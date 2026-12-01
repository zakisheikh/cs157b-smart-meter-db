"""Indexing and partitioning experiment.

1. Copy meter_reading into one plain (unpartitioned) table, lab.reading_flat, in time
   order (the order readings arrive in), with no indexes.
2. For each query in sql/queries/index_experiment.sql: time it with no index, then with
   each candidate index. Only one index exists at a time, so the planner's choice is clear.
   Record median time, index size, build time and the plan.
3. Run the same queries on the real partitioned table meter_reading (one partition per
   month, primary key (meter_id, read_at) in each) for comparison.
4. Write cost: insert 200,000 rows into an empty copy that has each index type.
5. Partition maintenance: remove one month with DELETE (plain table) versus
   DETACH + DROP of that month's partition.

Usage:  python -m src.bench_indexes --label my_run_1m
Output: results/<label>/index_bench.csv, write_cost.csv, partition_maintenance.csv, plans/*.txt
"""

import argparse
import time

from .bench_common import (environment, exec_times, load_queries, out_dir, pick_params,
                           save_plan, summary, write_csv, write_json)
from .db import connect, scalar

FLAT = "lab.reading_flat"

# query -> list of (variant name, index DDL or None)
VARIANTS = {
    "q1_meter_month": [
        ("no_index", None),
        ("btree_meter_time", f"CREATE INDEX ix ON {FLAT} (meter_id, read_at)"),
        ("btree_covering", f"CREATE INDEX ix ON {FLAT} (meter_id, read_at) INCLUDE (kwh)"),
    ],
    "q2_day_load": [
        ("no_index", None),
        ("btree_time", f"CREATE INDEX ix ON {FLAT} (read_at)"),
        ("brin_time", f"CREATE INDEX ix ON {FLAT} USING brin (read_at)"),
    ],
    "q4_month_total": [
        ("no_index", None),
        ("btree_time", f"CREATE INDEX ix ON {FLAT} (read_at)"),
        ("brin_time", f"CREATE INDEX ix ON {FLAT} USING brin (read_at)"),
    ],
}

# index set -> DDL applied to an empty table before inserting WRITE_ROWS rows
WRITE_VARIANTS = [
    ("no_index", []),
    ("btree_pk", ["ALTER TABLE {t} ADD PRIMARY KEY (meter_id, read_at)"]),
    ("btree_time", ["CREATE INDEX ON {t} (read_at)"]),
    ("brin_time", ["CREATE INDEX ON {t} USING brin (read_at)"]),
]
WRITE_ROWS = 200_000


def mb(conn, sql, params=None):
    return round(float(scalar(conn, sql, params)) / 1048576, 3)


def build_flat(conn):
    conn.execute(f"DROP TABLE IF EXISTS {FLAT}")
    conn.execute(f"CREATE TABLE {FLAT} AS SELECT * FROM meter_reading ORDER BY read_at, meter_id")
    conn.execute(f"VACUUM ANALYZE {FLAT}")


def run_queries(conn, label, params):
    queries = load_queries("index_experiment.sql")
    plans = out_dir(label) / "plans"
    rows = []
    for qname, variants in VARIANTS.items():
        sql = queries[qname].format(table=FLAT, **params)
        for variant, ddl in variants:
            build_s, size = 0.0, 0.0
            if ddl:
                t0 = time.perf_counter()
                conn.execute(ddl)
                build_s = time.perf_counter() - t0
                conn.execute(f"VACUUM ANALYZE {FLAT}")
                size = mb(conn, "SELECT pg_relation_size('lab.ix')")
            times = exec_times(conn, sql)
            plan = save_plan(conn, sql, plans / f"{qname}__{variant}.txt")
            rows.append({"query": qname, "variant": variant, "table": "flat", **summary(times),
                         "index_mb": size, "build_s": round(build_s, 3), "plan_top": plan[0].strip()})
            print(f"  {qname:16s} {variant:18s} {rows[-1]['median_ms']:9.3f} ms  index {size:7.3f} MB")
            if ddl:
                conn.execute("DROP INDEX lab.ix")
        # the same query on the partitioned application table
        psql = queries[qname].format(table="meter_reading", **params)
        times = exec_times(conn, psql)
        plan = save_plan(conn, psql, plans / f"{qname}__partitioned.txt")
        rows.append({"query": qname, "variant": "partitioned_pk", "table": "meter_reading", **summary(times),
                     "index_mb": 0, "build_s": 0, "plan_top": plan[0].strip()})
        print(f"  {qname:16s} {'partitioned_pk':18s} {rows[-1]['median_ms']:9.3f} ms")
    write_csv(out_dir(label) / "index_bench.csv", rows)


