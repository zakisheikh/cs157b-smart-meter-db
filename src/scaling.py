"""Scalability check: Q1 (one meter, one month) at several data sizes.

For each number of meters: rebuild the database with that many meters (365 days each),
copy the readings into an unindexed table, and time Q1 with no index, with the B+tree on
(meter_id, read_at) and with the covering B+tree. Results go to results/scaling/q1_scaling.csv,
or to --out. The database is emptied at the end (run `meterctl init` etc. after it).
Usage:  python -m src.scaling                      (20, 60 and 200 meters; replaces the saved CSV)
        python -m src.scaling --out /tmp/q1_scaling_check.csv   (a new file, to compare with it)
"""

import argparse
from pathlib import Path

from . import generator
from .bench_common import load_queries, mb, median_ms, pick_params, write_csv
from .bench_indexes import FLAT, build_flat
from .db import RESULTS, connect, reset_schema

INDEXES = [("btree", "(meter_id, read_at)"), ("covering", "(meter_id, read_at) INCLUDE (kwh)")]


def q1_at_size(meters):
    reset_schema()
    with connect(autocommit=False) as conn:
        readings, _ = generator.generate(conn, meters, holdout_month=None)
        conn.commit()
    with connect() as conn:
        conn.execute("VACUUM ANALYZE")
        params = pick_params(conn)
        row = {"meters": meters, "readings": readings, "table_mb": build_flat(conn)}
        sql = load_queries("index_experiment.sql")["q1_meter_month"].format(table=FLAT, **params)
        row["no_index_ms"] = median_ms(conn, sql)
        for name, index in INDEXES:
            conn.execute(f"CREATE INDEX ix ON {FLAT} {index}")
            conn.execute(f"VACUUM ANALYZE {FLAT}")
            row[f"{name}_ms"] = median_ms(conn, sql)
            row[f"{name}_mb"] = mb(conn, "SELECT pg_relation_size('lab.ix')")
            conn.execute("DROP INDEX lab.ix")
    print(row, flush=True)
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meters", type=int, nargs="+", default=[20, 60, 200])
    ap.add_argument("--out", type=Path, default=RESULTS / "scaling" / "q1_scaling.csv",
                    help="CSV file to write (default: results/scaling/q1_scaling.csv, the saved result)")
    args = ap.parse_args()
    rows = [q1_at_size(m) for m in args.meters]
    write_csv(args.out, rows)
    reset_schema()                                   # do not leave a large database behind
    print(f"written {args.out}; database emptied")


if __name__ == "__main__":
    main()
