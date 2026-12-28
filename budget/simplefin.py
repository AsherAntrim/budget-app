"""SimpleFIN Bridge sync (https://www.simplefin.org/protocol.html, version 2).

Flow: the user pastes a one-time setup token -> we POST to its claim URL and get an
Access URL (with Basic-auth credentials) -> we store that URL in a 0600 file in the data
volume (never in the database or its backups) -> every 6 hours we GET /accounts and add
new purchases.

What gets added:
  credit card:  purchases and refunds; card payments are skipped
  checking:     money going out (rent by Zelle, debit purchases, bills); card payments,
                deposits/paychecks and transfers between your own accounts are skipped,
                except transfers into savings, which become Savings
  savings:      balance only (for goals); no transactions
  ignore:       nothing
Anything matching a purchase you already entered (Quick add or CSV) is linked, not added.\nPending card charges are added right away (marked pending) and updated in place when they post.

Run as a daemon:  python -m budget.simplefin daemon
One sync now:     python -m budget.simplefin sync
"""
import base64
import binascii
import fcntl
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit, urlunsplit

from . import dates, importer, logic
from .money import MoneyError, parse_money

ALLOWED_HOST_SUFFIX = os.environ.get("SIMPLEFIN_ALLOWED_HOST_SUFFIX", "simplefin.org")
USER_AGENT = "budget-selfhosted/1.0"
OVERLAP_DAYS = 5            # SimpleFIN recommends re-reading ~5 days for late-posting items
MAX_WINDOW_DAYS = 88        # the Bridge caps a request below 90 days, counting the end day
DAILY_REQUEST_LIMIT = 20    # Bridge expects <= 24/day; stay under it
MANUAL_MIN_INTERVAL = timedelta(minutes=15)
SYNC_HOURS = (1, 7, 13, 19)  # every 6 hours, America/New_York
DEFAULT_IMPORT_FROM = "2020-12-01"

KIND_LABELS = {"credit": "Credit card", "checking": "Checking", "savings": "Savings (balance only)",
               "ignore": "Ignore"}

CARD_ISSUERS = ("chase", "citi", "capital one", "capitalone", "discover", "amex", "american express",
                "apple card", "applecard", "gsbank", "goldman", "synchrony", "barclay", "bank of america",
                "bk of amer", "wells fargo", "us bank", "usaa", "navy federal", "credit one", "bilt",
                "card services", "cardmember", "credit crd", "crd epay")
CARD_PAY_WORDS = re.compile(r"\b(payment|pymt|pmt|autopay|auto pay|epay|e-pay|crd|card|cc)\b", re.I)
AUTO_LOAN = re.compile(r"\bauto (loan|finance|financing)\b", re.I)
# Banks like SoFi describe card payments as just "ACH: CAPITAL ONE" -- no "payment" word.
ACH = re.compile(r"(^|\b)(ach|ach debit|ach pmt|ach withdrawal)\b\s*:?", re.I)
OWN_TRANSFER = re.compile(
    r"\b(online transfer|internal transfer|transfer (to|from)|xfer|tfr|funds transfer)\b"
    r"|^\s*(to|from)\s+[a-z][\w' ]*?(\s*-\s*[\d•]+)?\s*$",   # SoFi vaults/accounts: "To Savings - 1234"
    re.I)
SAVINGS_HINT = re.compile(r"\b(sav|savings|high yield|hysa|money market)\b", re.I)


class SyncError(Exception):
    pass


# ---------------------------------------------------------------- secrets & URLs

def _secret_path(data_dir):
    return os.path.join(data_dir, "simplefin_access_url")


def is_connected(data_dir):
    return os.path.exists(_secret_path(data_dir))


def _check_url(url, allow_userinfo):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not (host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)):
        raise SyncError("That token doesn't point to SimpleFIN (https://…simplefin.org).")
    if parts.username and not allow_userinfo:
        raise SyncError("That doesn't look like a SimpleFIN setup token.")
    return parts


