"""Data preparation checks on the application database. Changes nothing: every statement that
writes runs inside a transaction that is rolled back.

Needs the application data (meterctl init, generate --meters 60, seed-billing).

Usage: python -m src.data_checks            # writes results/data_quality/data_quality.txt
       python -m src.data_checks --out DIR
"""

import argparse
from pathlib import Path

import psycopg

from .db import REPO, RESULTS, connect, scalar

SLOTS_PER_DAY = 48


def profile(conn, say):
    one = lambda sql: scalar(conn, sql)
    meters = one("SELECT count(*) FROM meter")
    stored = one("SELECT count(*) FROM meter_reading")
    days = one("SELECT (max(read_at)::date - min(read_at)::date) + 1 FROM meter_reading")
    expected = meters * days * SLOTS_PER_DAY
    late_file = REPO / "data" / "generated" / "late_readings_2025-06.csv"
    held = sum(1 for _ in open(late_file)) - 1 if late_file.exists() else 0
    held_in = one("SELECT count(*) FROM meter_reading WHERE to_char(read_at, 'YYYY-MM') = '2025-06' "
                  "AND received_at > read_at + interval '30 days'")
    waiting = max(held - held_in, 0)
    missing = expected - stored - waiting

    say("1. Completeness")
    say(f"   meters {meters}, days {days}, half hours expected {expected:,}")
    say(f"   stored {stored:,}; held back as late and not yet ingested {waiting:,}")
    say(f"   missing {missing:,} ({100 * missing / expected:.2f}%): simulated gaps and outages, left as gaps")
    lo, hi = conn.execute("SELECT min(c), max(c) FROM (SELECT count(*) c FROM meter_reading GROUP BY meter_id) x").fetchone()
    say(f"   readings per meter: fewest {lo:,}, most {hi:,}")

    say("2. Uniqueness and validity (all should be 0)")
    for label, sql in [
        ("duplicate (meter, time) pairs", "SELECT count(*) - count(DISTINCT (meter_id, read_at)) FROM meter_reading"),
        ("missing energy value", "SELECT count(*) FROM meter_reading WHERE kwh IS NULL"),
        ("energy below 0 or 100 kWh and above", "SELECT count(*) FROM meter_reading WHERE kwh < 0 OR kwh >= 100"),
        ("time not on a half hour", "SELECT count(*) FROM meter_reading WHERE extract(epoch FROM read_at) % 1800 <> 0"),
    ]:
        say(f"   {label}: {one(sql):,}")

    say("3. Quality flags, unusual values and late arrivals")
    est = one("SELECT count(*) FROM meter_reading WHERE quality = 'E'")
    say(f"   flagged estimated: {est:,} ({100 * est / stored:.2f}%)")
    med, p999, top = conn.execute("SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY kwh), "
                                  "percentile_cont(0.999) WITHIN GROUP (ORDER BY kwh), max(kwh) FROM meter_reading").fetchone()
    big = one("SELECT count(*) FROM meter_reading WHERE kwh > 8")
    say(f"   energy per half hour: median {med:.3f}, 99.9th percentile {p999:.3f}, largest {top} kWh")
    say(f"   readings above 8 kWh: {big} (kept and billed; nothing is silently deleted)")
    late = one("SELECT count(*) FROM meter_reading WHERE received_at >= read_at + interval '1 day'")
    say(f"   arrived a day or more after the half hour: {late:,} ({100 * late / stored:.2f}%)")


def rejects(conn, say):
    say("4. Bad rows the database refuses (each tried, then rolled back)")
    meter = scalar(conn, "SELECT min(meter_id) FROM meter")
    ins = "INSERT INTO meter_reading (meter_id, read_at, kwh, quality) VALUES (%s, %s, %s, %s)"
    existing = scalar(conn, "SELECT min(read_at) FROM meter_reading WHERE meter_id = %s", (meter,))
    free = "2025-12-31 00:00:00+00"
    cases = [
        ("negative energy", ins, (meter, free, -1, "A")),
        ("100 kWh in one half hour", ins, (meter, free, 100, "A")),
        ("time not on a half hour", ins, (meter, "2025-12-31 00:10:00+00", 1, "A")),
        ("unknown quality code", ins, (meter, free, 1, "X")),
        ("meter that does not exist", ins, (999999, free, 1, "A")),
        ("second row for the same meter and time", ins, (meter, existing, 1, "A")),
        ("email without @", "INSERT INTO customer (full_name, email) VALUES ('x', %s)", ("not-an-email",)),
        ("second active meter at one premise",
         "INSERT INTO meter (premise_id, serial_no, installed_on) SELECT premise_id, 'SM-CHECK', date '2025-01-01' "
         "FROM meter WHERE meter_id = %s", (meter,)),
    ]
    for label, sql, params in cases:
        try:
            with conn.transaction(force_rollback=True):
                conn.execute(sql, params)
            say(f"   {label}: ACCEPTED (unexpected)")
        except psycopg.errors.IntegrityError as e:
            say(f"   {label}: refused ({type(e).__name__})")


def corrections(conn, say):
    say("5. Repeats and corrections to an already billed month (rolled back)")
    row = conn.execute("SELECT r.meter_id, r.read_at, r.kwh FROM meter_reading r JOIN meter m USING (meter_id) "
                       "JOIN invoice i ON i.premise_id = m.premise_id AND r.read_at >= i.period_start "
                       "AND r.read_at < i.period_end AND i.status <> 'void' ORDER BY r.read_at, r.meter_id LIMIT 1").fetchone()
    if not row:
        say("   skipped: no billed month (run meterctl seed-billing first)")
        return
    meter, at, kwh = row
    count = lambda: scalar(conn, "SELECT count(*) FROM rebill_request")
    with conn.transaction(force_rollback=True):
        before = count()
        first = scalar(conn, "SELECT ingest_reading(%s, %s, %s)", (meter, at, kwh + 1))
        after_first = count()
        second = scalar(conn, "SELECT ingest_reading(%s, %s, %s)", (meter, at, kwh + 1))
        after_second = count()
        rows = scalar(conn, "SELECT count(*) FROM meter_reading WHERE meter_id = %s AND read_at = %s", (meter, at))
    say(f"   corrected value sent: '{first}', re-bill requests {before} -> {after_first}")
    say(f"   same value sent again: '{second}', re-bill requests {after_first} -> {after_second}")
    say(f"   rows for that meter and time: {rows}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=RESULTS / "data_quality")
    args = ap.parse_args()
    lines = []

    def say(text):
        print(text)
        lines.append(text)

    with connect() as conn:
        profile(conn, say)
        rejects(conn, say)
        corrections(conn, say)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "data_quality.txt").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
