import base64
import json
import os
import stat
from datetime import date, datetime

import pytest

from budget import dates, logic, simplefin
from conftest import add_tx, cat_id, text_of

CLAIM_URL = "https://beta-bridge.simplefin.org/simplefin/claim/demo-token-123"
SETUP_TOKEN = base64.b64encode(CLAIM_URL.encode()).decode()
ACCESS_URL = "https://user123:s3cr3t-pass@beta-bridge.simplefin.org/simplefin"


def epoch(y, m, d, h=12):
    return int(datetime(y, m, d, h, tzinfo=dates.APP_TZ).timestamp())


def response():
    return {
        "errlist": [],
        "connections": [
            {"conn_id": "c1", "name": "Chase", "org_id": "o1", "sfin_url": "https://example.invalid"},
            {"conn_id": "c2", "name": "Ally Bank", "org_id": "o2", "sfin_url": "https://example.invalid"},
        ],
        "accounts": [
            {"id": "card1", "name": "Sapphire Preferred (1234)", "conn_id": "c1", "currency": "USD",
             "balance": "-842.10", "balance-date": epoch(2020, 12, 10), "transactions": [
                 {"id": "t1", "posted": epoch(2020, 12, 5), "amount": "-45.67", "description": "KROGER #543 CINCINNATI OH"},
                 {"id": "t2", "posted": epoch(2020, 12, 6), "amount": "-6.25", "description": "STARBUCKS STORE 123"},
                 {"id": "t3", "posted": epoch(2020, 12, 7), "amount": "500.00", "description": "Payment Thank You-Mobile"},
                 {"id": "t4", "posted": epoch(2020, 12, 8), "amount": "19.99", "description": "AMAZON.COM REFUND"},
                 {"id": "t5", "posted": epoch(2020, 12, 8), "amount": "-80.00", "description": "MYSTERY MERCHANT LLC"},
                 {"id": "t6", "posted": 0, "transacted_at": epoch(2020, 12, 9), "amount": "-9.99",
                  "description": "PENDING THING", "pending": True},
                 {"id": "t7", "posted": epoch(2020, 11, 20), "amount": "-12.00", "description": "BEFORE START"},
             ]},
            {"id": "chk1", "name": "Total Checking ...5678", "conn_id": "c1", "currency": "USD",
             "balance": "2400.00", "balance-date": epoch(2020, 12, 10), "transactions": [
                 {"id": "k1", "posted": epoch(2020, 12, 2), "amount": "2100.00", "description": "ACME CORP PAYROLL PPD"},
                 {"id": "k2", "posted": epoch(2020, 12, 3), "amount": "-500.00", "description": "CHASE CREDIT CRD AUTOPAY"},
                 {"id": "k3", "posted": epoch(2020, 12, 1), "amount": "-1200.00", "description": "Zelle payment to Landlord Properties"},
                 {"id": "k4", "posted": epoch(2020, 12, 4), "amount": "-300.00", "description": "Online Transfer to SAV ...5678"},
                 {"id": "k5", "posted": epoch(2020, 12, 4), "amount": "-200.00", "description": "Online Transfer to CHK ...3456"},
                 {"id": "k6", "posted": epoch(2020, 12, 9), "amount": "-320.00", "description": "TOYOTA FINANCIAL SVCS PAYMENT"},
             ]},
            {"id": "sav1", "name": "Online Savings", "conn_id": "c2", "currency": "USD",
             "balance": "3350.00", "balance-date": epoch(2020, 12, 10), "transactions": [
                 {"id": "s1", "posted": epoch(2020, 12, 4), "amount": "300.00", "description": "Online Transfer from CHK"},
             ]},
        ],
    }


class FakeBridge:
    def __init__(self, data=None, status=200, claim_status=200):
        self.data, self.status, self.claim_status = data or response(), status, claim_status
        self.calls = []

    def __call__(self, method, url, headers, data=None, timeout=60):
        self.calls.append((method, url, headers))
        if method == "POST":
            return self.claim_status, ACCESS_URL.encode()
        if self.status == 403:
            return 403, b'{"errlist":[{"code":"gen.auth","msg":"Authentication failed"}],"accounts":[]}'
        if self.status == 4031:  # Cloudflare block page, not a SimpleFIN answer
            return 403, b'{"type":"https://developers.cloudflare.com/support/troubleshooting/http-status-codes"}'
        return self.status, json.dumps(self.data).encode()


