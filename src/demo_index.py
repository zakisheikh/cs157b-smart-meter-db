"""Live demo: the same query before and after adding a B+tree index.

Copies meter_reading into an unindexed table lab.demo_flat, shows the EXPLAIN ANALYZE plan
of "one meter, one month", creates a (meter_id, read_at) index, shows the plan again, then
drops the copy. Used in the presentation.

Usage: python -m src.demo_index
"""

from .bench_common import exec_times, pick_params
from .db import connect, scalar

QUERY = ("SELECT read_at, kwh FROM lab.demo_flat WHERE meter_id = {meter} "
         "AND read_at >= '{m0}' AND read_at < '{m1}' ORDER BY read_at")


def show(conn, sql, title):
    print(f"\n--- {title}")
    for (line,) in conn.execute(f"EXPLAIN (ANALYZE, BUFFERS) {sql}"):
        if not line.strip().startswith(("Worker", "Sort Method", "I/O Timings")):
            print("  " + line)
    times = exec_times(conn, sql, runs=5)
    return sorted(times)[2]


def main():
    with connect() as conn:
        params = pick_params(conn)
        conn.execute("DROP TABLE IF EXISTS lab.demo_flat")
        conn.execute("CREATE TABLE lab.demo_flat AS SELECT * FROM meter_reading ORDER BY read_at, meter_id")
        conn.execute("VACUUM ANALYZE lab.demo_flat")
        rows = scalar(conn, "SELECT count(*) FROM lab.demo_flat")
        sql = QUERY.format(**params)
        print(f"lab.demo_flat: {rows:,} readings, no indexes\n{sql}")
        before = show(conn, sql, "BEFORE: no index")
        conn.execute("CREATE INDEX demo_ix ON lab.demo_flat (meter_id, read_at)")
        size = scalar(conn, "SELECT pg_size_pretty(pg_relation_size('lab.demo_ix'))")
        after = show(conn, sql, f"AFTER: CREATE INDEX demo_ix ON lab.demo_flat (meter_id, read_at)  [{size}]")
        print(f"\nmedian of 5 runs: {before:.3f} ms -> {after:.3f} ms  ({before / after:.0f}x faster)")
        conn.execute("DROP TABLE lab.demo_flat")


if __name__ == "__main__":
    main()
