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

## Software requirements

* Docker Desktop with Docker Compose. The database is the image `postgres:16.6-alpine`.
* Python 3.12 or newer, with the packages in `requirements.txt` (psycopg 3, numpy,
  matplotlib, pytest). Tested with Python 3.14.
* Tested on macOS (Apple silicon). Linux should work; on Windows use WSL2.
* About 1.5 GB of free disk (the 3.5M-reading scaling step is the largest).

## Installation and database setup

```bash
git clone https://github.com/zakisheikh/cs157b-smart-meter-db && cd cs157b-smart-meter-db
docker compose up -d --wait               # PostgreSQL 16 on localhost:5433, user/password meter/meter
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q             # 24 tests; 19 need the database and run in a throwaway schema
```

Every script connects with `METERDB_DSN` (default `postgresql://meter:meter@localhost:5433/meterdb`).
SQL prompt: `docker exec -it meterdb psql -U meter -d meterdb`. Stop the server with
`docker compose down` (add `-v` to delete the data too).

## How to execute the project

**`meterctl init`, `src.run_experiments` and `src.scaling` erase the database.** After any of
them, run `init`, `generate` and `seed-billing` again to get the application data back.

```bash
# The application (meterctl --help lists the commands)
.venv/bin/python -m src.meterctl init                     # tables, functions, views, reference data
.venv/bin/python -m src.meterctl generate --meters 60     # 60 homes x 365 days; holds back 1,703 late June readings
.venv/bin/python -m src.meterctl seed-billing             # billing runs 1-5 (January-May), pays about 85% of invoices
.venv/bin/python -m src.meterctl bill --month 2025-06     # billing run 6: 60 invoices, 18,590.8 kWh, $7,070.74
.venv/bin/python -m src.meterctl ingest data/generated/late_readings_2025-06.csv   # each late reading leaves a re-bill request
.venv/bin/python -m src.meterctl bill --month 2025-06     # billing run 7, the re-bill: 18,974.9 kWh, $7,197.08
.venv/bin/python -m src.meterctl usage --customer 2 --month 2025-06   # daily usage + invoice
.venv/bin/python -m src.meterctl pay --invoice 307 --amount 20        # the invoice id shown at the end of usage
.venv/bin/python -m src.meterctl stats                    # row counts and sizes

# Concurrency scenarios S2, S4, S6 (on the application data above; 40P01 = deadlock,
# 40001 = serialization failure, which the application retries)
.venv/bin/python -m src.concurrency --out check_concurrency  # writes results/check_concurrency/; compare with results/concurrency/
.venv/bin/python -m src.concurrency --only S4                # one scenario: the deadlock

# The three live demos (on the application data, after init, generate and seed-billing)
# 1: the two bill commands, ingest and usage above
.venv/bin/python -m src.demo_index                 # 2: one query before and after CREATE INDEX
.venv/bin/python -m src.concurrency --only S2      # 3: the late reading lost under READ COMMITTED

# Data checks (changes nothing) and statistical tests on query timings (on the application data)
.venv/bin/python -m src.data_checks
.venv/bin/python -m src.stats_tests

# Experiments (each takes several minutes)
# Scalability, Q1 at 20, 60 and 200 meters: ERASES the database (empty at the end)
.venv/bin/python -m src.scaling --out /tmp/q1_scaling_check.csv   # without --out it replaces results/scaling/q1_scaling.csv
# Indexing and partitioning: ERASES the database, loads all 1,044,506 readings, writes results/check_1m/
.venv/bin/python -m src.run_experiments --label check_1m          # compare with results/experiments_1m/
.venv/bin/python -m src.plots --label check_1m --scaling /tmp/q1_scaling_check.csv --out /tmp/charts_check   # without --out it replaces results/charts/
```

The report is `report/report.pdf`. The measured results, query plans, charts and terminal
captures are in `results/`, and `results/README.md` lists the command that produced each file.
The ER diagram, relational schema and normalization notes are in `docs/`.

Further write-ups: [data preparation](docs/data_preparation.md), [statistical analysis](docs/statistics.md),
[bias, ethics and limitations](docs/ethics.md).

## Team member responsibilities

Solo project. One student is responsible for all parts: database design (ER diagram, schema, normalization), SQL (tables, constraints, views, functions), the data generator, the indexing and partitioning experiments, the concurrency scenarios, benchmarking, the report and the presentation.

## Future enhancements

* Larger data sets (10M+ readings) and real smart-meter data.
* A throughput test with many concurrent ingest sessions.
* Bill each premise in its own short transaction, so a month that is still receiving
  readings can be billed without the whole run retrying.
* Bill in local time with daylight saving; tariff slots are in UTC here to keep the slot
  math simple.
* Automatic adjustments for late readings on invoices that are already paid.
