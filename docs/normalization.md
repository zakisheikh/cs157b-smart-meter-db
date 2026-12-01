# Functional dependencies and normalization

This file lists the functional dependencies (FDs) of every table and checks each table
against 3NF and BCNF. Result: every table is in BCNF except `invoice`, which
is in 3NF but not BCNF, on purpose (see "The one BCNF exception" below). The ER diagram is `er_diagram.png`
(source `er_diagram.dot`, Chen-style notation in two panels) and the relational schema is `schema_diagram.png`
(source `schema_diagram.dot`). The DDL is in `sql/01_schema.sql`.

## Starting point and the two decompositions

The first draft had a single wide `premise` table and an `invoice` table that stored
its money totals:

```
premise(premise_id, customer_id, address_line, postcode, city, region, tariff_code, ...)
invoice(invoice_id, premise_id, period_start, period_end, total_kwh, energy_amount,
        standing_charge, total_amount, ...)
invoice_line(invoice_id, band, kwh, rate, amount)
```

Problems found:

1. **premise**: `postcode -> city, region` holds, but `postcode` is not a key of premise.
   That is a transitive dependency `premise_id -> postcode -> city`, so the table is not
   in 3NF. Symptom: renaming a city or moving a postcode to another region means
   updating many premise rows, and a postcode with no premises cannot be recorded.
   Fix: decompose into `premise(..., postcode)` and `service_area(postcode, city, region)`.
   The decomposition is lossless because the common attribute `postcode` is the key of
   `service_area`, and it preserves the dependency (`postcode -> city, region` lives
   entirely in `service_area`).
2. **invoice_line.amount**: `{kwh, rate} -> amount` (amount = kwh x rate) with a non-key
   determinant, so `invoice_line` with `amount` is not in 3NF. Same for
   `invoice.total_amount` (`{energy_amount, standing_charge} -> total_amount`). The
   invoice header totals (`total_kwh`, `energy_amount`) are also derivable from the lines
   of another table, which is redundant data that can disagree with the lines. Fix:
   drop all derived money columns and compute them in the view `v_invoice_total`.

The design deliberately keeps `invoice_line.rate` and `invoice.standing_charge`. They look like
copies of `tariff_band.rate_per_kwh` and `tariff.standing_charge`, but they are not
functionally determined by the current tariff: tariffs change over time and an issued
invoice must keep the price it was issued with. They are facts about the invoice.
(`invoice.standing_charge` is a stored total, daily charge x days in the period, so it
is computed once at issue time; see the exception section below.)

## FDs and keys of the final tables

| Table | Key(s) | Non-trivial FDs (a superkey on the left, except the one in bold) |
|---|---|---|
| service_area | postcode | postcode -> city, region |
| customer | customer_id; email | customer_id -> full_name, email, phone, created_at; email -> customer_id |
| tariff | tariff_id; code | tariff_id -> code, name, standing_charge; code -> tariff_id |
| tariff_band | (tariff_id, band) | tariff_id, band -> rate_per_kwh |
| tariff_slot | (tariff_id, slot) | tariff_id, slot -> band |
| premise | premise_id | premise_id -> customer_id, address_line, postcode, tariff_id, has_solar |
| meter | meter_id; serial_no | meter_id -> premise_id, serial_no, installed_on, status; serial_no -> meter_id |
| meter_reading | (meter_id, read_at) | meter_id, read_at -> kwh, quality, received_at |
| billing_run | run_id | run_id -> period_start, period_end, started_at, finished_at, status, invoices |
| invoice | invoice_id; (premise_id, period_start, period_end); (premise_id, run_id) | invoice_id -> premise_id, run_id, period_start, period_end, standing_charge, status, issued_at; premise_id, period_start, period_end -> invoice_id; premise_id, run_id -> invoice_id; **run_id -> period_start, period_end** (not a superkey: see below) |
| invoice_line | (invoice_id, band) | invoice_id, band -> kwh, rate |
| payment | payment_id | payment_id -> invoice_id, paid_at, amount, method |
| alert_rule | rule_id; premise_id | rule_id -> premise_id, threshold_kwh, active; premise_id -> rule_id |
| usage_alert | alert_id; (rule_id, meter_id, read_at) | alert_id -> rule_id, meter_id, read_at, observed_kwh, raised_at |
| rebill_request | request_id; (invoice_id, meter_id, read_at) | request_id -> invoice_id, meter_id, read_at, requested_at |

