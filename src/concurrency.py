"""Concurrency scenarios: two connections, stepped in a fixed order, under
READ COMMITTED, REPEATABLE READ and SERIALIZABLE.

  S2   Late reading during billing. Billing computes a premise's invoice; before it
       commits, a late reading for that premise is ingested. Neither transaction sees the
       other, so the reading can end up neither on the invoice nor flagged for a re-bill.
  S2B  Correction during a re-bill. A late reading already has a pending re-bill request;
       billing starts; the reading is corrected and committed; billing then rebuilds the
       invoice from its older snapshot. Checks the rebill fix in ingest_reading.
  S4   Deadlock. Two correction batches update the same two readings in opposite order;
       then the same batches in sorted order.
  S6   Lost update on payments. (a) A naive read-then-write of a "paid" amount in a lab
       table; (b) two record_payment calls for one invoice at the same time (two halves,
       or two full payments); (c) one payment larger than the balance.

All scenarios use December 2025 of the loaded data and restore it at the end.
Start from: meterctl init, meterctl generate --meters 60, meterctl seed-billing --through 2025-11.

Usage:  python -m src.concurrency                         (all four, prints only)
        python -m src.concurrency --only S2               (one scenario, e.g. the live demo)
        python -m src.concurrency --out my_concurrency    (also save results/my_concurrency/)
"""

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import date

import psycopg
from psycopg import IsolationLevel

from .bench_common import environment, write_json
from .db import RESULTS, connect, scalar

LEVELS = {"READ COMMITTED": IsolationLevel.READ_COMMITTED,
          "REPEATABLE READ": IsolationLevel.REPEATABLE_READ,
          "SERIALIZABLE": IsolationLevel.SERIALIZABLE}
P_START, P_END = date(2025, 12, 1), date(2026, 1, 1)     # the billing period every scenario uses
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


def start_in_background(fn):
    """Run one statement on another thread, so the main thread can see whether it blocks."""
    return ThreadPoolExecutor(max_workers=1).submit(fn)


def is_blocked(future, wait=0.4):
    try:
        future.result(timeout=wait)
        return False
    except FutureTimeout:
        return True
    except Exception:
        return False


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


def invoice_vs_readings(admin, meter, premise):
    """(kWh on the December invoice, kWh in the readings, rebill requests for the late slot)"""
    on_invoice = float(scalar(admin, "SELECT coalesce(sum(kwh), 0) FROM invoice_line l JOIN invoice i "
                                     "USING (invoice_id) WHERE i.premise_id = %s AND i.period_start = %s",
                              (premise, P_START)))
    in_db = float(scalar(admin, "SELECT sum(kwh) FROM meter_reading WHERE meter_id = %s "
                                "AND read_at >= %s AND read_at < %s", (meter, P_START, P_END)))
    flagged = scalar(admin, "SELECT count(*) FROM rebill_request WHERE meter_id = %s AND read_at = %s",
                     (meter, LATE_TS))
    return on_invoice, in_db, flagged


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
    on_invoice, in_db, flagged = invoice_vs_readings(admin, meter, premise)
    lost = abs(on_invoice - in_db) > 1e-6 and flagged == 0
    billing.close(); ingest.close(); admin.close()
    log(f"S2 {level:16s} {outcome}, retried={retried}, invoice kWh={on_invoice:.3f}, readings kWh={in_db:.3f}, "
        f"rebill requests={flagged} -> {'ANOMALY: late reading lost' if lost else 'correct'}")
    return {"outcome": outcome, "retried": retried, "invoice_kwh": on_invoice, "readings_kwh": in_db,
            "rebill_requests": flagged, "late_reading_lost": lost}


# ---------------------------------------------------------------- S2B
def s2b_correction(level):
    admin = connect()
    meter, premise = target(admin)
    reset_period(admin, premise)
    admin.execute("DELETE FROM meter_reading WHERE meter_id = %s AND read_at = %s", (meter, LATE_TS))
    run = new_run(admin)
    admin.execute(GENERATE, (premise, P_START, P_END, run))         # December is billed
    admin.execute(INGEST, (meter, LATE_TS, 1.0))                    # late reading -> rebill request R
    billing, ingest = tx_conn(level), tx_conn(level)
    billing.execute("SELECT 1")                                     # billing's snapshot starts here
    outcome = {}
    try:
        ingest.execute(INGEST, (meter, LATE_TS, 2.0))               # correction 1.0 -> 2.0, commits
        ingest.commit(); outcome["I2_correction"] = "committed"
    except psycopg.Error as e:
        ingest.rollback(); outcome["I2_correction"] = f"aborted {sqlstate(e)}"
    try:
        billing.execute(GENERATE, (premise, P_START, P_END, run))   # re-bill from the older snapshot
        billing.commit(); outcome["billing"] = "committed"
    except psycopg.Error as e:
        billing.rollback(); outcome["billing"] = f"aborted {sqlstate(e)}"
    retried = None
    if outcome["billing"] != "committed":
        billing.execute(GENERATE, (premise, P_START, P_END, run)); billing.commit(); retried = "billing"
    elif outcome["I2_correction"] != "committed":
        ingest.execute(INGEST, (meter, LATE_TS, 2.0)); ingest.commit(); retried = "I2_correction"
    on_invoice, in_db, flagged = invoice_vs_readings(admin, meter, premise)
    lost = abs(on_invoice - in_db) > 1e-6 and flagged == 0
    billing.close(); ingest.close()
    reset_period(admin, premise); admin.close()
    log(f"S2B {level:16s} {outcome}, retried={retried}, invoice kWh={on_invoice:.3f}, readings kWh={in_db:.3f}, "
        f"rebill requests={flagged} -> {'ANOMALY: correction lost' if lost else 'correct'}")
    return {"outcome": outcome, "retried": retried, "invoice_kwh": on_invoice, "readings_kwh": in_db,
            "rebill_requests": flagged, "correction_lost": lost}


