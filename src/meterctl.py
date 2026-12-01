"""meterctl: the command-line application for the smart-meter billing database.

    python -m src.meterctl init                              rebuild schema + reference data
    python -m src.meterctl generate --meters 60              customers + a year of readings
    python -m src.meterctl seed-billing --through 2025-05    bill past months, pay most invoices
    python -m src.meterctl bill --month 2025-06              billing run for one month
    python -m src.meterctl ingest FILE.csv                   late readings, one transaction each
    python -m src.meterctl usage --customer 2 --month 2025-06   daily usage + invoice
    python -m src.meterctl pay --invoice 307 --amount 20     record a payment
    python -m src.meterctl refresh | stats
"""

import argparse
import csv
import random
import time
from datetime import date
from pathlib import Path

import psycopg

from . import generator
from .db import REPO, RETRYABLE, connect, in_transaction, reset_schema, wait_for_db

GENERATED = REPO / "data" / "generated"
TRIES = 10       # attempts per transaction for ingest and bill (1 try + up to 9 retries)


def month_bounds(text):
    """'2025-06' -> (date(2025, 6, 1), date(2025, 7, 1))"""
    y, m = map(int, text.split("-"))
    return date(y, m, 1), date(y + (m == 12), m % 12 + 1, 1)


def read_csv_rows(path):
    """Rows of a reading CSV with columns serial_no, read_at, kwh, quality."""
    with open(path, newline="") as f:
        for rec in csv.DictReader(f):
            yield rec["serial_no"], rec["read_at"], float(rec["kwh"]), rec.get("quality") or "A"


def cmd_init(args):
    wait_for_db()
    reset_schema()
    print("schema created")


def cmd_generate(args):
    GENERATED.mkdir(parents=True, exist_ok=True)
    holdout = GENERATED / f"late_readings_{args.holdout_month}.csv"
    t0 = time.perf_counter()
    with connect(autocommit=False) as conn:
        loaded, held = generator.generate(conn, args.meters, days=args.days, seed=args.seed,
                                          holdout_month=args.holdout_month, holdout_csv=holdout)
        conn.commit()
    with connect() as conn:
        conn.execute("VACUUM ANALYZE")
        conn.execute("REFRESH MATERIALIZED VIEW mv_daily_usage")
    print(f"loaded {loaded:,} readings for {args.meters} meters in {time.perf_counter() - t0:.1f}s")
    print(f"held back {held:,} late readings for {args.holdout_month} -> {holdout.relative_to(REPO)}")


def cmd_ingest(args):
    """Each reading is its own SERIALIZABLE transaction, retried on conflict, so a late
    reading cannot slip past a billing run that is running at the same time (scenario S2).
    If a reading fails all 10 attempts, ingest stops there; earlier readings stay committed.
    Running the same file again is safe because ingest_reading is an upsert."""
    counts = {"inserted": 0, "updated": 0}
    retries = 0
    t0 = time.perf_counter()
    count_sql = "SELECT (SELECT count(*) FROM rebill_request), (SELECT count(*) FROM usage_alert)"
    with connect(autocommit=False) as conn:
        before = conn.execute(count_sql).fetchone()
        meters = dict(conn.execute("SELECT serial_no, meter_id FROM meter").fetchall())
        conn.commit()
        for row_no, (serial, read_at, kwh, quality) in enumerate(read_csv_rows(args.file), start=1):
            if serial not in meters:
                raise SystemExit(f"ingest stopped at data row {row_no}: unknown meter serial {serial!r}. "
                                 f"{sum(counts.values()):,} readings before this row were committed.")
            try:
                result, r = in_transaction(conn, lambda c: c.execute(
                    "SELECT ingest_reading(%s::int, %s::timestamptz, %s::numeric, %s::char)",
                    (meters[serial], read_at, kwh, quality)).fetchone()[0], tries=TRIES)
            except RETRYABLE as e:
                raise SystemExit(f"ingest stopped at data row {row_no}: {e.sqlstate} on all {TRIES} attempts. "
                                 f"{sum(counts.values()):,} readings before this row were committed and stay.")
            counts[result] += 1
            retries += r
        after = conn.execute(count_sql).fetchone()
        conn.commit()
    secs = time.perf_counter() - t0
    total = sum(counts.values())
    print(f"ingested {total:,} readings in {secs:.2f}s ({total / secs:,.0f}/s): "
          f"{counts['inserted']} new, {counts['updated']} corrected, {retries} retries")
    print(f"rebill requests +{after[0] - before[0]}, usage alerts +{after[1] - before[1]}")


