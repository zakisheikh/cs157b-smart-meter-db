# Smart-meter utility database: half-hourly readings, billing, indexing, partitioning and concurrency

CS 157B (Advanced Database Systems) final project. Repository: <https://github.com/zakisheikh/cs157b-smart-meter-db>

## Project objective

A PostgreSQL database for a small electricity utility, plus measured experiments on the
database techniques it depends on.

Customers own premises. Each premise has a smart meter that reports the energy used (kWh)
every half hour, 48 readings a day. Time-of-use tariffs price each half hour. A monthly
billing run turns a month of readings into invoices, and payments settle them. Some
readings arrive late, after their month was billed; those must trigger a re-bill.

The project studies three advanced topics on this database.
**Primary track: Indexing; supporting: partitioning with partition pruning (query
optimization and execution plans) and concurrency control.**

1. **Indexing** (B+tree, covering B+tree and BRIN on a 1M-row reading table): query time
   before and after, with `EXPLAIN ANALYZE` plans, index size and insert cost, and one query
   timed at three data sizes (0.35M, 1M and 3.5M readings).
2. **Partitioning** (the reading table has one partition per month): partition pruning in
   the query plans, and removing a month with `DROP` of a partition versus `DELETE`.
   Two query rewrites and a materialized view show how plans change when a query is
   written so the planner can prune and use indexes.
3. **Concurrency control**: real anomalies between ingesting readings, billing and payments
   under READ COMMITTED, REPEATABLE READ and SERIALIZABLE: a late reading lost during
   billing (S2) and the fix for its correction race (S2B), a deadlock (S4), and a lost
   update on payments (S6).

The report is `report/report.pdf`. The measured results are in `results/` (its
`README.md` says which run produced each file).

## Software requirements

* Docker Desktop with Docker Compose. The database is the image `postgres:16.6-alpine`,
  so nothing database-related is installed on the computer itself.
* Python 3.12 or newer. Python packages and versions are in `requirements.txt`
  (psycopg 3, numpy, matplotlib, pytest).
* Tested on macOS (Apple silicon). Linux should work; on Windows use WSL2.
* About 1 GB of free disk for the 1M-reading database and the experiment copies.
* Optional: Google Chrome (to rebuild `report/report.pdf`) and Graphviz `dot` (to redraw
  `docs/*.png`).

## Installation and database setup

```bash
git clone https://github.com/zakisheikh/cs157b-smart-meter-db && cd cs157b-smart-meter-db
docker compose up -d --wait               # PostgreSQL 16 on localhost:5433, user/password meter/meter
python3 -m venv .venv                     # Python 3.12 or newer
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q             # 25 tests
```

Five tests need no database. The other 20 test the schema and the SQL functions against the
running server; they build everything in a throwaway schema and remove it afterwards, and
they are skipped if the server is not reachable.

* Connection: every script uses the environment variable `METERDB_DSN`; the default is
  `postgresql://meter:meter@localhost:5433/meterdb`. If port 5433 or the container name
  `meterdb` is already taken on your machine, change both in `docker-compose.yml` and
  `METERDB_DSN`.
* SQL prompt: `docker exec -it meterdb psql -U meter -d meterdb`.
* Stop: `docker compose down` (keeps the data) or `docker compose down -v` (deletes it).

## How to run the application

```bash
.venv/bin/python -m src.meterctl init                     # tables, functions, views, reference data
.venv/bin/python -m src.meterctl generate --meters 60     # 60 homes x 365 days of half-hourly readings
.venv/bin/python -m src.meterctl seed-billing --through 2025-05   # bill Jan-May, pay about 85% of invoices
.venv/bin/python -m src.meterctl bill --month 2025-06     # billing run for June
.venv/bin/python -m src.meterctl ingest data/generated/late_readings_2025-06.csv   # late June readings
.venv/bin/python -m src.meterctl bill --month 2025-06     # the re-bill picks them up
.venv/bin/python -m src.meterctl usage --customer 2 --month 2025-06   # daily usage + invoice
.venv/bin/python -m src.meterctl pay --invoice 307 --amount 20        # a payment on that invoice
.venv/bin/python -m src.meterctl stats                    # row counts and sizes
```

`generate` holds back 1,703 June readings that "arrive late" and writes them to
`data/generated/late_readings_2025-06.csv`. Expected output of the bill / ingest / bill /
usage steps is in `results/terminal/meterctl_usage.txt` (first bill: 60 invoices,
18,590.8 kWh, $7,070.74; after the late readings: 18,974.9 kWh, $7,197.08). The demo is
not repeatable without a reset, because June is then already billed: run `init`,
`generate --meters 60` and `seed-billing --through 2025-05` again.

`ingest` runs each reading as its own SERIALIZABLE transaction and `bill` runs the whole
month as one SERIALIZABLE transaction; both make up to 10 attempts on a serialization
failure or deadlock (`src/db.py`, `in_transaction`). The concurrency scenarios show why.
Other commands: `pay` refuses a payment larger than the open balance; `refresh` refreshes
the materialized daily rollup.

## How to run the experiments

Use new labels, so the saved results are not overwritten.

