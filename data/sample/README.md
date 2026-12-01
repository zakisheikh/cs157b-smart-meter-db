# Sample data

Small example files in the reading CSV format that `meterctl ingest` reads
(`serial_no,read_at,kwh,quality`; the one-day file also has a `tariff_code` column, which
`ingest` ignores). All readings are on half-hour boundaries. The full data set is not
stored here: `meterctl generate` creates it from a fixed seed in a few seconds.

| File | Rows | What it is |
|---|---|---|
| `synthetic_readings_2025-01-01.csv` | 2,851 | One day (2025-01-01) of half-hourly readings for the 60 synthetic meters of the demo database, produced by `src/generator.py` (seed 157). Missing half hours are simply absent. |
| `late_readings_sample.csv` | 59 | The first 59 of the 1,703 June 2025 readings that the generator holds back when it loads the demo database (`data/generated/late_readings_2025-06.csv`). |

Both files are generated, so they carry no third-party rights.
