-- 03_views.sql
-- Views the application and reports read from.
--   v_customer_meter  who owns which meter, where, and on which tariff
--   v_invoice_total   invoice money totals derived from invoice lines and payments
--   v_daily_usage     daily kWh per meter computed from raw readings (always current)
--   mv_daily_usage    the same rollup stored as a materialized view (fast, refreshed after loads)
--   v_pending_rebill  open rebill requests and what has to happen to each one

CREATE VIEW v_customer_meter AS
SELECT c.customer_id, c.full_name, p.premise_id, p.address_line, sa.city, sa.region,
       t.code AS tariff_code, p.has_solar, m.meter_id, m.serial_no
FROM customer c
JOIN premise p       ON p.customer_id = c.customer_id
JOIN service_area sa ON sa.postcode = p.postcode
JOIN tariff t        ON t.tariff_id = p.tariff_id
JOIN meter m         ON m.premise_id = p.premise_id AND m.status = 'active';

CREATE VIEW v_invoice_total AS
WITH lines AS (
    SELECT invoice_id, sum(kwh) AS total_kwh, round(sum(kwh * rate), 2) AS energy_amount
    FROM invoice_line GROUP BY invoice_id
), paid AS (
    SELECT invoice_id, sum(amount) AS paid_amount FROM payment GROUP BY invoice_id
)
SELECT i.invoice_id, i.premise_id, p.customer_id, i.period_start, i.period_end, i.status,
       coalesce(l.total_kwh, 0)                          AS total_kwh,
       coalesce(l.energy_amount, 0)                      AS energy_amount,
       i.standing_charge,
       coalesce(l.energy_amount, 0) + i.standing_charge  AS total_amount,
       coalesce(pd.paid_amount, 0)                       AS paid_amount,
       coalesce(l.energy_amount, 0) + i.standing_charge - coalesce(pd.paid_amount, 0) AS balance
FROM invoice i
JOIN premise p     ON p.premise_id = i.premise_id
LEFT JOIN lines l  ON l.invoice_id = i.invoice_id
LEFT JOIN paid pd  ON pd.invoice_id = i.invoice_id;

CREATE VIEW v_daily_usage AS
SELECT meter_id, (read_at AT TIME ZONE 'UTC')::date AS day,
       sum(kwh) AS kwh, count(*) AS readings, count(*) FILTER (WHERE quality = 'E') AS estimated
FROM meter_reading
GROUP BY meter_id, (read_at AT TIME ZONE 'UTC')::date;

CREATE MATERIALIZED VIEW mv_daily_usage AS
SELECT * FROM v_daily_usage
WITH NO DATA;

-- The unique index allows REFRESH MATERIALIZED VIEW CONCURRENTLY.
CREATE UNIQUE INDEX mv_daily_usage_pk ON mv_daily_usage (meter_id, day);
CREATE INDEX mv_daily_usage_day_idx ON mv_daily_usage (day);

-- A rebill request on an 'issued' invoice is cleared by the next billing run, which rebuilds
-- the invoice. One on a 'paid' invoice is not: paid invoices are never rewritten, so the
-- late reading has to be settled by an adjustment (credit or extra charge) on a later bill.
-- This view keeps those visible instead of leaving them as silent rows.
CREATE VIEW v_pending_rebill AS
SELECT q.request_id, q.invoice_id, i.premise_id, q.meter_id, q.read_at, q.requested_at,
       i.status AS invoice_status,
       CASE WHEN i.status = 'issued' THEN 'rebill: cleared by the next billing run'
            ELSE 'adjustment: invoice is already ' || i.status END AS action
FROM rebill_request q
JOIN invoice i ON i.invoice_id = q.invoice_id;
