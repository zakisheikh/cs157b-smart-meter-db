# Data preparation

## Where the data comes from
The data is synthetic. `src/generator.py` (random seed 157) creates 60 meters and a year of half-hourly
readings with morning and evening peaks, higher winter use, summer air conditioning, overnight electric-car
charging and midday solar. Customer names are invented and email addresses use `example.com`.
Readings are streamed straight into PostgreSQL with `COPY`, in the order they would arrive.

The generator also builds in the problems real meter data has: gaps and short outages, readings the meter
estimated, a few very large values, and readings that arrive days late.

## Checks on the loaded data
Command: `python -m src.data_checks` (changes nothing). Full output: `results/data_quality/data_quality.txt`.
Run on the application database after `init`, `generate --meters 60` and `seed-billing`.

| Check | Result |
|---|---|
| Half hours expected (60 meters, 365 days) | 1,051,200 |
| Readings stored | 1,042,803 |
| Held back as late, not yet ingested | 1,703 |
| Missing (gaps and outages) | 6,694 (0.64%) |
| Duplicate meter and time pairs | 0 |
| Missing, out-of-range or misaligned values | 0 |
| Flagged as estimated | 5,121 (0.49%) |
| Readings above 8 kWh in one half hour | 5 (largest 21.718; median 0.170) |
| Arrived a day or more late | 19,254 (1.85%) |

## How bad, repeated and late rows are handled
| Case | What happens |
|---|---|
| Negative energy, 100 kWh or more, time not on a half hour, unknown quality code | Refused by a `CHECK` constraint |
| Meter that does not exist | Refused by a foreign key |
| Second row for the same meter and time | Refused by the primary key |
| The same reading sent again, or a correction | `ingest_reading` updates the existing row, so there is never a second copy |
| Late or corrected reading in a billed month | A re-bill request is created; sending it again does not add a second request |
| Missing half hour | Left as a gap; no value is made up |
| Unusually large value within the allowed range | Kept and billed; the project does not delete or alter it |
