-- index_experiment.sql
-- Queries timed by src/bench_indexes.py. The harness fills in the placeholders:
--   {table}  the table to query (lab.reading_flat, the unindexed copy)
--   {meter}  one meter id;  {m0}/{m1} one month;  {d0}/{d1} one day;  {t0} one half hour
-- To run one by hand in psql, replace them, e.g. {table} = lab.reading_flat, {meter} = 1,
-- {m0} = '2025-03-01', {m1} = '2025-04-01', {d0} = '2025-03-12', {d1} = '2025-03-13',
-- {t0} = '2025-03-12 18:00'.

-- name: q1_meter_month
-- Customer usage page: one meter's readings for one month (about 1,480 of 1M rows).
SELECT read_at, kwh FROM {table}
WHERE meter_id = {meter} AND read_at >= '{m0}' AND read_at < '{m1}'
ORDER BY read_at;

-- name: q2_day_load
-- Network load report: total demand per half hour across all meters for one day.
SELECT read_at, sum(kwh) AS total_kwh FROM {table}
WHERE read_at >= '{d0}' AND read_at < '{d1}'
GROUP BY read_at ORDER BY read_at;

-- name: q3_half_hour
-- Network snapshot: every meter's reading for one half hour (about 60 rows; 59 in the
-- seeded data, because one meter's reading for that half hour is missing). An equality on
-- read_at, so a hash index can answer it as well as a B+tree (Q1 and Q2 are ranges, which a
-- hash index cannot answer).
SELECT meter_id, kwh FROM {table}
WHERE read_at = '{t0}';
