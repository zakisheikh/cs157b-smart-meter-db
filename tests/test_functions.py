"""Tests for the schema and the stored functions against the running PostgreSQL server.

Every test runs inside one transaction that builds the whole schema in a throwaway schema
(test_meterctl_<pid>) and is rolled back at the end, so nothing is left behind and the
application data in public is never touched. The tests are skipped if the server
(METERDB_DSN, default localhost:5433) is not reachable.
"""

import argparse
import os
from decimal import Decimal

import psycopg
import pytest

from src.db import DSN, SCHEMA_FILES, SQL_DIR

JAN0, JAN1 = "2025-01-01", "2025-02-01"


@pytest.fixture(scope="module")
def db():
    try:
        conn = psycopg.connect(DSN, autocommit=False, connect_timeout=3)
    except psycopg.OperationalError as e:
        pytest.skip(f"database not reachable ({e.__class__.__name__}); start it with 'docker compose up -d'")
    schema = f"test_meterctl_{os.getpid()}"
    conn.execute(f"CREATE SCHEMA {schema}")
    conn.execute(f"SET LOCAL search_path TO {schema}")
    conn.execute("SET LOCAL timezone = 'UTC'")
    for name in SCHEMA_FILES:
        conn.execute((SQL_DIR / name).read_text())
    yield conn
    conn.rollback()
    conn.close()


@pytest.fixture
def cur(db):
    """One test = one savepoint that is always rolled back."""
    with db.transaction(force_rollback=True):
        yield db


def one(conn, sql, params=None):
    return conn.execute(sql, params).fetchone()[0]


def add_home(conn, serial="SM-T1", tariff="TOU3", alert=None, meter_status="active"):
    cust = one(conn, "INSERT INTO customer (full_name, email) VALUES ('Test Person', %s) RETURNING customer_id",
               (f"{serial.lower()}@example.com",))
    premise = one(conn, "INSERT INTO premise (customer_id, address_line, postcode, tariff_id) "
                        "SELECT %s, '1 Test St', '95112', tariff_id FROM tariff WHERE code = %s RETURNING premise_id",
                  (cust, tariff))
    meter = one(conn, "INSERT INTO meter (premise_id, serial_no, installed_on, status) "
                      "VALUES (%s, %s, '2024-06-01', %s) RETURNING meter_id", (premise, serial, meter_status))
    if alert:
        conn.execute("INSERT INTO alert_rule (premise_id, threshold_kwh) VALUES (%s, %s)", (premise, alert))
    return premise, meter


def ingest(conn, meter, ts, kwh):
    return one(conn, "SELECT ingest_reading(%s::int, %s::timestamptz, %s::numeric)", (meter, ts, kwh))


def new_run(conn):
    return one(conn, "INSERT INTO billing_run (period_start, period_end) VALUES (%s, %s) RETURNING run_id",
               (JAN0, JAN1))


def invoice(conn, premise, run):
    return one(conn, "SELECT generate_invoice(%s::int, %s::date, %s::date, %s::int)", (premise, JAN0, JAN1, run))


def lines(conn, inv):
    return {band: (kwh, rate) for band, kwh, rate in
            conn.execute("SELECT band, kwh, rate FROM invoice_line WHERE invoice_id = %s", (inv,))}


def pay(conn, inv, amount):
    conn.execute("CALL record_payment(%s::bigint, %s::numeric, 'card')", (inv, amount))


def total(conn, inv):
    return conn.execute("SELECT status, total_amount, paid_amount, balance FROM v_invoice_total "
                        "WHERE invoice_id = %s", (inv,)).fetchone()


# ----------------------------------------------------------------- ingest_reading
def test_ingest_inserts_then_updates(cur):
    _, meter = add_home(cur)
    assert ingest(cur, meter, "2025-01-05 10:00+00", 0.4) == "inserted"
    assert ingest(cur, meter, "2025-01-05 10:00+00", 0.9) == "updated"
    assert one(cur, "SELECT kwh FROM meter_reading WHERE meter_id = %s", (meter,)) == Decimal("0.900")
    assert one(cur, "SELECT count(*) FROM rebill_request") == 0      # nothing billed yet


