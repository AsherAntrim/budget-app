import json
import os
from datetime import date

import pytest

from budget import digest, logic, subs
from conftest import add_tx, cat_id


def _monthly(conn, name, cents, days, category="Subscriptions", raw=""):
    for d in days:
        add_tx(conn, d, cents, category, name, source="import", raw=raw or name.upper())


def test_detects_subscriptions_cadence_and_increase(conn):
    _monthly(conn, "Netflix", 1549, ["2020-09-05", "2020-10-05", "2020-11-05"])
    _monthly(conn, "Spotify", 1199, ["2020-09-12", "2020-10-12"])
    _monthly(conn, "Spotify", 1399, ["2020-11-12"])                 # price went up
    _monthly(conn, "YMCA", 2218, ["2020-10-01", "2020-11-01"])
    for d in ["2020-09-03", "2020-09-04", "2020-09-10", "2020-09-29", "2020-10-02", "2020-10-15", "2020-11-01"]:
        add_tx(conn, d, 2100, "Subscriptions", "Anthropic", source="import", raw="ANTHROPIC")
    for d in ["2020-09-02", "2020-09-07", "2020-09-20", "2020-10-11"]:          # irregular snacks: not a subscription
        add_tx(conn, d, 350, "Drinks", "Sheetz", source="import", raw="SHEETZ 0001")
    _monthly(conn, "Landlord", 120000, ["2020-09-01", "2020-10-01", "2020-11-01"], category="Rent", raw="ZELLE LANDLORD")
    items = {i["name"]: i for i in subs.detect(conn, date(2020, 11, 20))}
    n = items["Netflix"]
    assert (n["cadence"], n["kind"], n["typical"], n["next_due"]) == ("monthly", "fixed", 1549, date(2020, 12, 5))
    assert 1500 <= n["monthly"] <= 1600
    assert items["Spotify"]["increase_from"] == 1199
    assert items["Anthropic"]["cadence"] == "usage-based" and items["Anthropic"]["monthly"] > 0
    assert "Sheetz" not in items
    assert items["Landlord"]["is_subscription"] is False          # recurring bill, listed separately
    assert subs.monthly_total(list(items.values())) < 120000


def test_cancelled_subscription_alert(conn):
    _monthly(conn, "Hulu", 1899, ["2020-09-10", "2020-10-10"])
    subs.set_flag(conn, "hulu", "cancelled", date(2020, 10, 20))
    _monthly(conn, "Hulu", 1899, ["2020-11-10"])
    x = next(i for i in subs.detect(conn, date(2020, 11, 11)) if i["name"] == "Hulu")
    assert x["charged_after_cancel"] is True
    subs.set_flag(conn, "hulu", "ignore", date(2020, 11, 11))
    assert all(i["name"] != "Hulu" for i in subs.detect(conn, date(2020, 11, 11)))


# ---------------------------------------------------------------- morning summary

def test_summary_pace_room_and_slow_down(conn, tmp_path):
    # January 2021, morning of the 16th: half the month is gone.
    add_tx(conn, "2021-01-03", 15000, "Dining out", "Chipotle")          # $150 of $165: slow down
    add_tx(conn, "2021-01-04", 5000, "Groceries", "Kroger")              # $50 of $400: room
    add_tx(conn, "2021-01-15", 2350, "Misc", "Target")                   # yesterday
    add_tx(conn, "2021-01-15", 600, "Drinks", "Sheetz")
    add_tx(conn, "2021-01-10", 4000, "Dining out", "Dinner for Sam", reimbursable=1)
    title, msg, priority = digest.build(conn, date(2021, 1, 16), str(tmp_path), str(tmp_path / "nobackups"))
    # title carries the verdict; urgent problems (no backup) flag it with ⚠️
    assert title.startswith("⚠️ ") and "left for 16 days" in title, title
    # lock-screen order: urgent first, then yesterday, then slow down / room
    first = msg.split("\n\n")[0].split("\n")
    assert first[0].startswith("⚠️ No backup yet") and first[1].startswith("Yesterday:"), first
    assert first[2].startswith("<b>Slow down:</b>") and first[3].startswith("<b>Room:</b>"), first
    assert "January 2021" in msg and "flexible spending" in msg
    assert "<b>Slow down:</b> Dining out" in msg
    assert "<b>Room:</b>" in msg and "Groceries: $350 left" in msg
    assert "Yesterday: $29.50 (Target $23.50, Sheetz $6.00)" in msg
    assert "$40.00 waiting to be repaid" in msg
    assert "No backup yet" in msg and priority == 1
    assert "Payday in 11 days" in msg
    assert len(msg) <= digest.MAX_LEN


