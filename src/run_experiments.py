"""Runs the indexing, partitioning and query experiments from an empty schema.

    python -m src.run_experiments --label my_run_1m            (60 meters x 365 days, about 1M readings)

Steps: rebuild the schema, load the synthetic data (timed), bill and pay January to
November, then src.bench_indexes and src.bench_queries. Results go to results/<label>/.
Use a new label so the saved results in results/synthetic_1m/ are not overwritten.
"""

import argparse
import subprocess
import sys
import time

from . import generator
from .bench_common import out_dir, total_mb, write_json
from .db import REPO, connect, reset_schema, scalar, wait_for_db


def step(*args):
    print(f"$ python -m {' '.join(args)}", flush=True)
    subprocess.run([sys.executable, "-m", *args], check=True, cwd=REPO)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--meters", type=int, default=60)
    args = ap.parse_args()

    wait_for_db()
    reset_schema()
    t0 = time.perf_counter()
    with connect(autocommit=False) as conn:
        loaded, _ = generator.generate(conn, args.meters, holdout_month=None)   # nothing held back
        conn.commit()
    load_s = time.perf_counter() - t0
    with connect() as conn:
        conn.execute("VACUUM ANALYZE")
        conn.execute("REFRESH MATERIALIZED VIEW mv_daily_usage")
        info = {"dataset": "synthetic", "meters": args.meters, "readings": loaded,
                "load_seconds": round(load_s, 2), "load_rows_per_s": round(loaded / load_s),
                "meter_reading_total_mb": total_mb(conn, "meter_reading"),
                "database_mb": round(scalar(conn, "SELECT pg_database_size(current_database())") / 1048576, 1)}
    write_json(out_dir(args.label) / "load.json", info)
    print(info, flush=True)

    step("src.meterctl", "seed-billing", "--through", "2025-11")
    step("src.bench_indexes", "--label", args.label)
    step("src.bench_queries", "--label", args.label)


if __name__ == "__main__":
    main()
