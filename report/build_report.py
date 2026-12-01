"""Builds the report: fills report_template.html with numbers read from results/, writes
report.html, and prints report.pdf with headless Google Chrome.

Usage:  python3 report/build_report.py [--url https://github.com/<account>/<repo>]

Every number in the report comes from a file in results/ through the functions below; the
template holds only the text. Standard library only.
"""

import argparse
import csv
import json
import os
import re
import shutil
import statistics
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
RES = REPO / "results"
ONE_M = RES / "synthetic_1m"


def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def n(x, digits=None):
    """Format a number: thousands separators, and the given number of decimals."""
    return f"{x:,.{digits}f}" if digits is not None else f"{x:,}"


def ratio(a, b):
    r = a / b
    return f"{r:.0f}" if r >= 10 else f"{r:.1f}"


def plan_buffers(name):
    """Shared buffers of the top plan node of a saved plan (the first 'Buffers:' line)."""
    text = (ONE_M / "plans" / f"{name}.txt").read_text()
    return int(re.search(r"Buffers: shared hit=(\d+)", text).group(1))


def plan_partitions(name):
    """Number of different reading partitions whose rows a saved plan reads."""
    text = (ONE_M / "plans" / f"{name}.txt").read_text()
    return len(set(re.findall(r" on (meter_reading_(?:\d{4}_\d{2}|default))\b(?!_pkey)", text)))


