"""Helpers shared by the benchmark scripts: timing, saving plans, writing results.

Timing method: each query runs once to warm the cache (result thrown away), then RUNS more
times under EXPLAIN (ANALYZE, TIMING OFF). We keep the server-side "Execution Time" of each
run (no network or client time) and report the median, minimum and maximum. One extra
EXPLAIN (ANALYZE, BUFFERS) run is saved as a text plan.
"""

import csv
import json
import platform
import statistics
from datetime import datetime, timedelta, timezone

from .db import RESULTS, SQL_DIR, scalar

RUNS = 7


def exec_times(conn, sql, runs=RUNS):
    conn.execute(sql).fetchall()                      # warm-up run
    times = []
    for _ in range(runs):
        plan = conn.execute(f"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) {sql}").fetchone()[0]
        times.append(plan[0]["Execution Time"])
    return times


def save_plan(conn, sql, path):
    """Save the query text and one EXPLAIN (ANALYZE, BUFFERS) plan; return the plan lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r[0] for r in conn.execute(f"EXPLAIN (ANALYZE, BUFFERS) {sql}")]
    path.write_text(sql.strip() + "\n\n" + "\n".join(lines) + "\n")
    return lines


def summary(times):
    return {"median_ms": round(statistics.median(times), 3), "min_ms": round(min(times), 3),
            "max_ms": round(max(times), 3), "runs": len(times)}


def out_dir(label):
    d = RESULTS / label
    d.mkdir(parents=True, exist_ok=True)
    return d


def pick_params(conn):
    """Meter 1 (the lowest id with readings), the third month of data, and day 12 of it."""
    meter = scalar(conn, "SELECT min(meter_id) FROM meter m WHERE EXISTS "
                         "(SELECT 1 FROM meter_reading r WHERE r.meter_id = m.meter_id)")
    first = scalar(conn, "SELECT min(read_at) FROM meter_reading")
    y, m = first.year, first.month + 2
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    m0 = datetime(y, m, 1, tzinfo=timezone.utc)
    m1 = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
    d0 = m0 + timedelta(days=11)
    fmt = lambda t: t.strftime("%Y-%m-%d %H:%M:%S+00")
    return {"meter": meter, "m0": fmt(m0), "m1": fmt(m1), "d0": fmt(d0), "d1": fmt(d0 + timedelta(days=1))}


def environment(conn):
    """Machine and server settings, saved next to the results."""
    keys = ["server_version", "shared_buffers", "work_mem", "effective_cache_size",
            "random_page_cost", "max_parallel_workers_per_gather", "jit"]
    return {"recorded_at": datetime.now().isoformat(timespec="seconds"),
            "host": platform.platform(),
            "postgres": {k: scalar(conn, f"SHOW {k}") for k in keys},
            "readings": scalar(conn, "SELECT count(*) FROM meter_reading"),
            "meters": scalar(conn, "SELECT count(*) FROM meter")}


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, default=str) + "\n")


def write_csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def total_mb(conn, name):
    """Size of a table plus its indexes, summing partitions for a partitioned table."""
    return round(float(scalar(conn, """
        SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c
        WHERE c.oid = %s::regclass OR c.oid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = %s::regclass)
    """, (name, name))) / 1048576, 3)


def load_queries(filename):
    """Named queries from sql/queries/<filename>; each starts with a line '-- name: <key>'."""
    queries, key = {}, None
    for line in (SQL_DIR / "queries" / filename).read_text().splitlines():
        if line.startswith("-- name:"):
            key = line.split(":", 1)[1].strip()
            queries[key] = []
        elif key and not line.startswith("--"):
            queries[key].append(line)
    return {k: "\n".join(v).strip().rstrip(";") for k, v in queries.items()}
