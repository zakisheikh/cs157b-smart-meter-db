"""Builds the report: fills report_template.html with numbers read from results/, writes
report.html, and prints report.pdf with headless Google Chrome.

Usage:  python3 report/build_report.py [--url https://github.com/<account>/<repo>]

Every number in the report comes from a file in results/; the template holds only the text.
"""

import argparse
import csv
import html
import json
import os
import re
import shutil
import statistics
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
RES = HERE.parent / "results"
EXP = RES / "experiments_1m"
LEVELS = ["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"]
VARIANTS = {"no_index": "no index", "btree_meter_time": "B+tree (meter_id, read_at)",
            "btree_time": "B+tree (read_at)", "btree_covering": "covering B+tree (meter_id, read_at) INCLUDE (kwh)",
            "hash_time": "hash (read_at)"}
QUERIES = {"q1_meter_month": "Q1 one meter, one month", "q2_day_load": "Q2 all meters, one day",
           "q3_half_hour": "Q3 all meters, one half hour"}


def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def ratio(a, b):
    r = a / b
    return f"{r:.0f}" if r >= 10 else f"{r:.1f}"


def plan_text(name):
    return (EXP / "plans" / f"{name}.txt").read_text()


def plan_rows(name, i=0):
    """Rows produced by the i-th plan node that reports actual rows."""
    return int(re.findall(r"actual time=\S+ rows=(\d+)", plan_text(name))[i])


def plan_excerpt(name, lines):
    """The first `lines` lines of a saved plan, with the cost estimates removed for space."""
    out = []
    for line in plan_text(name).split("\n\n", 1)[1].splitlines()[:lines]:
        line = re.sub(r"\s+\(cost=[^)]*\) \(actual time=[^ ]+ rows=(\d+) loops=\d+\)", r"  (rows=\1)", line)
        line = line.replace("::timestamp with time zone", "").replace("'::text", "'")
        out.append(html.escape(line if len(line) <= 100 else line[:97] + "..."))
    return "\n".join(out)


def index_numbers(v):
    idx = {(r["query"], r["variant"]): r for r in read_csv(EXP / "index_bench.csv")}
    table = []
    for q, title in QUERIES.items():
        table.append(f"<tr><td colspan=5><b>{title}</b></td></tr>")
        base = float(idx[(q, "no_index")]["median_ms"])
        for var, name in VARIANTS.items():
            r = idx[(q, var)]
            key = f"{q[:2]}_{var}"
            v[key] = f"{float(r['median_ms']):.3f}"
            v[key + "_buf"] = f"{int(r['buffers']):,}"
            v[key + "_x"] = ratio(base, float(r["median_ms"]))
            v["mb_" + var] = f"{float(r['index_mb']):.1f}"
            node = r["plan_top"].replace(" using ix on reading_flat", "")
            # a time near the timer's resolution gives a ratio that cannot be read to the last digit
            shown = "&gt;1000x*" if float(v[key + "_x"]) >= 1000 else v[key + "_x"] + "x"
            table.append(f"<tr><td>&nbsp;&nbsp;{name}</td><td class=r>{float(r['median_ms']):.3f}</td>"
                         f"<td class=r>{'' if var == 'no_index' else shown}</td>"
                         f"<td class=r>{int(r['buffers']):,}</td><td>{node}</td></tr>")
    v["index_table"] = "\n".join(table)
    size = lambda var: float(idx[("q1_meter_month", var)]["index_mb"])
    v["cov_pct"] = f"{100 * (size('btree_covering') / size('btree_meter_time') - 1):.0f}"
    v["hash_larger"] = ratio(size("hash_time"), size("btree_time"))
    removed = int(re.search(r"Rows Removed by Filter: (\d+)", plan_text("q1_meter_month__btree_time")).group(1))
    v.update(q1_rows=f"{plan_rows('q1_meter_month__btree_meter_time'):,}",
             q2_rows=f"{plan_rows('q2_day_load__btree_time', 1):,}",
             q3_rows=f"{plan_rows('q3_half_hour__btree_time'):,}",
             q1_removed=f"{removed:,}", q1_scanned=f"{removed + plan_rows('q1_meter_month__btree_time'):,}")

    write = {r["variant"]: r for r in read_csv(EXP / "write_cost.csv")}
    base = int(write["no_index"]["rows_per_s"])
    v["write_table"] = "\n".join(
        f"<tr><td>{VARIANTS[k]}</td><td class=r>{'' if k == 'no_index' else v['mb_' + k]}</td>"
        f"<td class=r>{int(write[k]['rows_per_s']):,}</td><td class=r>{100 * int(write[k]['rows_per_s']) / base:.0f}%</td></tr>"
        for k in VARIANTS)
    for k in VARIANTS:
        v[f"w_{k}_pct"] = f"{100 * int(write[k]['rows_per_s']) / base:.0f}"