def numbers():
    v = {}
    load = json.loads((ONE_M / "load.json").read_text())
    env = json.loads((ONE_M / "environment.json").read_text())
    v.update(readings=n(load["readings"]), meters=load["meters"], load_s=load["load_seconds"],
             load_rate=n(load["load_rows_per_s"]), table_mb=n(load["meter_reading_total_mb"], 1),
             db_mb=n(load["database_mb"], 0), flat_mb=n(env["flat_heap_mb"], 1),
             pg_version=env["postgres"]["server_version"], shared_buffers=env["postgres"]["shared_buffers"],
             work_mem=env["postgres"]["work_mem"])

    idx = {(r["query"], r["variant"]): r for r in read_csv(ONE_M / "index_bench.csv")}
    med = lambda q, var: float(idx[(q, var)]["median_ms"])
    size = lambda q, var: float(idx[(q, var)]["index_mb"])
    for q, short in [("q1_meter_month", "q1"), ("q2_day_load", "q2"), ("q4_month_total", "q4")]:
        for var, key in [("no_index", "none"), ("btree_meter_time", "btree"), ("btree_covering", "cov"),
                         ("btree_time", "btree"), ("brin_time", "brin"), ("partitioned_pk", "part")]:
            if (q, var) in idx:
                v[f"{short}_{key}"] = f"{med(q, var):.3f}"
                if var != "no_index":
                    v[f"{short}_{key}_x"] = ratio(med(q, "no_index"), med(q, var))
    v.update(sz_btree_mt=n(size("q1_meter_month", "btree_meter_time"), 1),
             sz_cov=n(size("q1_meter_month", "btree_covering"), 1),
             sz_btree_time=n(size("q2_day_load", "btree_time"), 1),
             sz_brin=f"{size('q2_day_load', 'brin_time'):.3f}",
             brin_smaller=ratio(size("q2_day_load", "btree_time"), size("q2_day_load", "brin_time")),
             cov_pct=f"{100 * (size('q1_meter_month', 'btree_covering') / size('q1_meter_month', 'btree_meter_time') - 1):.0f}")
    names = {"no_index": "no index", "btree_meter_time": "B+tree (meter_id, read_at)",
             "btree_covering": "covering B+tree (meter_id, read_at) INCLUDE (kwh)",
             "btree_time": "B+tree (read_at)", "brin_time": "BRIN (read_at)",
             "partitioned_pk": "partitioned table (primary key of each month)"}
    qnames = {"q1_meter_month": "Q1 one meter, one month", "q2_day_load": "Q2 all meters, one day",
              "q4_month_total": "Q4 all meters, one month"}
    rows = []
    for q in qnames:
        rows.append(f"<tr><td colspan=5><b>{qnames[q]}</b></td></tr>")
        for var in names:
            if (q, var) not in idx:
                continue
            r = idx[(q, var)]
            plan_top = re.split(r" using | on |  \(", r["plan_top"])[0].strip()
            sz = "" if var in ("no_index", "partitioned_pk") else n(float(r["index_mb"]), 3 if float(r["index_mb"]) < 1 else 1)
            speed = "" if var == "no_index" else ratio(med(q, "no_index"), med(q, var)) + "x"
            rows.append(f"<tr><td>&nbsp;&nbsp;{names[var]}</td>"
                        f"<td class=r>{float(r['median_ms']):.3f}</td><td class=r>{speed}</td>"
                        f"<td class=r>{sz}</td><td>{plan_top}</td></tr>")
    v["index_table"] = "\n".join(rows)
    for p in ["q1_meter_month__no_index", "q1_meter_month__btree_meter_time", "q1_meter_month__btree_covering",
              "q2_day_load__btree_time", "q2_day_load__brin_time", "q4_month_total__btree_time",
              "q4_month_total__brin_time", "pruning_plan_time", "pruning_none_full_scan", "pruning_run_time",
              "qo1_before", "qo1_after", "qo2_before", "qo2_after", "qo3_before", "qo3_after"]:
        v["buf_" + p] = n(plan_buffers(p))
    v["full_scan_parts"] = plan_partitions("pruning_none_full_scan")
    v["qo1_before_parts"] = plan_partitions("qo1_before")
    v["run_time_removed"] = re.search(r"Subplans Removed: (\d+)",
                                      (ONE_M / "plans" / "pruning_run_time.txt").read_text()).group(1)

    write = {r["variant"]: r for r in read_csv(ONE_M / "write_cost.csv")}
    wnames = {"no_index": "no index", "btree_pk": "B+tree primary key (meter_id, read_at)",
              "btree_time": "B+tree (read_at)", "brin_time": "BRIN (read_at)"}
    base = int(write["no_index"]["rows_per_s"])
    v["write_table"] = "\n".join(
        f"<tr><td>{wnames[k]}</td><td class=r>{n(int(write[k]['rows_per_s']))}</td>"
        f"<td class=r>{100 * int(write[k]['rows_per_s']) / base:.0f}%</td>"
        f"<td class=r>{n(float(write[k]['index_mb']), 3 if float(write[k]['index_mb']) < 1 else 2)}</td></tr>"
        for k in wnames)
    v.update(write_rows=n(int(write["no_index"]["rows"])),
             w_pk_pct=f"{100 * int(write['btree_pk']['rows_per_s']) / base:.0f}",
             w_brin_pct=f"{100 * int(write['brin_time']['rows_per_s']) / base:.0f}")

    maint = read_csv(ONE_M / "partition_maintenance.csv")
    m = lambda meth, col: statistics.median(float(r[col]) for r in maint if r["method"] == meth)
    v.update(del_ms=f"{m('delete_rows', 'seconds') * 1000:.1f}", drop_ms=f"{m('drop_partition', 'seconds') * 1000:.1f}",
             del_wal=f"{m('delete_rows', 'wal_mb'):.2f}", drop_wal=f"{m('drop_partition', 'wal_mb'):.3f}",
             del_rows=n(int(maint[0]["rows_deleted"])),
             maint_x=ratio(m("delete_rows", "seconds"), m("drop_partition", "seconds")),
             wal_x=ratio(m("delete_rows", "wal_mb"), m("drop_partition", "wal_mb")))

    qo = {(r["pair"], r["side"]): r for r in read_csv(ONE_M / "query_opt.csv")}
    qnames = {"qo1": "QO1 one meter's month: <code>date_trunc('month', read_at) = ...</code> &rarr; range on <code>read_at</code>",
              "qo2": "QO2 latest reading per meter: GROUP BY max + join back &rarr; LATERAL ... LIMIT 1",
              "qo3": "QO3 monthly kWh by region: from raw readings &rarr; from <code>mv_daily_usage</code>"}
    rows = []
    for p, label in qnames.items():
        b, a = float(qo[(p, "before")]["median_ms"]), float(qo[(p, "after")]["median_ms"])
        v[f"{p}_before"], v[f"{p}_after"], v[f"{p}_x"] = f"{b:.3f}", f"{a:.3f}", ratio(b, a)
        same = "yes" if qo[(p, "after")]["same_result"] == "True" else "NO"
        rows.append(f"<tr><td>{label}</td><td class=r>{b:.3f}</td><td class=r>{a:.3f}</td>"
                    f"<td class=r>{ratio(b, a)}x</td><td class=r>{same}</td></tr>")
    v["qo_table"] = "\n".join(rows)
    ops = {r["operation"]: float(r["median_ms"]) for r in read_csv(ONE_M / "app_ops.csv")}
    v.update(refresh_ms=f"{ops['refresh_mv']:.0f}", refresh_conc_ms=f"{ops['refresh_mv_concurrently']:.0f}")

    v.update(concurrency_tables(), **terminal_numbers(), **scaling_table())
    return v


