# Results

Every number in the report comes from a file in this folder. Machine: Apple M4 laptop,
Docker VM with 10 CPUs and 8 GB, PostgreSQL 16.6 with the settings in `docker-compose.yml`.

| File | Command that produced it |
|---|---|
| `experiments_1m/setup.json` (load time, sizes, query parameters) | `python -m src.run_experiments --label experiments_1m` |
| `experiments_1m/index_bench.csv` (Q1, Q2, Q3 per index: median ms, buffers, index size) | same |
| `experiments_1m/write_cost.csv` (insert 200,000 rows per index) | same |
| `experiments_1m/partition_queries.csv` (pruning and QO1: partitions read, buffers, ms) | same |
| `experiments_1m/partition_maintenance.csv` (DELETE vs DROP partition, 3 runs) | same |
| `experiments_1m/plans/*.txt` (one `EXPLAIN (ANALYZE, BUFFERS)` per case) | same |
| `scaling/q1_scaling.csv` (Q1 at 20, 60 and 200 meters) | `python -m src.scaling` (to re-check without replacing it: `--out /tmp/q1_scaling_check.csv`) |
| `charts/*.png` | `python -m src.plots --label experiments_1m` |
| `concurrency/scenarios.json`, `scenarios_log.txt` (S2, S4, S6) | `meterctl init`, `meterctl generate --meters 60`, `meterctl seed-billing`, then `python -m src.concurrency --out concurrency` |
| `data_quality/data_quality.txt` | application data (`init`, `generate --meters 60`, `seed-billing`), then `python -m src.data_checks` |
| `statistics/` (raw timings, test results, chart) | same application data, then `python -m src.stats_tests` |
| `terminal/meterctl_usage.txt` | after `meterctl init`, `generate --meters 60`, `seed-billing`: `meterctl bill --month 2025-06`, `meterctl ingest data/generated/late_readings_2025-06.csv`, `meterctl bill --month 2025-06`, `meterctl usage --customer 2 --month 2025-06 \| sed -n '1p;23,40p'` |
| `terminal/demo_index.txt` | then `python -m src.demo_index \| cut -c1-110` |
| `terminal/concurrency_s2.txt` | then `python -m src.concurrency --only S2` |
| `terminal/*.png` | images drawn from the `.txt` captures next to them (not screen grabs); the `.txt` files are the command output and are what re-running the command reproduces |

`run_experiments` and `scaling` load all readings (1,044,506 for 60 meters). The application
database (`meterctl generate`) holds back 1,703 late June readings, so it starts with 1,042,803.

Timing: one warm-up run, then the median of 7 runs of `EXPLAIN (ANALYZE, TIMING OFF)`
(server-side execution time, warm cache). Only the median is saved. Q1 at 1.04M readings appears
in two runs (`experiments_1m/index_bench.csv` and `scaling/q1_scaling.csv`): 11.212 vs 11.576 ms
with no index and 0.203 vs 0.173 ms with the B+tree, which shows the size of run-to-run variation. Re-running gives the same plans and scenario
outcomes; the times change a little from run to run, and which transaction the deadlock
detector aborts in S4 can change.
