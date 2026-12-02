# Smart-meter utility database: half-hourly readings, billing, indexing, partitioning and concurrency

CS 157B (Advanced Database Systems) final project. Repository: <https://github.com/zakisheikh/cs157b-smart-meter-db>

## Project objective

A PostgreSQL database for a small electricity utility, plus measured experiments on the
database techniques it depends on.

Customers own premises. Each premise has a smart meter that reports the energy used (kWh)
every half hour, 48 readings a day. Time-of-use tariffs price each half hour. A monthly
billing run turns a month of readings into invoices, and payments settle them. Some
readings arrive late, after their month was billed; those must trigger a re-bill.

**Primary track: Indexing; supporting: partitioning with partition pruning (query
optimization and execution plans) and concurrency control.** What is measured, on a table
of about 1M half-hourly readings:

1. **Indexing**: three queries (Q1 one meter for one month, Q2 all meters for one day, Q3 all
   meters for one half hour) with no index, a B+tree on `(meter_id, read_at)`, a B+tree on
   `read_at`, a covering B+tree `(meter_id, read_at) INCLUDE (kwh)` and a hash index on
   `read_at`: median time, `EXPLAIN (ANALYZE, BUFFERS)` plans, index size and insert cost.
   **Scalability**: Q1 at three data sizes (about 0.35M, 1M and 3.5M readings).
2. **Partitioning** (one partition per month): partition pruning in the plans (one month
   vs. all partitions), query QO1 (a `date_trunc` filter that prevents pruning vs. a plain
   range), and removing a month with `DROP` of a partition vs. `DELETE` (time and WAL).
3. **Concurrency control** under READ COMMITTED, REPEATABLE READ and SERIALIZABLE: a late
   reading lost during billing (S2), a deadlock between two correction batches and the
   sorted-order fix (S4), and a lost update on payments, naive vs. `record_payment` with
   `FOR UPDATE` (S6).

The report is `report/report.pdf`; the measured results are in `results/`.

## Software requirements

* Docker Desktop with Docker Compose. The database is the image `postgres:16.6-alpine`.
* Python 3.12 or newer, with the packages in `requirements.txt` (psycopg 3, numpy,
  matplotlib, pytest). Tested with Python 3.14.
* Tested on macOS (Apple silicon). Linux should work; on Windows use WSL2.
* About 1.5 GB of free disk (the 3.5M-reading scaling step is the largest).
* Optional: Google Chrome (to rebuild `report/report.pdf`) and Graphviz `dot` (to redraw
  `docs/*.png`).

## Installation and database setup

```bash
git clone https://github.com/zakisheikh/cs157b-smart-meter-db && cd cs157b-smart-meter-db
docker compose up -d --wait               # PostgreSQL 16 on localhost:5433, user/password meter/meter (first run downloads the image)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q             # 25 tests
```

Five tests need no database. The other 20 test the schema, the SQL functions and the
partitioning against the running server; they build everything in a throwaway schema that is
rolled back, and they are skipped if the server is not reachable.

* Connection: every script uses `METERDB_DSN`; the default is
  `postgresql://meter:meter@localhost:5433/meterdb`.
* SQL prompt: `docker exec -it meterdb psql -U meter -d meterdb`.
* Stop: `docker compose down` (keeps the data) or `docker compose down -v` (deletes it).

## How to run the application

**`init` erases the database** (it drops and recreates the schema). So do `src.run_experiments`
and `src.scaling` below. After any of them, run `init`, `generate` and `seed-billing` again to get
the application data back. `meterctl --help` lists the commands.

```bash
.venv/bin/python -m src.meterctl init                     # ERASES everything; tables, functions, views, reference data
.venv/bin/python -m src.meterctl generate --meters 60     # 60 homes x 365 days of half-hourly readings
.venv/bin/python -m src.meterctl seed-billing             # bill January-May, pay about 85% of invoices
.venv/bin/python -m src.meterctl bill --month 2025-06     # billing run for June
.venv/bin/python -m src.meterctl ingest data/generated/late_readings_2025-06.csv   # late June readings
.venv/bin/python -m src.meterctl bill --month 2025-06     # the re-bill picks them up
.venv/bin/python -m src.meterctl usage --customer 2 --month 2025-06   # daily usage + invoice
.venv/bin/python -m src.meterctl pay --invoice 307 --amount 20        # use the invoice id shown at the end of the usage output
.venv/bin/python -m src.meterctl stats                    # row counts and sizes
```