**BCNF check.** A table is in BCNF when the left side of every non-trivial FD is a
superkey. In every row of the table above, each determinant is a candidate key (the
primary key, a declared alternate key, or, for `invoice`, `(premise_id, run_id)`), so every
table is in BCNF, with one exception: in `invoice` the FD `run_id -> period_start,
period_end` has a left side that is not a key (one billing run covers one period, and many
invoices share a run). So `invoice` violates BCNF.

`invoice` has three candidate keys: `invoice_id`, `(premise_id, period_start, period_end)`
(declared `UNIQUE`), and `(premise_id, run_id)`, because a run covers one period and bills
each premise at most once in it (this one follows from the business rules and is not
declared). It still satisfies 3NF, because the right side of the offending FD,
`period_start` and `period_end`, consists of prime attributes (they belong to the
candidate key `(premise_id, period_start, period_end)`). All other tables are in BCNF and
therefore in 3NF. Dependencies considered and rejected:

* `meter_id -> premise_id` does not make `meter_reading` violate anything, because
  `meter_reading` does not store `premise_id`. Storing `premise_id` or `customer_id` in
  readings or invoices would have created a transitive dependency, so queries join instead.
* `tariff_slot.band` together with `tariff_id` references `tariff_band`, so a slot cannot
  name a band its tariff does not have (composite foreign key).
* `invoice.period_end` is not determined by `period_start` (billing periods are not
  forced to be calendar months), so `(premise_id, period_start, period_end)` is the
  natural key, enforced by `UNIQUE invoice_once_per_period`.

## The one BCNF exception: `invoice`

`invoice` repeats the period of its billing run (`run_id -> period_start, period_end`).
The textbook fix is to drop the two columns from `invoice` and read them through
`billing_run`. The design does not do that, for one reason: **dependency preservation.** The
double-billing defence is `UNIQUE (premise_id, period_start, period_end)` on `invoice`. After the BCNF decomposition the period would live only in
`billing_run`, so the FD `premise_id, period_start, period_end -> invoice_id` would span
two tables and could not be enforced by a constraint on one table. `UNIQUE (premise_id,
run_id)` would not replace it: two different runs for the same period (two billing runs started at
the same time) would then each be allowed an invoice for the same premise. Here BCNF and
dependency preservation cannot both be had, and the constraint is kept.

The redundancy is harmless because the period columns are written once, together with
`run_id`, by `generate_invoice` (never edited afterwards). The schema does not declare a
composite foreign key `(run_id, period_start, period_end)` to `billing_run`; that guard
would be the next step if the table were written by more than one function.

Two other `invoice` columns are also derived data, stored on purpose:

* `standing_charge` is a stored total (`tariff.standing_charge x days in the period`),
  not an input. It is stored because the price must stay the one in force when the invoice
  was issued (a later tariff change must not alter it).
* `status` is derivable from the payments (`issued` until the balance reaches zero, then
  `paid`), apart from `void`, which is an administrative state. It is stored so that
  `generate_invoice` can decide in a single index lookup whether an invoice may still be
  rebuilt, and so that `record_payment` can lock one row. `record_payment` updates it in the
  same transaction as the payment, and the invoice row lock keeps them consistent. The
  procedure writes the invoice row on every payment, so under REPEATABLE READ a second
  concurrent payment gets a serialization failure and retries instead of leaving a settled
  invoice marked `issued` (scenario S6, `results/concurrency/`); it also refuses overpayments.