def test_ingest_rejects_unaligned_timestamp(cur):
    _, meter = add_home(cur)
    with pytest.raises(psycopg.errors.CheckViolation):
        with cur.transaction():
            ingest(cur, meter, "2025-01-05 10:10+00", 0.4)


def test_ingest_raises_usage_alert_above_threshold(cur):
    _, meter = add_home(cur, alert=2.0)
    ingest(cur, meter, "2025-01-05 18:00+00", 1.5)
    ingest(cur, meter, "2025-01-05 18:30+00", 2.5)
    assert cur.execute("SELECT read_at::text, observed_kwh FROM usage_alert").fetchall() == \
        [("2025-01-05 18:30:00+00", Decimal("2.500"))]


def test_late_reading_after_billing_creates_rebill_request(cur):
    premise, meter = add_home(cur)
    ingest(cur, meter, "2025-01-05 10:00+00", 0.4)
    inv = invoice(cur, premise, new_run(cur))
    ingest(cur, meter, "2025-01-20 10:00+00", 0.6)                    # arrives after billing
    assert cur.execute("SELECT invoice_id, read_at::text, action FROM v_pending_rebill").fetchall() == \
        [(inv, "2025-01-20 10:00:00+00", "rebill: cleared by the next billing run")]


def test_late_reading_for_paid_invoice_is_visible_as_adjustment(cur):
    premise, meter = add_home(cur)
    ingest(cur, meter, "2025-01-05 10:00+00", 0.4)
    run = new_run(cur)
    inv = invoice(cur, premise, run)
    pay(cur, inv, total(cur, inv)[1])
    ingest(cur, meter, "2025-01-20 10:00+00", 0.6)
    assert invoice(cur, premise, run) is None                        # paid invoices are never rewritten
    assert cur.execute("SELECT invoice_status, action FROM v_pending_rebill").fetchall() == \
        [("paid", "adjustment: invoice is already paid")]


# ----------------------------------------------------------------- generate_invoice
def test_generate_invoice_splits_bands_and_standing_charge(cur):
    premise, meter = add_home(cur, tariff="TOU3")
    ingest(cur, meter, "2025-01-03 01:00+00", 1.0)    # slot 2: off_peak 0.21
    ingest(cur, meter, "2025-01-03 10:00+00", 2.0)    # slot 20: standard 0.31
    ingest(cur, meter, "2025-01-03 17:00+00", 3.0)    # slot 34: peak 0.48
    ingest(cur, meter, "2025-02-01 00:00+00", 9.0)    # next month, not on this invoice
    inv = invoice(cur, premise, new_run(cur))
    assert lines(cur, inv) == {"off_peak": (Decimal("1.000"), Decimal("0.2100")),
                               "standard": (Decimal("2.000"), Decimal("0.3100")),
                               "peak": (Decimal("3.000"), Decimal("0.4800"))}
    status, amount, paid, balance = total(cur, inv)
    # energy 0.21 + 0.62 + 1.44 = 2.27, standing charge 0.55/day x 31 days = 17.05
    assert (status, amount, paid, balance) == ("issued", Decimal("19.32"), 0, Decimal("19.32"))


def test_generate_invoice_rebuild_picks_up_late_reading_and_clears_request(cur):
    premise, meter = add_home(cur, tariff="FLAT")
    ingest(cur, meter, "2025-01-05 10:00+00", 1.0)
    run = new_run(cur)
    inv = invoice(cur, premise, run)
    ingest(cur, meter, "2025-01-06 10:00+00", 0.5)
    assert one(cur, "SELECT count(*) FROM rebill_request") == 1
    assert invoice(cur, premise, run) == inv                         # same invoice id, rebuilt
    assert lines(cur, inv)["standard"][0] == Decimal("1.500")
    assert one(cur, "SELECT count(*) FROM rebill_request") == 0