`generate` holds back 1,703 June readings that "arrive late" and writes them to
`data/generated/late_readings_2025-06.csv`. Expected output is in
`results/terminal/meterctl_usage.txt` (first bill: 60 invoices, 18,590.8 kWh, $7,070.74;
after the late readings: 18,974.9 kWh, $7,197.08). To repeat it, run `init`, `generate` and
`seed-billing` again (`generate` refuses to run on a database that already has data).

`ingest` runs each reading as its own SERIALIZABLE transaction and `bill` runs the whole
month as one SERIALIZABLE transaction; on a serialization failure or deadlock each is rolled
back and run again, up to 10 attempts in all (`in_transaction` in `src/db.py`). Scenarios S2 and
S4 show why. `pay` refuses a payment larger than the open balance or not above 0 (and exits
with status 1). A bad `--month`, a missing CSV file, an unknown customer or a stopped database
give a one-line message and a non-zero exit status.

### What the output means

* `billing run 6`: every `bill` (and each month of `seed-billing`, runs 1 to 5) is one billing
  run with its own number. Running `bill` again for the same month is the re-bill: it rebuilds
  the month's unpaid invoices with any late readings, so it shows up as a new run (7).
* `rebill requests +1703`: each late reading for a month that already has an invoice leaves a
  re-bill request ("this invoice is missing a reading"). The next `bill` for that month includes
  the reading and deletes the request, which is why `stats` then shows `rebill_request 0 rows`.
* `usage alerts +2`: a reading above a home's alert threshold (table `alert_rule`) is recorded
  in `usage_alert`.
* `(1 missing, 0 est.)` in `usage`: that day has 47 of its 48 half-hour readings (the generator
  leaves a few gaps on purpose, so this stays after the late readings arrive), and none is marked
  estimated (`quality = 'E'`).
* `invoice 307 ... [issued]`: invoice ids are given out in the order invoices are created, so
  they depend on the steps you ran; an invoice is `issued` until it is fully paid, then `paid`.
* `Buffers: shared hit=657 read=9` in `src.demo_index`: pages of 8 KB found in memory (hit) and
  read from disk (read). The time printed inside a plan is one run with per-step timing switched
  on, which adds overhead; the last line, a median of 5 runs without it, is the number to compare.
* `1,042,803` vs `1,044,506` readings: `generate` holds back the 1,703 late June readings, so the
  application database starts 1,703 short of the full year that the experiments load.

## How to run the experiments

`src.scaling` and `src.run_experiments` **erase the database** (they rebuild it), and each takes
several minutes on a laptop (not timed exactly; the 200-meter scaling step is the longest and needs
the free disk space above). The concurrency scenarios and the two demos take a few seconds each.

```bash
# Scalability: Q1 at 20, 60 and 200 meters (rebuilds the database for each size, empties it at the end).
# --out writes to a new file; without it the saved results/scaling/q1_scaling.csv is replaced.
.venv/bin/python -m src.scaling --out /tmp/q1_scaling_check.csv   # compare with results/scaling/q1_scaling.csv

# Indexing and partitioning (rebuilds the database with all 1,044,506 readings; writes results/check_1m/)
.venv/bin/python -m src.run_experiments --label check_1m     # compare with results/experiments_1m/
.venv/bin/python -m src.plots --label check_1m --scaling /tmp/q1_scaling_check.csv --out /tmp/charts_check   # without --out it replaces results/charts/

# Concurrency scenarios S2, S4 and S6 (on the application database)
.venv/bin/python -m src.meterctl init
.venv/bin/python -m src.meterctl generate --meters 60
.venv/bin/python -m src.meterctl seed-billing
.venv/bin/python -m src.concurrency --out check_concurrency  # writes results/check_concurrency/; compare with results/concurrency/
.venv/bin/python -m src.concurrency --only S4                # one scenario: the deadlock

# Live demos
.venv/bin/python -m src.demo_index                 # one query before and after CREATE INDEX
.venv/bin/python -m src.concurrency --only S2      # the late reading lost under READ COMMITTED
```

Reading the concurrency output: `40P01` means PostgreSQL found a deadlock and rolled one
transaction back; `40001` is a serialization failure, which means "run the transaction again"
(the application does that automatically). In S4 with the sorted order, `T2 aborted 40001` under
REPEATABLE READ and SERIALIZABLE is the expected outcome, not a failed fix: there is no deadlock
(no `40P01`), and the application would simply retry T2. Which transaction the deadlock detector
picks in the opposite order (T1 or T2) can change from run to run. S2 is the lost late reading,
S4 the deadlock, S6 the lost update on payments.