@pytest.fixture
def data_dir(db_path):
    return os.path.dirname(db_path)


@pytest.fixture
def connected(conn, data_dir):
    simplefin.claim(conn, data_dir, SETUP_TOKEN, http=FakeBridge())
    return data_dir


# ---------------------------------------------------------------- connecting

def test_claim_stores_access_url_privately(conn, data_dir):
    bridge = FakeBridge()
    simplefin.claim(conn, data_dir, f"  {SETUP_TOKEN}\n", http=bridge)
    assert bridge.calls[0][:2] == ("POST", CLAIM_URL)
    path = os.path.join(data_dir, "simplefin_access_url")
    assert open(path).read() == ACCESS_URL
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    # Never in the database (and so never in backups).
    dump = "\n".join(conn.iterdump())
    assert "s3cr3t" not in dump and "user123" not in dump


def test_claim_rejects_bad_tokens(conn, data_dir):
    with pytest.raises(simplefin.SyncError, match="setup token"):
        simplefin.claim(conn, data_dir, "not base64 at all!", http=FakeBridge())
    evil = base64.b64encode(b"https://evil.example.com/claim/x").decode()
    with pytest.raises(simplefin.SyncError, match="simplefin.org"):
        simplefin.claim(conn, data_dir, evil, http=FakeBridge())
    http_only = base64.b64encode(b"http://beta-bridge.simplefin.org/claim/x").decode()
    with pytest.raises(simplefin.SyncError):
        simplefin.claim(conn, data_dir, http_only, http=FakeBridge())
    with pytest.raises(simplefin.SyncError, match="already used"):
        simplefin.claim(conn, data_dir, SETUP_TOKEN, http=FakeBridge(claim_status=403))
    assert not simplefin.is_connected(data_dir)


def test_fetch_uses_basic_auth_not_url_credentials(conn, connected):
    bridge = FakeBridge()
    simplefin.sync(conn, connected, http=bridge)
    method, url, headers = bridge.calls[-1]
    assert method == "GET" and url.startswith("https://beta-bridge.simplefin.org/simplefin/accounts?")
    assert "user123" not in url and "s3cr3t" not in url and "version=2" in url
    assert headers["Authorization"] == "Basic " + base64.b64encode(b"user123:s3cr3t-pass").decode()


# ---------------------------------------------------------------- what gets added

def test_sync_adds_spending_and_skips_payments_income_transfers(conn, connected):
    add_tx(conn, "2020-12-06", 625, "Dining out", "Starbucks")          # already logged by hand
    s = simplefin.sync(conn, connected, http=FakeBridge())
    assert (s["accounts"], s["imported"], s["matched"], s["skipped"], s["review"]) == (3, 7, 1, 5, 4)

    got = {r["raw_description"]: r for r in conn.execute(
        "SELECT t.*, c.name AS cname FROM transactions t JOIN categories c ON c.id = t.category_id "
        "WHERE t.source = 'import'")}
    assert got["KROGER #543 CINCINNATI OH"]["cname"] == "Groceries"
    assert got["KROGER #543 CINCINNATI OH"]["amount_cents"] == 4567 and got["KROGER #543 CINCINNATI OH"]["needs_review"] == 0
    assert got["KROGER #543 CINCINNATI OH"]["date"] == "2020-12-05"
    assert got["AMAZON.COM REFUND"]["amount_cents"] == -1999                 # refund lowers spending
    assert got["MYSTERY MERCHANT LLC"]["needs_review"] == 1                   # unknown -> check list
    assert got["Zelle payment to Landlord Properties"]["amount_cents"] == 120000
    assert got["Online Transfer to SAV ...5678"]["cname"] == "Savings"        # money to savings = Savings
    assert got["TOYOTA FINANCIAL SVCS PAYMENT"]["cname"] == "Car payment"     # a loan payment isn't a card payment
    for skipped in ("Payment Thank You-Mobile", "ACME CORP PAYROLL PPD", "CHASE CREDIT CRD AUTOPAY",
                    "Online Transfer to CHK ...3456", "Online Transfer from CHK", "BEFORE START"):
        assert skipped not in got
    # The hand-entered coffee was linked instead of duplicated.
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE amount_cents = 625").fetchone()[0] == 1
    assert conn.execute("SELECT external_id FROM transactions WHERE amount_cents = 625").fetchone()[0] == "card1:t2"

    reasons = {r["description"]: r["reason"] for r in conn.execute("SELECT * FROM sfin_seen WHERE status = 'skipped'")}
    assert reasons["CHASE CREDIT CRD AUTOPAY"] == "credit card payment"
    assert reasons["ACME CORP PAYROLL PPD"].startswith("money in")
    assert reasons["Online Transfer to CHK ...3456"] == "transfer between your accounts"