# ---------------------------------------------------------------- S4
def s4_deadlock(level, sorted_order):
    admin = connect()
    meter, _ = target(admin)
    a, b = "2025-12-03 10:00:00+00", "2025-12-03 10:30:00+00"
    t1, t2 = tx_conn(level), tx_conn(level)
    order1, order2 = ([a, b], [a, b]) if sorted_order else ([a, b], [b, a])
    t1.execute(INGEST, (meter, order1[0], 0.7))                     # T1 locks its first reading
    f2 = start_in_background(lambda: (t2.execute(INGEST, (meter, order2[0], 0.8)),
                                      t2.execute(INGEST, (meter, order2[1], 0.8))))
    time.sleep(0.2)
    f1 = start_in_background(lambda: t1.execute(INGEST, (meter, order1[1], 0.7)))
    outcome = {}
    for name, fut, conn in [("T1", f1, t1), ("T2", f2, t2)]:
        try:
            fut.result(timeout=10)
            conn.commit()
            outcome[name] = "committed"
        except psycopg.Error as e:
            conn.rollback()
            outcome[name] = f"aborted {sqlstate(e)}"
    t1.close(); t2.close(); admin.close()
    variant = "sorted" if sorted_order else "opposite_order"
    log(f"S4 {variant:15s} {level:16s} {outcome}")
    return {"variant": variant, "level": level, "outcome": outcome}


# ---------------------------------------------------------------- S6
def s6_naive_lost_update(level):
    """Textbook lost update: two payments read the paid amount, both write 'what I read + 10'."""
    admin = connect()
    admin.execute("DROP TABLE IF EXISTS lab.account_naive")
    admin.execute("CREATE TABLE lab.account_naive (invoice_id int PRIMARY KEY, paid numeric NOT NULL)")
    admin.execute("INSERT INTO lab.account_naive VALUES (1, 0)")
    t1, t2 = tx_conn(level), tx_conn(level)
    read = "SELECT paid FROM lab.account_naive WHERE invoice_id = 1"
    write = "UPDATE lab.account_naive SET paid = %s WHERE invoice_id = 1"
    p1 = t1.execute(read).fetchone()[0]
    p2 = t2.execute(read).fetchone()[0]
    outcome = {}
    for name, conn, seen in [("T1", t1, p1), ("T2", t2, p2)]:
        try:
            conn.execute(write, (seen + 10,))
            conn.commit()
            outcome[name] = "committed"
        except psycopg.Error as e:
            conn.rollback()
            outcome[name] = f"aborted {sqlstate(e)}"
    final = float(scalar(admin, "SELECT paid FROM lab.account_naive WHERE invoice_id = 1"))
    committed = sum(1 for v in outcome.values() if v == "committed")
    lost = final < 10 * committed
    t1.close(); t2.close()
    admin.execute("DROP TABLE lab.account_naive"); admin.close()
    log(f"S6 naive_read_then_write {level:16s} both read {p1}/{p2}, {outcome}, final paid={final:.2f} "
        f"for {committed} committed payments of 10 -> {'ANOMALY: lost update' if lost else 'correct'}")
    return {"variant": "naive_read_then_write", "level": level, "outcome": outcome,
            "final_paid": final, "committed_payments": committed, "lost_update": lost}


def december_invoice(admin):
    """A fresh unpaid December invoice for the first premise; returns (invoice_id, total)."""
    _, premise = target(admin)
    reset_period(admin, premise)
    inv = scalar(admin, GENERATE, (premise, P_START, P_END, new_run(admin)))
    total = scalar(admin, "SELECT total_amount FROM v_invoice_total WHERE invoice_id = %s", (inv,))
    return inv, total