| Script | What it does |
|---|---|
| `src/run_experiments.py` | Rebuild the schema, load the data (timed), then run the two experiments below |
| `src/bench_indexes.py` | Copy the readings into an unindexed table; time Q1, Q2 and Q3 with no index and with each index (one at a time); insert cost per index |
| `src/bench_partitions.py` | Pruning plans (one month vs. all), QO1 before/after with a same-answer check, DELETE vs. DROP partition |
| `src/scaling.py` | Q1 with no index, B+tree and covering B+tree at several data sizes |
| `src/concurrency.py` | Two connections stepped in a fixed order under each isolation level; restores December afterwards |
| `src/demo_index.py` | Live index demo (makes and drops its own copy of the table) |
| `src/plots.py` | Charts from a results folder and a scaling CSV (default `results/scaling/q1_scaling.csv`) |

Timing method: one warm-up run, then the median of 7 runs under
`EXPLAIN (ANALYZE, TIMING OFF)` (server-side execution time). Only medians are kept; repeated
runs of the same case differ by a few percent up to about a third (report Section 5). The server
settings in `docker-compose.yml` (commented there) are the same for every variant. The data is seeded (seed 157
in `src/generator.py`), so the same command gives the same data. `results/README.md` lists
which command produced each file.

## Repository layout

```
docker-compose.yml     PostgreSQL 16 server and its settings
requirements.txt       Python packages
sql/01_schema.sql      tables, keys, constraints, foreign-key indexes, partitioned meter_reading
sql/02_functions.sql   slot_of, create_month_partitions, ingest_reading, generate_invoice, run_billing, record_payment
sql/03_views.sql       v_customer_meter, v_invoice_total, v_pending_rebill
sql/04_reference_data.sql   service areas, tariffs, half-hour slot maps, the 2025 monthly partitions
sql/queries/           the experiment queries (index_experiment.sql, partition_experiment.sql)
src/                   application (meterctl), data generator, experiments, concurrency scenarios, charts
tests/                 database tests and tests that need no database
data/sample/           small sample CSV files (README.md explains them)
docs/                  ER diagram, relational schema diagram, architecture, normalization notes
results/               measured results, plans, charts, terminal captures
report/                report.pdf, its HTML template and build script
CONTRIBUTIONS.md       contribution statement
```

## Rebuilding the report and diagrams

* `python3 report/build_report.py --url https://github.com/zakisheikh/cs157b-smart-meter-db` fills
  `report/report_template.html` with numbers read from `results/`, writes
  `report/report.html` and prints `report/report.pdf` with headless Google Chrome (set
  `CHROME` if Chrome is not in the default macOS location).
* `dot -Tpng -Gdpi=200 docs/architecture.dot -o docs/architecture.png` (same for
  `er_diagram.dot` and `schema_diagram.dot`).

## Team member responsibilities

Solo project. One student is responsible for all parts: database design (ER diagram, schema, normalization), SQL (tables, constraints, views, functions), the data generator, the indexing and partitioning experiments, the concurrency scenarios, benchmarking, the report and the presentation.

See `CONTRIBUTIONS.md`.

## Future enhancements

* Larger data sets (10M+ readings) and real smart-meter data.
* A throughput test with many concurrent ingest sessions.
* Bill each premise in its own short transaction, so a month that is still receiving
  readings can be billed without the whole run retrying.
* Bill in local time with daylight saving; tariff slots are in UTC here to keep the slot
  math simple.
* Automatic adjustments for late readings on invoices that are already paid.

## Known limitations

* READ COMMITTED and REPEATABLE READ lose a late reading that arrives while its premise is
  being billed (scenario S2). The application avoids this by running ingest and billing at
  SERIALIZABLE.
* `meterctl bill` bills the whole month in one SERIALIZABLE transaction; if readings for that
  month are ingested at the same time it may need several attempts. Bill a month when its
  ingest is idle.
* A late reading for an invoice that is already paid creates a re-bill request, but paid
  invoices are never rewritten; the view `v_pending_rebill` lists such requests.
* Some cross-table rules are kept by the functions, not by constraints, and `invoice` is in
  3NF but not BCNF on purpose; see `docs/normalization.md`.
* All timings come from one laptop with warm caches and synthetic data; only Q1 was measured
  at several sizes, and there is no throughput benchmark.