def scaling_table():
    """Q1 at three data sizes: results/scaling/synthetic_0.35m, synthetic_1m, scaling/synthetic_3.5m."""
    rows, none, btree, sizes = [], [], [], []
    for folder in [RES / "scaling" / "synthetic_0.35m", ONE_M, RES / "scaling" / "synthetic_3.5m"]:
        load = json.loads((folder / "load.json").read_text())
        idx = {r["variant"]: r for r in read_csv(folder / "index_bench.csv") if r["query"] == "q1_meter_month"}
        med = lambda var: float(idx[var]["median_ms"])
        rows.append(f"<tr><td class=r>{n(load['readings'])}</td><td class=r>{load['meters']}</td>"
                    f"<td class=r>{med('no_index'):.3f}</td><td class=r>{med('btree_meter_time'):.3f}</td>"
                    f"<td class=r>{med('btree_covering'):.3f}</td><td class=r>{med('partitioned_pk'):.3f}</td>"
                    f"<td class=r>{float(idx['btree_meter_time']['index_mb']):.1f}</td></tr>")
        none.append(f"{med('no_index'):.1f}")
        btree.append(f"{med('btree_meter_time'):.2f}")
        sizes.append(f"{load['readings'] / 1e6:.2f}".rstrip("0") + "M")
    arrow = " &rarr; "
    return {"scaling_table": "\n".join(rows), "scale_sizes": arrow.join(sizes),
            "scale_none": arrow.join(none), "scale_btree": arrow.join(btree)}


def outcome_text(outcome):
    """Short text for a scenario outcome, e.g. 'both committed' or 'billing aborted 40001'."""
    names = {"I2_correction": "correction"}
    if all(val == "committed" for val in outcome.values()):
        return "both committed"
    return "; ".join(f"{names.get(k, k)} {val}" for k, val in outcome.items() if val != "committed")


def concurrency_tables():
    v = {}
    conc = json.loads((RES / "concurrency" / "scenarios.json").read_text())
    before = json.loads((RES / "concurrency_before_rebill_fix" / "scenarios.json").read_text())
    env = json.loads((RES / "concurrency" / "environment.json").read_text())
    v["conc_readings"] = n(env["readings"])
    levels = ["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"]
    short = {"READ COMMITTED": "READ COMMITTED", "REPEATABLE READ": "REPEATABLE READ", "SERIALIZABLE": "SERIALIZABLE"}

    def verdict(bad):
        return "<b class=bad>lost</b>" if bad else "correct"

    rows = []
    for lvl in levels:
        r = conc["S2_late_reading"][lvl]
        rows.append(f"<tr><td>S2 late reading during billing</td><td>{short[lvl]}</td><td>{outcome_text(r['outcome'])}"
                    f"{', retried' if r['retried'] else ''}</td><td class=r>{r['invoice_kwh']:.3f}</td>"
                    f"<td class=r>{r['readings_kwh']:.3f}</td><td>{verdict(r['late_reading_lost'])}</td></tr>")
    for tag, data in [("S2B before the fix", before), ("S2B after the fix", conc)]:
        for lvl in levels:
            r = data["S2B_correction_after_request"][lvl]
            rows.append(f"<tr><td>{tag}</td><td>{short[lvl]}</td><td>{outcome_text(r['outcome'])}"
                        f"{', retried' if r['retried'] else ''}</td><td class=r>{r['invoice_kwh']:.3f}</td>"
                        f"<td class=r>{r['readings_kwh']:.3f}</td><td>{verdict(r['correction_lost'])}</td></tr>")
    v["s2_table"] = "\n".join(rows)
    for lvl, key in zip(levels, ["rc", "rr", "ser"]):
        r = conc["S2_late_reading"][lvl]
        v[f"s2_{key}_inv"], v[f"s2_{key}_db"] = f"{r['invoice_kwh']:.3f}", f"{r['readings_kwh']:.3f}"
        b = before["S2B_correction_after_request"][lvl]
        v[f"s2b_before_{key}_inv"], v[f"s2b_before_{key}_db"] = f"{b['invoice_kwh']:.3f}", f"{b['readings_kwh']:.3f}"

    rows = []
    for r in conc["S4_deadlock"]:
        label = "opposite order" if r["variant"] == "opposite_order" else "sorted order"
        res = ", ".join(f"{k} {val}" for k, val in r["outcome"].items())
        rows.append(f"<tr><td>{label}</td><td>{short[r['level']]}</td><td>{res}</td></tr>")
    v["s4_table"] = "\n".join(rows)

    rows = []
    for r in conc["S6_lost_update"]:
        variant = r["variant"]
        if variant == "naive_read_then_write":
            res = f"{outcome_text(r['outcome'])}; final paid {r['final_paid']:.2f} after {r['committed_payments']} x 10"
            rows.append(f"<tr><td>naive read-then-write</td><td>{short[r['level']]}</td><td>{res}</td>"
                        f"<td>{'<b class=bad>lost update</b>' if r['lost_update'] else 'correct'}</td></tr>")
        elif variant in ("two_halves", "two_full_payments"):
            t2 = r["outcome"]["T2"]
            t2 = "T2 refused (invoice already paid)" if t2.startswith("refused") else f"T2 {t2}"
            if r["t2_waited"]:
                t2 = "T2 waited for the row lock, then " + t2[3:]
            if r["retried"]:
                t2 += ", retry " + ("refused (invoice already paid)" if "refused" in r["retried"] else "committed")
            res = f"{t2}; final {r['final_status']}, balance {r['balance']:.2f}"
            label = "record_payment, two halves" if variant == "two_halves" else "record_payment, two full payments"
            rows.append(f"<tr><td>{label}</td><td>{short[r['level']]}</td><td>{res}</td>"
                        f"<td>{'<b class=bad>wrong</b>' if r['anomaly'] else 'correct'}</td></tr>")
        elif variant == "overpay":
            rows.append(f"<tr><td>record_payment, total + 10</td><td>one session</td>"
                        f"<td>refused: more than the open balance</td>"
                        f"<td>{'correct' if r['outcome'].startswith('refused') else '<b class=bad>accepted</b>'}</td></tr>")
    v["s6_table"] = "\n".join(rows)
    naive_rc = next(r for r in conc["S6_lost_update"] if r["variant"] == "naive_read_then_write"
                    and r["level"] == "READ COMMITTED")
    v["s6_rc_final"] = f"{naive_rc['final_paid']:.2f}"
    return v


