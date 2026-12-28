from datetime import date

from budget import logic
from conftest import add_tx, cat_id


def row(summary, name, section="spending"):
    return next(r for r in summary[section] if r["name"] == name)


# ---------------------------------------------------------------- seed data

def test_seeded_budgets(conn):
    dec = logic.limits_for_month(conn, "2020-12")
    jan = logic.limits_for_month(conn, "2021-01")
    assert sum(dec.values()) == 389700       # first month
    assert sum(jan.values()) == 376500       # standard month
    assert dec[cat_id(conn, "Vacation spending")] == 100000
    assert cat_id(conn, "Rent") not in dec   # rent starts in January
    assert logic.limits_for_month(conn, "2021-06") == jan  # standard budget continues
    assert logic.limits_for_month(conn, "2020-11") == {}   # nothing before December


# ---------------------------------------------------------------- statuses

def test_status_thresholds():
    assert logic.status_for(7999, 10000) == "ok"
    assert logic.status_for(8000, 10000) == "close"      # exactly 80%
    assert logic.status_for(9999, 10000) == "close"
    assert logic.status_for(10000, 10000) == "at_limit"  # exactly 100%
    assert logic.status_for(10001, 10000) == "over"
    assert logic.status_for(0, 0) == "ok"
    assert logic.status_for(1, 0) == "over"
    assert logic.status_for(-500, 10000) == "ok"          # net refund


# ---------------------------------------------------------------- totals

def test_month_totals_statuses_reimbursable_and_savings(conn):
    add_tx(conn, "2021-01-03", 30000, "Groceries", "Kroger")
    add_tx(conn, "2021-01-20", -2000, "Groceries", "Kroger refund")       # refund lowers spent
    add_tx(conn, "2021-01-05", 14000, "Dining out")                       # 84.8% -> Close
    add_tx(conn, "2021-01-06", 5000, "Dining out", reimbursable=1)        # not counted
    add_tx(conn, "2021-01-07", 11000, "Entertainment")                    # exactly 100% -> At limit
    add_tx(conn, "2021-01-08", 20000, "Misc")                             # 117% -> Over
    add_tx(conn, "2021-01-15", 30000, "Savings")                          # separate
    add_tx(conn, "2021-01-15", 10000, "Investing")                        # separate
    add_tx(conn, "2021-02-01", 99900, "Misc")                             # different month

    s = logic.month_summary(conn, "2021-01")
    g = row(s, "Groceries")
    assert (g["limit"], g["spent"], g["left"], g["status"]) == (40000, 28000, 12000, "ok")
    d = row(s, "Dining out")
    assert (d["spent"], d["status"]) == (14000, "close")
    assert row(s, "Entertainment")["status"] == "at_limit"
    m = row(s, "Misc")
    assert (m["spent"], m["left"], m["status"]) == (20000, -3000, "over")
    assert row(s, "Rent")["status"] == "ok" and row(s, "Rent")["spent"] == 0

    # Spending budget = the standard month minus savings ($300) and investing ($300).
    assert s["total"]["budget"] == 316500
    # Actual spending + the two monthly set-asides ($97 + $33); savings/investing excluded.
    assert s["total"]["spent"] == 28000 + 14000 + 11000 + 20000 + 9700 + 3300
    assert s["saving_total"] == {"planned": 60000, "moved": 40000}
    assert row(s, "Savings", "saving")["done"] is True
    assert row(s, "Investing", "saving")["done"] is False
    assert all(r["name"] not in ("Savings", "Investing") for r in s["spending"])


def test_set_aside_bill_is_not_counted_twice(conn):
    ins = conn.execute("SELECT * FROM categories WHERE name = 'Car insurance set-aside'").fetchone()
    fee = conn.execute("SELECT * FROM categories WHERE name = 'Card annual fee set-aside'").fetchone()
    add_tx(conn, "2021-03-10", 29000, "Car insurance set-aside", "Progressive")
    add_tx(conn, "2021-02-02", 9500, "Card annual fee set-aside", "Annual fee")

    # Car insurance: $97 set aside in Dec, Jan, Feb and Mar = $388, minus the $290 bill.
    assert logic.setaside_fund(conn, ins, "2021-02") == 9700 * 3
    assert logic.setaside_fund(conn, ins, "2021-03") == 9700 * 4 - 29000

    mar = logic.month_summary(conn, "2021-03")
    r = row(mar, "Car insurance set-aside", "setasides")
    assert (r["limit"], r["spent"], r["fund"], r["status"]) == (9700, 29000, 9800, "ok")
    # March spending counts the $97 set-aside, not the $290 bill.
    assert mar["total"]["spent"] == 9700 + 3300

    # Card fee: $33 Jan + $33 Feb - $95 = -$29 -> Over (fund ran short).
    feb = logic.month_summary(conn, "2021-02")
    f = row(feb, "Card annual fee set-aside", "setasides")
    assert (f["fund"], f["status"]) == (3300 * 2 - 9500, "over")
    assert logic.setaside_fund(conn, fee, "2020-12") == 0  # fee set-aside starts in January


