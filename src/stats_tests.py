"""Statistical tests on query timings: are the speed differences real or run-to-run noise?

Question 1 (one meter, one month) is timed on three copies of the readings (no index,
B+tree, covering B+tree), and the date_trunc query is timed against its range rewrite on the
partitioned table. Runs are done in a random order so that anything else happening on the
machine affects all variants alike. The copies in schema lab are dropped at the end; the
application tables are only read.

Usage: python -m src.stats_tests                 # 40 runs per variant, results/statistics/
       python -m src.stats_tests --runs 40 --out DIR
"""

import argparse
import itertools
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy import stats

from .bench_common import load_queries, pick_params, write_csv
from .db import RESULTS, connect

ALPHA = 0.05          # significance level, chosen before the runs
SEED = 157
COPIES = {"no index": ("lab.stat_none", None),
          "B+tree": ("lab.stat_btree", "(meter_id, read_at)"),
          "covering B+tree": ("lab.stat_cov", "(meter_id, read_at) INCLUDE (kwh)")}


def one_time(conn, sql):
    return conn.execute(f"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) {sql}").fetchone()[0][0]["Execution Time"]


def measure(conn, queries, runs, rng):
    """queries: {name: sql}. Returns {name: array of ms}, runs interleaved in random order."""
    for sql in queries.values():
        conn.execute(sql).fetchall()                          # warm-up
    order = [name for name in queries for _ in range(runs)]
    rng.shuffle(order)
    times = {name: [] for name in queries}
    for name in order:
        times[name].append(one_time(conn, queries[name]))
    return {name: np.array(t) for name, t in times.items()}


def holm(pvalues):
    """Holm-Bonferroni adjustment for several comparisons."""
    order = np.argsort(pvalues)
    adjusted, running = np.empty(len(pvalues)), 0.0
    for rank, i in enumerate(order):
        running = max(running, (len(pvalues) - rank) * pvalues[i])
        adjusted[i] = min(running, 1.0)
    return adjusted


def speedup_ci(slow, fast, rng, n=10_000):
    """Median speed-up (slow/fast) with a 95% bootstrap percentile interval."""
    s = np.median(rng.choice(slow, (n, len(slow))), axis=1)
    f = np.median(rng.choice(fast, (n, len(fast))), axis=1)
    lo, hi = np.percentile(s / f, [2.5, 97.5])
    return np.median(slow) / np.median(fast), lo, hi


def chart(groups, path):
    fig, axes = plt.subplots(1, len(groups), figsize=(10, 3.6), gridspec_kw={"width_ratios": [3, 2]})
    for ax, (title, times) in zip(axes, groups):
        ax.boxplot(list(times.values()), tick_labels=[n.replace(" B+tree", "\nB+tree").replace(" rewrite", "\nrewrite")
                                                      for n in times], medianprops={"color": "#b08d57", "linewidth": 2})
        ax.set_yscale("log")
        ax.set_title(title, fontsize=10, loc="left")
        ax.set_ylabel("execution time, ms (log scale)")
        ax.spines[["top", "right"]].set_visible(False)
        ax.tick_params(axis="x", labelsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=180)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=40)
    ap.add_argument("--out", type=Path, default=RESULTS / "statistics")
    args = ap.parse_args()
    rng = np.random.default_rng(SEED)
    lines, rows = [], []

    def say(text=""):
        print(text)
        lines.append(text)

    with connect() as conn:
        params = pick_params(conn)
        q1 = load_queries("index_experiment.sql")["q1_meter_month"]
        qo = load_queries("partition_experiment.sql")
        try:
            conn.execute("CREATE SCHEMA IF NOT EXISTS lab")
            for table, index in COPIES.values():
                conn.execute(f"DROP TABLE IF EXISTS {table}")
                conn.execute(f"CREATE TABLE {table} AS SELECT * FROM meter_reading ORDER BY read_at, meter_id")
                if index:
                    conn.execute(f"CREATE INDEX ON {table} {index}")
                conn.execute(f"VACUUM ANALYZE {table}")
            idx = measure(conn, {n: q1.format(table=t, **params) for n, (t, _) in COPIES.items()}, args.runs, rng)
        finally:
            for table, _ in COPIES.values():
                conn.execute(f"DROP TABLE IF EXISTS {table}")
        trunc = measure(conn, {"date_trunc": qo["qo1_before"].format(**params),
                               "range rewrite": qo["qo1_after"].format(**params)}, args.runs, rng)

    all_times = {**idx, **trunc}
    say(f"{args.runs} runs per variant, random order, warm cache; significance level {ALPHA}")
    say()
    say("Medians and shape (Shapiro-Wilk p below 0.05 means the times are not normally distributed)")
    for name, t in all_times.items():
        say(f"  {name:16s} median {np.median(t):8.3f} ms   min {t.min():8.3f}   max {t.max():8.3f}   "
            f"Shapiro-Wilk p = {stats.shapiro(t).pvalue:.2g}")
    say()
    h = stats.kruskal(*idx.values())
    say(f"Test 1, Kruskal-Wallis (do the three index choices differ at all?): H = {h.statistic:.1f}, p = {h.pvalue:.2g}")
    rows.append({"test": "Kruskal-Wallis", "comparison": " / ".join(idx), "statistic": round(h.statistic, 2),
                 "p": f"{h.pvalue:.3g}", "p_adjusted": "", "share_faster": "", "speedup": "", "ci_low": "", "ci_high": ""})

    pairs = list(itertools.combinations(idx, 2)) + [("date_trunc", "range rewrite")]
    results = [stats.mannwhitneyu(all_times[a], all_times[b], alternative="two-sided") for a, b in pairs]
    adjusted = holm(np.array([r.pvalue for r in results]))
    say()
    say("Test 2, Mann-Whitney U for each pair (p adjusted for four comparisons, Holm method)")
    say("Test 3, 95% bootstrap interval for the speed-up (ratio of medians, 10,000 resamples)")
    for (slow, fast), r, p_adj in zip(pairs, results, adjusted):
        a, b = all_times[slow], all_times[fast]
        faster = float(np.mean(b[:, None] < a[None, :]))
        ratio, lo, hi = speedup_ci(a, b, rng)
        verdict = "significant" if p_adj < ALPHA else "not significant"
        say(f"  {slow} vs {fast}: U = {r.statistic:.0f}, adjusted p = {p_adj:.2g} ({verdict}); "
            f"{fast} faster in {100 * faster:.1f}% of run pairs; speed-up {ratio:.1f}x [{lo:.1f}, {hi:.1f}]")
        rows.append({"test": "Mann-Whitney U", "comparison": f"{slow} vs {fast}", "statistic": round(float(r.statistic), 1),
                     "p": f"{r.pvalue:.3g}", "p_adjusted": f"{p_adj:.3g}", "share_faster": round(faster, 4),
                     "speedup": round(float(ratio), 2), "ci_low": round(float(lo), 2), "ci_high": round(float(hi), 2)})

    args.out.mkdir(parents=True, exist_ok=True)
    write_csv(args.out / "timings.csv", [{"variant": n, "run": i + 1, "ms": v} for n, t in all_times.items() for i, v in enumerate(t)])
    write_csv(args.out / "tests.csv", rows)
    (args.out / "summary.txt").write_text("\n".join(lines) + "\n")
    chart([("Question 1, one meter, one month", idx), ("date_trunc vs range", trunc)], args.out / "timings_boxplot.png")


if __name__ == "__main__":
    main()
