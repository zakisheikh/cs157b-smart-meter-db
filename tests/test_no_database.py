"""Tests that need no database: the data generator, CSV reading and command-line checks.
They run anywhere with `python -m pytest`."""

from datetime import date
from pathlib import Path

import numpy as np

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


def test_bad_command_line_input_is_refused_before_touching_the_database(tmp_path, capsys):
    import argparse
    import pytest
    for bad in ["2025-13", "June", "2025"]:
        with pytest.raises(argparse.ArgumentTypeError):
            meterctl.month_arg(bad)
    assert meterctl.month_arg("2025-06") == "2025-06"
    for amount in (0, -3, 0.001, float('nan')):
        with pytest.raises(SystemExit) as e:
            meterctl.cmd_pay(argparse.Namespace(invoice=1, amount=amount, method="card"))
        assert e.value.code == 1
    assert "amount must be greater than 0" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        meterctl.require_file(tmp_path / "missing.csv")
    assert e.value.code == 1 and "file not found" in capsys.readouterr().out