def scaling_numbers(v):
    rows = read_csv(RES / "scaling" / "q1_scaling.csv")
    v["scaling_table"] = "\n".join(
        f"<tr><td class=r>{int(r['readings']):,}</td><td class=r>{r['meters']}</td><td class=r>{float(r['table_mb']):.1f}</td>"
        f"<td class=r>{float(r['no_index_ms']):.3f}</td><td class=r>{float(r['btree_ms']):.3f}</td>"
        f"<td class=r>{float(r['covering_ms']):.3f}</td><td class=r>{float(r['btree_mb']):.1f}</td></tr>" for r in rows)
    first, last = rows[0], rows[-1]
    # estimate only (not measured): pages of March in the flat table = MB * 128 pages/MB * 31/365
    march = [float(r["table_mb"]) * 128 * 31 / 365 for r in rows]
    q1_rows = int(v["q1_rows"].replace(",", ""))              # meter 1's March readings (Table 1 plans)
    touched = [min(p, q1_rows) for p in march]
    v.update(sc_march_pages=", ".join(f"{p:,.0f}" for p in march[:-1]) + f" and {march[-1]:,.0f}",
             sc_touch_pages=", ".join(f"{p:,.0f}" for p in touched[:-1]) + f" and up to {touched[-1]:,.0f}",
             sc_touch_x=ratio(touched[-1], touched[0]))
    mid = next(r for r in rows if int(r["meters"]) == 60)
    v.update(sc_mid_none=f"{float(mid['no_index_ms']):.3f}", sc_mid_btree=f"{float(mid['btree_ms']):.3f}")
    v.update(sc_rows_x=ratio(int(last["readings"]), int(first["readings"])),
             sc_none_x=ratio(float(last["no_index_ms"]), float(first["no_index_ms"])),
             sc_btree_x=ratio(float(last["btree_ms"]), float(first["btree_ms"])),
             sc_cov_lo=f"{min(float(r['covering_ms']) for r in rows):.3f}",
             sc_cov_hi=f"{max(float(r['covering_ms']) for r in rows):.3f}",
             sc_mb_x=ratio(float(last["btree_mb"]), float(first["btree_mb"])))