def cmd_bill(args):
    """The whole month is one SERIALIZABLE transaction (retried up to 10 times)."""
    start, end = month_bounds(args.month)
    with connect(autocommit=False) as conn:
        t0 = time.perf_counter()
        try:
            run, _ = in_transaction(conn, lambda c: c.execute(
                "SELECT run_billing(%s, %s)", (start, end)).fetchone()[0], tries=TRIES)
        except RETRYABLE as e:
            raise SystemExit(f"billing {start}..{end} failed on all {TRIES} attempts ({e.sqlstate}); "
                             "nothing was billed. Run it again when no readings are being ingested.")
        secs = time.perf_counter() - t0
        status, n = conn.execute("SELECT status, invoices FROM billing_run WHERE run_id = %s",
                                 (run,)).fetchone()
        total, kwh = conn.execute("SELECT sum(total_amount), sum(total_kwh) FROM v_invoice_total "
                                  "JOIN invoice USING (invoice_id) WHERE run_id = %s", (run,)).fetchone()
        conn.commit()
    print(f"billing run {run} for {start}..{end}: {status}, {n} invoices in {secs:.2f}s")
    if total is not None:
        print(f"billed {kwh:,.1f} kWh, ${total:,.2f}")


# Daily usage of one meter for one month. A plain range on read_at (not a function of it),
# so PostgreSQL reads only that month's partition and uses the (meter_id, read_at) primary
# key. Same idea as rewrite QO1 in sql/queries/query_optimization.sql.
DAILY_USAGE = """
    SELECT (read_at AT TIME ZONE 'UTC')::date AS day, sum(kwh) AS kwh, count(*) AS readings,
           count(*) FILTER (WHERE quality = 'E') AS estimated
    FROM meter_reading
    WHERE meter_id = %(meter)s
      AND read_at >= (%(start)s::date)::timestamp AT TIME ZONE 'UTC'
      AND read_at <  (%(end)s::date)::timestamp AT TIME ZONE 'UTC'
    GROUP BY 1
    ORDER BY 1"""


def daily_usage(conn, meter_id, start, end):
    """(day, kwh, readings, estimated) for every day of [start, end) that has readings."""
    return conn.execute(DAILY_USAGE, {"meter": meter_id, "start": start, "end": end}).fetchall()


def cmd_usage(args):
    start, end = month_bounds(args.month)
    with connect() as conn:
        rows = conn.execute(
            "SELECT full_name, address_line, city, tariff_code, meter_id, serial_no "
            "FROM v_customer_meter WHERE customer_id = %s ORDER BY premise_id", (args.customer,)).fetchall()
        if not rows:
            print("no such customer")
            return
        for name, addr, city, tariff, meter_id, serial in rows:
            print(f"{name} | {addr}, {city} | tariff {tariff} | meter {serial}")
            days = daily_usage(conn, meter_id, start, end)
            peak = max((float(d[1]) for d in days), default=1.0) or 1.0
            for day, kwh, n, est in days:
                bar = "#" * int(round(float(kwh) / peak * 40))
                flag = f"  ({48 - n} missing, {est} est.)" if n < 48 or est else ""
                print(f"  {day}  {float(kwh):6.2f} kWh  {bar}{flag}")
        invoices = conn.execute(
            "SELECT invoice_id, premise_id, status, total_kwh, standing_charge, total_amount, paid_amount, balance "
            "FROM v_invoice_total WHERE customer_id = %s AND period_start = %s ORDER BY premise_id",
            (args.customer, start)).fetchall()
        for inv_id, premise_id, status, kwh, standing, total, paid, bal in invoices:
            print(f"invoice {inv_id} (premise {premise_id}) {start}..{end} [{status}]")
            for band, lkwh, rate in conn.execute(
                    "SELECT band, kwh, rate FROM invoice_line WHERE invoice_id = %s ORDER BY rate", (inv_id,)):
                print(f"  {band:9s} {lkwh:9.3f} kWh x ${rate:.4f} = ${lkwh * rate:8.2f}")
            print(f"  standing charge {'':>23} ${standing:8.2f}")
            print(f"  total {kwh:.1f} kWh {'':>21} ${total:8.2f}   paid ${paid:.2f}   balance ${bal:.2f}")
        if not invoices:
            print("no invoice for this period yet (run: meterctl bill --month ...)")