## Cross-table consistency that the schema does not enforce

Some rules span tables and are kept true by the application functions, not by a declared
constraint. They are listed here as assumptions, not as guarantees of the schema:

* `rebill_request(invoice_id, meter_id, ...)`: the meter should belong to the premise of
  the invoice. `ingest_reading` creates the row from the meter's own premise, but a manual
  insert could mismatch.
* `usage_alert(rule_id, meter_id, ...)`: the meter should belong to the premise of the
  alert rule. `ingest_reading` joins the two on the premise; a manual insert could mismatch.
* A reading may be stored for a meter that is not the premise's active meter
  (`meter_one_active_per_premise` limits active meters, it does not gate ingestion).
* A late reading for an invoice that is already `paid` creates a `rebill_request`, but
  `generate_invoice` never rewrites a paid invoice, so that request stays open. The view
  `v_pending_rebill` lists it with the action "adjustment: invoice is already paid" (and
  `meterctl ingest` reports how many it created), but no credit or debit line is generated
  automatically (a documented limitation, see the report).
* `invoice_line.band` has only a `CHECK (band IN ('off_peak', 'standard', 'peak'))` and no
  foreign key to `tariff_band`, so the schema would accept a line for a band the premise's
  tariff does not have (unlike `tariff_slot`, which has a composite FK). `generate_invoice`
  builds the lines from the premise's own `tariff_slot` rows, so it never writes such a line.
* `invoice.status = 'void'` is allowed by the `CHECK` and respected by `ingest_reading` (no rebill
  request) and `generate_invoice` (not rebuilt), but no
  application function or `meterctl` command ever writes it; it is reserved for a manual
  (staff) correction.
* `run_id -> period_start, period_end` in `invoice` is not enforced (no composite FK to
  `billing_run`; see "The one BCNF exception" above). `generate_invoice` writes both from the
  same call.
* Tariff bands are defined in **UTC hours**: `slot_of` computes the slot with
  `AT TIME ZONE 'UTC'`, so the TOU3/EV peak band 16:00-21:00 UTC is 8 am to 1 pm Pacific
  standard time (9 am to 2 pm in summer). The demo tariffs are therefore illustrative, not a
  real Californian time-of-use schedule; billing in local time is listed as future work.

## Constraints that carry business rules

* `meter_reading`: `kwh >= 0 AND kwh < 100`, quality in (`A`, `E`), `read_at` must be on
  a half-hour boundary, PK `(meter_id, read_at)` so a meter cannot report the same slot
  twice (late corrections become updates through `ingest_reading`).
* `meter_one_active_per_premise`: a partial unique index, `UNIQUE (premise_id) WHERE
  status = 'active'`, so a premise can keep its history of removed meters but only one is
  active.
* `invoice_once_per_period`: one invoice per premise and period. This is the constraint
  that stops two concurrent billing runs from double-billing.
* `rebill_request` and `usage_alert` have natural unique keys so retries of the same
  ingestion are idempotent. Alerts use `ON CONFLICT DO NOTHING`; a repeated rebill request
  uses `ON CONFLICT DO UPDATE SET requested_at = now()`, so a pending request gets a new row
  version and a billing transaction working from an older snapshot fails with a
  serialization error instead of deleting it unseen (scenario S2B).
* Every foreign-key column leads an index (`sql/01_schema.sql`; a test checks this), so
  checks on deletes of parent rows and parent-to-child joins do not scan the child table.

## Denormalization chosen on purpose

`mv_daily_usage` is a materialized view: a stored, redundant daily rollup of
`meter_reading`. It breaks the "store each fact once" rule on purpose to speed up
dashboards and reports (experiment QO3). It is read-only, rebuilt with
`REFRESH MATERIALIZED VIEW CONCURRENTLY`. The report measures the speed-up and the refresh
cost; between refreshes the view is out of date.
