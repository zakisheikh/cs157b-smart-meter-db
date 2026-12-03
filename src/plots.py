"""Draws the charts in results/charts/ from the CSV files of one experiment run and from
a scaling CSV (default results/scaling/q1_scaling.csv). It replaces the charts in results/charts/
unless --out names another folder.

Usage:  python -m src.plots --label experiments_1m
        python -m src.plots --label check_1m --scaling /tmp/q1_scaling_check.csv --out /tmp/charts_check
"""

import argparse
import csv
import statistics
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from .db import RESULTS

CHARTS = RESULTS / "charts"
DARK, MID, ACCENT, LIGHT = "#3b4a5a", "#7d8fa3", "#b08d57", "#c9d3de"
VARIANTS = ["no_index", "btree_meter_time", "btree_time", "btree_covering", "hash_time"]
NAMES = ["no index", "B+tree\n(meter_id,\nread_at)", "B+tree\n(read_at)", "covering\nB+tree", "hash\n(read_at)"]
COLORS = [DARK, MID, MID, ACCENT, LIGHT]


def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def bars(ax, labels, values, colors, title, ylabel, fmt):
    b = ax.bar(labels, values, color=colors, edgecolor=DARK, linewidth=0.8)   # outline keeps pale bars visible
    ax.set_title(title, fontsize=10, loc="left")
    ax.set_ylabel(ylabel)
    ax.spines[["top", "right"]].set_visible(False)
    ax.tick_params(axis="x", labelsize=7)
    for r in b:
        ax.annotate(fmt(r.get_height()), (r.get_x() + r.get_width() / 2, r.get_height()),
                    ha="center", va="bottom", fontsize=7.5, xytext=(0, 2), textcoords="offset points")


def save(fig, name, out=CHARTS):
    fig.tight_layout()
    fig.savefig(out / name, dpi=180)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--scaling", type=Path, default=RESULTS / "scaling" / "q1_scaling.csv",
                    help="scaling CSV written by src.scaling (default: the saved result)")
    ap.add_argument("--out", type=Path, default=CHARTS,
                    help="folder for the charts (default: results/charts, the saved charts)")
    args = ap.parse_args()
    folder = RESULTS / args.label
    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    # 1. Q1, Q2, Q3 median time for each index variant (log scale)
    rows = read_csv(folder / "index_bench.csv")
    med = {(r["query"], r["variant"]): float(r["median_ms"]) for r in rows}
    fig, axes = plt.subplots(1, 3, figsize=(12, 3.4))
    for ax, q, title in zip(axes, ["q1_meter_month", "q2_day_load", "q3_half_hour"],
                            ["Q1 one meter, one month", "Q2 all meters, one day", "Q3 all meters, one half hour"]):
        bars(ax, NAMES, [med[(q, v)] for v in VARIANTS], COLORS, title,
             "median ms (log scale)" if q.startswith("q1") else "", lambda h: f"{h:.3g}")
        ax.set_yscale("log")
        ax.set_ylim(0.003, 60)
    save(fig, "index_query_times.png", out)

    # 2. index size and insert speed
    size = {r["variant"]: float(r["index_mb"]) for r in rows}
    speed = {r["variant"]: int(r["rows_per_s"]) for r in read_csv(folder / "write_cost.csv")}
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(10, 3.3))
    bars(a1, NAMES[1:], [size[v] for v in VARIANTS[1:]], COLORS[1:], "Index size on the 1M-row table", "MB",
         lambda h: f"{h:.3g}")
    bars(a2, NAMES, [speed[v] / 1e6 for v in VARIANTS], COLORS, "Insert speed, 200,000 rows into an empty table",
         "million rows / s", lambda h: f"{h:.2f}")
    save(fig, "index_size_and_write_cost.png", out)

    # 3. removing one month: DELETE vs DROP partition (medians of 3 repetitions)
    maint = read_csv(folder / "partition_maintenance.csv")
    m = {meth: [statistics.median(float(r[col]) for r in maint if r["method"] == meth) for col in ("seconds", "wal_mb")]
         for meth in ("delete_rows", "drop_partition")}
    labels = ["DELETE one month", "DETACH + DROP\npartition"]
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(7, 3))
    bars(a1, labels, [m[k][0] * 1000 for k in m], [DARK, ACCENT], "Time", "ms", lambda h: f"{h:.3g}")
    bars(a2, labels, [m[k][1] for k in m], [DARK, ACCENT], "Write-ahead log written", "MB", lambda h: f"{h:.3g}")
    save(fig, "partition_maintenance.png", out)

    # 4. scalability: Q1 time against the number of readings
    scale = read_csv(args.scaling)
    x = [int(r["readings"]) / 1e6 for r in scale]
    fig, ax = plt.subplots(figsize=(6, 3.2))
    for col, label, color, marker, line in [("no_index_ms", "no index", DARK, "o", "-"),
                                            ("btree_ms", "B+tree (meter_id, read_at)", MID, "s", "--"),
                                            ("covering_ms", "covering B+tree", ACCENT, "^", ":")]:
        y = [float(r[col]) for r in scale]
        ax.plot(x, y, marker=marker, linestyle=line, color=color, label=label)   # shape and dash, not colour alone
        for xi, yi in zip(x, y):
            ax.annotate(f"{yi:.3g}", (xi, yi), fontsize=7.5, xytext=(4, 4), textcoords="offset points")
    ax.set_yscale("log")
    ax.set_xlabel("readings in the table (millions)")
    ax.set_ylabel("Q1 median ms (log scale)")
    ax.set_title("Q1 one meter, one month, at three data sizes", fontsize=10, loc="left")
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(frameon=False, fontsize=8)
    save(fig, "q1_scaling.png", out)
    print(f"charts written to {out}")


if __name__ == "__main__":
    main()