```bash
# Indexing, partitioning and query plans (rebuilds the database: 1,044,506 readings)
.venv/bin/python -m src.run_experiments --label check_1m        # compare with results/synthetic_1m/
.venv/bin/python -m src.run_experiments --meters 20 --label check_0.35m    # other sizes: compare with
.venv/bin/python -m src.run_experiments --meters 200 --label check_3.5m    #   results/scaling/ (needs ~1 GB)
.venv/bin/python -m src.plots --label check_1m                  # charts (overwrites results/charts/)

# Concurrency scenarios S2, S2B, S4, S6 (on the application database)
.venv/bin/python -m src.meterctl init
.venv/bin/python -m src.meterctl generate --meters 60
.venv/bin/python -m src.meterctl seed-billing --through 2025-11
.venv/bin/python -m src.concurrency --out check_concurrency     # compare with results/concurrency/

# Live demos used in the presentation
.venv/bin/python -m src.demo_index                    # one query before and after CREATE INDEX
.venv/bin/python -m src.concurrency --only S2         # the late reading lost under READ COMMITTED
```

The saved results in `results/` were produced with exactly these commands on 30 November 2026
(`results/README.md` lists each file). The full concurrency run leaves some extra December
rows in `billing_run`; run `init` again before the demos.

What each script does:

| Script | What it does |
|---|---|
| `src/run_experiments.py` | Rebuild the schema, load the data (timed), bill and pay January to November, then run the two benchmarks below |
| `src/bench_indexes.py` | Copy the readings into an unindexed table; time Q1, Q2, Q4 with no index and with each index; same queries on the partitioned table; insert cost per index type; DELETE vs DROP partition |
| `src/bench_queries.py` | Partition-pruning plans; before/after timing of QO1-QO3 with a same-result check; materialized view refresh cost |
| `src/concurrency.py` | Two connections stepped in a fixed order, under each isolation level; restores December afterwards |
| `src/demo_index.py` | Live index demo (makes and drops its own copy of the table) |
| `src/plots.py` | Charts from a results folder |

Timing method: one warm-up run, then 7 runs (5 for slow "before" queries) under
`EXPLAIN (ANALYZE, TIMING OFF)`; the median server-side execution time is reported.
The synthetic data is seeded (`--seed 157`), so the same command gives the same data.

## Repository layout

```
docker-compose.yml     PostgreSQL 16 server and its settings
requirements.txt       Python packages
sql/01_schema.sql      tables, keys, constraints, foreign-key indexes, partitioned meter_reading
sql/02_functions.sql   ingest_reading, generate_invoice, run_billing, record_payment, partitions
sql/03_views.sql       v_customer_meter, v_invoice_total, v_daily_usage, mv_daily_usage, v_pending_rebill
sql/04_reference_data.sql   service areas, tariffs, half-hour slot maps, the 2025 monthly partitions
sql/queries/           the benchmark queries (index_experiment.sql, query_optimization.sql)
src/                   application (meterctl), generator, benchmarks, concurrency scenarios, charts
tests/                 database tests and tests that need no database
data/sample/           small sample CSV files (README.md explains them)
docs/                  ER diagram, relational schema diagram, architecture, normalization notes
results/               measured results, plans, charts, terminal captures (README.md is the guide)
report/                report.pdf, its HTML source and build script
CONTRIBUTIONS.md       contribution statement
```

## Rebuilding the report and diagrams

* `python3 report/build_report.py [--url https://github.com/<account>/<repo>]` fills
  `report/report_template.html` with numbers read from `results/`, writes
  `report/report.html` and prints `report/report.pdf` with headless Google Chrome (set the
  `CHROME` environment variable if Chrome is not in the default macOS location). Without
  `--url` the repository link stays a placeholder.
* `dot -Tpng -Gdpi=200 docs/architecture.dot -o docs/architecture.png` (same for
  `er_diagram.dot` and `schema_diagram.dot`).

## Team member responsibilities

Solo project. Most of the code, experiments, report and slides were produced with an AI assistant (Claude).

See `CONTRIBUTIONS.md`.

## Future enhancements

* Larger data sets (10M+ readings) and real smart-meter data, to see how the results scale.
* Bill in local time with daylight saving; tariff slots are in UTC here to keep the slot
  math simple.
* Incremental rollups (refresh only the days that changed) instead of a full refresh of
  the materialized view.
* Bill each premise in its own short transaction, so a month that is still receiving
  readings can be billed without the whole run failing and retrying.
* A recovery experiment (point-in-time recovery from the write-ahead log).

## Known limitations

* READ COMMITTED and REPEATABLE READ lose a late reading that arrives while its premise is
  being billed (scenario S2). The application avoids this by running ingest and billing at
  SERIALIZABLE.
* `meterctl bill` bills the whole month in one SERIALIZABLE transaction. If readings for that
  month are ingested at the same time it can hit serialization failures; it makes up to 10
  attempts and, if every attempt fails, says that nothing was billed. Bill a month when its
  ingest is idle.
* A late reading for an invoice that is already paid creates a re-bill request, but paid
  invoices are never rewritten; the view `v_pending_rebill` lists such requests as
  adjustments to make by hand.
* Some cross-table rules are kept by the functions, not by constraints, and `invoice` is in
  3NF but not BCNF on purpose; see `docs/normalization.md`.
* Timings are warm-cache, from one machine, with the database and the client on the same
  laptop.