def partition_numbers(v):
    pq = {r["query"]: r for r in read_csv(EXP / "partition_queries.csv")}
    for name, r in pq.items():
        v[f"{name}_ms"] = f"{float(r['median_ms']):.3f}"
        v[f"{name}_buf"] = f"{int(r['buffers']):,}"
        v[f"{name}_parts"] = r["partitions_read"]
    v["qo1_x"] = ratio(float(pq["qo1_before"]["median_ms"]), float(pq["qo1_after"]["median_ms"]))
    v["qo1_same"] = "the same" if pq["qo1_after"]["same_answer_as_pair"] == "True" else "DIFFERENT"
    v["prune_x"] = ratio(int(pq["prune_none"]["buffers"]), int(pq["prune_one_month"]["buffers"]))
    names = {"prune_one_month": "One month, <code>read_at &gt;= '2025-03-01' AND read_at &lt; '2025-04-01'</code>",
             "prune_none": "No filter on <code>read_at</code> (whole table)",
             "qo1_before": "QO1 before: meter 1, <code>date_trunc('month', read_at) = '2025-03-01'</code>",
             "qo1_after": "QO1 after: meter 1, the same month as a range on <code>read_at</code>"}
    v["partition_table"] = "\n".join(
        f"<tr><td>{names[k]}</td><td class=r>{pq[k]['partitions_read']}</td><td class=r>{int(pq[k]['buffers']):,}</td>"
        f"<td class=r>{float(pq[k]['median_ms']):.3f}</td></tr>" for k in names)
    est_b, act_b = re.search(r"Append\s+\(cost=\S+ rows=(\d+) .*?actual time=\S+ rows=(\d+)", plan_text("qo1_before")).groups()
    est_a = re.search(r"Bitmap Heap Scan on \S+ \S+\s+\(cost=\S+ rows=(\d+)", plan_text("qo1_after")).group(1)
    v.update(qo1_est_before=f"{int(est_b):,}", qo1_actual=f"{int(act_b):,}", qo1_est_after=f"{int(est_a):,}")
    v["plan_qo1_before"] = plan_excerpt("qo1_before", 13) + f"\n        ... the same for the other {int(pq['qo1_before']['partitions_read']) - 1} partitions"
    v["plan_qo1_after"] = plan_excerpt("qo1_after", 9)

    maint = read_csv(EXP / "partition_maintenance.csv")
    m = lambda meth, col: statistics.median(float(r[col]) for r in maint if r["method"] == meth)
    v.update(del_ms=f"{m('delete_rows', 'seconds') * 1000:.1f}", drop_ms=f"{m('drop_partition', 'seconds') * 1000:.1f}",
             del_wal=f"{m('delete_rows', 'wal_mb'):.2f}", drop_wal=f"{m('drop_partition', 'wal_mb'):.3f}",
             del_rows=f"{int(maint[0]['rows_deleted']):,}",
             del_ms_lo=f"{min(float(r['seconds']) for r in maint if r['method'] == 'delete_rows') * 1000:.1f}",
             del_ms_hi=f"{max(float(r['seconds']) for r in maint if r['method'] == 'delete_rows') * 1000:.1f}",
             drop_ms_lo=f"{min(float(r['seconds']) for r in maint if r['method'] == 'drop_partition') * 1000:.1f}",
             drop_ms_hi=f"{max(float(r['seconds']) for r in maint if r['method'] == 'drop_partition') * 1000:.1f}",
             maint_x=ratio(m("delete_rows", "seconds"), m("drop_partition", "seconds")),
             wal_x=ratio(m("delete_rows", "wal_mb"), m("drop_partition", "wal_mb")))


def outcome_text(outcome):
    if all(val == "committed" for val in outcome.values()):
        return "both committed"
    return "; ".join(f"{k} {val}" for k, val in outcome.items() if val != "committed")


def concurrency_numbers(v):
    conc = json.loads((RES / "concurrency" / "scenarios.json").read_text())
    v["conc_readings"] = f"{conc['readings_in_database']:,}"
    rows = []
    for lvl in LEVELS:
        r = conc["S2_late_reading"][lvl]
        rows.append(f"<tr><td>{lvl}</td><td>{outcome_text(r['outcome'])}{', billing retried' if r['retried'] else ''}</td>"
                    f"<td class=r>{r['invoice_kwh']:.3f}</td><td class=r>{r['readings_kwh']:.3f}</td>"
                    f"<td class=r>{r['rebill_requests']}</td>"
                    f"<td>{'<b class=bad>reading lost</b>' if r['late_reading_lost'] else 'correct'}</td></tr>")
    v["s2_table"] = "\n".join(rows)
    rc = conc["S2_late_reading"]["READ COMMITTED"]
    v.update(s2_inv=f"{rc['invoice_kwh']:.3f}", s2_db=f"{rc['readings_kwh']:.3f}")

    v["s4_table"] = "\n".join(
        f"<tr><td>{'opposite order' if r['variant'] == 'opposite_order' else 'sorted order'}</td><td>{r['level']}</td>"
        f"<td>{', '.join(f'{k} {val}' for k, val in r['outcome'].items())}</td></tr>" for r in conc["S4_deadlock"])

    rows = []
    for r in conc["S6_lost_update"]:
        if r["case"] == "naive":
            n = {1: "one committed payment", 2: "two committed payments"}.get(r["committed_payments"], f"{r['committed_payments']} committed payments")
            res = f"{outcome_text(r['outcome'])}; paid {r['final_paid']:.2f} for {n} of 10"
            ok = "<b class=bad>lost update</b>" if r["lost_update"] else "correct"
            rows.append(f"<tr><td>naive read, then write paid + 10</td><td>{r['level']}</td><td>{res}</td><td>{ok}</td></tr>")
        else:
            t2 = "T2 waited for the row lock, then " if r["t2_waited"] else "T2 "
            t2 += "committed" if r["outcome"]["T2"] == "committed" else f"{r['outcome']['T2']}, retried and committed"
            res = f"{t2}; invoice {r['final_status']}, paid {r['paid']:.2f} of {r['invoice_total']:.2f}"
            ok = "<b class=bad>wrong</b>" if r["anomaly"] else "correct"
            rows.append(f"<tr><td><code>record_payment</code>, two halves</td><td>{r['level']}</td><td>{res}</td><td>{ok}</td></tr>")
    v["s6_table"] = "\n".join(rows)
    naive_rc = next(r for r in conc["S6_lost_update"] if r["case"] == "naive" and r["level"] == "READ COMMITTED")
    v["s6_rc_final"] = f"{naive_rc['final_paid']:.2f}"
    v["s6_total"] = f"{next(r for r in conc['S6_lost_update'] if r['case'] != 'naive')['invoice_total']:.2f}"


