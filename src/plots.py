"""Draws the charts in results/charts/ from the CSV files of one experiment run.

Usage:  python -m src.plots                   (reads results/synthetic_1m/)
        python -m src.plots --label my_run_1m
"""

import argparse
import csv
import statistics

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from .db import RESULTS

CHARTS = RESULTS / "charts"
DARK, MID, LIGHT, ACCENT = "#3b4a5a", "#7d8fa3", "#c9d3de", "#b08d57"


def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def style(ax, title, ylabel):
    ax.set_title(title, fontsize=11, loc="left")
    ax.set_ylabel(ylabel)
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", color="#e5e5e5", linewidth=0.6)
    ax.set_axisbelow(True)


def label_bars(ax, bars, fmt):
    for b in bars:
        ax.annotate(fmt(b.get_height()), (b.get_x() + b.get_width() / 2, b.get_height()),
                    ha="center", va="bottom", fontsize=8, xytext=(0, 2), textcoords="offset points")


def index_times(folder):
    """Median time of each query with no index, each index and the partitioned table."""
    rows = read_csv(folder / "index_bench.csv")
    shown = {"q1_meter_month": ["no_index", "btree_meter_time", "btree_covering", "partitioned_pk"],
             "q2_day_load": ["no_index", "btree_time", "brin_time", "partitioned_pk"],
             "q4_month_total": ["no_index", "btree_time", "brin_time", "partitioned_pk"]}
    names = {"no_index": "no index", "btree_meter_time": "B+tree (meter, time)",
             "btree_covering": "covering B+tree", "btree_time": "B+tree (time)", "brin_time": "BRIN (time)",
             "partitioned_pk": "partitioned table"}
    titles = {"q1_meter_month": "Q1 one meter, one month", "q2_day_load": "Q2 all meters, one day",
              "q4_month_total": "Q4 all meters, one month"}
    fig, axes = plt.subplots(1, 3, figsize=(10, 3.4))
    for ax, (q, variants) in zip(axes, shown.items()):
        med = {r["variant"]: float(r["median_ms"]) for r in rows if r["query"] == q}
        vals = [med[v] for v in variants]
        colors = [DARK if v == "no_index" else ACCENT if v == "partitioned_pk" else MID for v in variants]
        bars = ax.bar(range(len(vals)), vals, color=colors)
        ax.set_yscale("log")
        ax.set_ylim(0.03, 40)                     # same scale in all three panels
        ax.set_xticks(range(len(vals)), [names[v] for v in variants], rotation=30, ha="right", fontsize=8)
        style(ax, titles[q], "median ms (log scale)" if ax is axes[0] else "")
        label_bars(ax, bars, lambda h: f"{h:.3g}")
    fig.tight_layout()
    fig.savefig(CHARTS / "index_query_times.png", dpi=180)
    plt.close(fig)


def index_costs(folder):
    """Index size (from index_bench.csv) and insert speed (from write_cost.csv)."""
    rows = read_csv(folder / "index_bench.csv")
    size = {r["variant"]: float(r["index_mb"]) for r in rows if r["table"] == "flat" and r["variant"] != "no_index"}
    order = ["btree_meter_time", "btree_covering", "btree_time", "brin_time"]
    names = ["B+tree\n(meter, time)", "covering\nB+tree", "B+tree\n(time)", "BRIN\n(time)"]
    write = {r["variant"]: int(r["rows_per_s"]) for r in read_csv(folder / "write_cost.csv")}
    w_order = ["no_index", "btree_pk", "btree_time", "brin_time"]
    w_names = ["no index", "B+tree PK\n(meter, time)", "B+tree\n(time)", "BRIN\n(time)"]
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(10, 3.3))
    bars = a1.bar(names, [size[v] for v in order], color=MID)
    style(a1, "Index size on the 1M-row table", "MB")
    label_bars(a1, bars, lambda h: f"{h:.3g}")
    bars = a2.bar(w_names, [write[v] / 1e6 for v in w_order], color=[DARK, MID, MID, MID])
    style(a2, "Insert speed, 200,000 rows into an empty table", "million rows / s")
    label_bars(a2, bars, lambda h: f"{h:.2f}")
    for ax in (a1, a2):
        ax.tick_params(axis="x", labelsize=8)
    fig.tight_layout()
    fig.savefig(CHARTS / "index_size_and_write_cost.png", dpi=180)
    plt.close(fig)


def partition_maintenance(folder):
    """Removing one month: DELETE vs DROP partition (medians of 3 repetitions)."""
    rows = read_csv(folder / "partition_maintenance.csv")
    med = {m: (statistics.median(float(r["seconds"]) for r in rows if r["method"] == m),
               statistics.median(float(r["wal_mb"]) for r in rows if r["method"] == m))
           for m in ("delete_rows", "drop_partition")}
    names = ["DELETE one month", "DETACH + DROP\npartition"]
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(7, 3))
    bars = a1.bar(names, [med[m][0] * 1000 for m in med], color=[DARK, ACCENT])
    style(a1, "Time", "ms")
    label_bars(a1, bars, lambda h: f"{h:.3g}")
    bars = a2.bar(names, [med[m][1] for m in med], color=[DARK, ACCENT])
    style(a2, "Write-ahead log written", "MB")
    label_bars(a2, bars, lambda h: f"{h:.3g}")
    fig.tight_layout()
    fig.savefig(CHARTS / "partition_maintenance.png", dpi=180)
    plt.close(fig)


def query_rewrites(folder):
    rows = read_csv(folder / "query_opt.csv")
    med = {(r["pair"], r["side"]): float(r["median_ms"]) for r in rows}
    pairs = [("qo1", "QO1 month filter\n(pruning)"), ("qo2", "QO2 latest reading\n(LATERAL)"),
             ("qo3", "QO3 region report\n(materialized view)")]
    fig, ax = plt.subplots(figsize=(7, 3.2))
    x = range(len(pairs))
    b1 = ax.bar([i - 0.2 for i in x], [med[(p, "before")] for p, _ in pairs], 0.4, color=DARK, label="before")
    b2 = ax.bar([i + 0.2 for i in x], [med[(p, "after")] for p, _ in pairs], 0.4, color=ACCENT, label="after")
    ax.set_yscale("log")
    ax.set_xticks(list(x), [n for _, n in pairs], fontsize=8)
    style(ax, "Query rewrites: median time before and after", "median ms (log scale)")
    label_bars(ax, list(b1) + list(b2), lambda h: f"{h:.3g}")
    ax.legend(frameon=False, fontsize=8)
    fig.tight_layout()
    fig.savefig(CHARTS / "query_rewrites.png", dpi=180)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="synthetic_1m")
    args = ap.parse_args()
    folder = RESULTS / args.label
    CHARTS.mkdir(parents=True, exist_ok=True)
    index_times(folder)
    index_costs(folder)
    partition_maintenance(folder)
    query_rewrites(folder)
    print("charts written to", CHARTS.relative_to(RESULTS.parent))


if __name__ == "__main__":
    main()
