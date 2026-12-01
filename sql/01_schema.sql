-- 01_schema.sql
-- Tables and constraints for the smart-meter utility database.
-- The readings table is range-partitioned by month on read_at.
-- All timestamps are stored as timestamptz and the database runs in UTC.

SET client_min_messages = warning;

CREATE SCHEMA IF NOT EXISTS lab;   -- scratch area used only by experiments

-- Postcode -> city/region lives in its own table so premise stays in 3NF.
CREATE TABLE service_area (
    postcode    text PRIMARY KEY CHECK (postcode ~ '^[0-9]{5}$'),
    city        text NOT NULL,
    region      text NOT NULL
);

CREATE TABLE customer (
    customer_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    full_name   text NOT NULL,
    email       text NOT NULL UNIQUE CHECK (position('@' in email) > 1),
    phone       text,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE tariff (
    tariff_id       smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code            text NOT NULL UNIQUE,
    name            text NOT NULL,
    standing_charge numeric(6,4) NOT NULL CHECK (standing_charge >= 0)  -- dollars per day
);

-- Price of each band (off_peak / standard / peak) within a tariff.
CREATE TABLE tariff_band (
    tariff_id    smallint NOT NULL REFERENCES tariff,
    band         text NOT NULL CHECK (band IN ('off_peak', 'standard', 'peak')),
    rate_per_kwh numeric(6,4) NOT NULL CHECK (rate_per_kwh > 0),
    PRIMARY KEY (tariff_id, band)
);

-- Which band each of the 48 half-hour slots of a day belongs to (slot 0 = 00:00-00:30 UTC).
CREATE TABLE tariff_slot (
    tariff_id smallint NOT NULL,
    slot      smallint NOT NULL CHECK (slot BETWEEN 0 AND 47),
    band      text NOT NULL,
    PRIMARY KEY (tariff_id, slot),
    FOREIGN KEY (tariff_id, band) REFERENCES tariff_band (tariff_id, band)
);
CREATE INDEX tariff_slot_band_idx ON tariff_slot (tariff_id, band);   -- FK index (see note at the end)

CREATE TABLE premise (
    premise_id   integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id  integer NOT NULL REFERENCES customer,
    address_line text NOT NULL,
    postcode     text NOT NULL REFERENCES service_area,
    tariff_id    smallint NOT NULL REFERENCES tariff,
    has_solar    boolean NOT NULL DEFAULT false
);
CREATE INDEX premise_customer_idx ON premise (customer_id);
CREATE INDEX premise_postcode_idx ON premise (postcode);     -- FK index (see note at the end)
CREATE INDEX premise_tariff_idx ON premise (tariff_id);      -- FK index

CREATE TABLE meter (
    meter_id     integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    premise_id   integer NOT NULL REFERENCES premise,
    serial_no    text NOT NULL UNIQUE,
    installed_on date NOT NULL,
    status       text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'removed'))
);
-- A premise can have old removed meters but only one active meter at a time.
CREATE UNIQUE INDEX meter_one_active_per_premise ON meter (premise_id) WHERE status = 'active';
-- The partial index above only covers active meters, so it cannot serve the foreign-key
-- check or a join on premise_id in general; this one covers every meter.
CREATE INDEX meter_premise_idx ON meter (premise_id);

-- Half-hourly energy imported by a meter. quality: A = actual, E = estimated by the meter head-end.
CREATE TABLE meter_reading (
    meter_id    integer NOT NULL REFERENCES meter,
    read_at     timestamptz NOT NULL,
    kwh         numeric(7,3) NOT NULL CHECK (kwh >= 0 AND kwh < 100),
    quality     char(1) NOT NULL DEFAULT 'A' CHECK (quality IN ('A', 'E')),
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (meter_id, read_at),
    CHECK (extract(epoch FROM read_at) % 1800 = 0)   -- aligned to a half hour
) PARTITION BY RANGE (read_at);

