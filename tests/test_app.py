import gzip
import io
import os
from datetime import date

from budget import backup
from budget.db import connect
from conftest import PASSWORD, add_tx, cat_id, csrf_of, text_of


# ---------------------------------------------------------------- auth & security

def test_pages_require_login(client):
    for path in ("/", "/add", "/transactions", "/import", "/goals", "/review", "/settings",
                 "/export/transactions.csv", "/settings/backup/latest"):
        resp = client.get(path)
        assert resp.status_code == 302 and "/login" in resp.headers["Location"], path
    assert client.get("/healthz").status_code == 200


def test_wrong_password_and_lockout(client):
    token = csrf_of(client)
    for _ in range(5):
        assert client.post("/login", data={"username": "demo", "password": "nope", "csrf_token": token}).status_code == 401
    resp = client.post("/login", data={"username": "demo", "password": PASSWORD, "csrf_token": token})
    assert resp.status_code == 429      # locked out even with the right password


def test_password_is_scrypt_hashed(app, db_path):
    c = connect(db_path)
    h = c.execute("SELECT password_hash FROM users").fetchone()[0]
    assert h.startswith("scrypt:") and PASSWORD not in h


def test_csrf_is_required(auth_client):
    resp = auth_client.post("/add", data={"amount": "5", "category": "1"})
    assert resp.status_code == 400


def test_open_redirect_blocked(client):
    token = csrf_of(client)
    resp = client.post("/login?next=https://evil.example/", data={"username": "demo", "password": PASSWORD,
                                                                   "csrf_token": token})
    assert resp.headers["Location"] == "/"


def test_security_headers_and_no_third_party_assets(auth_client):
    resp = auth_client.get("/")
    csp = resp.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "script-src 'self'" in csp
    assert resp.headers["X-Frame-Options"] == "DENY"
    html = resp.get_data(as_text=True)
    assert "http://" not in html and "https://" not in html


def test_changing_password_signs_out_other_sessions(app, auth_client):
    other = app.test_client()
    token = csrf_of(other)
    other.post("/login", data={"username": "demo", "password": PASSWORD, "csrf_token": token})
    assert other.get("/").status_code == 200
    new = "a much better passphrase 2021"
    auth_client.post("/settings/password", data={"current": PASSWORD, "new": new, "confirm": new,
                                                 "csrf_token": auth_client.csrf})
    assert auth_client.get("/").status_code == 200
    assert other.get("/").status_code == 302


# ---------------------------------------------------------------- quick add, dashboard, transactions

def test_quick_add_shows_on_dashboard(auth_client, db_path):
    c = connect(db_path)
    groceries = cat_id(c, "Groceries")
    resp = auth_client.post("/add", data={"amount": "$45.50", "category": groceries, "place": "Kroger",
                                          "date": "2021-01-10", "csrf_token": auth_client.csrf})
    assert resp.status_code == 302
    page = text_of(auth_client.get("/"))
    assert "January 2021" in page
    assert "$45.50 of $400" in page and "$354.50 left" in page
    # Learned the place for next time.
    resp = auth_client.get("/api/suggest?place=kroger")
    assert resp.get_json()["category_id"] == groceries


def test_quick_add_validation(auth_client):
    resp = auth_client.post("/add", data={"amount": "abc", "csrf_token": auth_client.csrf})
    assert resp.status_code == 400
    assert "isn't a valid amount" in text_of(resp) and "Pick a category" in text_of(resp)


def test_quick_add_defaults_to_today(auth_client, db_path):
    c = connect(db_path)
    auth_client.post("/add", data={"amount": "3", "category": cat_id(c, "Misc"), "csrf_token": auth_client.csrf})
    assert c.execute("SELECT date FROM transactions").fetchone()[0] == "2021-01-15"


def test_dashboard_statuses_payday_and_drinks(auth_client, db_path):
    c = connect(db_path)
    add_tx(c, "2021-01-05", 14000, "Dining out")
    add_tx(c, "2021-01-07", 11000, "Entertainment")
    add_tx(c, "2021-01-08", 20000, "Misc")
    add_tx(c, "2021-01-12", 1600, "Drinks")
    page = text_of(auth_client.get("/"))
    assert "Dining out Close" in page and "Entertainment At limit" in page and "Misc Over" in page
    assert "$30.00 over" in page
    assert "Next payday" in page and "12 days" in page          # Jan 15 -> Jan 27
    assert "$16.00 of $17" in page


def test_dashboard_highlights_three_paydays(auth_client):
    page = text_of(auth_client.get("/?m=2020-12"))
    assert "3 paydays this month" in page and "2, 16, 30" in page
    assert "Vacation spending" in page and "Move-in" in page