def cmd_pay(args):
    with connect() as conn:
        try:
            conn.execute("CALL record_payment(%s::bigint, %s::numeric, %s::text)",
                         (args.invoice, args.amount, args.method))
        except psycopg.errors.RaiseException as e:
            print(f"payment rejected: {e.diag.message_primary}")
            return
        status, bal = conn.execute("SELECT status, balance FROM v_invoice_total WHERE invoice_id = %s",
                                   (args.invoice,)).fetchone()
    print(f"payment recorded; invoice {args.invoice} is {status}, balance ${bal:.2f}")


def cmd_seed_billing(args):
    """Bill January..`through` and pay about 85% of the invoices (fixed random seed 7)."""
    rng = random.Random(7)
    y, last = map(int, args.through.split("-"))
    with connect() as conn:
        for m in range(1, last + 1):
            start, end = month_bounds(f"{y}-{m:02d}")
            run = conn.execute("SELECT run_billing(%s, %s)", (start, end)).fetchone()[0]
            # pay the open balance (equal to the total unless a payment was already made)
            invoices = conn.execute(
                "SELECT invoice_id, balance FROM v_invoice_total JOIN invoice USING (invoice_id) "
                "WHERE run_id = %s", (run,)).fetchall()
            for inv, amount in invoices:
                if rng.random() < 0.85 and amount > 0:
                    conn.execute("CALL record_payment(%s::bigint, %s::numeric, %s::text)",
                                 (inv, amount, rng.choice(["card", "bank", "cash"])))
        total, paid = conn.execute("SELECT count(*), count(*) FILTER (WHERE status = 'paid') FROM invoice").fetchone()
        print(f"{total} invoices, {paid} paid")


def cmd_refresh(args):
    with connect() as conn:
        t0 = time.perf_counter()
        conn.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_daily_usage")
        print(f"mv_daily_usage refreshed in {time.perf_counter() - t0:.2f}s")


def cmd_stats(args):
    with connect() as conn:
        for table in ["customer", "premise", "meter", "meter_reading", "billing_run", "invoice",
                      "invoice_line", "payment", "usage_alert", "rebill_request", "mv_daily_usage"]:
            n = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            size = conn.execute("SELECT pg_size_pretty(sum(pg_total_relation_size(c.oid))) FROM pg_class c "
                                "WHERE c.oid = %s::regclass OR c.oid IN (SELECT inhrelid FROM pg_inherits "
                                "WHERE inhparent = %s::regclass)", (table, table)).fetchone()[0]
            print(f"{table:16s} {n:>12,} rows  {size}")


def main():
    ap = argparse.ArgumentParser(prog="meterctl", description="Smart-meter billing application")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    g = sub.add_parser("generate")
    g.add_argument("--meters", type=int, default=60)
    g.add_argument("--days", type=int, default=365)
    g.add_argument("--seed", type=int, default=157)
    g.add_argument("--holdout-month", default="2025-06")
    g.set_defaults(fn=cmd_generate)
    s = sub.add_parser("seed-billing")
    s.add_argument("--through", default="2025-05")
    s.set_defaults(fn=cmd_seed_billing)
    b = sub.add_parser("bill")
    b.add_argument("--month", required=True)
    b.set_defaults(fn=cmd_bill)
    i = sub.add_parser("ingest")
    i.add_argument("file", type=Path)
    i.set_defaults(fn=cmd_ingest)
    u = sub.add_parser("usage")
    u.add_argument("--customer", type=int, required=True)
    u.add_argument("--month", required=True)
    u.set_defaults(fn=cmd_usage)
    p = sub.add_parser("pay")
    p.add_argument("--invoice", type=int, required=True)
    p.add_argument("--amount", type=float, required=True)
    p.add_argument("--method", default="card", choices=["card", "bank", "cash"])
    p.set_defaults(fn=cmd_pay)
    sub.add_parser("refresh").set_defaults(fn=cmd_refresh)
    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