def terminal_numbers(v):
    # Figure 10: the S2 capture shortened the way demo.sh 3 prints it (presentation/demo.sh pipes it through sed)
    pat = re.compile(r"^(S2 [A-Z ]*[A-Z]) +\{'ingest': '[^']*', 'billing': '([^']*)'\}, retried=\w+, invoice kWh=([\d.]+), "
                     r"readings kWh=([\d.]+), rebill requests=(\d+) ")
    lines = (RES / "terminal" / "concurrency_s2.txt").read_text().splitlines()
    v["s2_demo_lines"] = html.escape("\n".join(pat.sub(r"\1 | billing \2 | invoice \3 | readings \4 | rebills \5 ", l) for l in lines))
    demo = (RES / "terminal" / "demo_index.txt").read_text()
    m = re.search(r"median of 5 runs: ([\d.]+) ms -> ([\d.]+) ms\s+\((\d+)x faster\)", demo)
    v.update(demo_before=m.group(1), demo_after=m.group(2), demo_x=m.group(3))
    usage = (RES / "terminal" / "meterctl_usage.txt").read_text()
    bills = re.findall(r"billed ([\d,.]+) kWh, \$([\d,.]+)", usage)
    runs = re.findall(r"done, (\d+) invoices in ([\d.]+)s", usage)
    v.update(bill_n=runs[0][0], bill1_kwh=bills[0][0], bill1_usd=bills[0][1], bill2_kwh=bills[1][0], bill2_usd=bills[1][1],
             late_n=re.search(r"ingested ([\d,]+) readings", usage).group(1),
             rebill_n=re.search(r"rebill requests \+(\d+)", usage).group(1))


def numbers():
    setup = json.loads((EXP / "setup.json").read_text())
    v = {"readings": f"{setup['readings']:,}", "load_s": setup["load_seconds"], "load_rate": f"{setup['load_rows_per_s']:,}",
         "table_mb": f"{setup['meter_reading_mb']:.1f}", "flat_mb": f"{setup['flat_copy_mb']:.1f}",
         "pg_version": setup["server_version"]}
    index_numbers(v)
    scaling_numbers(v)
    partition_numbers(v)
    concurrency_numbers(v)
    terminal_numbers(v)
    return v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="", help="repository URL for the title page")
    args = ap.parse_args()
    v = numbers()
    v["repo_url"] = f'<a href="{args.url}">{args.url}</a>' if args.url else "&lt;repository URL&gt;"
    template = (HERE / "report_template.html").read_text()
    missing = sorted(set(re.findall(r"\[\[(\w+)\]\]", template)) - set(v))
    if missing:
        raise SystemExit(f"template keys without a value: {missing}")
    (HERE / "report.html").write_text(re.sub(r"\[\[(\w+)\]\]", lambda mt: str(v[mt.group(1)]), template))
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
