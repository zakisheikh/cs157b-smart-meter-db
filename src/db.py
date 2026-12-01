"""Shared database helpers: connection, rebuilding the schema, and a retry helper."""

import os
import random
import time
from pathlib import Path

import psycopg
from psycopg import IsolationLevel, errors

REPO = Path(__file__).resolve().parent.parent          # the repository folder
SQL_DIR = REPO / "sql"
RESULTS = REPO / "results"
DSN = os.environ.get("METERDB_DSN", "postgresql://meter:meter@localhost:5433/meterdb")

# Applied in this order by reset_schema() (and by the tests).
SCHEMA_FILES = ["01_schema.sql", "02_functions.sql", "03_views.sql", "04_reference_data.sql"]

# Errors that mean "try the whole transaction again": serialization failure, deadlock.
RETRYABLE = (errors.SerializationFailure, errors.DeadlockDetected)


def connect(autocommit=True, **kwargs):
    return psycopg.connect(DSN, autocommit=autocommit, **kwargs)


def in_transaction(conn, fn, isolation=IsolationLevel.SERIALIZABLE, tries=10):
    """Run fn(conn) as one transaction and commit it.

    On a serialization failure or deadlock the transaction is rolled back and run again,
    up to `tries` attempts in total; after the last one the error goes to the caller.
    Returns (result of fn, number of retries). conn must not be in autocommit mode.
    """
    conn.isolation_level = isolation
    for attempt in range(1, tries + 1):
        try:
            result = fn(conn)
            conn.commit()
            return result, attempt - 1
        except RETRYABLE:
            conn.rollback()
            if attempt == tries:
                raise
            time.sleep(random.uniform(0, 0.002 * attempt))   # short random back-off


def wait_for_db(timeout=60):
    deadline = time.time() + timeout
    while True:
        try:
            with connect() as conn:
                conn.execute("SELECT 1")
                return
        except psycopg.OperationalError:
            if time.time() > deadline:
                raise
            time.sleep(1)


def reset_schema():
    """Drop everything and rebuild tables, functions, views and reference data."""
    with connect() as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS lab CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.execute("DO $$ BEGIN EXECUTE format('ALTER DATABASE %I SET timezone = ''UTC''', "
                     "current_database()); END $$")
    with connect() as conn:
        for name in SCHEMA_FILES:
            conn.execute((SQL_DIR / name).read_text())


def scalar(conn, sql, params=None):
    row = conn.execute(sql, params).fetchone()
    return row[0] if row else None
