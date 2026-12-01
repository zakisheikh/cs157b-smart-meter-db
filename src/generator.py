"""Seeded synthetic data generator for the smart-meter database.

Creates customers, premises, meters and alert rules, then streams half-hourly readings
straight into meter_reading with COPY (no big files on disk). Readings are produced in
time order (every meter for 00:00, then every meter for 00:30, ...) which is the order a
real head-end system would deliver them in.

The load shape has a morning and an evening peak, a later morning on weekends, higher
use in winter, afternoon air conditioning in summer for some homes, overnight charging
for EV-tariff homes and a midday dip for homes with solar panels. About 0.6% of readings
are missing (random gaps plus short communication outages), 0.5% are flagged as estimated and a handful are outliers. Readings for one
chosen month (June 2025 by default) that arrive more than a day late are held back and
written to a CSV, so the demo can ingest them after that month has been billed.
"""

import csv
import io
from datetime import date, datetime, timedelta, timezone

import numpy as np

FIRST = ["Ana", "Ben", "Chen", "Dina", "Eli", "Fatima", "Gabe", "Hana", "Ivan", "Jia",
         "Kofi", "Lena", "Marco", "Nadia", "Omar", "Priya", "Quinn", "Rosa", "Sam", "Tara"]
LAST = ["Alvarez", "Brooks", "Cho", "Diaz", "Evans", "Fong", "Garcia", "Haddad", "Ito",
        "Jensen", "Khan", "Lopez", "Morris", "Nguyen", "Okafor", "Patel", "Reyes", "Singh"]
STREETS = ["Oak St", "Elm Ave", "Bascom Ave", "Almaden Blvd", "Park Ave", "Lincoln Ave",
           "Stevens Creek Blvd", "Hamilton Ave", "Market St", "Willow St"]
POSTCODES = ["95112", "95126", "95050", "94086", "94040", "94301", "94401", "94538", "94612", "94704"]

SLOT_HOURS = np.arange(48) / 2 + 0.25   # middle of each half hour


def _bump(center, width):
    return np.exp(-0.5 * ((SLOT_HOURS - center) / width) ** 2)


def make_population(n_meters, seed):
    """Return one dict per premise/meter with the attributes that drive its load shape."""
    rng = np.random.default_rng(seed)
    people = []
    n_customers = max(1, int(round(n_meters / 1.1)))
    owners = np.concatenate([np.arange(n_customers),
                             rng.integers(0, n_customers, n_meters - n_customers)])
    rng.shuffle(owners)
    for i in range(n_meters):
        tariff = rng.choice(["FLAT", "TOU3", "EV"], p=[0.45, 0.40, 0.15])
        people.append({
            "customer": int(owners[i]),
            "tariff": str(tariff),
            "solar": bool(rng.random() < 0.20),
            "aircon": bool(rng.random() < 0.50),
            "scale": float(rng.lognormal(0.0, 0.35)),
            "postcode": POSTCODES[int(rng.integers(len(POSTCODES)))],
            "street": f"{int(rng.integers(10, 9999))} {STREETS[int(rng.integers(len(STREETS)))]}",
            "alert": float(np.round(rng.uniform(1.8, 3.0), 1)) if rng.random() < 0.3 else None,
        })
    names = [f"{FIRST[int(rng.integers(len(FIRST)))]} {LAST[int(rng.integers(len(LAST)))]}"
             for _ in range(n_customers)]
    return people, names


def day_matrix(people, day, rng):
    """kWh for one day as an array of shape (48 slots, n_meters)."""
    n = len(people)
    doy = day.timetuple().tm_yday
    weekend = day.weekday() >= 5
    winter = 1 + 0.35 * np.cos(2 * np.pi * (doy - 15) / 365)          # peaks mid January
    summer = max(0.0, -np.cos(2 * np.pi * (doy - 15) / 365))          # peaks mid July

    # Typical household shape: morning and evening peaks, later morning on weekends.
    if weekend:
        base = 0.08 + 0.09 * _bump(9.5, 1.3) + 0.19 * _bump(13.5, 3.2) + 0.32 * _bump(20.5, 1.8)
    else:
        base = 0.08 + 0.22 * _bump(7.75, 0.7) + 0.11 * _bump(11.0, 2.5) + 0.30 * _bump(20.75, 1.5)
    scale = np.array([p["scale"] for p in people])
    load = np.outer(base * winter, scale)

    aircon = np.array([p["aircon"] for p in people], dtype=float)
    load += np.outer(0.45 * summer * _bump(16.5, 2.0), aircon * scale)

    ev = np.array([p["tariff"] == "EV" for p in people]) & (rng.random(n) < 0.55)
    ev_slots = (SLOT_HOURS >= 1) & (SLOT_HOURS < 4)
    load[np.ix_(ev_slots, ev)] += 1.6

    load *= rng.lognormal(0.0, 0.25, size=load.shape)
    spikes = rng.random(load.shape) < 0.03                              # kettle, oven, dryer
    load[spikes] += rng.uniform(0.3, 1.0, size=spikes.sum())

    solar = np.array([p["solar"] for p in people])
    if solar.any():
        sun = np.clip(np.cos((SLOT_HOURS - 13.0) / 6.5 * (np.pi / 2)), 0, None) ** 2
        cloud = rng.uniform(0.3, 1.0, size=solar.sum())
        pv = np.outer(sun * (0.6 + 0.6 * summer), 1.6 * cloud)
        load[:, solar] = np.clip(load[:, solar] - pv, 0.0, None)

    outliers = rng.random(load.shape) < 0.0002
    load[outliers] *= 10
    return np.clip(np.round(load, 3), 0, 99.0)