def test_sync_is_idempotent(conn, connected):
    simplefin.sync(conn, connected, http=FakeBridge())
    n = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    logic.set_setting(conn, "sfin_last_attempt", "")
    s = simplefin.sync(conn, connected, http=FakeBridge())
    assert s["imported"] == 0 and s["matched"] == 0
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == n


def test_accounts_balances_and_masked_names(conn, connected):
    simplefin.sync(conn, connected, http=FakeBridge())
    accts = {a["id"]: a for a in simplefin.accounts(conn)}
    assert accts["card1"]["kind"] == "credit" and accts["card1"]["name"] == "Sapphire Preferred"
    assert accts["chk1"]["kind"] == "checking" and accts["chk1"]["name"] == "Total Checking"
    assert accts["sav1"]["kind"] == "savings" and accts["sav1"]["goal_name"] == "Emergency fund"
    assert accts["card1"]["balance_cents"] == -84210
    assert "1234" not in repr([tuple(a) for a in accts.values()])
    assert "5678" not in repr([tuple(a) for a in accts.values()])


def test_totals_and_goals_use_synced_data(conn, connected):
    simplefin.sync(conn, connected, http=FakeBridge())
    s = logic.month_summary(conn, "2020-12")
    misc = next(r for r in s["spending"] if r["name"] == "Misc")
    assert misc["spent"] == 8000 - 1999 + 120000 + 999   # mystery + refund + Zelle + a pending charge
    assert next(r for r in s["saving"] if r["name"] == "Savings")["spent"] == 30000
    goals = {g["goal"]["name"]: g for g in logic.goals_overview(conn, date(2020, 12, 15))}
    assert goals["Emergency fund"]["current"] == 335000 and goals["Emergency fund"]["auto"]
    cash = goals["Cash after move-in"]
    assert (cash["cash"], cash["owed"], cash["current"], cash["met"]) == (240000, 84210, 155790, True)


def test_ignored_account_adds_nothing(conn, connected):
    simplefin.sync(conn, connected, http=FakeBridge(data={"errlist": [], "connections": [], "accounts": [
        {"id": "card9", "name": "Business Card", "currency": "USD", "balance": "0", "balance-date": 0}]}))
    conn.execute("UPDATE sfin_accounts SET kind = 'ignore' WHERE id = 'card9'")
    data = {"errlist": [], "connections": [], "accounts": [
        {"id": "card9", "name": "Business Card", "currency": "USD", "balance": "0", "balance-date": 0,
         "transactions": [{"id": "x1", "posted": epoch(2020, 12, 5), "amount": "-99.00", "description": "OFFICE DEPOT"}]}]}
    logic.set_setting(conn, "sfin_last_attempt", "")
    s = simplefin.sync(conn, connected, http=FakeBridge(data=data))
    assert s["imported"] == 0 and s["skipped"] == 1


# ---------------------------------------------------------------- learning & overrides

