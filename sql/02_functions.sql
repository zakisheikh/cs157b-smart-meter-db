-- 02_functions.sql
-- Stored functions and procedures used by the application:
--   slot_of            half-hour slot number (0-47) of a timestamp, used to look up the tariff band
--   create_month_partitions  adds monthly partitions of meter_reading
--   ingest_reading     upsert one reading, flag a re-bill if its period is already billed, raise alerts
--   generate_invoice   build (or rebuild) one premise's invoice for a period
--   run_billing        bill every premise with an active meter for a period
--   record_payment     procedure that records a payment (never more than the open balance)
--                      and marks the invoice paid when settled

CREATE OR REPLACE FUNCTION slot_of(ts timestamptz) RETURNS smallint
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT (extract(hour FROM ts AT TIME ZONE 'UTC') * 2
            + (extract(minute FROM ts AT TIME ZONE 'UTC') >= 30)::int)::smallint
$$;

CREATE OR REPLACE FUNCTION create_month_partitions(p_from date, p_to date) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    m date := date_trunc('month', p_from)::date;
    n integer := 0;
    part text;
BEGIN
    WHILE m < p_to LOOP
        part := format('meter_reading_%s', to_char(m, 'YYYY_MM'));
        IF to_regclass(part) IS NULL THEN
            EXECUTE format(
                'CREATE TABLE %I PARTITION OF meter_reading FOR VALUES FROM (%L) TO (%L)',
                part, m::timestamptz, (m + interval '1 month')::timestamptz);
            n := n + 1;
        END IF;
        m := (m + interval '1 month')::date;
    END LOOP;
    RETURN n;
END $$;

-- Returns 'inserted' or 'updated'. A late or corrected reading for a period that already
-- has an invoice creates a rebill_request so the invoice can be regenerated. If that
-- invoice is already paid, generate_invoice will not rewrite it; the request then stays
-- open as an adjustment for staff (listed by v_pending_rebill in 03_views.sql).
CREATE OR REPLACE FUNCTION ingest_reading(
    p_meter integer, p_read_at timestamptz, p_kwh numeric, p_quality char DEFAULT 'A')
RETURNS text
LANGUAGE plpgsql AS $$
DECLARE
    was_insert boolean;
BEGIN
    -- (RETURNING xmax is not allowed on a partitioned table, so check first; only used for the label)
    was_insert := NOT EXISTS (SELECT 1 FROM meter_reading WHERE meter_id = p_meter AND read_at = p_read_at);

    INSERT INTO meter_reading (meter_id, read_at, kwh, quality)
    VALUES (p_meter, p_read_at, p_kwh, p_quality)
    ON CONFLICT (meter_id, read_at) DO UPDATE
        SET kwh = EXCLUDED.kwh, quality = EXCLUDED.quality, received_at = now();

    -- Re-bill request. If one is already pending for this reading (an earlier late value
    -- that is now corrected), touch it (DO UPDATE) instead of doing nothing. That gives the
    -- row a new version, so a billing transaction that started before this correction
    -- cannot silently delete the request: under REPEATABLE READ or SERIALIZABLE its DELETE
    -- fails with 40001 and billing is retried with the corrected value (scenario S2B).
    INSERT INTO rebill_request AS q (invoice_id, meter_id, read_at)
    SELECT i.invoice_id, p_meter, p_read_at
    FROM meter m
    JOIN invoice i ON i.premise_id = m.premise_id
                  AND p_read_at >= i.period_start AND p_read_at < i.period_end
                  AND i.status <> 'void'
    WHERE m.meter_id = p_meter
    ON CONFLICT (invoice_id, meter_id, read_at) DO UPDATE SET requested_at = now();

    INSERT INTO usage_alert (rule_id, meter_id, read_at, observed_kwh)
    SELECT ar.rule_id, p_meter, p_read_at, p_kwh
    FROM meter m
    JOIN alert_rule ar ON ar.premise_id = m.premise_id AND ar.active
    WHERE m.meter_id = p_meter AND p_kwh > ar.threshold_kwh
    ON CONFLICT DO NOTHING;

    RETURN CASE WHEN was_insert THEN 'inserted' ELSE 'updated' END;
END $$;

-- Creates the invoice for one premise and period, or rebuilds it if it exists and is still
-- unpaid. Energy is split into tariff bands using the half-hour slot of each reading.
-- Returns the invoice id, or NULL if the existing invoice is already paid or void.
CREATE OR REPLACE FUNCTION generate_invoice(
    p_premise integer, p_start date, p_end date, p_run integer)
RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    v_id bigint;
BEGIN
    INSERT INTO invoice AS i (premise_id, run_id, period_start, period_end, standing_charge)
    SELECT p.premise_id, p_run, p_start, p_end, round(t.standing_charge * (p_end - p_start), 2)
    FROM premise p JOIN tariff t USING (tariff_id)
    WHERE p.premise_id = p_premise
    ON CONFLICT (premise_id, period_start, period_end) DO UPDATE
        SET run_id = EXCLUDED.run_id,
            standing_charge = EXCLUDED.standing_charge,
            issued_at = clock_timestamp()
        WHERE i.status = 'issued'
    RETURNING invoice_id INTO v_id;

    IF v_id IS NULL THEN
        RETURN NULL;
    END IF;

    DELETE FROM invoice_line WHERE invoice_id = v_id;

    INSERT INTO invoice_line (invoice_id, band, kwh, rate)
    SELECT v_id, b.band, sum(r.kwh), b.rate_per_kwh
    FROM premise p
    JOIN meter m         ON m.premise_id = p.premise_id
    JOIN meter_reading r ON r.meter_id = m.meter_id
                        AND r.read_at >= p_start::timestamptz
                        AND r.read_at <  p_end::timestamptz
    JOIN tariff_slot s   ON s.tariff_id = p.tariff_id AND s.slot = slot_of(r.read_at)
    JOIN tariff_band b   ON b.tariff_id = s.tariff_id AND b.band = s.band
    WHERE p.premise_id = p_premise
    GROUP BY b.band, b.rate_per_kwh;

    -- Readings that were waiting for a re-bill are now included.
    DELETE FROM rebill_request WHERE invoice_id = v_id;
    RETURN v_id;
END $$;

-- Bills every premise that has an active meter. The run takes a transaction-level advisory
-- lock on the period, so a second run for the same period started at the same time returns
-- at once with status 'skipped' instead of racing the first one.
CREATE OR REPLACE FUNCTION run_billing(p_start date, p_end date)
RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    v_run integer;
    v_count integer := 0;
    v_premise integer;
BEGIN
    INSERT INTO billing_run (period_start, period_end) VALUES (p_start, p_end)
    RETURNING run_id INTO v_run;

    IF NOT pg_try_advisory_xact_lock(hashtext('billing'), hashtext(p_start::text || p_end::text)) THEN
        UPDATE billing_run SET status = 'skipped', finished_at = clock_timestamp(), invoices = 0
        WHERE run_id = v_run;
        RETURN v_run;
    END IF;

    FOR v_premise IN
        SELECT p.premise_id FROM premise p
        WHERE EXISTS (SELECT 1 FROM meter m WHERE m.premise_id = p.premise_id AND m.status = 'active')
        ORDER BY p.premise_id
    LOOP
        IF generate_invoice(v_premise, p_start, p_end, v_run) IS NOT NULL THEN
            v_count := v_count + 1;
        END IF;
    END LOOP;

    UPDATE billing_run SET status = 'done', finished_at = clock_timestamp(), invoices = v_count
    WHERE run_id = v_run;
    RETURN v_run;
END $$;

-- Records a payment. It locks the invoice row first (FOR UPDATE), so two payments for the
-- same invoice cannot both read the old balance (the lost update of scenario S6). A payment
-- larger than the open balance is refused. The invoice row is written on every payment, so
-- under REPEATABLE READ or SERIALIZABLE a second concurrent payment fails with 40001 and is
-- retried; under READ COMMITTED it waits for the lock and then reads the new balance.
CREATE OR REPLACE PROCEDURE record_payment(p_invoice bigint, p_amount numeric, p_method text)
LANGUAGE plpgsql AS $$
DECLARE
    v_status text;
    v_balance numeric;
BEGIN
    SELECT status INTO v_status FROM invoice WHERE invoice_id = p_invoice FOR UPDATE;
    IF v_status IS NULL THEN
        RAISE EXCEPTION 'invoice % does not exist', p_invoice;
    ELSIF v_status <> 'issued' THEN
        RAISE EXCEPTION 'invoice % is %, not open for payment', p_invoice, v_status;
    END IF;

    SELECT balance INTO v_balance FROM v_invoice_total WHERE invoice_id = p_invoice;
    IF p_amount > v_balance THEN
        RAISE EXCEPTION 'payment % is more than the open balance % of invoice %', p_amount, v_balance, p_invoice;
    END IF;

    INSERT INTO payment (invoice_id, amount, method) VALUES (p_invoice, p_amount, p_method);

    UPDATE invoice SET status = CASE WHEN v_balance - p_amount <= 0 THEN 'paid' ELSE status END
    WHERE invoice_id = p_invoice;
END $$;