# ----------------------------------------------------------------- run_billing
def test_run_billing_bills_every_premise_with_an_active_meter(cur):
    for i in range(3):
        _, meter = add_home(cur, serial=f"SM-A{i}")
        ingest(cur, meter, "2025-01-10 12:00+00", 1.0)
    add_home(cur, serial="SM-OLD", meter_status="removed")           # no active meter: not billed
    run = one(cur, "SELECT run_billing(%s::date, %s::date)", (JAN0, JAN1))
    assert cur.execute("SELECT status, invoices FROM billing_run WHERE run_id = %s", (run,)).fetchone() == ("done", 3)
    assert one(cur, "SELECT count(*) FROM invoice WHERE run_id = %s", (run,)) == 3
    # a second run re-bills the same invoices instead of duplicating them
    run2 = one(cur, "SELECT run_billing(%s::date, %s::date)", (JAN0, JAN1))
    assert one(cur, "SELECT count(*) FROM invoice") == 3
    assert one(cur, "SELECT count(*) FROM invoice WHERE run_id = %s", (run2,)) == 3


def test_run_billing_is_skipped_while_another_run_holds_the_period(cur):
    add_home(cur)
    other = psycopg.connect(DSN, autocommit=False)
    try:
        other.execute("SELECT pg_advisory_xact_lock(hashtext('billing'), hashtext(%s::date::text || %s::date::text))",
                      (JAN0, JAN1))
        run = one(cur, "SELECT run_billing(%s::date, %s::date)", (JAN0, JAN1))
        assert cur.execute("SELECT status, invoices FROM billing_run WHERE run_id = %s", (run,)).fetchone() == \
            ("skipped", 0)
        assert one(cur, "SELECT count(*) FROM invoice") == 0
    finally:
        other.rollback()
        other.close()


# ----------------------------------------------------------------- record_payment
def billed_invoice(conn):
    premise, meter = add_home(conn, tariff="FLAT")
    ingest(conn, meter, "2025-01-05 10:00+00", 10.0)                 # 10 kWh x 0.32 = 3.20
    return invoice(conn, premise, new_run(conn))                     # + 17.05 standing = 20.25


def test_partial_then_full_payment_marks_invoice_paid(cur):
    inv = billed_invoice(cur)
    assert total(cur, inv) == ("issued", Decimal("20.25"), 0, Decimal("20.25"))
    pay(cur, inv, Decimal("5.25"))
    assert total(cur, inv) == ("issued", Decimal("20.25"), Decimal("5.25"), Decimal("15.00"))
    pay(cur, inv, Decimal("15.00"))
    assert total(cur, inv) == ("paid", Decimal("20.25"), Decimal("20.25"), Decimal("0.00"))


def test_overpayment_is_refused(cur):
    inv = billed_invoice(cur)
    with pytest.raises(psycopg.errors.RaiseException, match="more than the open balance"):
        with cur.transaction():
            pay(cur, inv, Decimal("20.26"))
    assert total(cur, inv)[2] == 0


def test_payment_on_paid_or_missing_invoice_is_refused(cur):
    inv = billed_invoice(cur)
    pay(cur, inv, Decimal("20.25"))
    with pytest.raises(psycopg.errors.RaiseException, match="not open for payment"):
        with cur.transaction():
            pay(cur, inv, Decimal("1.00"))
    with pytest.raises(psycopg.errors.RaiseException, match="does not exist"):
        with cur.transaction():
            pay(cur, 987654321, Decimal("1.00"))
    assert one(cur, "SELECT count(*) FROM payment") == 1


