"""Helpers shared by the experiment scripts: timing, saving plans, writing CSV files.

Timing method: each query runs once to warm the cache (result thrown away), then `runs`
more times under EXPLAIN (ANALYZE, TIMING OFF). We keep the server-side "Execution Time"
of each run (no network or client time) and report the median. One extra
EXPLAIN (ANALYZE, BUFFERS) run is saved as a text plan.
"""

import csv
import re
import statistics
from datetime import datetime, timedelta, timezone

from .db import SQL_DIR, scalar


def exec_times(conn, sql, runs=7):
    conn.execute(sql).fetchall()                      # warm-up run
    times = []
    for _ in range(runs):
        plan = conn.execute(f"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) {sql}").fetchone()[0]
        times.append(plan[0]["Execution Time"])
    return times


def median_ms(conn, sql):
    return round(statistics.median(exec_times(conn, sql)), 3)


def save_plan(conn, sql, path):
    """Save the query text and one EXPLAIN (ANALYZE, BUFFERS) plan; return the plan lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r[0] for r in conn.execute(f"EXPLAIN (ANALYZE, BUFFERS) {sql}")]
    path.write_text(sql.strip() + "\n\n" + "\n".join(lines) + "\n")
    return lines


def buffers(plan_lines):
    """Pages (8 KB buffers) the whole plan touched: hit + read on its first 'Buffers:' line."""
    line = next(l for l in plan_lines if "Buffers:" in l)
    return sum(int(x) for x in re.findall(r"(?:hit|read)=(\d+)", line))


def pick_params(conn):
    """Meter 1 (the lowest id with readings), the third month of data, day 12 of it, and 18:00 that day."""
    meter = scalar(conn, "SELECT min(meter_id) FROM meter m WHERE EXISTS "
                         "(SELECT 1 FROM meter_reading r WHERE r.meter_id = m.meter_id)")
    first = scalar(conn, "SELECT min(read_at) FROM meter_reading")
    y, m = first.year, first.month + 2
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    m0 = datetime(y, m, 1, tzinfo=timezone.utc)
    m1 = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
    d0 = m0 + timedelta(days=11)
    fmt = lambda t: t.strftime("%Y-%m-%d %H:%M:%S+00")
    return {"meter": meter, "m0": fmt(m0), "m1": fmt(m1), "d0": fmt(d0), "d1": fmt(d0 + timedelta(days=1)),
            "t0": fmt(d0 + timedelta(hours=18))}


def mb(conn, sql, params=None):
    return round(float(scalar(conn, sql, params)) / 1048576, 3)


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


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