def test_summary_during_trip_shows_per_day(conn, tmp_path):
    add_tx(conn, "2020-12-15", 30000, "Vacation spending", "Lawson")
    title, msg, _ = digest.build(conn, date(2020, 12, 20), str(tmp_path), str(tmp_path))
    assert "Vacation spending: $700 left for 10 trip days (~$70/day)" in msg
    assert "Vacation: $700 left · ~$70/day" in title, title


class FakePushover:
    def __init__(self, status=200, body=b'{"status":1}'):
        self.status, self.body, self.calls = status, body, []

    def __call__(self, method, url, headers, data):
        self.calls.append((url, data))
        return self.status, self.body


def test_pushover_send_once_per_day(conn, tmp_path):
    d = str(tmp_path)
    assert digest.send_daily(conn, date(2021, 1, 16), d, d, http=FakePushover()) is False   # not set up
    digest.save_creds(d, "apptoken123", "userkey456")
    assert oct(os.stat(os.path.join(d, "pushover.json")).st_mode & 0o777) == "0o600"
    fake = FakePushover()
    assert digest.send_daily(conn, date(2021, 1, 16), d, d, http=fake) is True
    assert digest.send_daily(conn, date(2021, 1, 16), d, d, http=fake) is False            # already sent today
    url, body = fake.calls[0]
    assert url == digest.PUSHOVER_URL and b"token=apptoken123" in body and b"html=1" in body
    assert "apptoken123" not in "\n".join(conn.iterdump())                                   # never in the DB


def test_pushover_errors(tmp_path):
    with pytest.raises(digest.NotifyError, match="didn't accept"):
        digest.validate("bad", "bad", http=FakePushover(400, b'{"status":0,"errors":["application token is invalid"]}'))


def test_summary_and_subscription_pages(auth_client, db_path):
    from budget.db import connect
    c = connect(db_path)
    _monthly(c, "Netflix", 1549, ["2020-11-05", "2020-12-05", "2021-01-05"])
    assert "Netflix" in auth_client.get("/subscriptions").get_data(as_text=True)
    assert "flexible spending" in auth_client.get("/summary").get_data(as_text=True)
    page = auth_client.get("/settings").get_data(as_text=True)
    assert "Morning summary (Pushover)" in page
    resp = auth_client.post("/subscriptions/flag", data={"csrf_token": auth_client.csrf, "key": "netflix",
                                                         "status": "cancelled"})
    assert resp.status_code == 302


def test_generic_words_are_not_learned_alone(conn):
    from budget import importer
    importer.learn_rule(conn, "ACH: DEPT EDUCATION", cat_id(conn, "Misc"))
    keys = {r[0] for r in conn.execute("SELECT merchant_key FROM merchant_rules")}
    assert "dept education" in keys and "dept" not in keys


def test_two_coincidental_charges_are_not_a_bill(conn):
    for d in ["2020-09-13", "2020-09-27"]:
        add_tx(conn, d, 11920, "Misc", "Ebay", source="import", raw="EBAY O*12345")
    assert all(i["name"] != "Ebay" for i in subs.detect(conn, date(2020, 11, 1)))


def test_no_per_day_in_last_days_of_month(conn, tmp_path):
    add_tx(conn, "2021-01-03", 2000, "Groceries", "Kroger")
    _, msg, _ = digest.build(conn, date(2021, 1, 30), str(tmp_path), str(tmp_path))
    assert "Groceries: $380 left" in msg and "/day" not in msg.split("Room:")[-1]


def test_glance_endpoint_needs_token(app, client, tmp_path):
    from budget import create_glance_token
    import os
    data_dir = os.path.dirname(os.path.abspath(app.config["DB_PATH"]))
    assert client.get("/api/glance").status_code == 401                       # disabled: no token file yet
    tok = create_glance_token(data_dir)
    assert oct(os.stat(os.path.join(data_dir, "glance_token")).st_mode & 0o777) == "0o600"
    assert client.get("/api/glance", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = client.get("/api/glance", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and "headline" in r.get_json() and "payday_in_days" in r.get_json()
    assert create_glance_token(data_dir) == tok                                # stable, not rotated


def test_glance_extras_bills_rent_yesterday(conn, tmp_path):
    from budget import digest
    _monthly(conn, "Netflix", 1549, ["2020-11-30", "2020-12-30"])           # due again ~Jan 30
    add_tx(conn, "2021-01-26", 2350, "Misc", "Target")                      # yesterday
    today = date(2021, 1, 27)
    _, msg, _ = digest.build(conn, today, str(tmp_path), str(tmp_path / "nobackups"))
    x = digest.glance_extras(conn, today, msg)
    assert x["yesterday_cents"] == 2350
    assert any(s["name"] == "Rent" and s["due"] == "2021-02-01" for s in x["due_soon"]), x["due_soon"]
    assert any("No backup yet" in u for u in x["urgent"]) and all("<" not in u for u in x["urgent"])