def test_seed_billing_pays_the_open_balance_of_a_partly_paid_invoice(cur, monkeypatch):
    from contextlib import nullcontext
    from src import meterctl
    inv = billed_invoice(cur)
    pay(cur, inv, Decimal("5.25"))                                   # partly paid: balance 15.00
    monkeypatch.setattr(meterctl, "connect", lambda: nullcontext(cur))   # run inside the test schema
    meterctl.cmd_seed_billing(argparse.Namespace(through="2025-01"))    # rebills January, then pays
    assert total(cur, inv) == ("paid", Decimal("20.25"), Decimal("20.25"), Decimal("0.00"))


# ----------------------------------------------------------------- partitioning
def test_readings_land_in_their_month_partition(cur):
    _, meter = add_home(cur)
    ingest(cur, meter, "2025-03-31 23:30+00", 1.0)                    # last half hour of March
    ingest(cur, meter, "2025-04-01 00:00+00", 2.0)                    # first half hour of April
    rows = cur.execute("SELECT tableoid::regclass::text, kwh FROM meter_reading ORDER BY read_at").fetchall()
    assert [(t.split(".")[-1], k) for t, k in rows] == [("meter_reading_2025_03", Decimal("1.000")),
                                                        ("meter_reading_2025_04", Decimal("2.000"))]


def test_dropping_a_month_partition_removes_only_that_month(cur):
    _, meter = add_home(cur)
    for ts in ["2025-02-10 08:00+00", "2025-03-10 08:00+00", "2025-04-10 08:00+00"]:
        ingest(cur, meter, ts, 1.0)
    cur.execute("ALTER TABLE meter_reading DETACH PARTITION meter_reading_2025_03")
    cur.execute("DROP TABLE meter_reading_2025_03")
    assert [str(r[0])[:7] for r in cur.execute("SELECT read_at FROM meter_reading ORDER BY 1")] == \
        ["2025-02", "2025-04"]


def test_month_query_is_pruned_to_one_partition(cur):
    plan = "\n".join(r[0] for r in cur.execute(
        "EXPLAIN SELECT sum(kwh) FROM meter_reading WHERE read_at >= '2025-03-01' AND read_at < '2025-04-01'"))
    assert "meter_reading_2025_03" in plan
    assert "meter_reading_2025_02" not in plan and "meter_reading_2025_04" not in plan


# ----------------------------------------------------------------- meterctl usage query
def test_usage_query_matches_the_view_and_reads_one_partition(cur):
    from src.meterctl import DAILY_USAGE, daily_usage
    _, meter = add_home(cur)
    for ts, kwh, q in [("2024-12-31 23:30+00", 5.0, "A"),              # previous month: excluded
                       ("2025-01-01 00:00+00", 0.5, "A"), ("2025-01-01 12:00+00", 0.25, "E"),
                       ("2025-01-15 08:30+00", 1.0, "A"),
                       ("2025-01-31 23:30+00", 2.0, "A"),               # last slot of the month
                       ("2025-02-01 00:00+00", 7.0, "A")]:              # next month: excluded
        cur.execute("INSERT INTO meter_reading (meter_id, read_at, kwh, quality) VALUES (%s, %s, %s, %s)",
                    (meter, ts, kwh, q))
    got = daily_usage(cur, meter, JAN0, JAN1)
    view = cur.execute("SELECT day, kwh, readings, estimated FROM v_daily_usage "
                       "WHERE meter_id = %s AND day >= %s AND day < %s ORDER BY day", (meter, JAN0, JAN1)).fetchall()
    assert got == view
    assert [(str(d), k, n, e) for d, k, n, e in got] == [("2025-01-01", Decimal("0.750"), 2, 1),
                                                       ("2025-01-15", Decimal("1.000"), 1, 0),
                                                       ("2025-01-31", Decimal("2.000"), 1, 0)]
    plan = "\n".join(r[0] for r in cur.execute("EXPLAIN " + DAILY_USAGE, {"meter": meter, "start": JAN0, "end": JAN1}))
    assert "meter_reading_2025_01" in plan
    assert "meter_reading_2025_02" not in plan and "meter_reading_2024_12" not in plan