def test_edit_delete_and_repaid(auth_client, db_path):
    c = connect(db_path)
    tid = add_tx(c, "2021-01-04", 6000, "Dining out", "Dinner")
    resp = auth_client.post(f"/tx/{tid}/edit", data={
        "amount": "60", "category": cat_id(c, "Dining out"), "date": "2021-01-04", "place": "Dinner for Sam",
        "note": "", "reimbursable": "on", "csrf_token": auth_client.csrf})
    assert resp.status_code == 302
    assert "Waiting to be repaid" in text_of(auth_client.get("/"))
    assert "$0.00 of $165" in text_of(auth_client.get("/"))
    auth_client.post(f"/tx/{tid}/repaid", data={"csrf_token": auth_client.csrf})
    assert c.execute("SELECT reimbursed_on FROM transactions WHERE id = ?", (tid,)).fetchone()[0] == "2021-01-15"
    assert "Waiting to be repaid" not in text_of(auth_client.get("/"))
    auth_client.post(f"/tx/{tid}/delete", data={"csrf_token": auth_client.csrf})
    assert c.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0


def test_transaction_search_and_filters(auth_client, db_path):
    c = connect(db_path)
    add_tx(c, "2021-01-04", 1234, "Groceries", "Aldi")
    add_tx(c, "2021-01-05", 999, "Dining out", "Chipotle", reimbursable=1)
    add_tx(c, "2020-12-20", 5000, "Vacation spending", "Lawson")
    assert "Aldi" in text_of(auth_client.get("/transactions?q=aldi"))
    assert "Aldi" in text_of(auth_client.get("/transactions?q=12.34"))
    page = text_of(auth_client.get("/transactions?flag=owed"))
    assert "Chipotle" in page and "Aldi" not in page
    page = text_of(auth_client.get("/transactions?month=2020-12"))
    assert "Lawson" in page and "Aldi" not in page


# ---------------------------------------------------------------- import

