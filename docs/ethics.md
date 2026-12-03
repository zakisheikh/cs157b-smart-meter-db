# Bias, ethics and limitations

## Privacy
Half-hourly readings describe daily life: when people get up, when a home is empty, when a car is charged.
With a name and address attached, as in this schema, that is sensitive personal information.

- **In this project:** all people and readings are invented.
- **Not built:** there are no database roles or permissions. One development account can read everything,
  and its password is in `docker-compose.yml`. A real utility would need separate roles (billing staff,
  support, analysts), analysts working on totals without names, access logs and managed secrets.
- **Retention:** readings are partitioned by month, so a retention rule can remove an old month by dropping
  its partition. Invoices keep only totals per price band. No retention period is enforced here.

## Fair billing
- **Late readings.** In the demonstration, June billed before 1,703 late readings arrive totals
  18,590.8 kWh and $7,070.74. Billed again with them it totals 18,974.9 kWh and $7,197.08. Without the
  re-bill, the bills would be $126.34 short, and customers could later see an unexpected correction.
- **Paid invoices** are not rewritten. The re-bill request stays open (`v_pending_rebill`) for a person to
  decide how to adjust it.
- **Missing readings** (0.64%) are not billed, so the utility bears that gap. Estimating them instead would
  shift the risk of a wrong estimate to the customer.
- **Estimated readings** (0.49%) are billed like measured ones. The flag is stored, but the invoice does not
  show how much of a bill was estimated. It should.
- **Very large values** are billed without review. A real system should hold them for a check.
- **Time-of-use prices** cost more for households that cannot move their use away from peak hours.

## Bias and limits of the data and results
- The 60 homes come from one generator with assumed daily patterns. They do not represent real households,
  incomes, climates or building types, so nothing here is a finding about how people use electricity.
- The shares of tariffs, solar panels and air conditioning were chosen, not surveyed.
- Timings come from one laptop with a warm cache and the database and client on the same machine. Another
  system will give different times.
- The concurrency scenarios are scripted interleavings. They show that an error can happen, not how often.