def test_confirmed_categories_are_learned(app, auth_client, db_path):
    from budget.db import connect
    c = connect(db_path)
    d = os.path.dirname(db_path)
    simplefin.claim(c, d, SETUP_TOKEN, http=FakeBridge())
    simplefin.sync(c, d, http=FakeBridge())
    page = text_of(auth_client.get("/"))
    assert "4 new purchases to check" in page
    rent = c.execute("SELECT id FROM transactions WHERE raw_description LIKE 'Zelle%'").fetchone()[0]
    resp = auth_client.post("/check", data={"csrf_token": auth_client.csrf, "tx": [str(rent)],
                                            f"cat_{rent}": str(cat_id(c, "Rent"))})
    assert resp.status_code == 302
    assert c.execute("SELECT needs_review FROM transactions WHERE id = ?", (rent,)).fetchone()[0] == 0
    # Next month's rent arrives already categorized.
    data = {"errlist": [], "connections": [], "accounts": [{"id": "chk1", "name": "Total Checking", "currency": "USD",
            "balance": "1000", "balance-date": epoch(2021, 1, 2), "transactions": [
                {"id": "k9", "posted": epoch(2021, 1, 1), "amount": "-1200.00",
                 "description": "Zelle payment to Landlord Properties"}]}]}
    logic.set_setting(c, "sfin_last_attempt", "")
    c.commit()
    s = simplefin.sync(c, d, http=FakeBridge(data=data))
    assert s["review"] == 0
    row = c.execute("SELECT c.name FROM transactions t JOIN categories c ON c.id = t.category_id "
                    "WHERE t.external_id = 'chk1:k9'").fetchone()
    assert row[0] == "Rent"


def test_add_skipped_item_as_spending(conn, connected):
    simplefin.sync(conn, connected, http=FakeBridge())
    tx_id = simplefin.add_skipped_as_spending(conn, "chk1:k5")
    row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    assert row["amount_cents"] == 20000 and row["needs_review"] == 1 and row["external_id"] == "chk1:k5"
    assert simplefin.add_skipped_as_spending(conn, "chk1:k5") is None   # only once


def test_quick_add_warns_when_bank_already_has_it(app, auth_client, db_path):
    from budget.db import connect
    c = connect(db_path)
    d = os.path.dirname(db_path)
    simplefin.claim(c, d, SETUP_TOKEN, http=FakeBridge())
    simplefin.sync(c, d, http=FakeBridge())
    resp = auth_client.post("/add", data={"amount": "45.67", "category": cat_id(c, "Groceries"),
                                          "date": "2020-12-06", "csrf_token": auth_client.csrf},
                            follow_redirects=True)
    assert "Your bank already sent a $45.67 purchase" in text_of(resp)


# ---------------------------------------------------------------- limits & errors

def test_window_overlap_and_cap(conn, connected):
    today = date(2021, 1, 15)
    assert simplefin.sync_window_start(conn, today) == date(2020, 12, 1)
    logic.set_setting(conn, "sfin_last_success", "2021-01-14T13:17:00-05:00")
    assert simplefin.sync_window_start(conn, today) == date(2021, 1, 9)     # 5 days of overlap
    logic.set_setting(conn, "sfin_last_success", "2020-01-01T00:00:00-05:00")
    logic.set_setting(conn, "sfin_import_from", "2020-01-01")
    assert simplefin.sync_window_start(conn, today) == date(2020, 10, 19)   # never more than 88 days back


def test_daily_request_budget(conn, connected):
    logic.set_setting(conn, "sfin_quota", f"{dates.today().isoformat()}:20")
    conn.commit()
    with pytest.raises(simplefin.SyncError, match="Paused"):
        simplefin.sync(conn, connected, http=FakeBridge())


def test_manual_sync_is_rate_limited(conn, connected):
    simplefin.sync(conn, connected, http=FakeBridge())
    with pytest.raises(simplefin.SyncError, match="15 minutes"):
        simplefin.sync(conn, connected, http=FakeBridge(), manual=True)


@pytest.mark.parametrize("code, text", [(402, "payment is required"), (403, "Reconnect"), (4031, "firewall")])
def test_errors_are_reported(conn, connected, code, text):
    with pytest.raises(simplefin.SyncError, match=text):
        simplefin.sync(conn, connected, http=FakeBridge(status=code))
    assert text in simplefin.status(conn, connected)["last_error"]


