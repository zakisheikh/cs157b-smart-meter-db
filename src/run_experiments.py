"""Runs the indexing and partitioning experiments from an empty database.

    python -m src.run_experiments --label my_run

Steps: rebuild the schema, generate and load 60 meters x 365 days of readings (timed),
VACUUM ANALYZE, then src/bench_indexes.py and src/bench_partitions.py. Everything goes to
results/<label>/ (use a new label so saved results are not overwritten). This replaces
the application data, so run `meterctl init` etc. again afterwards.
"""

import argparse
import json
import time

from . import bench_indexes, bench_partitions, generator
from .bench_common import mb, pick_params
from .db import RESULTS, connect, reset_schema, scalar


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    args = ap.parse_args()
    folder = RESULTS / args.label
    folder.mkdir(parents=True, exist_ok=True)

    reset_schema()
    t0 = time.perf_counter()
    with connect(autocommit=False) as conn:
        loaded, _ = generator.generate(conn, 60, holdout_month=None)   # nothing held back
        conn.commit()
    load_s = time.perf_counter() - t0

    with connect() as conn:
        conn.execute("VACUUM ANALYZE")
        params = pick_params(conn)
        setup = {"server_version": scalar(conn, "SHOW server_version"), "meters": 60, "readings": loaded,
                 "load_seconds": round(load_s, 2), "load_rows_per_s": round(loaded / load_s),
                 "meter_reading_mb": mb(conn, "SELECT sum(pg_total_relation_size(inhrelid)) FROM pg_inherits "
                                              "WHERE inhparent = 'meter_reading'::regclass"),
                 "query_params": params}
        print(setup, flush=True)
        setup["flat_copy_mb"] = bench_indexes.run(conn, folder, params)
        bench_partitions.run(conn, folder, params)
    (folder / "setup.json").write_text(json.dumps(setup, indent=2) + "\n")
    print(f"results written to results/{args.label}/")


if __name__ == "__main__":
    main()