# ----------------------------------------------------------------- rebill request on a correction
def test_correction_of_a_pending_late_reading_touches_its_request(cur):
    premise, meter = add_home(cur)
    ingest(cur, meter, "2025-01-05 10:00+00", 0.4)
    invoice(cur, premise, new_run(cur))
    ingest(cur, meter, "2025-01-20 10:00+00", 0.6)                    # late -> request
    before = one(cur, "SELECT ctid::text FROM rebill_request")
    assert ingest(cur, meter, "2025-01-20 10:00+00", 0.7) == "updated"  # correction of the same reading
    assert one(cur, "SELECT count(*) FROM rebill_request") == 1
    assert one(cur, "SELECT ctid::text FROM rebill_request") != before   # a new row version, not a no-op


# ----------------------------------------------------------------- foreign-key indexes
def test_every_foreign_key_column_leads_an_index(cur):
    schema = one(cur, "SELECT current_schema()")
    missing = cur.execute("""
        SELECT c.conrelid::regclass::text, c.conname FROM pg_constraint c
        WHERE c.contype = 'f' AND c.connamespace = %s::regnamespace
          AND c.conrelid::regclass::text NOT LIKE '%%meter_reading_%%'
          AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.conrelid AND i.indpred IS NULL
                          AND (i.indkey::int2[])[0:cardinality(c.conkey) - 1] @> c.conkey
                          AND (i.indkey::int2[])[0:cardinality(c.conkey) - 1] <@ c.conkey)
        ORDER BY 1, 2""", (schema,)).fetchall()
    assert missing == []


# ----------------------------------------------------------------- the S2B race, with real concurrency
@pytest.fixture
def committed_schema():
    """A throwaway schema whose setup is COMMITTED (two sessions must see it); dropped afterwards."""
    try:
        admin = psycopg.connect(DSN, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as e:
        pytest.skip(f"database not reachable ({e.__class__.__name__})")
    schema = f"test_race_{os.getpid()}"
    admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    admin.execute(f"CREATE SCHEMA {schema}")
    admin.execute(f"SET search_path TO {schema}")
    admin.execute("SET timezone = 'UTC'")
    for name in SCHEMA_FILES:
        admin.execute((SQL_DIR / name).read_text())
    try:
        yield admin, schema
    finally:
        admin.execute("SET search_path TO public")
        admin.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def test_correction_race_is_caught_under_repeatable_read(committed_schema):
    """S2B: a pending late reading is corrected while an older-snapshot billing run rebuilds
    the invoice. The billing run must fail with 40001 instead of deleting the request."""
    admin, schema = committed_schema
    premise, meter = add_home(admin)
    ingest(admin, meter, "2025-01-05 10:00+00", 1.0)
    run = new_run(admin)
    inv = invoice(admin, premise, run)
    ingest(admin, meter, "2025-01-20 10:00+00", 1.0)                  # late reading -> request R
    billing = psycopg.connect(DSN, autocommit=False)
    correction = psycopg.connect(DSN, autocommit=True)
    try:
        billing.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        for c in (billing, correction):
            c.execute(f"SET search_path TO {schema}")
        billing.commit()
        billing.execute("SELECT 1")                                   # billing snapshot starts
        ingest(correction, meter, "2025-01-20 10:00+00", 2.0)         # correction commits, touches R
        with pytest.raises(psycopg.errors.SerializationFailure, match="concurrent update"):
            invoice(billing, premise, run)
        billing.rollback()
        assert invoice(billing, premise, run) == inv                  # the retry sees the correction
        billing.commit()
    finally:
        billing.close()
        correction.close()
    assert lines(admin, inv)["standard"][0] == Decimal("3.000")             # 1.0 + corrected 2.0
    assert one(admin, "SELECT count(*) FROM rebill_request") == 0