def test_limit_changes_do_not_rewrite_past_months(conn):
    groceries = cat_id(conn, "Groceries")
    jan_period = logic.period_for_month(conn, "2021-01")
    assert logic.period_is_locked(jan_period, "2021-02") is True

    logic.set_limits_from_month(conn, "2021-02", {groceries: 45000})
    conn.commit()
    assert logic.limits_for_month(conn, "2020-12")[groceries] == 15000
    assert logic.limits_for_month(conn, "2021-01")[groceries] == 40000   # unchanged
    assert logic.limits_for_month(conn, "2021-02")[groceries] == 45000
    assert logic.limits_for_month(conn, "2021-09")[groceries] == 45000
    # Every other limit was copied into the new period.
    assert sum(logic.limits_for_month(conn, "2021-02").values()) == 376500 + 5000
    # A second edit in the same month updates that period instead of making another.
    logic.set_limits_from_month(conn, "2021-02", {groceries: 42500})
    conn.commit()
    assert len(logic.periods(conn)) == 3
    assert logic.limits_for_month(conn, "2021-02")[groceries] == 42500


def test_reimbursements(conn):
    a = add_tx(conn, "2021-01-04", 6000, "Dining out", "Dinner for Sam", reimbursable=1)
    add_tx(conn, "2021-01-05", 2500, "Groceries", "For roommate", reimbursable=1, repaid="2021-01-09")
    add_tx(conn, "2021-01-05", 1000, "Dining out", "Lunch")
    owed, total = logic.reimbursements_owed(conn)
    assert [r["id"] for r in owed] == [a] and total == 6000
    s = logic.month_summary(conn, "2021-01")
    assert row(s, "Dining out")["spent"] == 1000           # repaid or not, never counted
    assert row(s, "Groceries")["spent"] == 0
    conn.execute("UPDATE transactions SET reimbursed_on = '2021-01-20' WHERE id = ?", (a,))
    assert logic.reimbursements_owed(conn)[1] == 0
    assert row(logic.month_summary(conn, "2021-01"), "Dining out")["spent"] == 1000


# ---------------------------------------------------------------- paydays

def test_paydays(conn):
    assert logic.paydays_in_month(conn, "2020-12") == [date(2020, 12, 2), date(2020, 12, 16), date(2020, 12, 30)]
    assert logic.paydays_in_month(conn, "2021-01") == [date(2021, 1, 13), date(2021, 1, 27)]
    assert logic.paydays_in_month(conn, "2020-11") == []
    assert logic.next_payday(conn, date(2020, 11, 28)) == date(2020, 12, 2)
    assert logic.next_payday(conn, date(2020, 12, 2)) == date(2020, 12, 2)   # payday today
    assert logic.next_payday(conn, date(2020, 12, 3)) == date(2020, 12, 16)
    extra = [m["summary"]["month"] for m in logic.review_months(conn, "2020-12", "2021-12") if m["extra_payday"]]
    assert extra == ["2020-12", "2021-06", "2021-12"]


def test_moved_and_skipped_paydays(conn):
    conn.execute("INSERT INTO paydays_moved VALUES ('2021-01-13', '2021-01-12')")
    conn.execute("INSERT INTO paydays_moved VALUES ('2021-01-27', NULL)")
    assert logic.paydays_in_month(conn, "2021-01") == [date(2021, 1, 12)]
    assert logic.next_payday(conn, date(2021, 1, 13)) == date(2021, 2, 10)


# ---------------------------------------------------------------- drinks tracker

def test_drinks_tracker_waits_for_january(conn):
    info = logic.drinks_week(conn, date(2020, 12, 20))
    assert info["active"] is False and info["starts"] == date(2021, 1, 1) and info["weekly"] == 1700


def test_drinks_tracker_current_week(conn):
    add_tx(conn, "2021-01-04", 350, "Drinks", "Speedway")    # Monday
    add_tx(conn, "2021-01-09", 1200, "Drinks", "Total Wine")  # Saturday
    add_tx(conn, "2021-01-05", 1000, "Drinks", reimbursable=1)
    add_tx(conn, "2021-01-11", 500, "Drinks")                 # next week
    add_tx(conn, "2021-01-06", 900, "Dining out")                         # other category
    info = logic.drinks_week(conn, date(2021, 1, 6))
    assert (info["week_start"], info["week_end"]) == (date(2021, 1, 4), date(2021, 1, 10))
    assert (info["spent"], info["left"], info["status"]) == (1550, 150, "close")


