# Results

Every number in the report and the slides comes from a file in this folder. The CSV, JSON,
plan and log files were written by the scripts in this repository and have not been edited
since. The charts in `charts/` were drawn from `synthetic_1m/*.csv` by `src/plots.py`;
drawing them measured nothing new.

**Machine.** Apple M4 laptop (macOS), Docker VM with 10 CPUs and about 8 GB RAM,
PostgreSQL 16.6 with the settings in `docker-compose.yml` (each `environment.json` lists them).

**When and how.** On 30 November 2026, with the current scripts:

```bash
.venv/bin/python -m src.run_experiments --label rerun_1m                          # -> synthetic_1m/
.venv/bin/python -m src.meterctl init
.venv/bin/python -m src.meterctl generate --meters 60
.venv/bin/python -m src.meterctl seed-billing --through 2025-11
.venv/bin/python -m src.concurrency --out concurrency_rerun                         # -> concurrency/
.venv/bin/python -m src.run_experiments --meters 20 --label scaling/synthetic_0.35m
.venv/bin/python -m src.run_experiments --meters 200 --label scaling/synthetic_3.5m
.venv/bin/python -m src.plots --label synthetic_1m                                  # -> charts/
```

The folders `rerun_1m` and `concurrency_rerun` were then renamed to `synthetic_1m` and
`concurrency` (so `concurrency/environment.json` still shows `"out": "concurrency_rerun"`).
These runs replaced an earlier set of runs from 24 November 2026, made with a longer version of
the scripts. Compared with that earlier set, every plan has the same shape and buffer
counts, every concurrency scenario has the same outcome at every isolation level, and the
medians differ only by run-to-run noise (the deadlock victim in S4, and the order of two
nearly equal Q4 times, can change from run to run).

| Folder / file | What it holds |
|---|---|
| `synthetic_1m/load.json` | Load of 60 meters x 365 days = 1,044,506 half-hourly readings (nothing held back); the time covers generating the values and loading them with COPY; sizes |
| `synthetic_1m/environment.json` | Server settings, query parameters (meter 1, March 2025, 12 March), size of the unindexed copy |
| `synthetic_1m/index_bench.csv` | Q1, Q2, Q4: median/min/max of 7 timed runs per access path, index size, build time, top plan line |
| `synthetic_1m/write_cost.csv` | Inserting 200,000 rows into an empty table with each index set, 3 runs |
| `synthetic_1m/partition_maintenance.csv` | Removing one month (88,750 rows): DELETE vs DETACH + DROP partition, time and WAL, 3 runs |
| `synthetic_1m/query_opt.csv` | QO1-QO3 before/after, median of 5 (before) or 7 (after) runs, same-result check |
| `synthetic_1m/app_ops.csv` | Materialized view refresh, plain and CONCURRENTLY, 3 runs |
| `synthetic_1m/plans/` | One `EXPLAIN (ANALYZE, BUFFERS)` plan per query and access path, the three `pruning_*` plans, and the `qo1`-`qo3` plans |
| `scaling/synthetic_0.35m/`, `scaling/synthetic_3.5m/` | The same experiment with 20 meters (348,136 readings) and 200 meters (3,480,970 readings). The report uses only the Q1 rows of `index_bench.csv` and `load.json` (report Table 2); the other files are the rest of the same runs |
| `concurrency/` | S2, S2B, S4 and S6 under READ COMMITTED, REPEATABLE READ and SERIALIZABLE, on the demo database (1,042,803 readings, January to November billed) |
| `concurrency_before_rebill_fix/` | Scenario S2B run once **before** the rebill fix (24 November 2026), i.e. with an earlier `ingest_reading` whose re-bill insert ended in `ON CONFLICT DO NOTHING` instead of `ON CONFLICT ... DO UPDATE SET requested_at = now()`. That earlier line is not in `sql/` any more, so the current scripts cannot reproduce this file |
| `terminal/demo_index.txt`, `.png` | Captured output of `python -m src.demo_index` on the 1M database (24 November 2026, a separate run from `index_bench.csv`, so its times differ slightly) |
| `terminal/meterctl_usage.txt`, `.png` | Captured output of the application demo (24 November 2026): bill June, ingest the 1,703 late readings, bill again, show customer 2's usage and invoice. Re-running the same commands on 30 November gave the same kWh and dollar amounts |
| `charts/*.png` | Bar charts drawn by `python -m src.plots` from `synthetic_1m/*.csv` |

The `.png` files in `terminal/` are the `.txt` captures drawn as terminal images; the text
is the real program output.

## Two databases, two reading counts

* `synthetic_1m/` used `python -m src.run_experiments`, which loads all 1,044,506 readings.
* The application demo and the concurrency scenarios used `meterctl generate --meters 60`,
  which holds back 1,703 late June readings (to ingest later), so the database starts with
  1,042,803 readings (`concurrency/environment.json`).

## Timing method

One warm-up run, then 7 runs (5 for slow "before" queries) under
`EXPLAIN (ANALYZE, TIMING OFF)`; the server-side execution time is recorded and the
median is reported. Caches are warm. Planning time is not included. Write cost, partition
maintenance and refresh use 3 runs. Times below about 0.1 ms are close to the timer's
resolution, so ratios built on them are approximate.

## Checking the results

Use a **new** label so the saved folders are not overwritten, then compare:

```bash
.venv/bin/python -m src.run_experiments --label check_1m
diff <(cut -d, -f1-2 results/synthetic_1m/index_bench.csv) <(cut -d, -f1-2 results/check_1m/index_bench.csv)
```

Medians will differ by normal run-to-run noise. The plan shapes and the scenario outcomes
should be the same, except which transaction the deadlock detector picks in S4.