def terminal_numbers():
    demo = (RES / "terminal" / "demo_index.txt").read_text()
    m = re.search(r"median of 5 runs: ([\d.]+) ms -> ([\d.]+) ms\s+\((\d+)x faster\)", demo)
    usage = (RES / "terminal" / "meterctl_usage.txt").read_text()
    bills = re.findall(r"billed ([\d,.]+) kWh, \$([\d,.]+)", usage)
    ingested = re.search(r"ingested ([\d,]+) readings", usage).group(1)
    runs = re.findall(r"done, (\d+) invoices in ([\d.]+)s", usage)
    return {"bill_n": runs[0][0], "bill1_s": runs[0][1], "bill2_s": runs[1][1],
            "demo_before": m.group(1), "demo_after": m.group(2), "demo_x": m.group(3),
            "bill1_kwh": bills[0][0], "bill1_usd": bills[0][1], "bill2_kwh": bills[1][0], "bill2_usd": bills[1][1],
            "late_n": ingested}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="", help="repository URL for the title page")
    args = ap.parse_args()
    v = numbers()
    v["repo_url"] = (f'<a href="{args.url}">{args.url}</a>' if args.url
                     else "&lt;repository URL&gt; (rebuild with --url to fill in)")
    template = (HERE / "report_template.html").read_text()
    missing = sorted(set(re.findall(r"\[\[(\w+)\]\]", template)) - set(v))
    if missing:
        raise SystemExit(f"template keys without a value: {missing}")
    html = re.sub(r"\[\[(\w+)\]\]", lambda mt: str(v[mt.group(1)]), template)
    (HERE / "report.html").write_text(html)
    print("wrote report/report.html")

    chrome = next((c for c in [os.environ.get("CHROME"), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                               shutil.which("google-chrome"), shutil.which("chromium")] if c and Path(c).exists()), None)
    if chrome is None:
        raise SystemExit("Chrome not found (set CHROME); report.html was written, report.pdf was not")
    subprocess.run([chrome, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                    f"--print-to-pdf={HERE / 'report.pdf'}", (HERE / "report.html").as_uri()],
                   check=True, capture_output=True)
    print("wrote report/report.pdf")


if __name__ == "__main__":
    main()
