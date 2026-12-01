-- 04_reference_data.sql
-- Small fixed reference data: service areas, three tariffs with their bands and
-- half-hour slot maps, and monthly reading partitions for 2025.

INSERT INTO service_area (postcode, city, region) VALUES
    ('95112', 'San Jose',      'South Bay'),
    ('95126', 'San Jose',      'South Bay'),
    ('95050', 'Santa Clara',   'South Bay'),
    ('94086', 'Sunnyvale',     'South Bay'),
    ('94040', 'Mountain View', 'Peninsula'),
    ('94301', 'Palo Alto',     'Peninsula'),
    ('94401', 'San Mateo',     'Peninsula'),
    ('94538', 'Fremont',       'East Bay'),
    ('94612', 'Oakland',       'East Bay'),
    ('94704', 'Berkeley',      'East Bay');

INSERT INTO tariff (code, name, standing_charge) VALUES
    ('FLAT', 'Flat rate',                  0.5500),
    ('TOU3', 'Three-band time of use',     0.5500),
    ('EV',   'Electric vehicle overnight', 0.6000);

INSERT INTO tariff_band (tariff_id, band, rate_per_kwh)
SELECT t.tariff_id, v.band, v.rate
FROM (VALUES
    ('FLAT', 'standard', 0.3200),
    ('TOU3', 'off_peak', 0.2100),
    ('TOU3', 'standard', 0.3100),
    ('TOU3', 'peak',     0.4800),
    ('EV',   'off_peak', 0.1500),
    ('EV',   'standard', 0.3400),
    ('EV',   'peak',     0.5200)) v(code, band, rate)
JOIN tariff t ON t.code = v.code;

-- FLAT: every slot is standard.
-- TOU3: off_peak 00:00-07:00, peak 16:00-21:00, standard otherwise.
-- EV:   off_peak 00:00-05:00, peak 16:00-21:00, standard otherwise.
INSERT INTO tariff_slot (tariff_id, slot, band)
SELECT t.tariff_id, s.slot,
       CASE
           WHEN t.code = 'FLAT' THEN 'standard'
           WHEN t.code = 'TOU3' AND s.slot < 14 THEN 'off_peak'
           WHEN t.code = 'EV'   AND s.slot < 10 THEN 'off_peak'
           WHEN s.slot BETWEEN 32 AND 41 THEN 'peak'
           ELSE 'standard'
       END
FROM tariff t CROSS JOIN generate_series(0, 47) AS s(slot);

SELECT create_month_partitions('2025-01-01', '2026-01-01');