def test_import_flow(auth_client, db_path):
    c = connect(db_path)
    add_tx(c, "2021-01-09", 4567, "Groceries", "Kroger")
    csv_text = ("Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
                "01/10/2021,01/11/2021,KROGER #543 CINCINNATI OH,Groceries,Sale,-45.67,\n"
                "01/12/2021,01/13/2021,CHIPOTLE 2231,Food & Drink,Sale,-11.80,\n"
                "01/14/2021,01/14/2021,Payment Thank You-Mobile,,Payment,500.00,\n")
    resp = auth_client.post("/import", data={"csrf_token": auth_client.csrf,
                                             "file": (io.BytesIO(csv_text.encode()), "chase.csv")},
                            content_type="multipart/form-data")
    assert resp.status_code == 302
    preview_url = resp.headers["Location"]
    page = text_of(auth_client.get(preview_url))
    assert "Likely duplicate of $45.67 at Kroger" in page and "Card payment" in page
    bid = int(preview_url.rstrip("/").split("/")[-1])
    resp = auth_client.post(f"/import/{bid}/confirm", data={
        "csrf_token": auth_client.csrf, "include": ["2"], "cat_2": str(cat_id(c, "Dining out"))})
    assert resp.status_code == 302
    rows = c.execute("SELECT place, amount_cents, source FROM transactions ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("Kroger", 4567, "manual"), ("Chipotle", 1180, "import")]


# ---------------------------------------------------------------- settings, review, export

def test_editing_limits_in_effect_keeps_past_months(auth_client, db_path, freeze):
    freeze(date(2021, 2, 15))
    c = connect(db_path)
    jan = c.execute("SELECT id FROM budget_periods WHERE start_month = '2021-01'").fetchone()[0]
    form = {f"limit_{cid}": f"{cents / 100:.2f}" for cid, cents in
            c.execute("SELECT category_id, limit_cents FROM period_limits WHERE period_id = ?", (jan,))}
    form[f"limit_{cat_id(c, 'Groceries')}"] = "450"
    form["csrf_token"] = auth_client.csrf
    assert auth_client.post(f"/settings/periods/{jan}", data=form).status_code == 302
    assert "$0.00 of $400" in text_of(auth_client.get("/?m=2021-01"))
    assert "$0.00 of $450" in text_of(auth_client.get("/?m=2021-02"))


def test_review_and_csv_exports(auth_client, db_path):
    c = connect(db_path)
    add_tx(c, "2021-01-04", 2500, "Groceries", "=HYPERLINK(\"x\")")
    page = text_of(auth_client.get("/review?from=2020-12&to=2021-01"))
    assert "December 2020" in page and "3 paydays" in page and "January 2021" in page
    csv_resp = auth_client.get("/export/transactions.csv")
    body = csv_resp.get_data(as_text=True)
    assert csv_resp.mimetype == "text/csv"
    assert body.startswith("date,amount,category")
    assert "'=HYPERLINK" in body        # formula neutralized
    review = auth_client.get("/export/review.csv?from=2021-01&to=2021-01").get_data(as_text=True)
    assert "2021-01,Groceries,spending,400.00,25.00,375.00,OK" in review
    assert "2021-01,TOTAL SPENDING" in review


def test_settings_pages_render(auth_client, db_path):
    c = connect(db_path)
    for path in ("/settings", "/goals", "/import", "/more", "/add"):
        assert auth_client.get(path).status_code == 200, path
    pid = c.execute("SELECT id FROM budget_periods LIMIT 1").fetchone()[0]
    assert auth_client.get(f"/settings/periods/{pid}").status_code == 200


def test_goal_entry(auth_client, db_path):
    c = connect(db_path)
    gid = c.execute("SELECT id FROM goals WHERE name = 'Emergency fund'").fetchone()[0]
    auth_client.post(f"/goals/{gid}/entry", data={"balance": "5000", "date": "2021-01-10",
                                                  "csrf_token": auth_client.csrf})
    page = text_of(auth_client.get("/goals"))
    assert "$5,000.00 of $10,000" in page and "50%" in page


# ---------------------------------------------------------------- backups

def test_backup_and_restore_round_trip(app, db_path, tmp_path):
    c = connect(db_path)
    add_tx(c, "2021-01-04", 1111, "Groceries", "Before backup")
    c.close()
    bdir = str(tmp_path / "backups")
    path = backup.make_backup(db_path, bdir)
    ok, details = backup.verify_backup(path)
    assert ok and details["transactions"] == 1 and details["users"] == 1
    assert backup.read_status(bdir)["ok"] is True

    c = connect(db_path)
    add_tx(c, "2021-01-05", 2222, "Groceries", "After backup")
    c.close()
    backup.restore(path, db_path)
    c = connect(db_path)
    assert [r[0] for r in c.execute("SELECT place FROM transactions")] == ["Before backup"]
    files = os.listdir(os.path.dirname(db_path))
    assert any(n.startswith("budget.sqlite3.pre-restore-") for n in files)
    assert not any(n.startswith(".restore") for n in files)


def test_corrupt_backup_is_rejected(tmp_path, db_path):
    bad = tmp_path / "budget-20210101-000000.sqlite3.gz"
    with gzip.open(bad, "wb") as f:
        f.write(b"not a database")
    ok, _ = backup.verify_backup(str(bad))
    assert ok is False
    try:
        backup.restore(str(bad), db_path)
        raise AssertionError("restore should refuse")
    except RuntimeError:
        pass


def test_prune_keeps_daily_and_monthly(tmp_path):
    from datetime import datetime, timedelta
    d = tmp_path / "b"
    d.mkdir()
    start = datetime(2020, 1, 1, 3, 15)
    for i in range(400):
        (d / f"budget-{(start + timedelta(days=i)).strftime('%Y%m%d-%H%M%S')}.sqlite3.gz").write_bytes(b"x")
    backup.prune(str(d))
    left = sorted(os.listdir(d))
    # 30 newest days, plus the newest backup of each of the 12 newest months; the two most
    # recent months are already among the 30 days, so 10 extra.
    assert len(left) == 30 + 10


def test_comparison_months_on_dashboard_and_review(auth_client, db_path):
    c = connect(db_path)
    standard = c.execute("SELECT id FROM budget_periods WHERE start_month = '2021-01'").fetchone()[0]
    resp = auth_client.post("/settings/periods/compare", data={"csrf_token": auth_client.csrf,
                                                               "start_month": "2020-10", "source": standard})
    assert resp.status_code == 302
    add_tx(c, "2020-11-03", 50000, "Groceries", "Kroger")
    page = text_of(auth_client.get("/?m=2020-11"))
    assert "compared with your standard budget" in page and "Groceries Over" in page
    page = text_of(auth_client.get("/review?from=2020-10&to=2020-12"))
    assert "Comparison" in page and "October 2020" in page
    pid = c.execute("SELECT id FROM budget_periods WHERE is_comparison = 1").fetchone()[0]
    assert auth_client.post(f"/settings/periods/{pid}", data={"csrf_token": auth_client.csrf}).status_code == 302
    assert c.execute("SELECT COUNT(*) FROM budget_periods").fetchone()[0] == 3     # edit refused, nothing added
    auth_client.post(f"/settings/periods/{pid}/delete", data={"csrf_token": auth_client.csrf})
    assert c.execute("SELECT COUNT(*) FROM budget_periods").fetchone()[0] == 2


def test_split_with_someone(auth_client, db_path):
    c = connect(db_path)
    tid = add_tx(c, "2020-11-19", 50000, "Vacation lodging", "Airbnb")
    resp = auth_client.post(f"/tx/{tid}/split", data={"csrf_token": auth_client.csrf, "who": "Sam", "owed": "250.00"})
    assert resp.status_code == 302
    rows = c.execute("SELECT amount_cents, reimbursable, place FROM transactions ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(25000, 0, "Airbnb"), (25000, 1, "Airbnb (Sam's share)")]
    page = text_of(auth_client.get("/?m=2020-11"))
    assert "Waiting to be repaid" in page and "$250.00" in page
    bad = auth_client.post(f"/tx/{tid}/split", data={"csrf_token": auth_client.csrf, "who": "Sam", "owed": "999"})
    assert bad.status_code == 302 and c.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
