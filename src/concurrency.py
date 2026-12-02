"""Concurrency scenarios: two connections, stepped in a fixed order, under
READ COMMITTED, REPEATABLE READ and SERIALIZABLE.

  S2  Late reading during billing. Billing computes a premise's invoice; before it
      commits, a late reading for that premise is ingested. Neither transaction sees the
      other, so the reading can end up neither on the invoice nor flagged for a re-bill.
  S4  Deadlock. Two correction batches update the same two readings in opposite order;
      then the same batches in sorted order.
  S6  Lost update on payments. (a) A naive read-then-write of a "paid" amount in a lab
      table; (b) two record_payment calls paying half of one invoice each, at the same time.

All scenarios use December 2025 of the loaded data and restore it at the end.
Start from: meterctl init, meterctl generate --meters 60, meterctl seed-billing.

Usage:  python -m src.concurrency                       (all scenarios, print only)
        python -m src.concurrency --only S2             (one scenario, e.g. the live demo)
        python -m src.concurrency --out my_concurrency  (also save results/my_concurrency/)
"""

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import date

import psycopg
from psycopg import IsolationLevel

from .db import RESULTS, connect, scalar

LEVELS = {"READ COMMITTED": IsolationLevel.READ_COMMITTED,
          "REPEATABLE READ": IsolationLevel.REPEATABLE_READ,
          "SERIALIZABLE": IsolationLevel.SERIALIZABLE}
P_START, P_END = date(2025, 12, 1), date(2026, 1, 1)     # the billing period the scenarios use
LATE_TS = "2025-12-15 18:00:00+00"                       # the half-hour slot of the "late" reading
INGEST = "SELECT ingest_reading(%s::int, %s::timestamptz, %s::numeric)"
GENERATE = "SELECT generate_invoice(%s::int, %s::date, %s::date, %s::int)"
LOG = []


def log(msg):
    print(msg)
    LOG.append(msg)


def tx_conn(level):
    """A connection whose transactions run at the given isolation level."""
    conn = connect(autocommit=False)
    conn.isolation_level = LEVELS[level]
    return conn


def sqlstate(exc):
    return getattr(exc, "sqlstate", None) or type(exc).__name__


def in_background(fn):
    """Run statements on another thread, so the main thread can see whether they block."""
    return ThreadPoolExecutor(max_workers=1).submit(fn)


def target(conn):
    """The meter and premise the scenarios use: the first meter."""
    return conn.execute("SELECT meter_id, premise_id FROM meter ORDER BY meter_id LIMIT 1").fetchone()


def reset_period(conn, premise=None):
    """Remove December invoices (and their lines, payments, rebill requests)."""
    cond = "period_start = %s" + (" AND premise_id = %s" if premise else "")
    params = (P_START, premise) if premise else (P_START,)
    ids = f"SELECT invoice_id FROM invoice WHERE {cond}"
    conn.execute(f"DELETE FROM rebill_request WHERE invoice_id IN ({ids})", params)
    conn.execute(f"DELETE FROM payment WHERE invoice_id IN ({ids})", params)
    conn.execute(f"DELETE FROM invoice WHERE {cond}", params)


def new_run(conn):
    return scalar(conn, "INSERT INTO billing_run (period_start, period_end, status) "
                        "VALUES (%s, %s, 'done') RETURNING run_id", (P_START, P_END))


# ---------------------------------------------------------------- S2
def s2_late_reading(level):
    admin = connect()
    meter, premise = target(admin)
    reset_period(admin, premise)
    admin.execute("DELETE FROM meter_reading WHERE meter_id = %s AND read_at = %s", (meter, LATE_TS))
    run = new_run(admin)
    billing, ingest = tx_conn(level), tx_conn(level)
    billing.execute(GENERATE, (premise, P_START, P_END, run))      # 1. billing computes the invoice
    ingest.execute(INGEST, (meter, LATE_TS, 3.0))                  # 2. late reading: no invoice visible yet
    outcome = {}
    for name, conn in [("ingest", ingest), ("billing", billing)]:  # 3. ingest commits, then billing
        try:
            conn.commit()
            outcome[name] = "committed"
        except psycopg.Error as e:
            conn.rollback()
            outcome[name] = f"aborted {sqlstate(e)}"
    retried = None
    if outcome["billing"] != "committed":                          # what the application does: retry
        billing.execute(GENERATE, (premise, P_START, P_END, run)); billing.commit()
        retried = "billing"
    elif outcome["ingest"] != "committed":
        ingest.execute(INGEST, (meter, LATE_TS, 3.0)); ingest.commit()
        retried = "ingest"
    on_invoice = float(scalar(admin, "SELECT coalesce(sum(kwh), 0) FROM invoice_line l JOIN invoice i "
                                     "USING (invoice_id) WHERE i.premise_id = %s AND i.period_start = %s",
                              (premise, P_START)))
    in_db = float(scalar(admin, "SELECT sum(kwh) FROM meter_reading WHERE meter_id = %s "
                                "AND read_at >= %s AND read_at < %s", (meter, P_START, P_END)))
    flagged = scalar(admin, "SELECT count(*) FROM rebill_request WHERE meter_id = %s AND read_at = %s",
                     (meter, LATE_TS))
    lost = abs(on_invoice - in_db) > 1e-6 and flagged == 0
    billing.close(); ingest.close(); admin.close()
    log(f"S2 {level:16s} {outcome}, retried={retried}, invoice kWh={on_invoice:.3f}, readings kWh={in_db:.3f}, "
        f"rebill requests={flagged} -> {'ANOMALY: late reading lost' if lost else 'correct'}")
    return {"outcome": outcome, "retried": retried, "invoice_kwh": on_invoice, "readings_kwh": in_db,
            "rebill_requests": flagged, "late_reading_lost": lost}