def write_cost(conn, label):
    rows = []
    for name, ddls in WRITE_VARIANTS:
        times = []
        for _ in range(3):
            conn.execute("DROP TABLE IF EXISTS lab.write_test")
            conn.execute(f"CREATE TABLE lab.write_test (LIKE {FLAT})")
            for ddl in ddls:
                conn.execute(ddl.format(t="lab.write_test"))
            t0 = time.perf_counter()
            conn.execute(f"INSERT INTO lab.write_test SELECT * FROM {FLAT} LIMIT {WRITE_ROWS}")
            times.append(time.perf_counter() - t0)
        med = sorted(times)[1]
        rows.append({"variant": name, "rows": WRITE_ROWS, "median_s": round(med, 3), "min_s": round(min(times), 3),
                     "max_s": round(max(times), 3), "rows_per_s": round(WRITE_ROWS / med),
                     "index_mb": mb(conn, "SELECT pg_indexes_size('lab.write_test'::regclass)")})
        print(f"  write {name:12s} {rows[-1]['rows_per_s']:12,} rows/s")
    conn.execute("DROP TABLE IF EXISTS lab.write_test")
    write_csv(out_dir(label) / "write_cost.csv", rows)


def partition_maintenance(conn, label, params):
    """Remove one month: DELETE from a plain table vs DETACH + DROP of a partition.
    Both test tables hold the first four months only; time and WAL volume are measured."""
    rows = []
    for rep in range(3):
        conn.execute("DROP TABLE IF EXISTS lab.maint_flat, lab.maint_part")
        conn.execute(f"CREATE TABLE lab.maint_flat AS SELECT * FROM {FLAT} "
                     f"WHERE read_at < '{params['m1']}'::timestamptz + interval '1 month'")
        conn.execute("ALTER TABLE lab.maint_flat ADD PRIMARY KEY (meter_id, read_at)")
        conn.execute("CREATE TABLE lab.maint_part (LIKE lab.maint_flat INCLUDING ALL) PARTITION BY RANGE (read_at)")
        conn.execute(f"CREATE TABLE lab.maint_old PARTITION OF lab.maint_part FOR VALUES FROM (MINVALUE) TO ('{params['m0']}')")
        conn.execute(f"CREATE TABLE lab.maint_m PARTITION OF lab.maint_part FOR VALUES FROM ('{params['m0']}') TO ('{params['m1']}')")
        conn.execute(f"CREATE TABLE lab.maint_new PARTITION OF lab.maint_part FOR VALUES FROM ('{params['m1']}') TO (MAXVALUE)")
        conn.execute("INSERT INTO lab.maint_part SELECT * FROM lab.maint_flat")
        conn.execute("CHECKPOINT")
        for method, stmts in [
            ("delete_rows", [f"DELETE FROM lab.maint_flat WHERE read_at >= '{params['m0']}' AND read_at < '{params['m1']}'"]),
            ("drop_partition", ["ALTER TABLE lab.maint_part DETACH PARTITION lab.maint_m", "DROP TABLE lab.maint_m"]),
        ]:
            lsn0 = scalar(conn, "SELECT pg_current_wal_lsn()")
            t0 = time.perf_counter()
            affected = sum(max(conn.execute(s).rowcount, 0) for s in stmts)
            secs = time.perf_counter() - t0
            wal = mb(conn, "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), %s)", (lsn0,))
            rows.append({"rep": rep, "method": method, "seconds": round(secs, 4), "wal_mb": wal,
                         "rows_deleted": affected})
        print(f"  rep {rep}: DELETE {rows[-2]['seconds']:.4f} s / {rows[-2]['wal_mb']} MB WAL, "
              f"DROP partition {rows[-1]['seconds']:.4f} s / {rows[-1]['wal_mb']} MB WAL")
    conn.execute("DROP TABLE IF EXISTS lab.maint_flat, lab.maint_part")
    write_csv(out_dir(label) / "partition_maintenance.csv", rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="results/<label>/ (use a new name)")
    args = ap.parse_args()
    with connect() as conn:
        params = pick_params(conn)
        env = environment(conn)
        env["params"] = params
        print(f"[{args.label}] {env['readings']:,} readings, params {params}")
        build_flat(conn)
        env["flat_heap_mb"] = mb(conn, f"SELECT pg_relation_size('{FLAT}')")
        run_queries(conn, args.label, params)
        write_cost(conn, args.label)
        partition_maintenance(conn, args.label, params)
        conn.execute(f"DROP TABLE IF EXISTS {FLAT}")
        write_json(out_dir(args.label) / "environment.json", env)


if __name__ == "__main__":
    main()
