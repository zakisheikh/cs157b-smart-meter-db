"""Tests that need no database: the data generator, CSV reading, and meterctl ingest's
error message. They run anywhere with `python -m pytest`."""

import argparse
from datetime import date
from pathlib import Path

import numpy as np
import psycopg
import pytest

from src import generator, meterctl

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "sample" / "late_readings_sample.csv"


def test_generator_makes_48_half_hour_slots_per_day():
    people, _ = generator.make_population(5, seed=157)
    kwh = generator.day_matrix(people, date(2025, 3, 12), np.random.default_rng(1))
    assert kwh.shape == (48, 5)                     # 48 half hours x 5 meters
    assert (kwh >= 0).all() and (kwh < 100).all()   # inside the CHECK on meter_reading.kwh


def test_generator_is_repeatable_with_the_same_seed():
    a, names_a = generator.make_population(20, seed=157)
    b, names_b = generator.make_population(20, seed=157)
    assert a == b and names_a == names_b


def test_month_bounds():
    assert meterctl.month_bounds("2025-06") == (date(2025, 6, 1), date(2025, 7, 1))
    assert meterctl.month_bounds("2025-12") == (date(2025, 12, 1), date(2026, 1, 1))


def test_sample_late_readings_are_on_half_hour_boundaries():
    rows = list(meterctl.read_csv_rows(SAMPLE))
    assert len(rows) == 59
    for serial, read_at, kwh, quality in rows:
        minute_second = read_at[14:19]
        assert minute_second in ("00:00", "30:00") and quality in ("A", "E") and kwh >= 0


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows


class FakeConn:
    """Stands in for a database connection: knows one meter, SM-1."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if "FROM meter" in sql:
            return FakeResult([("SM-1", 1)])
        return FakeResult([(0, 0)])

    def commit(self):
        pass


def test_ingest_reports_committed_rows_when_retries_run_out(tmp_path, monkeypatch):
    csv_file = tmp_path / "late.csv"
    csv_file.write_text("serial_no,read_at,kwh,quality\n"
                        "SM-1,2025-06-01T00:00:00+00:00,0.1,A\n"
                        "SM-1,2025-06-01T00:30:00+00:00,0.2,A\n"
                        "SM-1,2025-06-01T01:00:00+00:00,0.3,A\n")
    calls = []

    def fake_in_transaction(conn, fn, tries=10):
        calls.append(tries)
        if len(calls) == 3:                          # the third reading keeps failing
            raise psycopg.errors.SerializationFailure("could not serialize access")
        return "inserted", 0

    monkeypatch.setattr(meterctl, "connect", lambda **kw: FakeConn())
    monkeypatch.setattr(meterctl, "in_transaction", fake_in_transaction)
    with pytest.raises(SystemExit) as stop:
        meterctl.cmd_ingest(argparse.Namespace(file=csv_file))
    message = str(stop.value)
    assert "stopped at data row 3" in message
    assert "on all 10 attempts" in message
    assert "2 readings before this row were committed" in message
    assert calls == [10, 10, 10]