# ---------------------------------------------------------------- S4
def s4_deadlock(level, sorted_order):
    """T1 corrects reading a then b; T2 corrects b then a (or a then b when sorted)."""
    admin = connect()
    meter, _ = target(admin)
    admin.close()
    a, b = "2025-12-03 10:00:00+00", "2025-12-03 10:30:00+00"
    order1, order2 = ([a, b], [a, b]) if sorted_order else ([a, b], [b, a])
    t1, t2 = tx_conn(level), tx_conn(level)
    t1.execute(INGEST, (meter, order1[0], 0.7))                     # T1 locks its first reading
    f2 = in_background(lambda: (t2.execute(INGEST, (meter, order2[0], 0.8)),
                                t2.execute(INGEST, (meter, order2[1], 0.8))))
    time.sleep(0.2)                                                 # T2 takes its first lock (or waits)
    f1 = in_background(lambda: t1.execute(INGEST, (meter, order1[1], 0.7)))
    outcome = {}
    for name, fut, conn in [("T1", f1, t1), ("T2", f2, t2)]:
        try:
            fut.result(timeout=10)
            conn.commit()
            outcome[name] = "committed"
        except psycopg.Error as e:
            conn.rollback()
            outcome[name] = f"aborted {sqlstate(e)}"
    t1.close(); t2.close()
    variant = "sorted" if sorted_order else "opposite_order"
    log(f"S4 {variant:15s} {level:16s} {outcome}")
    return {"variant": variant, "level": level, "outcome": outcome}


# ---------------------------------------------------------------- S6
def s6_naive(level):
    """Textbook lost update: two payments read the paid amount, both write 'what I read + 10'."""
    admin = connect()
    admin.execute("DROP TABLE IF EXISTS lab.account_naive")
    admin.execute("CREATE TABLE lab.account_naive (invoice_id int PRIMARY KEY, paid numeric NOT NULL)")
    admin.execute("INSERT INTO lab.account_naive VALUES (1, 0)")
    t1, t2 = tx_conn(level), tx_conn(level)
    read = "SELECT paid FROM lab.account_naive WHERE invoice_id = 1"
    p1 = t1.execute(read).fetchone()[0]
    p2 = t2.execute(read).fetchone()[0]
    outcome = {}
    for name, conn, seen in [("T1", t1, p1), ("T2", t2, p2)]:
        try:
            conn.execute("UPDATE lab.account_naive SET paid = %s WHERE invoice_id = 1", (seen + 10,))
            conn.commit()
            outcome[name] = "committed"
        except psycopg.Error as e:
            conn.rollback()
            outcome[name] = f"aborted {sqlstate(e)}"
    final = float(scalar(admin, read))
    committed = sum(1 for v in outcome.values() if v == "committed")
    lost = final < 10 * committed
    t1.close(); t2.close()
    admin.execute("DROP TABLE lab.account_naive"); admin.close()
    log(f"S6 naive read-then-write   {level:16s} both read {p1}/{p2}, {outcome}, final paid={final:.2f} "
        f"for {committed} committed payments of 10 -> {'ANOMALY: lost update' if lost else 'correct'}")
    return {"case": "naive", "level": level, "outcome": outcome, "final_paid": final,
            "committed_payments": committed, "lost_update": lost}