def decode_setup_token(token):
    raw = re.sub(r"\s+", "", token or "")
    if not raw:
        raise SyncError("Paste the setup token from SimpleFIN.")
    try:
        url = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise SyncError("That doesn't look like a SimpleFIN setup token.") from None
    _check_url(url, allow_userinfo=False)
    return url


def _read_access(data_dir):
    try:
        with open(_secret_path(data_dir)) as f:
            return f.read().strip()
    except FileNotFoundError:
        raise SyncError("Bank sync isn't connected.") from None


def _split_access(access_url):
    parts = _check_url(access_url, allow_userinfo=True)
    if not parts.username or not parts.password:
        raise SyncError("The saved SimpleFIN access link is invalid. Reconnect in Settings.")
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    base = urlunsplit((parts.scheme, host, parts.path.rstrip("/"), "", ""))
    return base, urllib.request.unquote(parts.username), urllib.request.unquote(parts.password)


def default_http(method, url, headers, data=None, timeout=60):
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SyncError(f"Couldn't reach SimpleFIN: {getattr(exc, 'reason', exc)}") from None


def claim(conn, data_dir, token, http=default_http):
    """Exchange a one-time setup token for an access URL and save it."""
    claim_url = decode_setup_token(token)
    status, body = http("POST", claim_url, {"Content-Length": "0", "User-Agent": USER_AGENT}, b"")
    if status == 403:
        raise SyncError("SimpleFIN says that setup token was already used or doesn't exist. "
                        "Create a new one on the SimpleFIN site.")
    if status != 200:
        raise SyncError(f"SimpleFIN returned HTTP {status} while claiming the token.")
    access = body.decode("utf-8", "replace").strip()
    _split_access(access)  # validate before saving
    path = _secret_path(data_dir)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(access)
    os.replace(tmp, path)
    logic.set_setting(conn, "sfin_connected_at", dates.now_iso())
    if not logic.get_setting(conn, "sfin_import_from"):
        logic.set_setting(conn, "sfin_import_from", DEFAULT_IMPORT_FROM)
    logic.set_setting(conn, "sfin_last_error", "")
    conn.commit()


def disconnect(conn, data_dir):
    try:
        os.remove(_secret_path(data_dir))
    except FileNotFoundError:
        pass
    for key in ("sfin_connected_at", "sfin_last_success", "sfin_last_error", "sfin_last_result"):
        logic.set_setting(conn, key, "")
    conn.commit()


# ---------------------------------------------------------------- request budget

def _note_request(conn):
    today = dates.today().isoformat()
    day, _, n = (logic.get_setting(conn, "sfin_quota", "") or "").partition(":")
    used = int(n) if day == today and n.isdigit() else 0
    if used >= DAILY_REQUEST_LIMIT:
        raise SyncError(f"Paused until tomorrow: {used} requests to SimpleFIN today "
                        f"(their limit is about 24).")
    logic.set_setting(conn, "sfin_quota", f"{today}:{used + 1}")
    conn.commit()


def requests_today(conn):
    day, _, n = (logic.get_setting(conn, "sfin_quota", "") or "").partition(":")
    return int(n) if day == dates.today().isoformat() and n.isdigit() else 0


def fetch_accounts(conn, data_dir, start_date, http=default_http):
    base, user, password = _split_access(_read_access(data_dir))
    today = dates.today()
    start_date = min(start_date, today)
    start = datetime(start_date.year, start_date.month, start_date.day, tzinfo=dates.APP_TZ)
    tomorrow = today + timedelta(days=1)
    end = datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=dates.APP_TZ)
    # Always send both ends so the range is explicit and stays under the 90-day cap.
    url = f"{base}/accounts?" + urlencode({"version": "2", "start-date": int(start.timestamp()),
                                           "end-date": int(end.timestamp()), "pending": "1"})
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    _note_request(conn)
    status, body = http("GET", url, {"Authorization": f"Basic {token}", "Accept": "application/json",
                                     "User-Agent": USER_AGENT})
    if status == 402:
        raise SyncError("SimpleFIN says payment is required. Check your SimpleFIN subscription.")
    if status == 403:
        if b'"errlist"' not in (body or b"")[:2000]:
            raise SyncError("SimpleFIN's firewall blocked the request (not your bank login). It usually clears "
                            "up on its own; if it keeps happening, check for app updates.")
        raise SyncError("SimpleFIN rejected the connection (access was revoked or changed). "
                        "Reconnect in Settings with a new setup token.")
    if status != 200:
        raise SyncError(f"SimpleFIN returned HTTP {status}.")
    try:
        return json.loads(body)
    except ValueError:
        raise SyncError("SimpleFIN sent a response that couldn't be read.") from None