def test_bridge_messages_are_kept(conn, connected):
    data = response()
    data["errlist"] = [{"code": "con.auth", "msg": "Chase needs you to sign in again", "conn_id": "c1"}]
    s = simplefin.sync(conn, connected, http=FakeBridge(data=data))
    assert s["messages"] == ["Chase needs you to sign in again"]


def test_settings_page_shows_bank_section(app, auth_client, db_path):
    page = text_of(auth_client.get("/settings"))
    assert "Bank sync (SimpleFIN)" in page and "Setup token" in page
    from budget.db import connect
    c = connect(db_path)
    d = os.path.dirname(db_path)
    simplefin.claim(c, d, SETUP_TOKEN, http=FakeBridge())
    simplefin.sync(c, d, http=FakeBridge())
    page = text_of(auth_client.get("/settings"))
    assert "Sapphire Preferred" in page and "Credit card" in page and "Sync now" in page
    assert "s3cr3t" not in auth_client.get("/settings").get_data(as_text=True)
    assert auth_client.get("/bank/skipped").status_code == 200
    assert auth_client.get("/check").status_code == 200


def test_migration_from_v1_keeps_data(tmp_path):
    """An existing v1 database is upgraded in place, with a safety copy."""
    import sqlite3
    from importlib import resources
    from budget import seed
    from budget.db import ensure_schema
    path = str(tmp_path / "old.sqlite3")
    c = sqlite3.connect(path)
    c.executescript(resources.files("budget").joinpath("schema.sql").read_text())
    seed.seed(c)
    c.execute("INSERT INTO transactions(date, amount_cents, category_id, created_at, updated_at) "
              "VALUES ('2020-12-03', 999, 1, 'x', 'x')")
    c.execute("PRAGMA user_version = 1")
    c.commit()
    c.close()
    ensure_schema(path)
    c = sqlite3.connect(path)
    from budget.db import SCHEMA_VERSION
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT amount_cents, needs_review, external_id FROM transactions").fetchone() == (999, 0, None)
    assert os.path.exists(path + ".pre-migrate-v2")


# ---------------------------------------------------------------- past months

def test_request_always_has_an_explicit_range(conn, connected):
    bridge = FakeBridge()
    simplefin.sync(conn, connected, http=bridge)   # import_from (Dec 1, 2020) is before "today" (Jan 15, 2021)
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(bridge.calls[-1][1]).query)
    start, end = int(q["start-date"][0]), int(q["end-date"][0])
    assert end > start and (end - start) <= 90 * 86400


def test_future_start_date_is_clamped_to_today(conn, connected, freeze):
    freeze(date(2020, 11, 29))
    assert simplefin.sync_window_start(conn, date(2020, 11, 29)) == date(2020, 11, 29)


def test_moving_start_date_earlier_rereads_history(conn, connected):
    simplefin.sync(conn, connected, http=FakeBridge())
    assert conn.execute("SELECT COUNT(*) FROM sfin_seen WHERE reason = 'before the budget start date'").fetchone()[0] == 1
    assert simplefin.set_import_from(conn, date(2020, 11, 1)) is True
    assert logic.get_setting(conn, "sfin_last_success") == ""
    logic.set_setting(conn, "sfin_last_attempt", "")
    s = simplefin.sync(conn, connected, http=FakeBridge())
    assert s["imported"] == 1          # the Nov 20 purchase is added now
    assert conn.execute("SELECT date FROM transactions WHERE raw_description = 'BEFORE START'").fetchone()[0] == "2020-11-20"
    assert simplefin.set_import_from(conn, date(2020, 11, 15)) is False   # moving later doesn't reset


