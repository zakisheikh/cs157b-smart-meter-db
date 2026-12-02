-- partition_experiment.sql: queries run by src/bench_partitions.py on the partitioned
-- meter_reading table. Placeholders: {meter}, {m0}/{m1} (one month).

-- name: prune_one_month
-- A plain range on the partition key: the planner reads only that month's partition.
SELECT count(*), sum(kwh) FROM meter_reading
WHERE read_at >= '{m0}' AND read_at < '{m1}';

-- name: prune_none
-- No filter on read_at: every partition is scanned.
SELECT count(*), sum(kwh) FROM meter_reading;

-- name: qo1_before
-- A function around the partition key: no pruning, and the read_at part of the primary
-- key cannot be used as a range, so every partition's entries for the meter are read.
SELECT sum(kwh) FROM meter_reading
WHERE meter_id = {meter} AND date_trunc('month', read_at) = '{m0}';

-- name: qo1_after
-- The same condition as a plain range: one partition, one index range.
SELECT sum(kwh) FROM meter_reading
WHERE meter_id = {meter} AND read_at >= '{m0}' AND read_at < '{m1}';