# ---------------------------------------------------------------- classification

def mask_name(text):
    """Account names often include the last digits of the number; drop them."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = re.sub(r"\(?\s*(x|\*|\.\.\.|…|ending in|ending)?\s*\d{3,}\s*\)?", "", s, flags=re.I)
    return re.sub(r"\s{2,}", " ", s).strip(" -–·")[:80]


def guess_kind(text):
    t = (text or "").lower()
    if re.search(r"saving|money market|hysa|high yield", t):
        return "savings"
    if re.search(r"credit|card|visa|mastercard|amex|american express|sapphire|freedom|quicksilver|"
                 r"venture|savor|discover|platinum|bilt|apple", t):
        return "credit"
    return "checking"


def classify(kind, desc, spend_cents):
    """Return (action, detail): ('import', None | 'savings') or ('skip', reason)."""
    text = (desc or "").lower()
    if kind == "ignore":
        return "skip", "account set to ignore"
    if kind == "savings":
        return "skip", "savings account (balance only)"
    if kind == "credit":
        if spend_cents < 0 and importer.looks_like_payment(desc):
            return "skip", "credit card payment"
        return "import", None
    # checking
    if spend_cents < 0:
        return "skip", "money in (paycheck, deposit or refund to checking)"
    if (any(i in text for i in CARD_ISSUERS) and not AUTO_LOAN.search(text)
            and (CARD_PAY_WORDS.search(desc or "") or ACH.search(desc or ""))):
        return "skip", "credit card payment"
    if OWN_TRANSFER.search(desc or ""):
        moving_in = re.search(r"^\s*from\b|\btransfer from\b", text)
        if SAVINGS_HINT.search(desc or "") and not moving_in:
            return "import", "savings"
        return "skip", "transfer between your accounts"
    return "import", None


def _epoch_to_date(value):
    try:
        ts = int(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(dates.APP_TZ).date()


def _cents(value):
    if value in (None, ""):
        return None
    try:
        return parse_money(str(value))
    except MoneyError:
        return None


# ---------------------------------------------------------------- applying a response

def _record(conn, ext, account_id, d, amount, desc, status, reason="", tx_id=None):
    conn.execute(
        "INSERT OR IGNORE INTO sfin_seen(external_id, account_id, date, amount_cents, description, status, "
        "reason, tx_id, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ext, account_id, d.isoformat() if d else None, amount, desc, status, reason, tx_id, dates.now_iso()))


def _savings_category(conn):
    row = conn.execute("SELECT id FROM categories WHERE kind = 'savings' AND archived = 0 "
                       "ORDER BY sort_order LIMIT 1").fetchone()
    return row["id"] if row else None


def _finalize(conn, tx, ext, d, spend, desc):
    """A pending charge posted: update its amount/date (tips can change it), keep your category and edits."""
    untouched = tx["created_at"] == tx["updated_at"]
    conn.execute(
        "UPDATE transactions SET amount_cents = ?, date = ?, raw_description = ?, external_id = ?, pending = 0, "
        "place = CASE WHEN ? THEN ? ELSE place END WHERE id = ?",
        (spend, d.isoformat(), desc, ext, untouched, importer.merchant_display(desc), tx["id"]))


def _find_pending_match(conn, account_id, d, spend, desc):
    lo, hi = (d - timedelta(days=7)).isoformat(), (d + timedelta(days=3)).isoformat()
    rows = conn.execute(
        "SELECT t.* FROM transactions t JOIN sfin_seen s ON s.tx_id = t.id "
        "WHERE t.pending = 1 AND s.account_id = ? AND t.date BETWEEN ? AND ? ORDER BY t.date", (account_id, lo, hi)
    ).fetchall()
    for tx in rows:
        if tx["amount_cents"] == spend:
            return tx
    for tx in rows:  # amount changed (tip, currency conversion): same merchant, within 30%
        if importer._similar(desc, tx["raw_description"]) and abs(tx["amount_cents"] - spend) <= abs(spend) * 0.3:
            return tx
    return None


def apply_response(conn, data):
    """Store balances and add new transactions. Returns a summary dict."""
    now = dates.now_iso()
    import_from = dates.parse_date(logic.get_setting(conn, "sfin_import_from", DEFAULT_IMPORT_FROM)
                                   or DEFAULT_IMPORT_FROM)
    conn_names = {str(c.get("conn_id")): c.get("name") or c.get("org_name") or ""
                  for c in data.get("connections") or []}
    messages = [importer.clean_description(e.get("msg") or e.get("code") or "")
                for e in data.get("errlist") or [] if isinstance(e, dict)]
    messages += [importer.clean_description(str(e)) for e in data.get("errors") or []]
    emergency = conn.execute("SELECT id FROM goals WHERE kind = 'balance' AND archived = 0 "
                             "ORDER BY sort_order, id LIMIT 1").fetchone()
    summary = {"accounts": 0, "imported": 0, "matched": 0, "skipped": 0, "review": 0, "new_accounts": 0,
               "posted": 0, "dropped": 0}
    new_rows = []

    for acct in data.get("accounts") or []:
        aid = str(acct.get("id") or "")
        if not aid:
            continue
        summary["accounts"] += 1
        org = mask_name(conn_names.get(str(acct.get("conn_id")), "") or (acct.get("org") or {}).get("name", ""))
        name = mask_name(acct.get("name", "")) or "Account"
        bdate = _epoch_to_date(acct.get("balance-date"))
        existing = conn.execute("SELECT * FROM sfin_accounts WHERE id = ?", (aid,)).fetchone()
        values = (org, name, (acct.get("currency") or "USD")[:12], _cents(acct.get("balance")),
                  _cents(acct.get("available-balance")), bdate.isoformat() if bdate else None, now)
        if existing:
            conn.execute("UPDATE sfin_accounts SET org_name = ?, name = ?, currency = ?, balance_cents = ?, "
                         "available_cents = ?, balance_date = ?, last_seen = ? WHERE id = ?", values + (aid,))
            kind = existing["kind"]
        else:
            kind = guess_kind(f"{org} {name}")
            conn.execute("INSERT INTO sfin_accounts(id, org_name, name, currency, balance_cents, available_cents, "
                         "balance_date, last_seen, kind, goal_id, first_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (aid,) + values + (kind, emergency["id"] if (emergency and kind == "savings") else None, now))
            summary["new_accounts"] += 1

        pending_now = set()       # pending charges this account still reports
        for t in acct.get("transactions") or []:
            tid = str(t.get("id") or "")
            if not tid:
                continue
            ext = f"{aid}:{tid}"
            is_pending = bool(t.get("pending"))
            amount = _cents(t.get("amount"))
            d = _epoch_to_date(t.get("transacted_at")) or _epoch_to_date(t.get("posted"))
            if d is None and is_pending:
                d = dates.today()
            desc = importer.clean_description(t.get("description") or t.get("payee") or "")
            if is_pending:
                pending_now.add(ext)
            seen = conn.execute("SELECT * FROM sfin_seen WHERE external_id = ?", (ext,)).fetchone()
            if seen:
                # Same id, now posted: finalize our pending row in place.
                if not is_pending and seen["tx_id"] and amount is not None and d is not None:
                    tx = conn.execute("SELECT * FROM transactions WHERE id = ? AND pending = 1",
                                      (seen["tx_id"],)).fetchone()
                    if tx:
                        _finalize(conn, tx, ext, d, -amount, desc)
                        summary["posted"] += 1
                continue
            if amount is None or d is None:
                _record(conn, ext, aid, d, amount, desc, "skipped", "unreadable amount or date")
                summary["skipped"] += 1
                continue
            spend = -amount  # SimpleFIN: positive = money into the account
            if d < import_from:
                _record(conn, ext, aid, d, spend, desc, "skipped", "before the budget start date")
                continue
            if spend == 0:
                _record(conn, ext, aid, d, spend, desc, "skipped", "zero amount")
                continue
            action, detail = classify(kind, desc, spend)
            if action == "skip":
                _record(conn, ext, aid, d, spend, desc, "skipped", detail)
                summary["skipped"] += 1
                continue
            if not is_pending:
                # A posted charge often gets a new id; replace the pending row we already added.
                tx = _find_pending_match(conn, aid, d, spend, desc)
                if tx:
                    old_ext = tx["external_id"]
                    _finalize(conn, tx, ext, d, spend, desc)
                    conn.execute("UPDATE sfin_seen SET reason = 'posted' WHERE external_id = ?", (old_ext,))
                    _record(conn, ext, aid, d, spend, desc, "imported", "posted", tx["id"])
                    summary["posted"] += 1
                    continue
                # ...or its pending twin is in this same response and hasn't been saved yet.
                twin = next((r for r in new_rows if r["pending"] and r["account"] == aid
                             and r["amount_cents"] == spend and abs((r["date"] - d).days) <= 7), None)
                if twin:
                    new_rows.remove(twin)
                    _record(conn, twin["ext"], aid, twin["date"], spend, twin["description"], "skipped", "posted")
            new_rows.append({"ext": ext, "account": aid, "date": d, "amount_cents": spend,
                             "description": desc, "merchant": importer.merchant_display(desc),
                             "kind": "purchase" if spend > 0 else "refund", "detail": detail,
                             "pending": 1 if is_pending else 0})

        # Pending charges the bank stopped reporting (cancelled holds, or posted under a new id we couldn't match).
        stale = conn.execute(
            "SELECT t.*, s.external_id AS seen_ext FROM transactions t JOIN sfin_seen s ON s.tx_id = t.id "
            "WHERE t.pending = 1 AND s.account_id = ?", (aid,)).fetchall()
        for tx in stale:
            if tx["seen_ext"] in pending_now:
                continue
            if tx["created_at"] == tx["updated_at"]:
                conn.execute("DELETE FROM transactions WHERE id = ?", (tx["id"],))
                conn.execute("UPDATE sfin_seen SET status = 'skipped', reason = 'pending charge disappeared', "
                             "tx_id = NULL WHERE external_id = ?", (tx["seen_ext"],))
                summary["dropped"] += 1
            else:
                conn.execute("UPDATE transactions SET pending = 0 WHERE id = ?", (tx["id"],))

    new_rows.sort(key=lambda r: (r["date"], r["ext"]))
    bank_ids = {f"{a.get('id')}:{t.get('id')}" for a in data.get("accounts") or []
                for t in a.get("transactions") or []}
    importer.detect_duplicates(conn, new_rows, bank_ids=bank_ids)
    rules = importer.load_rules(conn)
    catmap = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM categories WHERE archived = 0")}
    trips = conn.execute("SELECT * FROM trips").fetchall()
    savings_cat = _savings_category(conn)
    for r in new_rows:
        if r["dup_status"] in ("imported", "likely") and r["dup_tx_id"]:
            conn.execute("UPDATE transactions SET external_id = ? WHERE id = ? AND external_id IS NULL",
                         (r["ext"], r["dup_tx_id"]))
            _record(conn, r["ext"], r["account"], r["date"], r["amount_cents"], r["description"], "matched",
                    "already entered", r["dup_tx_id"])
            summary["matched"] += 1
            continue
        if r["detail"] == "savings" and savings_cat:
            cid, source = savings_cat, "transfer"
        else:
            cid, source = importer.suggest_category(conn, r["description"], r["date"], r["kind"], rules, catmap, trips)
        review = 1 if source in ("default",) or cid is None else 0
        if cid is None:
            cid = catmap.get("misc")
        tx_id = conn.execute(
            "INSERT INTO transactions(date, amount_cents, category_id, place, note, source, raw_description, "
            "import_fingerprint, external_id, needs_review, pending, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, '', 'import', ?, ?, ?, ?, ?, ?, ?)",
            (r["date"].isoformat(), r["amount_cents"], cid, r["merchant"], r["description"], r["fingerprint"],
             r["ext"], review, r["pending"], now, now)).lastrowid
        _record(conn, r["ext"], r["account"], r["date"], r["amount_cents"], r["description"], "imported",
                "pending" if r["pending"] else "", tx_id)
        summary["imported"] += 1
        summary["review"] += review
    summary["messages"] = [m for m in messages if m]
    return summary


# ---------------------------------------------------------------- sync orchestration

@contextmanager
def _lock(data_dir):
    path = os.path.join(data_dir, ".simplefin.lock")
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError("A sync is already running.") from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def sync_window_start(conn, today):
    import_from = dates.parse_date(logic.get_setting(conn, "sfin_import_from", DEFAULT_IMPORT_FROM)
                                   or DEFAULT_IMPORT_FROM)
    last = logic.get_setting(conn, "sfin_last_success", "")
    start = import_from
    if last:
        start = max(import_from, datetime.fromisoformat(last).date() - timedelta(days=OVERLAP_DAYS))
    return min(today, max(start, today - timedelta(days=MAX_WINDOW_DAYS)))


def set_import_from(conn, new_date):
    """Change the earliest date to add. Moving it earlier re-reads history on the next sync."""
    old = dates.parse_date(logic.get_setting(conn, "sfin_import_from", DEFAULT_IMPORT_FROM) or DEFAULT_IMPORT_FROM)
    logic.set_setting(conn, "sfin_import_from", new_date.isoformat())
    if new_date < old:
        # Forget items we skipped only because they were too early, and widen the next window.
        conn.execute("DELETE FROM sfin_seen WHERE reason = 'before the budget start date' AND date >= ?",
                     (new_date.isoformat(),))
        logic.set_setting(conn, "sfin_last_success", "")
    conn.commit()
    return new_date < old


def sync(conn, data_dir, http=default_http, manual=False):
    with _lock(data_dir):
        if not is_connected(data_dir):
            raise SyncError("Bank sync isn't connected.")
        last_attempt = logic.get_setting(conn, "sfin_last_attempt", "")
        if manual and last_attempt and dates.now() - datetime.fromisoformat(last_attempt) < MANUAL_MIN_INTERVAL:
            raise SyncError("Synced in the last 15 minutes. Banks only update a few times a day; try again later.")
        logic.set_setting(conn, "sfin_last_attempt", dates.now_iso())
        conn.commit()
        try:
            data = fetch_accounts(conn, data_dir, sync_window_start(conn, dates.today()), http)
            summary = apply_response(conn, data)
        except SyncError as exc:
            conn.rollback()
            logic.set_setting(conn, "sfin_last_error", str(exc))
            conn.commit()
            raise
        except Exception as exc:  # keep a readable status for the Settings page
            conn.rollback()
            logic.set_setting(conn, "sfin_last_error", f"Sync failed: {exc}")
            conn.commit()
            raise
        summary["at"] = dates.now_iso()
        logic.set_setting(conn, "sfin_last_success", summary["at"])
        logic.set_setting(conn, "sfin_last_result", json.dumps(summary))
        logic.set_setting(conn, "sfin_last_error", "")
        conn.commit()
        return summary


def status(conn, data_dir):
    raw = logic.get_setting(conn, "sfin_last_result", "")
    try:
        result = json.loads(raw) if raw else None
    except ValueError:
        result = None
    return {
        "connected": is_connected(data_dir),
        "connected_at": logic.get_setting(conn, "sfin_connected_at", ""),
        "last_success": logic.get_setting(conn, "sfin_last_success", ""),
        "last_error": logic.get_setting(conn, "sfin_last_error", ""),
        "result": result,
        "import_from": logic.get_setting(conn, "sfin_import_from", DEFAULT_IMPORT_FROM) or DEFAULT_IMPORT_FROM,
        "requests_today": requests_today(conn),
    }


def accounts(conn):
    return conn.execute("SELECT a.*, g.name AS goal_name FROM sfin_accounts a LEFT JOIN goals g ON g.id = a.goal_id "
                        "ORDER BY a.kind = 'ignore', a.org_name, a.name").fetchall()


def reclassify(conn):
    """Re-run the add/skip rules on bank items already added (after a rule fix or an account-type change).

    Items you've edited by hand are left alone. Returns counts.
    """
    savings_cat = _savings_category(conn)
    out = {"removed": 0, "to_savings": 0}
    rows = conn.execute(
        "SELECT s.*, a.kind, t.created_at AS t_created, t.updated_at AS t_updated, t.category_id "
        "FROM sfin_seen s JOIN sfin_accounts a ON a.id = s.account_id JOIN transactions t ON t.id = s.tx_id "
        "WHERE s.status = 'imported' AND s.reason != 'added by you'").fetchall()
    for r in rows:
        if r["t_created"] != r["t_updated"]:
            continue  # you've changed it; don't second-guess
        action, detail = classify(r["kind"], r["description"], r["amount_cents"])
        if action == "skip":
            conn.execute("DELETE FROM transactions WHERE id = ?", (r["tx_id"],))
            conn.execute("UPDATE sfin_seen SET status = 'skipped', reason = ?, tx_id = NULL WHERE external_id = ?",
                         (detail, r["external_id"]))
            out["removed"] += 1
        elif detail == "savings" and savings_cat and r["category_id"] != savings_cat:
            conn.execute("UPDATE transactions SET category_id = ?, needs_review = 0 WHERE id = ?",
                         (savings_cat, r["tx_id"]))
            out["to_savings"] += 1
    conn.commit()
    return out


def resuggest(conn):
    """Try again to categorize purchases still waiting for a check (e.g. after new keywords or rules)."""
    rules = importer.load_rules(conn)
    catmap = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM categories WHERE archived = 0")}
    trips = conn.execute("SELECT * FROM trips").fetchall()
    fixed = 0
    for t in conn.execute("SELECT * FROM transactions WHERE needs_review = 1 AND created_at = updated_at").fetchall():
        cid, source = importer.suggest_category(conn, t["raw_description"] or t["place"], dates.parse_date(t["date"]),
                                                "purchase" if t["amount_cents"] > 0 else "refund", rules, catmap, trips)
        if source != "default" and cid:
            conn.execute("UPDATE transactions SET category_id = ?, needs_review = 0 WHERE id = ?", (cid, t["id"]))
            fixed += 1
    conn.commit()
    return fixed


def add_skipped_as_spending(conn, external_id):
    """User override: a skipped bank item really was spending."""
    row = conn.execute("SELECT * FROM sfin_seen WHERE external_id = ? AND status = 'skipped'", (external_id,)).fetchone()
    if row is None or row["date"] is None or not row["amount_cents"]:
        return None
    d = dates.parse_date(row["date"])
    cid, _ = importer.suggest_category(conn, row["description"], d, "purchase" if row["amount_cents"] > 0 else "refund")
    now = dates.now_iso()
    tx_id = conn.execute(
        "INSERT INTO transactions(date, amount_cents, category_id, place, note, source, raw_description, "
        "external_id, needs_review, created_at, updated_at) VALUES (?, ?, ?, ?, '', 'import', ?, ?, 1, ?, ?)",
        (row["date"], row["amount_cents"], cid, importer.merchant_display(row["description"]), row["description"],
         external_id, now, now)).lastrowid
    conn.execute("UPDATE sfin_seen SET status = 'imported', reason = 'added by you', tx_id = ? WHERE external_id = ?",
                 (tx_id, external_id))
    conn.commit()
    return tx_id


# ---------------------------------------------------------------- daemon

def _next_run(now, minute):
    candidates = []
    for day in (0, 1):
        base = (now + timedelta(days=day)).replace(second=0, microsecond=0)
        for hour in SYNC_HOURS:
            t = base.replace(hour=hour, minute=minute)
            if t > now:
                candidates.append(t)
    return min(candidates)


def _next_daily(now, hhmm):
    hour, minute = (int(x) for x in hhmm.split(":"))
    t = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


def daemon():
    """Bank sync about every 6 hours, plus the morning summary (see digest.py)."""
    from . import digest
    from .db import SCHEMA_VERSION, connect, schema_version
    db_path = os.environ.get("BUDGET_DB", "/data/budget.sqlite3")
    backup_dir = os.environ.get("BUDGET_BACKUP_DIR", "/backups")
    data_dir = os.path.dirname(os.path.abspath(db_path))
    log = lambda msg: print(msg, flush=True)  # noqa: E731
    while not os.path.exists(db_path) or schema_version(db_path) < SCHEMA_VERSION:
        log("[sync] waiting for the app to create/upgrade the database...")
        time.sleep(20)
    conn = connect(db_path)
    minute = logic.get_setting(conn, "sfin_minute")
    if not minute:
        minute = str(random.randint(3, 56))  # spread load, as SimpleFIN asks
        logic.set_setting(conn, "sfin_minute", minute)
        conn.commit()
    minute = int(minute)
    while True:
        now = dates.now()
        nxt_sync = _next_run(now, minute)
        # Catch up soon after a restart, but key off the last *attempt* so failures don't retry in a loop.
        last = logic.get_setting(conn, "sfin_last_attempt", "")
        if is_connected(data_dir) and (not last or now - datetime.fromisoformat(last) > timedelta(hours=7)):
            nxt_sync = now + timedelta(seconds=60)
        hhmm = logic.get_setting(conn, "digest_time", "08:00") or "08:00"
        nxt_digest = _next_daily(now, hhmm)
        nxt = min(nxt_sync, nxt_digest)
        log(f"[sync] next {'summary' if nxt == nxt_digest else 'sync'} at {nxt.isoformat(timespec='minutes')}")
        time.sleep(max(1, (nxt - dates.now()).total_seconds()))
        if nxt == nxt_digest:
            if logic.get_setting(conn, "digest_enabled", "1") != "1":
                continue
            try:
                if digest.send_daily(conn, dates.today(), data_dir, backup_dir):
                    log("[sync] morning summary sent")
            except Exception as exc:
                logic.set_setting(conn, "digest_last_error", str(exc))
                conn.commit()
                log(f"[sync] summary FAILED: {exc}")
            continue
        if not is_connected(data_dir):
            continue
        try:
            s = sync(conn, data_dir)
            log(f"[sync] {s['accounts']} accounts, {s['imported']} added ({s['review']} to check), "
                f"{s['posted']} pending posted, {s['dropped']} pending dropped, "
                f"{s['matched']} already entered, {s['skipped']} skipped")
        except SyncError as exc:
            log(f"[sync] {exc}")
        except Exception as exc:
            log(f"[sync] FAILED: {exc!r}")
            time.sleep(300)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "sync"
    if cmd == "daemon":
        daemon()
    elif cmd == "sync":
        from .db import connect
        path = os.environ.get("BUDGET_DB", "/data/budget.sqlite3")
        print(sync(connect(path), os.path.dirname(os.path.abspath(path))))
    else:
        sys.exit("usage: python -m budget.simplefin [daemon|sync]")
