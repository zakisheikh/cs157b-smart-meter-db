-- query_optimization.sql
-- Slow queries and their faster versions, timed by src/bench_queries.py on the application
-- tables (partitioned meter_reading with its primary key). Each pair has a *_before and an
-- *_after version that return the same answer (the harness checks this).
--   qo1, qo2: query rewrites.   qo3: the same report read from the materialized view.

-- name: qo1_before
-- Function on the partition key: no partition pruning and the read_at part of the
-- primary key cannot be used as a range, so every partition's index entries for the
-- meter are read and filtered.
SELECT sum(kwh) FROM meter_reading
WHERE meter_id = {meter} AND date_trunc('month', read_at) = '{m0}';

-- name: qo1_after
-- Plain range on read_at: the planner prunes to one partition and uses an index range.
SELECT sum(kwh) FROM meter_reading
WHERE meter_id = {meter} AND read_at >= '{m0}' AND read_at < '{m1}';

-- name: qo2_before
-- Latest reading of every meter, written as "group to find max, then join back".
-- Reads the whole table.
SELECT r.meter_id, r.read_at, r.kwh
FROM meter_reading r
JOIN (SELECT meter_id, max(read_at) AS last_at FROM meter_reading GROUP BY meter_id) l
  ON l.meter_id = r.meter_id AND l.last_at = r.read_at;

-- name: qo2_after
-- Same answer with a LATERAL top-1 per meter: one short backward index scan per meter.
SELECT m.meter_id, r.read_at, r.kwh
FROM meter m
CROSS JOIN LATERAL (
    SELECT read_at, kwh FROM meter_reading x
    WHERE x.meter_id = m.meter_id ORDER BY read_at DESC LIMIT 1) r;

-- name: qo3_before
-- Monthly kWh by region for the year, aggregated from raw readings.
SELECT sa.region, date_trunc('month', r.read_at AT TIME ZONE 'UTC') AS month, sum(r.kwh) AS kwh
FROM meter_reading r
JOIN meter m ON m.meter_id = r.meter_id
JOIN premise p ON p.premise_id = m.premise_id
JOIN service_area sa ON sa.postcode = p.postcode
GROUP BY sa.region, month ORDER BY sa.region, month;

-- name: qo3_after
-- Same report from the daily rollup materialized view (one row per meter per day).
SELECT sa.region, date_trunc('month', d.day::timestamp) AS month, sum(d.kwh) AS kwh
FROM mv_daily_usage d
JOIN meter m ON m.meter_id = d.meter_id
JOIN premise p ON p.premise_id = m.premise_id
JOIN service_area sa ON sa.postcode = p.postcode
GROUP BY sa.region, month ORDER BY sa.region, month;