def day_masks(n, rng):
    """Boolean masks (48, n) for missing readings and estimated readings on one day."""
    missing = rng.random((48, n)) < 0.006
    for m in np.nonzero(rng.random(n) < 0.004)[0]:                      # short comms outage
        start = int(rng.integers(0, 40))
        missing[start:start + int(rng.integers(2, 12)), m] = True
    estimated = (rng.random((48, n)) < 0.005) & ~missing
    return missing, estimated


def insert_population(conn, people, names):
    """Insert customers, premises, meters and alert rules. Returns meter ids in order."""
    with conn.cursor() as cur:
        cust_ids = []
        for i, name in enumerate(names):
            email = f"customer{i + 1}@example.com"
            cur.execute("INSERT INTO customer (full_name, email, phone) VALUES (%s, %s, %s) "
                        "RETURNING customer_id", (name, email, f"408-555-{1000 + i % 9000:04d}"))
            cust_ids.append(cur.fetchone()[0])
        meter_ids = []
        for i, p in enumerate(people):
            cur.execute(
                "INSERT INTO premise (customer_id, address_line, postcode, tariff_id, has_solar) "
                "SELECT %s, %s, %s, tariff_id, %s FROM tariff WHERE code = %s RETURNING premise_id",
                (cust_ids[p["customer"]], p["street"], p["postcode"], p["solar"], p["tariff"]))
            premise_id = cur.fetchone()[0]
            cur.execute("INSERT INTO meter (premise_id, serial_no, installed_on) VALUES (%s, %s, %s) "
                        "RETURNING meter_id", (premise_id, f"SM-{i + 1:06d}", date(2024, 6, 1)))
            meter_ids.append(cur.fetchone()[0])
            if p["alert"]:
                cur.execute("INSERT INTO alert_rule (premise_id, threshold_kwh) VALUES (%s, %s)",
                            (premise_id, p["alert"]))
    return meter_ids


def load_readings(conn, people, meter_ids, start, days, seed, holdout_month=None, holdout_csv=None):
    """Stream readings into meter_reading with COPY. Returns (rows_loaded, rows_held_out)."""
    rng = np.random.default_rng(seed + 1)
    ids = np.array(meter_ids)
    loaded = held = 0
    held_rows = []
    with conn.cursor() as cur, cur.copy(
            "COPY meter_reading (meter_id, read_at, kwh, quality, received_at) FROM STDIN") as cp:
        for d in range(days):
            day = start + timedelta(days=d)
            kwh = day_matrix(people, day, rng)
            missing, estimated = day_masks(len(people), rng)
            delay_days = np.where(rng.random(kwh.shape) < 0.02, rng.integers(1, 6, kwh.shape), 0)
            midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            buf = io.StringIO()
            for s in range(48):
                ts = midnight + timedelta(minutes=30 * s)
                ts_txt = ts.strftime("%Y-%m-%d %H:%M:%S+00")
                for j in np.nonzero(~missing[s])[0]:
                    q = "E" if estimated[s, j] else "A"
                    late = int(delay_days[s, j])
                    if late and holdout_month and ts.strftime("%Y-%m") == holdout_month:
                        held_rows.append((f"SM-{j + 1:06d}", ts.isoformat(), f"{kwh[s, j]:.3f}", q))
                        continue
                    recv = (ts + timedelta(minutes=30, days=late)).strftime("%Y-%m-%d %H:%M:%S+00")
                    buf.write(f"{ids[j]}\t{ts_txt}\t{kwh[s, j]:.3f}\t{q}\t{recv}\n")
                    loaded += 1
            cp.write(buf.getvalue())
    if holdout_csv and held_rows:
        with open(holdout_csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["serial_no", "read_at", "kwh", "quality"])
            w.writerows(held_rows)
        held = len(held_rows)
    return loaded, held


def generate(conn, n_meters, days=365, start=date(2025, 1, 1), seed=157,
             holdout_month="2025-06", holdout_csv=None):
    people, names = make_population(n_meters, seed)
    meter_ids = insert_population(conn, people, names)
    return load_readings(conn, people, meter_ids, start, days, seed, holdout_month, holdout_csv)
