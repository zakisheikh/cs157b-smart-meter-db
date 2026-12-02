"""Indexing experiment (the primary track).

1. Copy meter_reading into one plain, unpartitioned table lab.reading_flat with no
   indexes, in time order (the order readings arrive in).
2. For each index variant (none, then one index at a time): build it, then time Q1, Q2 and
   Q3 from sql/queries/index_experiment.sql and save their plans. Only one index exists at a
   time, so the planner's choice is clear.
3. Insert cost: insert 200,000 rows into an empty table that has each index.

Output in results/<label>/: index_bench.csv, write_cost.csv, plans/q*_*.txt
"""

import statistics
import time

from .bench_common import buffers, load_queries, mb, median_ms, save_plan, write_csv

FLAT = "lab.reading_flat"
QUERIES = ["q1_meter_month", "q2_day_load", "q3_half_hour"]
VARIANTS = [                              # (name, index definition or None)
    ("no_index", None),
    ("btree_meter_time", "(meter_id, read_at)"),
    ("btree_time", "(read_at)"),
    ("btree_covering", "(meter_id, read_at) INCLUDE (kwh)"),
    ("hash_time", "USING hash (read_at)"),
]
WRITE_ROWS = 200_000


def query_times(conn, folder, params):
    queries = load_queries("index_experiment.sql")
    rows = []
    for variant, index in VARIANTS:
        size, build_s = 0.0, 0.0
        if index:
            t0 = time.perf_counter()
            conn.execute(f"CREATE INDEX ix ON {FLAT} {index}")
            build_s = time.perf_counter() - t0
            conn.execute(f"VACUUM ANALYZE {FLAT}")
            size = mb(conn, "SELECT pg_relation_size('lab.ix')")
        for qname in QUERIES:
            sql = queries[qname].format(table=FLAT, **params)
            med = median_ms(conn, sql)
            plan = save_plan(conn, sql, folder / "plans" / f"{qname}__{variant}.txt")
            rows.append({"query": qname, "variant": variant, "median_ms": med, "buffers": buffers(plan),
                         "index_mb": size, "build_s": round(build_s, 2), "plan_top": plan[0].split("  (")[0]})
            print(f"  {qname:15s} {variant:17s} {med:9.3f} ms  {rows[-1]['buffers']:6d} buffers  index {size:6.1f} MB")
        if index:
            conn.execute("DROP INDEX lab.ix")
    write_csv(folder / "index_bench.csv", rows)


def write_cost(conn, folder):
    rows = []
    for variant, index in VARIANTS:
        times = []
        for _ in range(3):
            conn.execute("DROP TABLE IF EXISTS lab.write_test")
            conn.execute(f"CREATE TABLE lab.write_test (LIKE {FLAT})")
            if index:
                conn.execute(f"CREATE INDEX ON lab.write_test {index}")
            t0 = time.perf_counter()
            conn.execute(f"INSERT INTO lab.write_test SELECT * FROM {FLAT} LIMIT {WRITE_ROWS}")
            times.append(time.perf_counter() - t0)
        med = statistics.median(times)
        rows.append({"variant": variant, "rows": WRITE_ROWS, "median_s": round(med, 3),
                     "rows_per_s": round(WRITE_ROWS / med),
                     "index_mb": mb(conn, "SELECT pg_indexes_size('lab.write_test'::regclass)")})
        print(f"  insert {variant:17s} {rows[-1]['rows_per_s']:12,} rows/s")
    conn.execute("DROP TABLE lab.write_test")
    write_csv(folder / "write_cost.csv", rows)


def build_flat(conn):
    """The unindexed copy of meter_reading, in time order; returns its size in MB."""
    conn.execute(f"DROP TABLE IF EXISTS {FLAT}")
    conn.execute(f"CREATE TABLE {FLAT} AS SELECT * FROM meter_reading ORDER BY read_at, meter_id")
    conn.execute(f"VACUUM ANALYZE {FLAT}")
    return mb(conn, f"SELECT pg_relation_size('{FLAT}')")


def run(conn, folder, params):
    """Runs the whole indexing experiment; returns the size of the unindexed copy in MB."""
    flat_mb = build_flat(conn)
    query_times(conn, folder, params)
    write_cost(conn, folder)
    conn.execute(f"DROP TABLE {FLAT}")
    return flat_mb
