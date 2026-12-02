"""Partitioning experiment: partition pruning in the query plans, and removing a month.

1. Pruning: run the queries in sql/queries/partition_experiment.sql on the partitioned
   meter_reading table (one month with a plain range, no filter, and QO1: the same month
   written with date_trunc vs as a range). Save each plan and count the partitions it reads.
2. Removing one month: DELETE from a plain table vs DETACH + DROP of that month's
   partition, with the time and the amount of write-ahead log (WAL) written. 3 repetitions.

Output in results/<label>/: partition_queries.csv, partition_maintenance.csv, plans/prune_*.txt, plans/qo1_*.txt
"""

import re
import time

from .bench_common import buffers, load_queries, mb, median_ms, save_plan, write_csv
from .db import scalar


def partitions_read(plan_lines):
    """Number of different reading partitions scanned in the plan (index names end in _pkey)."""
    return len(set(re.findall(r" on (meter_reading_(?:\d{4}_\d{2}|default))\b", "\n".join(plan_lines))))


def pruning(conn, folder, params):
    queries = load_queries("partition_experiment.sql")
    rows, answers = [], {}
    for name in ["prune_one_month", "prune_none", "qo1_before", "qo1_after"]:
        sql = queries[name].format(**params)
        med = median_ms(conn, sql)
        plan = save_plan(conn, sql, folder / "plans" / f"{name}.txt")
        answers[name] = conn.execute(sql).fetchall()
        rows.append({"query": name, "median_ms": med, "buffers": buffers(plan),
                     "partitions_read": partitions_read(plan), "plan_top": plan[0].split("  (")[0]})
        print(f"  {name:16s} {med:9.3f} ms  {rows[-1]['buffers']:6d} buffers  {rows[-1]['partitions_read']} partitions")
    same = answers["qo1_before"] == answers["qo1_after"]
    print(f"  qo1 before and after return the same answer: {same}")
    for r in rows:
        r["same_answer_as_pair"] = same if r["query"].startswith("qo1") else ""
    write_csv(folder / "partition_queries.csv", rows)


def maintenance(conn, folder, params):
    """Both test tables hold the first four months; the third month is removed."""
    rows = []
    for rep in range(3):
        conn.execute("DROP TABLE IF EXISTS lab.maint_flat, lab.maint_part")
        conn.execute(f"CREATE TABLE lab.maint_flat AS SELECT * FROM meter_reading "
                     f"WHERE read_at < '{params['m1']}'::timestamptz + interval '1 month' ORDER BY read_at, meter_id")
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
            removed = sum(max(conn.execute(s).rowcount, 0) for s in stmts)
            secs = time.perf_counter() - t0
            rows.append({"rep": rep, "method": method, "seconds": round(secs, 4), "rows_deleted": removed,
                         "wal_mb": mb(conn, "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), %s)", (lsn0,))})
        print(f"  rep {rep}: DELETE {rows[-2]['seconds']:.4f} s / {rows[-2]['wal_mb']} MB WAL, "
              f"DROP partition {rows[-1]['seconds']:.4f} s / {rows[-1]['wal_mb']} MB WAL")
    conn.execute("DROP TABLE lab.maint_flat, lab.maint_part")
    write_csv(folder / "partition_maintenance.csv", rows)


def run(conn, folder, params):
    pruning(conn, folder, params)
    maintenance(conn, folder, params)