@pytest.mark.parametrize("desc, expected", [
    ("ACH: CAPITAL ONE", ("skip", "credit card payment")),
    ("ACH: APPLECARD GSBANK", ("skip", "credit card payment")),
    ("ACH: DISCOVER CAP ONE", ("skip", "credit card payment")),
    ("CHASE CREDIT CRD AUTOPAY", ("skip", "credit card payment")),
    ("ACH: CAPITAL ONE AUTO LOAN", ("import", None)),          # a car loan, not a card
    ("To Savings - 1234", ("import", "savings")),
    ("To China - 1234", ("skip", "transfer between your accounts")),
    ("From Savings - 1234", ("skip", "transfer between your accounts")),
    ("ACH: DEPT EDUCATION", ("import", None)),
    ("Zelle payment to Landlord Properties", ("import", None)),
    ("TOYOTA FINANCIAL SVCS PAYMENT", ("import", None)),
])
def test_checking_rules_for_bank_wording(desc, expected):
    assert simplefin.classify("checking", desc, 50000) == expected


def test_reclassify_removes_double_counted_card_payments(conn, connected):
    data = {"errlist": [], "connections": [], "accounts": [{"id": "chk1", "name": "Checking", "currency": "USD",
            "balance": "1000", "balance-date": epoch(2020, 12, 10), "transactions": [
                {"id": "a", "posted": epoch(2020, 12, 3), "amount": "-500.00", "description": "ACH: CAPITAL ONE"},
                {"id": "b", "posted": epoch(2020, 12, 4), "amount": "-200.00", "description": "To Savings - 1234"},
                {"id": "c", "posted": epoch(2020, 12, 5), "amount": "-40.00", "description": "ACH: CITY WATER WORKS"}]}]}
    real_classify = simplefin.classify
    try:  # simulate the old, too-narrow rules that let these through
        simplefin.classify = lambda kind, desc, spend: ("import", None)
        simplefin.sync(conn, connected, http=FakeBridge(data=data))
    finally:
        simplefin.classify = real_classify
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 3
    out = simplefin.reclassify(conn)
    assert out == {"removed": 1, "to_savings": 1}
    rows = {r[0]: r[1] for r in conn.execute(
        "SELECT t.raw_description, c.name FROM transactions t JOIN categories c ON c.id = t.category_id")}
    assert rows == {"To Savings - 1234": "Savings", "ACH: CITY WATER WORKS": "Water + sewage"}


def test_resuggest_uses_new_knowledge(conn, connected):
    data = {"errlist": [], "connections": [], "accounts": [{"id": "card1", "name": "Venture X", "currency": "USD",
            "balance": "-10", "balance-date": epoch(2020, 12, 10), "transactions": [
                {"id": "a", "posted": epoch(2020, 12, 3), "amount": "-15.00", "description": "CORNER SHOP 12"},
                {"id": "b", "posted": epoch(2020, 12, 9), "amount": "-9.00", "description": "CORNER SHOP 12"}]}]}
    simplefin.sync(conn, connected, http=FakeBridge(data=data))
    assert logic.needs_review_count(conn) == 2
    from budget import importer
    importer.learn_rule(conn, "CORNER SHOP 12", cat_id(conn, "Groceries"), correction=True)
    assert simplefin.resuggest(conn) == 2 and logic.needs_review_count(conn) == 0


# ---------------------------------------------------------------- pending charges

def _one(conn, data_dir, txs, clear=True):
    if clear:
        logic.set_setting(conn, "sfin_last_attempt", "")
        conn.commit()
    data = {"errlist": [], "connections": [], "accounts": [{"id": "card1", "name": "Venture X", "currency": "USD",
            "balance": "-50", "balance-date": epoch(2020, 12, 10), "transactions": txs}]}
    return simplefin.sync(conn, data_dir, http=FakeBridge(data=data))