def test_drinks_first_week_ignores_december(conn):
    add_tx(conn, "2020-12-30", 900, "Drinks")
    add_tx(conn, "2021-01-01", 400, "Drinks")
    info = logic.drinks_week(conn, date(2021, 1, 2))
    assert info["spent"] == 400


def test_drinks_sunday_weeks(conn):
    logic.set_setting(conn, "week_start", "sun")
    add_tx(conn, "2021-01-10", 1800, "Drinks")   # Sunday
    info = logic.drinks_week(conn, date(2021, 1, 12))
    assert info["week_start"] == date(2021, 1, 10)
    assert info["status"] == "over"


# ---------------------------------------------------------------- goals

def _entry(conn, goal, day, balance, owed=0):
    gid = conn.execute("SELECT id FROM goals WHERE name = ?", (goal,)).fetchone()["id"]
    conn.execute("INSERT INTO goal_entries(goal_id, date, balance_cents, cards_owed_cents, created_at) "
                 "VALUES (?, ?, ?, ?, '2021-01-01')", (gid, day, balance, owed))


def test_goals(conn):
    _entry(conn, "Emergency fund", "2020-12-01", 150000)
    _entry(conn, "Emergency fund", "2021-01-10", 500000)
    _entry(conn, "Cash after move-in", "2020-12-31", 250000, 170000)
    goals = {g["goal"]["name"]: g for g in logic.goals_overview(conn, date(2021, 1, 15))}
    ef = goals["Emergency fund"]
    assert (ef["current"], ef["target"], ef["pct"], ef["remaining"], ef["met"]) == (500000, 1000000, 50, 500000, False)
    cash = goals["Cash after move-in"]
    assert (cash["current"], cash["met"], cash["remaining"]) == (80000, False, 20000)
    _entry(conn, "Cash after move-in", "2021-01-02", 250000, 120000)
    cash = {g["goal"]["name"]: g for g in logic.goals_overview(conn, date(2021, 1, 15))}["Cash after move-in"]
    assert (cash["current"], cash["met"]) == (130000, True)
    # The December goal disappears from the dashboard after January.
    names = [g["goal"]["name"] for g in logic.goals_overview(conn, date(2021, 2, 1))]
    assert names == ["Emergency fund"]


# ---------------------------------------------------------------- comparison months

def test_comparison_period_for_past_months(conn):
    standard = conn.execute("SELECT id FROM budget_periods WHERE start_month = '2021-01'").fetchone()[0]
    logic.create_comparison_period(conn, "2020-09", standard)
    add_tx(conn, "2020-10-05", 45000, "Groceries", "Kroger")
    add_tx(conn, "2020-10-09", 14000, "Dining out")
    add_tx(conn, "2020-10-20", 58000, "Car insurance set-aside", "Progressive")   # six-month bill, before the budget
    oct_ = logic.month_summary(conn, "2020-10")
    assert oct_["comparison"] is True
    assert row(oct_, "Groceries")["status"] == "over" and row(oct_, "Groceries")["limit"] == 40000
    assert row(oct_, "Dining out")["status"] == "close"
    ins = row(oct_, "Car insurance set-aside", "setasides")
    assert ins["fund"] is None and ins["spent"] == 58000
    assert oct_["total"]["budget"] == 316500
    # The real budget is untouched: December still starts it, and the October bill doesn't drain the fund.
    assert logic.first_budget_month(conn) == "2020-12"
    assert logic.first_any_month(conn) == "2020-09"
    assert logic.month_summary(conn, "2020-12")["comparison"] is False
    dec = logic.month_summary(conn, "2020-12")
    assert row(dec, "Car insurance set-aside", "setasides")["fund"] == 9700
    assert logic.limits_for_month(conn, "2020-12")[cat_id(conn, "Vacation spending")] == 100000


def test_comparison_period_rules(conn):
    standard = conn.execute("SELECT id FROM budget_periods WHERE start_month = '2021-01'").fetchone()[0]
    import pytest
    with pytest.raises(ValueError):
        logic.create_comparison_period(conn, "2020-12", standard)    # not before the budget
    logic.create_comparison_period(conn, "2020-09", standard)
    with pytest.raises(ValueError):
        logic.create_comparison_period(conn, "2020-10", standard)    # only one
