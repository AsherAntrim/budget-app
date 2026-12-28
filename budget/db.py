"""SQLite connection handling and schema setup."""
import os
import sqlite3
from importlib import resources

from flask import current_app, g

from . import seed

SCHEMA_VERSION = 4

# Each migration upgrades from (version - 1) to version. Statements run in one transaction.
MIGRATIONS = {
    2: [  # SimpleFIN bank sync
        "ALTER TABLE transactions ADD COLUMN external_id TEXT",
        "ALTER TABLE transactions ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_tx_external ON transactions(external_id) "
        "WHERE external_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS ix_tx_review ON transactions(needs_review) WHERE needs_review = 1",
        "ALTER TABLE goals ADD COLUMN auto_from_accounts INTEGER NOT NULL DEFAULT 1",
        """CREATE TABLE IF NOT EXISTS sfin_accounts (
             id                TEXT PRIMARY KEY,          -- SimpleFIN's opaque account id
             org_name          TEXT NOT NULL DEFAULT '',
             name              TEXT NOT NULL DEFAULT '',  -- digits masked; never a full number
             kind              TEXT NOT NULL DEFAULT 'checking'
                               CHECK (kind IN ('credit','checking','savings','ignore')),
             goal_id           INTEGER REFERENCES goals(id) ON DELETE SET NULL,
             currency          TEXT NOT NULL DEFAULT 'USD',
             balance_cents     INTEGER,
             available_cents   INTEGER,
             balance_date      TEXT,
             first_seen        TEXT NOT NULL,
             last_seen         TEXT NOT NULL
           )""",
        """CREATE TABLE IF NOT EXISTS sfin_seen (
             external_id   TEXT PRIMARY KEY,               -- '<account id>:<transaction id>'
             account_id    TEXT NOT NULL,
             date          TEXT,
             amount_cents  INTEGER,
             description   TEXT NOT NULL DEFAULT '',
             status        TEXT NOT NULL CHECK (status IN ('imported','matched','skipped')),
             reason        TEXT NOT NULL DEFAULT '',
             tx_id         INTEGER,
             seen_at       TEXT NOT NULL
           )""",
        "CREATE INDEX IF NOT EXISTS ix_sfin_seen_status ON sfin_seen(status, date)",
    ],
    3: [  # comparison periods: past months measured against a budget you didn't have yet
        "ALTER TABLE budget_periods ADD COLUMN is_comparison INTEGER NOT NULL DEFAULT 0",
    ],
    4: [  # pending card charges + subscription tracking
        "ALTER TABLE transactions ADD COLUMN pending INTEGER NOT NULL DEFAULT 0",
        """CREATE TABLE IF NOT EXISTS subscription_flags (
             merchant_key  TEXT PRIMARY KEY,
             status        TEXT NOT NULL CHECK (status IN ('ignore', 'cancelled')),
             since         TEXT NOT NULL
           )""",
    ],
}


def connect(path):
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def _safety_copy(conn, path, target):
    dest = sqlite3.connect(f"{path}.pre-migrate-v{target}")
    try:
        conn.backup(dest)
    finally:
        dest.close()


def ensure_schema(path):
    """Create tables and seed data on first run, then apply migrations. Safe on every start."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            schema = resources.files("budget").joinpath("schema.sql").read_text()
            conn.executescript(schema)
            conn.execute("BEGIN IMMEDIATE")
            # Another process may have seeded between our version check and the lock.
            if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                seed.seed(conn)
                conn.execute("PRAGMA user_version = 1")
            conn.commit()
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            fresh = True
        else:
            fresh = False
        for target in range(version + 1, SCHEMA_VERSION + 1):
            if not fresh:
                _safety_copy(conn, path, target)
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA user_version").fetchone()[0] != target - 1:
                conn.rollback()  # another process already migrated
                continue
            for statement in MIGRATIONS[target]:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {target}")
            conn.commit()
    finally:
        conn.close()


def schema_version(path):
    conn = connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DB_PATH"])
    return g.db


def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_app(app):
    ensure_schema(app.config["DB_PATH"])
    app.teardown_appcontext(close_db)
