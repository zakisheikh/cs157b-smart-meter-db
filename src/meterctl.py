"""meterctl: the command-line application for the smart-meter billing database.

    python -m src.meterctl init                              rebuild schema + reference data
    python -m src.meterctl generate --meters 60              customers + a year of readings
    python -m src.meterctl seed-billing --through 2025-05    bill past months, pay most invoices
    python -m src.meterctl bill --month 2025-06              billing run for one month
    python -m src.meterctl ingest FILE.csv                   late readings, one transaction each
    python -m src.meterctl usage --customer 2 --month 2025-06   daily usage + invoice
    python -m src.meterctl pay --invoice 307 --amount 20     record a payment
    python -m src.meterctl stats                             row counts and sizes
"""

import argparse
import csv
import random
import time
from datetime import date
from pathlib import Path

import psycopg

from . import generator
from .db import REPO, connect, in_transaction, reset_schema

GENERATED = REPO / "data" / "generated"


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
    reset_schema()
    print("schema dropped and recreated (all earlier data erased)")


def cmd_generate(args):
    GENERATED.mkdir(parents=True, exist_ok=True)
    holdout = GENERATED / "late_readings_2025-06.csv"
    require_empty_database()
    t0 = time.perf_counter()
    with connect(autocommit=False) as conn:
        loaded, held = generator.generate(conn, args.meters, holdout_month="2025-06", holdout_csv=holdout)
        conn.commit()
    with connect() as conn:
        conn.execute("VACUUM ANALYZE")
    print(f"loaded {loaded:,} readings for {args.meters} meters in {time.perf_counter() - t0:.1f}s")
    print(f"held back {held:,} late readings for 2025-06 -> {holdout.relative_to(REPO)}")


def cmd_ingest(args):
    """Each reading is its own SERIALIZABLE transaction, retried on conflict, so a late
    reading cannot slip past a billing run that is running at the same time (scenario S2).
    Running the same file again is safe because ingest_reading is an upsert."""
    require_file(args.file)
    counts = {"inserted": 0, "updated": 0}
    retries = 0
    t0 = time.perf_counter()
    count_sql = "SELECT (SELECT count(*) FROM rebill_request), (SELECT count(*) FROM usage_alert)"
    with connect(autocommit=False) as conn:
        before = conn.execute(count_sql).fetchone()
        meters = dict(conn.execute("SELECT serial_no, meter_id FROM meter").fetchall())
        conn.commit()
        for serial, read_at, kwh, quality in read_csv_rows(args.file):
            result, r = in_transaction(conn, lambda c: c.execute(
                "SELECT ingest_reading(%s::int, %s::timestamptz, %s::numeric, %s::char)",
                (meters[serial], read_at, kwh, quality)).fetchone()[0])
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
    """The whole month is one SERIALIZABLE transaction (up to 10 attempts in all)."""
    start, end = month_bounds(args.month)
    with connect(autocommit=False) as conn:
        t0 = time.perf_counter()
        run, _ = in_transaction(conn, lambda c: c.execute(
            "SELECT run_billing(%s, %s)", (start, end)).fetchone()[0])
        secs = time.perf_counter() - t0
        status, n = conn.execute("SELECT status, invoices FROM billing_run WHERE run_id = %s",
                                 (run,)).fetchone()
        total, kwh = conn.execute("SELECT sum(total_amount), sum(total_kwh) FROM v_invoice_total "
                                  "JOIN invoice USING (invoice_id) WHERE run_id = %s", (run,)).fetchone()
        conn.commit()
    print(f"billing run {run} for {start}..{end}: {status}, {n} invoices in {secs:.2f}s")
    if total is not None:
        print(f"billed {kwh:,.1f} kWh, ${total:,.2f}")
        if not kwh:
            print(f"warning: no readings for {args.month}; only standing charges were billed")


