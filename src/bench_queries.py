"""Partition pruning and query optimization on the application tables.

* Saves partition-pruning plans: a one-month query with literal dates (pruned when the
  plan is made), the same query as a prepared statement with a generic plan (pruned when it
  runs), and a query with no date filter (reads every partition).
* Times each *_before / *_after pair in sql/queries/query_optimization.sql, saves both
  plans and checks that both versions return the same rows.
* Times REFRESH MATERIALIZED VIEW (plain and CONCURRENTLY): the cost side of qo3.

Usage:  python -m src.bench_queries --label my_run_1m
Output: results/<label>/query_opt.csv, app_ops.csv, plans/qo*.txt, plans/pruning_*.txt
"""

import argparse
import time

from .bench_common import exec_times, load_queries, out_dir, pick_params, save_plan, summary, write_csv
from .db import connect

PAIRS = ["qo1", "qo2", "qo3"]


def pruning_plans(conn, label, params):
    plans = out_dir(label) / "plans"
    month = (f"SELECT count(*), sum(kwh) FROM meter_reading "
             f"WHERE read_at >= '{params['m0']}' AND read_at < '{params['m1']}'")
    save_plan(conn, month, plans / "pruning_plan_time.txt")
    conn.execute("SET plan_cache_mode = force_generic_plan")
    conn.execute("PREPARE month_q(timestamptz, timestamptz) AS SELECT count(*), sum(kwh) "
                 "FROM meter_reading WHERE read_at >= $1 AND read_at < $2")
    save_plan(conn, f"EXECUTE month_q('{params['m0']}', '{params['m1']}')", plans / "pruning_run_time.txt")
    conn.execute("DEALLOCATE month_q")
    conn.execute("RESET plan_cache_mode")
    save_plan(conn, "SELECT count(*), sum(kwh) FROM meter_reading", plans / "pruning_none_full_scan.txt")


def query_pairs(conn, label, params):
    queries = load_queries("query_optimization.sql")
    rows = []
    for pair in PAIRS:
        answers = {}
        for side in ["before", "after"]:
            sql = queries[f"{pair}_{side}"].format(**params)
            times = exec_times(conn, sql, runs=5 if side == "before" else 7)
            plan = save_plan(conn, sql, out_dir(label) / "plans" / f"{pair}_{side}.txt")
            answers[side] = conn.execute(sql).fetchall()
            rows.append({"pair": pair, "side": side, **summary(times), "plan_top": plan[0].strip()})
            print(f"  {pair} {side:6s} {rows[-1]['median_ms']:9.3f} ms")
        same = sorted(map(str, answers["before"])) == sorted(map(str, answers["after"]))
        rows[-1]["same_result"] = rows[-2]["same_result"] = same
        if not same:
            print(f"  WARNING: {pair} before/after results differ")
    write_csv(out_dir(label) / "query_opt.csv", rows)


def refresh_cost(conn, label):
    rows = []
    for mode in ["", "CONCURRENTLY"]:
        times = []
        for _ in range(3):
            t0 = time.perf_counter()
            conn.execute(f"REFRESH MATERIALIZED VIEW {mode} mv_daily_usage")
            times.append((time.perf_counter() - t0) * 1000)
        rows.append({"operation": "refresh_mv" + ("_concurrently" if mode else ""), **summary(times)})
        print(f"  {rows[-1]['operation']:24s} {rows[-1]['median_ms']:9.1f} ms")
    write_csv(out_dir(label) / "app_ops.csv", rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="results/<label>/ (use a new name)")
    args = ap.parse_args()
    with connect() as conn:
        params = pick_params(conn)
        conn.execute("REFRESH MATERIALIZED VIEW mv_daily_usage")
        conn.execute("VACUUM ANALYZE")
        query_pairs(conn, args.label, params)
        pruning_plans(conn, args.label, params)
        refresh_cost(conn, args.label)


if __name__ == "__main__":
    main()
