-- Budget app schema. All money is stored as integer cents (USD).
-- Dates are ISO strings (YYYY-MM-DD) in America/New_York; months are YYYY-MM.

CREATE TABLE IF NOT EXISTS users (
  id               INTEGER PRIMARY KEY,
  username         TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash    TEXT NOT NULL,
  session_version  INTEGER NOT NULL DEFAULT 1,
  created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS login_failures (
  ip  TEXT NOT NULL,
  ts  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_login_failures_ip ON login_failures(ip, ts);

CREATE TABLE IF NOT EXISTS settings (
  key    TEXT PRIMARY KEY,
  value  TEXT NOT NULL
);

-- kind: spending  = counts toward spending totals
--       setaside  = a fixed monthly set-aside (car insurance, card fee); bills draw from the fund
--       savings / investing = tracked separately from spending
CREATE TABLE IF NOT EXISTS categories (
  id                      INTEGER PRIMARY KEY,
  name                    TEXT NOT NULL UNIQUE COLLATE NOCASE,
  kind                    TEXT NOT NULL CHECK (kind IN ('spending','setaside','savings','investing')),
  sort_order              INTEGER NOT NULL DEFAULT 100,
  archived                INTEGER NOT NULL DEFAULT 0,
  setaside_opening_cents  INTEGER NOT NULL DEFAULT 0
);

-- A budget period applies from start_month until the next period starts.
-- Past periods are never edited; changes create a new period from the current month.
CREATE TABLE IF NOT EXISTS budget_periods (
  id           INTEGER PRIMARY KEY,
  start_month  TEXT NOT NULL UNIQUE CHECK (start_month GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]'),
  label        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS period_limits (
  period_id    INTEGER NOT NULL REFERENCES budget_periods(id) ON DELETE CASCADE,
  category_id  INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
  limit_cents  INTEGER NOT NULL CHECK (limit_cents >= 0),
  PRIMARY KEY (period_id, category_id)
);

CREATE TABLE IF NOT EXISTS import_batches (
  id              INTEGER PRIMARY KEY,
  filename        TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'preview' CHECK (status IN ('preview','done','discarded')),
  header_sig      TEXT NOT NULL DEFAULT '',
  flip_sign       INTEGER NOT NULL DEFAULT 0,
  raw_csv         TEXT,
  imported_count  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS transactions (
  id                  INTEGER PRIMARY KEY,
  date                TEXT NOT NULL,
  amount_cents        INTEGER NOT NULL,          -- positive = money spent/moved, negative = refund
  category_id         INTEGER NOT NULL REFERENCES categories(id),
  place               TEXT NOT NULL DEFAULT '',
  note                TEXT NOT NULL DEFAULT '',
  reimbursable        INTEGER NOT NULL DEFAULT 0,
  reimbursed_on       TEXT,
  source              TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual','import')),
  raw_description     TEXT NOT NULL DEFAULT '',
  import_batch_id     INTEGER REFERENCES import_batches(id) ON DELETE SET NULL,
  import_fingerprint  TEXT,
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tx_date     ON transactions(date);
CREATE INDEX IF NOT EXISTS ix_tx_cat_date ON transactions(category_id, date);
CREATE INDEX IF NOT EXISTS ix_tx_amount   ON transactions(amount_cents, date);
CREATE INDEX IF NOT EXISTS ix_tx_fp       ON transactions(import_fingerprint);

CREATE TABLE IF NOT EXISTS import_rows (
  batch_id               INTEGER NOT NULL REFERENCES import_batches(id) ON DELETE CASCADE,
  row_no                 INTEGER NOT NULL,
  date                   TEXT,
  amount_cents           INTEGER,
  description            TEXT NOT NULL DEFAULT '',
  merchant               TEXT NOT NULL DEFAULT '',
  kind                   TEXT NOT NULL CHECK (kind IN ('purchase','refund','payment','error')),
  error                  TEXT NOT NULL DEFAULT '',
  fingerprint            TEXT,
  suggested_category_id  INTEGER,
  suggestion_source      TEXT NOT NULL DEFAULT '',
  dup_status             TEXT NOT NULL DEFAULT '' CHECK (dup_status IN ('','imported','likely','in_file')),
  dup_tx_id              INTEGER,
  PRIMARY KEY (batch_id, row_no)
);

-- Remembers the sign convention used for a card's CSV layout.
CREATE TABLE IF NOT EXISTS import_profiles (
  header_sig  TEXT PRIMARY KEY,
  flip_sign   INTEGER NOT NULL DEFAULT 0,
  updated_at  TEXT NOT NULL
);

-- Learned merchant -> category corrections.
CREATE TABLE IF NOT EXISTS merchant_rules (
  merchant_key  TEXT PRIMARY KEY,
  category_id   INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
  updated_at    TEXT NOT NULL
);

-- Paydays that moved (holiday) or were skipped. actual_date NULL = skipped.
CREATE TABLE IF NOT EXISTS paydays_moved (
  scheduled_date  TEXT PRIMARY KEY,
  actual_date     TEXT
);

CREATE TABLE IF NOT EXISTS goals (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('balance','cash_after_cards')),
  target_cents  INTEGER NOT NULL CHECK (target_cents >= 0),
  show_until    TEXT,
  sort_order    INTEGER NOT NULL DEFAULT 100,
  archived      INTEGER NOT NULL DEFAULT 0,
  note          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS goal_entries (
  id                INTEGER PRIMARY KEY,
  goal_id           INTEGER NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
  date              TEXT NOT NULL,
  balance_cents     INTEGER NOT NULL,
  cards_owed_cents  INTEGER NOT NULL DEFAULT 0,
  note              TEXT NOT NULL DEFAULT '',
  created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trips (
  id                    INTEGER PRIMARY KEY,
  name                  TEXT NOT NULL,
  start_date            TEXT NOT NULL,
  end_date              TEXT NOT NULL,
  spending_category_id  INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  lodging_category_id   INTEGER REFERENCES categories(id) ON DELETE SET NULL
);