# Daily usage of one meter for one month. A plain range on read_at (not a function of it),
# so PostgreSQL reads only that month's partition and uses the (meter_id, read_at) primary
# key (see QO1 in sql/queries/partition_experiment.sql).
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
            print(f"no such customer: {args.customer}")
            raise SystemExit(1)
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
    if not round(args.amount, 2) > 0:              # 0.001 rounds to 0.00 cents; also catches nan
        print("payment rejected: amount must be greater than 0")
        raise SystemExit(1)
    with connect() as conn:
        try:
            conn.execute("CALL record_payment(%s::bigint, %s::numeric, %s::text)",
                         (args.invoice, args.amount, args.method))
        except psycopg.errors.RaiseException as e:
            print(f"payment rejected: {e.diag.message_primary}")
            raise SystemExit(1)              # a refused payment is an error for scripts that call meterctl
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


def cmd_stats(args):
    with connect() as conn:
        for table in ["customer", "premise", "meter", "meter_reading", "billing_run", "invoice",
                      "invoice_line", "payment", "usage_alert", "rebill_request"]:
            n = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            size = conn.execute("SELECT pg_size_pretty(sum(pg_total_relation_size(c.oid))) FROM pg_class c "
                                "WHERE c.oid = %s::regclass OR c.oid IN (SELECT inhrelid FROM pg_inherits "
                                "WHERE inhparent = %s::regclass)", (table, table)).fetchone()[0]
            print(f"{table:16s} {n:>12,} rows  {size}")


def month_arg(text):
    """argparse type for --month / --through: 'YYYY-MM' with a real month."""
    try:
        month_bounds(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"month must be YYYY-MM, for example 2025-06 (got {text!r})")
    return text


def require_file(path):
    if not Path(path).is_file():
        print(f"file not found: {path}")
        raise SystemExit(1)


def require_empty_database():
    """generate adds customers and readings; on a database that already has them it would fail."""
    with connect() as conn:
        if conn.execute("SELECT count(*) FROM customer").fetchone()[0]:
            print("the database already has data; run `python -m src.meterctl init` first (it erases everything)")
            raise SystemExit(1)


def main():
    ap = argparse.ArgumentParser(prog="meterctl", description="Smart-meter billing application")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")
    sub.add_parser("init", help="drop and recreate the schema (erases all data)").set_defaults(fn=cmd_init)
    g = sub.add_parser("generate", help="create customers and a year of readings (after init)")
    g.add_argument("--meters", type=int, default=60)
    g.set_defaults(fn=cmd_generate)
    s = sub.add_parser("seed-billing", help="bill January to --through and pay about 85%% of invoices")
    s.add_argument("--through", type=month_arg, default="2025-05")
    s.set_defaults(fn=cmd_seed_billing)
    b = sub.add_parser("bill", help="billing run for one month (re-running it rebuilds unpaid invoices)")
    b.add_argument("--month", type=month_arg, required=True)
    b.set_defaults(fn=cmd_bill)
    i = sub.add_parser("ingest", help="load (late) readings from a CSV file")
    i.add_argument("file", type=Path)
    i.set_defaults(fn=cmd_ingest)
    u = sub.add_parser("usage", help="one customer's daily usage and invoice for a month")
    u.add_argument("--customer", type=int, required=True)
    u.add_argument("--month", type=month_arg, required=True)
    u.set_defaults(fn=cmd_usage)
    p = sub.add_parser("pay", help="record a payment on an invoice")
    p.add_argument("--invoice", type=int, required=True)
    p.add_argument("--amount", type=float, required=True)
    p.add_argument("--method", default="card", choices=["card", "bank", "cash"])
    p.set_defaults(fn=cmd_pay)
    sub.add_parser("stats", help="row counts and sizes").set_defaults(fn=cmd_stats)
    args = ap.parse_args()
    try:
        args.fn(args)
    except psycopg.OperationalError as e:
        print(f"cannot reach the database ({str(e).splitlines()[0] if str(e) else 'connection failed'}); "
              "start it with: docker compose up -d --wait")
        raise SystemExit(1)
    except psycopg.errors.UndefinedTable:
        print("the schema is missing; run: python -m src.meterctl init")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