def s6_payments(level, split):
    """Two record_payment calls for one invoice, the second starting while the first is open.
    split=True: two halves of the balance. split=False: both pay the full balance."""
    admin = connect()
    inv, total = december_invoice(admin)
    amounts = [round(total / 2, 2), total - round(total / 2, 2)] if split else [total, total]
    call = "CALL record_payment(%s::bigint, %s::numeric, 'card')"
    t1, t2 = tx_conn(level), tx_conn(level)
    t2.execute("SELECT 1")                      # T2's transaction (and snapshot) starts first
    t1.execute(call, (inv, amounts[0]))
    fut = start_in_background(lambda: t2.execute(call, (inv, amounts[1])))
    t2_waited = is_blocked(fut)
    outcome = {}
    try:
        t1.commit(); outcome["T1"] = "committed"
    except psycopg.Error as e:
        t1.rollback(); outcome["T1"] = f"aborted {sqlstate(e)}"
    try:
        fut.result(timeout=10)
        t2.commit(); outcome["T2"] = "committed"
    except psycopg.errors.RaiseException as e:
        t2.rollback(); outcome["T2"] = f"refused: {e.diag.message_primary}"
    except psycopg.Error as e:
        t2.rollback(); outcome["T2"] = f"aborted {sqlstate(e)}"
    retried = None
    if outcome["T2"].startswith("aborted"):     # what the application does on 40001: retry
        try:
            admin.execute(call, (inv, amounts[1]))
            retried = "T2 retried: committed"
        except psycopg.errors.RaiseException as e:
            retried = f"T2 retried: refused: {e.diag.message_primary}"
    status, paid, balance = admin.execute("SELECT status, paid_amount, balance FROM v_invoice_total "
                                          "WHERE invoice_id = %s", (inv,)).fetchone()
    wrong = (balance <= 0 and status != "paid") or balance < 0
    t1.close(); t2.close()
    reset_period(admin); admin.close()
    variant = "two_halves" if split else "two_full_payments"
    log(f"S6 {variant:24s} {level:16s} total={total} T2 waited={t2_waited}, {outcome}, {retried}, "
        f"final status={status} paid={paid} balance={balance} -> "
        f"{'ANOMALY: ' + ('overpaid' if balance < 0 else 'settled but still issued') if wrong else 'correct'}")
    return {"variant": variant, "level": level, "invoice_total": float(total),
            "amounts": [float(a) for a in amounts], "t2_waited": t2_waited, "outcome": outcome,
            "retried": retried, "final_status": status, "paid": float(paid), "balance": float(balance),
            "anomaly": wrong}


def s6_overpay():
    """A single payment larger than the balance (no concurrency)."""
    admin = connect()
    inv, total = december_invoice(admin)
    try:
        admin.execute("CALL record_payment(%s::bigint, %s::numeric, 'card')", (inv, total + 10))
        outcome = "accepted"
    except psycopg.errors.RaiseException as e:
        outcome = f"refused: {e.diag.message_primary}"
    status, balance = admin.execute("SELECT status, balance FROM v_invoice_total WHERE invoice_id = %s",
                                    (inv,)).fetchone()
    reset_period(admin); admin.close()
    log(f"S6 overpay record_payment         pay total+10 on total={total}: {outcome}, status={status} balance={balance}")
    return {"variant": "overpay", "outcome": outcome, "final_status": status, "balance": float(balance)}


# ---------------------------------------------------------------- setup / restore
def backup_december():
    """The scenarios change December readings of the first meter; keep a copy to put back."""
    with connect() as conn:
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
    ap.add_argument("--only", default="S2,S2B,S4,S6", help="comma list of S2, S2B, S4, S6")
    ap.add_argument("--out", default=None, help="also save results/<out>/ (use a new name)")
    args = ap.parse_args()
    only = {s.strip().upper() for s in args.only.split(",")}
    with connect() as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS lab")
    backup_december()
    results = {}
    try:
        if "S2" in only:
            results["S2_late_reading"] = {lvl: s2_late_reading(lvl) for lvl in LEVELS}
        if "S2B" in only:
            results["S2B_correction_after_request"] = {lvl: s2b_correction(lvl) for lvl in LEVELS}
        if "S4" in only:
            results["S4_deadlock"] = ([s4_deadlock(lvl, False) for lvl in LEVELS]
                                      + [s4_deadlock(lvl, True) for lvl in LEVELS])
        if "S6" in only:
            results["S6_lost_update"] = ([s6_naive_lost_update(lvl) for lvl in LEVELS]
                                         + [s6_payments(lvl, split) for split in (True, False) for lvl in LEVELS]
                                         + [s6_overpay()])
        if args.out and results:
            out = RESULTS / args.out
            out.mkdir(parents=True, exist_ok=True)
            (out / "scenarios.json").write_text(json.dumps(results, indent=2, default=str) + "\n")
            (out / "scenarios_log.txt").write_text("\n".join(LOG) + "\n")
            with connect() as conn:
                env = environment(conn)
            env["arguments"] = vars(args)
            write_json(out / "environment.json", env)
    finally:
        restore_december()


if __name__ == "__main__":
    main()