def test_pending_then_posted_with_new_id_and_tip(conn, connected):
    s = _one(conn, connected, [{"id": "p1", "posted": 0, "transacted_at": epoch(2020, 12, 5), "pending": True,
                                "amount": "-20.00", "description": "TACO BELL #123"}])
    tx = conn.execute("SELECT * FROM transactions").fetchone()
    assert (s["imported"], tx["pending"], tx["amount_cents"]) == (1, 1, 2000)
    conn.execute("UPDATE transactions SET note = 'lunch w/ Jo', updated_at = 'x' WHERE id = ?", (tx["id"],))
    s = _one(conn, connected, [{"id": "z9", "posted": epoch(2020, 12, 7), "transacted_at": epoch(2020, 12, 5),
                                "amount": "-23.50", "description": "TACO BELL #123"}])
    rows = conn.execute("SELECT * FROM transactions").fetchall()
    assert len(rows) == 1 and s["posted"] == 1 and s["imported"] == 0
    r = rows[0]
    assert (r["pending"], r["amount_cents"], r["external_id"], r["note"]) == (0, 2350, "card1:z9", "lunch w/ Jo")


def test_pending_same_id_posts(conn, connected):
    _one(conn, connected, [{"id": "q1", "posted": 0, "transacted_at": epoch(2020, 12, 5), "pending": True,
                            "amount": "-8.00", "description": "SHEETZ 0001"}])
    _one(conn, connected, [{"id": "q1", "posted": epoch(2020, 12, 6), "amount": "-8.00", "description": "SHEETZ 0001"}])
    r = conn.execute("SELECT * FROM transactions").fetchone()
    assert r["pending"] == 0 and conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


def test_pending_that_disappears_is_removed(conn, connected):
    _one(conn, connected, [{"id": "h1", "posted": 0, "transacted_at": epoch(2020, 12, 5), "pending": True,
                            "amount": "-1.00", "description": "HOTEL HOLD"}])
    s = _one(conn, connected, [])
    assert s["dropped"] == 1 and conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0


def test_pending_and_posted_in_same_response(conn, connected):
    _one(conn, connected, [
        {"id": "a1", "posted": 0, "transacted_at": epoch(2020, 12, 5), "pending": True, "amount": "-12.00",
         "description": "WAWA 0002"},
        {"id": "a2", "posted": epoch(2020, 12, 6), "transacted_at": epoch(2020, 12, 5), "amount": "-12.00",
         "description": "WAWA 0002"}])
    assert tuple(conn.execute("SELECT COUNT(*), MAX(pending) FROM transactions").fetchone()) == (1, 0)


def test_request_asks_for_pending(conn, connected):
    bridge = FakeBridge()
    simplefin.sync(conn, connected, http=bridge)
    assert "pending=1" in bridge.calls[-1][1]


def test_apple_card_payment_wording_is_skipped(conn, connected):
    s = _one(conn, connected, [{"id": "ap1", "posted": epoch(2020, 12, 8), "amount": "320.15",
                                "description": "ACH Deposit Internet transfer from account ending in 1578"}])
    assert s["skipped"] == 1 and s["imported"] == 0


def _metro(tid, day):
    return {"id": tid, "posted": epoch(2020, 12, day), "amount": "-10.00", "description": "METRO CARD TOPUP"}


def test_equal_purchases_days_apart_are_both_kept(conn, connected):
    _one(conn, connected, [_metro("s1", 5)])
    s = _one(conn, connected, [_metro("s1", 5), _metro("s2", 7)])
    assert (s["imported"], s["matched"]) == (1, 0)
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2


def test_equal_purchases_same_day_in_later_sync_are_both_kept(conn, connected):
    _one(conn, connected, [_metro("s1", 5)])
    s = _one(conn, connected, [_metro("s1", 5), _metro("s2", 5)])
    assert (s["imported"], s["matched"]) == (1, 0)


def test_hand_entered_purchase_absorbs_only_one_bank_row(conn, connected):
    add_tx(conn, "2020-12-05", 1000, "Misc", "Metro")
    s = _one(conn, connected, [_metro("s1", 5)])
    assert (s["imported"], s["matched"]) == (0, 1)
    s = _one(conn, connected, [_metro("s1", 5), _metro("s2", 6)])
    assert (s["imported"], s["matched"]) == (1, 0)


def test_reissued_bank_id_is_still_one_purchase(conn, connected):
    _one(conn, connected, [_metro("old", 5)])
    s = _one(conn, connected, [_metro("new", 5)])     # bank dropped the old id
    assert (s["imported"], s["matched"]) == (0, 1)