def s6_record_payment(level):
    """Two record_payment calls, each paying half of one fresh December invoice. T2 starts
    its transaction first, then T1 pays and holds the row lock while T2 tries to pay."""
    admin = connect()
    _, premise = target(admin)
    reset_period(admin, premise)
    inv = scalar(admin, GENERATE, (premise, P_START, P_END, new_run(admin)))
    total = scalar(admin, "SELECT total_amount FROM v_invoice_total WHERE invoice_id = %s", (inv,))
    half = round(total / 2, 2)
    amounts = [half, total - half]
    call = "CALL record_payment(%s::bigint, %s::numeric, 'card')"
    t1, t2 = tx_conn(level), tx_conn(level)
    t2.execute("SELECT 1")                                  # T2's transaction (and snapshot) starts
    t1.execute(call, (inv, amounts[0]))                     # T1 locks the invoice row
    fut = in_background(lambda: t2.execute(call, (inv, amounts[1])))
    try:                                                    # does T2 block on T1's lock?
        fut.result(timeout=0.4)
        t2_waited = False
    except FutureTimeout:
        t2_waited = True
    except psycopg.Error:
        t2_waited = False
    outcome = {}
    t1.commit(); outcome["T1"] = "committed"
    try:
        fut.result(timeout=10)
        t2.commit(); outcome["T2"] = "committed"
    except psycopg.Error as e:
        t2.rollback(); outcome["T2"] = f"aborted {sqlstate(e)}"
    retried = None
    if outcome["T2"] != "committed":                        # what the application does on 40001: retry
        admin.execute(call, (inv, amounts[1]))
        retried = "T2"
    status, paid, balance = admin.execute("SELECT status, paid_amount, balance FROM v_invoice_total "
                                          "WHERE invoice_id = %s", (inv,)).fetchone()
    wrong = paid != total or status != "paid"
    t1.close(); t2.close()
    reset_period(admin); admin.close()
    log(f"S6 record_payment (halves) {level:16s} total={total} T2 waited={t2_waited}, {outcome}, retried={retried}, "
        f"final status={status} paid={paid} balance={balance} -> {'ANOMALY' if wrong else 'correct'}")
    return {"case": "record_payment_two_halves", "level": level, "invoice_total": float(total),
            "t2_waited": t2_waited, "outcome": outcome, "retried": retried, "final_status": status,
            "paid": float(paid), "balance": float(balance), "anomaly": wrong}


# ---------------------------------------------------------------- setup / restore
def backup_december():
    """The scenarios change December readings of the first meter; keep a copy to put back."""
    with connect() as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS lab")
        conn.execute("DROP TABLE IF EXISTS lab.conc_backup")
        conn.execute("CREATE TABLE lab.conc_backup AS SELECT r.* FROM meter_reading r WHERE r.meter_id IN "
                     "(SELECT meter_id FROM meter ORDER BY meter_id LIMIT 1) AND r.read_at >= %s AND r.read_at < %s",
                     (P_START, P_END))


def restore_december():
    with connect() as conn:
        reset_period(conn)
        conn.execute("DELETE FROM usage_alert WHERE read_at >= %s AND read_at < %s", (P_START, P_END))
        conn.execute("DELETE FROM meter_reading r WHERE r.read_at >= %s AND r.read_at < %s AND r.meter_id IN "
                     "(SELECT DISTINCT meter_id FROM lab.conc_backup)", (P_START, P_END))
        conn.execute("INSERT INTO meter_reading SELECT * FROM lab.conc_backup")
        conn.execute("DROP TABLE lab.conc_backup")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="S2,S4,S6", help="comma list of S2, S4, S6")
    ap.add_argument("--out", default=None, help="also save results/<out>/ (use a new name)")
    args = ap.parse_args()
    only = {s.strip().upper() for s in args.only.split(",")}
    backup_december()
    results = {}
    try:
        if "S2" in only:
            results["S2_late_reading"] = {lvl: s2_late_reading(lvl) for lvl in LEVELS}
        if "S4" in only:
            results["S4_deadlock"] = ([s4_deadlock(lvl, False) for lvl in LEVELS]
                                      + [s4_deadlock(lvl, True) for lvl in LEVELS])
        if "S6" in only:
            results["S6_lost_update"] = ([s6_naive(lvl) for lvl in LEVELS]
                                         + [s6_record_payment(lvl) for lvl in LEVELS])
        if args.out:
            out = RESULTS / args.out
            out.mkdir(parents=True, exist_ok=True)
            with connect() as conn:
                results["readings_in_database"] = scalar(conn, "SELECT count(*) FROM meter_reading")
            (out / "scenarios.json").write_text(json.dumps(results, indent=2, default=str) + "\n")
            (out / "scenarios_log.txt").write_text("\n".join(LOG) + "\n")
    finally:
        restore_december()


if __name__ == "__main__":
    main()