CREATE TABLE meter_reading_default PARTITION OF meter_reading DEFAULT;

CREATE TABLE billing_run (
    run_id       integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    period_start date NOT NULL,
    period_end   date NOT NULL,
    started_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at  timestamptz,
    status       text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'skipped')),
    invoices     integer,
    CHECK (period_end > period_start)
);

-- One invoice per premise per billing period. Money totals are derived in v_invoice_total.
CREATE TABLE invoice (
    invoice_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    premise_id      integer NOT NULL REFERENCES premise,
    run_id          integer NOT NULL REFERENCES billing_run,
    period_start    date NOT NULL,
    period_end      date NOT NULL,
    standing_charge numeric(10,2) NOT NULL CHECK (standing_charge >= 0),
    status          text NOT NULL DEFAULT 'issued' CHECK (status IN ('issued', 'paid', 'void')),
    issued_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (period_end > period_start),
    CONSTRAINT invoice_once_per_period UNIQUE (premise_id, period_start, period_end)
);
CREATE INDEX invoice_run_idx ON invoice (run_id);

-- Energy per tariff band on an invoice. rate is copied from tariff_band at billing
-- time because tariffs can change later and an issued invoice must not.
CREATE TABLE invoice_line (
    invoice_id bigint NOT NULL REFERENCES invoice ON DELETE CASCADE,
    band       text NOT NULL CHECK (band IN ('off_peak', 'standard', 'peak')),
    kwh        numeric(12,3) NOT NULL CHECK (kwh >= 0),
    rate       numeric(6,4) NOT NULL CHECK (rate > 0),
    PRIMARY KEY (invoice_id, band)
);

CREATE TABLE payment (
    payment_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    invoice_id bigint NOT NULL REFERENCES invoice,
    paid_at    timestamptz NOT NULL DEFAULT now(),
    amount     numeric(10,2) NOT NULL CHECK (amount > 0),
    method     text NOT NULL CHECK (method IN ('card', 'bank', 'cash'))
);
CREATE INDEX payment_invoice_idx ON payment (invoice_id);

-- Customer-defined usage alerts: raise an alert when one half-hour exceeds threshold_kwh.
CREATE TABLE alert_rule (
    rule_id       integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    premise_id    integer NOT NULL REFERENCES premise,
    threshold_kwh numeric(7,3) NOT NULL CHECK (threshold_kwh > 0),
    active        boolean NOT NULL DEFAULT true,
    UNIQUE (premise_id)
);

CREATE TABLE usage_alert (
    alert_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rule_id      integer NOT NULL REFERENCES alert_rule,
    meter_id     integer NOT NULL REFERENCES meter,
    read_at      timestamptz NOT NULL,
    observed_kwh numeric(7,3) NOT NULL,
    raised_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (rule_id, meter_id, read_at)
);
CREATE INDEX usage_alert_meter_idx ON usage_alert (meter_id);   -- FK index

-- A reading that arrives (or is corrected) after its period was billed asks for a re-bill.
CREATE TABLE rebill_request (
    request_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    invoice_id   bigint NOT NULL REFERENCES invoice,
    meter_id     integer NOT NULL REFERENCES meter,
    read_at      timestamptz NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (invoice_id, meter_id, read_at)
);
CREATE INDEX rebill_request_meter_idx ON rebill_request (meter_id);   -- FK index

-- Note on foreign-key indexes. PostgreSQL indexes the referenced side of a foreign key (it
-- must be a primary key or unique) but not the referencing column. Without an index there,
-- deleting or re-keying a parent row (a meter, premise, tariff band or postcode) scans the
-- whole child table to check for references, and joins from parent to child cannot use an
-- index. Every referencing column above is now the leading column of some index: either
-- its own (the *_idx indexes marked "FK index") or a primary key / unique constraint that
-- starts with it (meter_reading, invoice, invoice_line, payment, alert_rule, usage_alert
-- rule_id, rebill_request invoice_id, tariff_band).
