"""Budget rules: limits by period, statuses, set-asides, paydays, drinks tracker, goals.

Every function takes a sqlite3 connection so it can be tested without Flask.
"""
from datetime import timedelta

from . import dates

STATUS_LABELS = {"ok": "OK", "close": "Close", "at_limit": "At limit", "over": "Over"}
KIND_LABELS = {
    "spending": "Spending",
    "setaside": "Monthly set-aside",
    "savings": "Savings",
    "investing": "Investing",
}


# ---------------------------------------------------------------- settings

def get_setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


# ---------------------------------------------------------------- statuses

def status_for(spent, limit):
    """OK below 80%; Close from 80%; At limit at exactly 100%; Over above 100%."""
    if limit <= 0:
        return "over" if spent > 0 else "ok"
    if spent > limit:
        return "over"
    if spent == limit:
        return "at_limit"
    if spent * 100 >= limit * 80:
        return "close"
    return "ok"


def pct(spent, limit):
    if limit <= 0:
        return 100 if spent > 0 else 0
    return max(0, round(spent * 100 / limit))


# ---------------------------------------------------------------- categories & periods

def categories(conn, include_archived=False):
    sql = "SELECT * FROM categories"
    if not include_archived:
        sql += " WHERE archived = 0"
    return conn.execute(sql + " ORDER BY sort_order, name").fetchall()


def periods(conn):
    return conn.execute("SELECT * FROM budget_periods ORDER BY start_month").fetchall()


def period_for_month(conn, mk):
    return conn.execute(
        "SELECT * FROM budget_periods WHERE start_month <= ? ORDER BY start_month DESC LIMIT 1",
        (mk,),
    ).fetchone()


def period_limits(conn, period_id):
    rows = conn.execute(
        "SELECT category_id, limit_cents FROM period_limits WHERE period_id = ?", (period_id,)
    )
    return {r["category_id"]: r["limit_cents"] for r in rows}


def limits_for_month(conn, mk):
    period = period_for_month(conn, mk)
    return period_limits(conn, period["id"]) if period else {}


def first_budget_month(conn):
    """When your real budget starts (comparison periods for past months don't count)."""
    return conn.execute("SELECT MIN(start_month) FROM budget_periods WHERE is_comparison = 0").fetchone()[0]


def first_any_month(conn):
    """Earliest month with any period, including comparison periods (for Review)."""
    return conn.execute("SELECT MIN(start_month) FROM budget_periods").fetchone()[0]


def create_comparison_period(conn, start_mk, source_period_id):
    """Measure months before the real budget against an existing period's limits.

    The comparison period runs from start_mk until the real budget starts. It never feeds
    set-aside funds and isn't edited like a normal period (delete and recreate instead).
    """
    first = first_budget_month(conn)
    if first is None or start_mk >= first:
        raise ValueError("Comparison months must be before your budget starts.")
    if conn.execute("SELECT 1 FROM budget_periods WHERE start_month = ?", (start_mk,)).fetchone():
        raise ValueError("A period already starts that month.")
    if conn.execute("SELECT 1 FROM budget_periods WHERE start_month < ?", (first,)).fetchone():
        raise ValueError("There's already a comparison period. Delete it first to change it.")
    source = conn.execute("SELECT * FROM budget_periods WHERE id = ?", (source_period_id,)).fetchone()
    if source is None:
        raise ValueError("Pick which budget to compare with.")
    pid = conn.execute(
        "INSERT INTO budget_periods(start_month, label, is_comparison) VALUES (?, ?, 1)",
        (start_mk, f"Before your budget: compared with {source['label'] or 'your budget'}")).lastrowid
    for cid, cents in period_limits(conn, source_period_id).items():
        conn.execute("INSERT INTO period_limits(period_id, category_id, limit_cents) VALUES (?, ?, ?)",
                     (pid, cid, cents))
    return pid


def period_is_locked(period, current_mk):
    """A period that started before the current month is history: never edit it in place."""
    return period["start_month"] < current_mk


def set_limits_from_month(conn, from_mk, new_limits, label=None):
    """Apply limit changes starting at from_mk without touching earlier months.

    If a period already starts at from_mk it is updated; otherwise a new period
    is created at from_mk, copying the limits that were in effect.
    Returns the period id.
    """
    existing = conn.execute(
        "SELECT * FROM budget_periods WHERE start_month = ?", (from_mk,)
    ).fetchone()
    if existing:
        pid = existing["id"]
        if label:
            conn.execute("UPDATE budget_periods SET label = ? WHERE id = ?", (label, pid))
    else:
        base = limits_for_month(conn, from_mk)
        pid = conn.execute(
            "INSERT INTO budget_periods(start_month, label) VALUES (?, ?)",
            (from_mk, label or f"From {dates.month_label(from_mk)}"),
        ).lastrowid
        for cid, cents in base.items():
            conn.execute(
                "INSERT INTO period_limits(period_id, category_id, limit_cents) VALUES (?, ?, ?)",
                (pid, cid, cents),
            )
    for cid, cents in new_limits.items():
        conn.execute(
            "INSERT INTO period_limits(period_id, category_id, limit_cents) VALUES (?, ?, ?) "
            "ON CONFLICT(period_id, category_id) DO UPDATE SET limit_cents = excluded.limit_cents",
            (pid, cid, cents),
        )
    return pid


# ---------------------------------------------------------------- actuals

def actuals_between(conn, start, end):
    """Sum of non-reimbursable amounts per category in [start, end]."""
    rows = conn.execute(
        "SELECT category_id, SUM(amount_cents) AS total FROM transactions "
        "WHERE date BETWEEN ? AND ? AND reimbursable = 0 GROUP BY category_id",
        (start.isoformat(), end.isoformat()),
    )
    return {r["category_id"]: r["total"] for r in rows}


def setaside_fund(conn, category, through_mk, limit_cache=None):
    """Opening balance + every month's set-aside so far - bills paid so far."""
    limit_cache = limit_cache if limit_cache is not None else {}
    first = first_budget_month(conn)
    if not first or through_mk < first:
        return category["setaside_opening_cents"]
    contributed = 0
    for mk in dates.month_iter(first, through_mk):
        if mk not in limit_cache:
            limit_cache[mk] = limits_for_month(conn, mk)
        contributed += limit_cache[mk].get(category["id"], 0)
    # Bills paid before the budget started came out of money you had then, not this fund.
    start, _ = dates.month_bounds(first)
    _, last = dates.month_bounds(through_mk)
    bills = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM transactions "
        "WHERE category_id = ? AND date BETWEEN ? AND ? AND reimbursable = 0",
        (category["id"], start.isoformat(), last.isoformat()),
    ).fetchone()[0]
    return category["setaside_opening_cents"] + contributed - bills


def month_summary(conn, mk, limit_cache=None):
    """Everything the dashboard and review need for one month."""
    limit_cache = limit_cache if limit_cache is not None else {}
    if mk not in limit_cache:
        limit_cache[mk] = limits_for_month(conn, mk)
    limits = limit_cache[mk]
    first, last = dates.month_bounds(mk)
    actual = actuals_between(conn, first, last)
    period = period_for_month(conn, mk)
    comparison = bool(period and period["is_comparison"])

    spending, setasides, saving = [], [], []
    total_budget = total_spent = 0
    save_planned = save_moved = 0
    for c in categories(conn, include_archived=True):
        lim = limits.get(c["id"], 0)
        act = actual.get(c["id"], 0)
        base = {"id": c["id"], "name": c["name"], "kind": c["kind"], "limit": lim, "spent": act}
        if c["kind"] == "spending":
            if lim == 0 and act == 0:
                continue
            row = dict(base, left=lim - act, status=status_for(act, lim), pct=pct(act, lim))
            spending.append(row)
            total_budget += lim
            total_spent += act
        elif c["kind"] == "setaside" and comparison:
            # Before the budget: show the bill against the monthly amount; there is no fund yet.
            if lim == 0 and act == 0:
                continue
            row = dict(base, fund=None, left=None, status="ok", pct=pct(act, lim))
            setasides.append(row)
            total_budget += lim
            total_spent += lim
            continue
        elif c["kind"] == "setaside":
            fund = setaside_fund(conn, c, mk, limit_cache)
            if lim == 0 and act == 0 and fund == 0:
                continue
            # The monthly set-aside is what counts toward spending; the bill itself
            # draws from the fund so it is not counted a second time.
            row = dict(base, fund=fund, left=fund, status="over" if fund < 0 else "ok",
                       pct=pct(act, max(fund + act, 0)))
            setasides.append(row)
            total_budget += lim
            total_spent += lim
        else:
            if lim == 0 and act == 0:
                continue
            row = dict(base, left=lim - act, pct=pct(act, lim), done=act >= lim)
            saving.append(row)
            save_planned += lim
            save_moved += act

    return {
        "month": mk,
        "label": dates.month_label(mk),
        "period": period,
        "comparison": comparison,
        "spending": spending,
        "setasides": setasides,
        "saving": saving,
        "total": {
            "budget": total_budget,
            "spent": total_spent,
            "left": total_budget - total_spent,
            "status": status_for(total_spent, total_budget),
            "pct": pct(total_spent, total_budget),
        },
        "saving_total": {"planned": save_planned, "moved": save_moved},
    }


# ---------------------------------------------------------------- reimbursements

def reimbursements_owed(conn):
    rows = conn.execute(
        "SELECT t.*, c.name AS category_name FROM transactions t JOIN categories c ON c.id = t.category_id "
        "WHERE t.reimbursable = 1 AND t.reimbursed_on IS NULL ORDER BY t.date, t.id"
    ).fetchall()
    return rows, sum(r["amount_cents"] for r in rows)


def split_transaction(conn, tx_id, owed_cents, who, now):
    """Someone owes you part of a purchase: keep your share, add their share as reimbursable.

    The original row keeps its bank link (so it's never re-imported); the two parts add up to the
    charge. Returns the id of the new reimbursable part.
    """
    tx = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    if tx is None:
        raise ValueError("That transaction doesn't exist.")
    if tx["reimbursable"]:
        raise ValueError("This one is already reimbursable as a whole.")
    if not 0 < owed_cents < tx["amount_cents"]:
        raise ValueError("The amount they owe must be more than $0 and less than the whole purchase.")
    who = (who or "Someone").strip()[:40]
    conn.execute("UPDATE transactions SET amount_cents = ?, note = TRIM(note || ' ' || ?), needs_review = 0, "
                 "updated_at = ? WHERE id = ?",
                 (tx["amount_cents"] - owed_cents, f"(split: {who} owes the rest)", now, tx_id))
    return conn.execute(
        "INSERT INTO transactions(date, amount_cents, category_id, place, note, reimbursable, source, "
        "raw_description, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, 'manual', ?, ?, ?)",
        (tx["date"], owed_cents, tx["category_id"], f"{tx['place'] or 'Purchase'} ({who}'s share)",
         f"{who} owes this part of #{tx_id}", tx["raw_description"], now, now)).lastrowid


# ---------------------------------------------------------------- paydays

def pay_schedule(conn):
    anchor = dates.parse_date(get_setting(conn, "payday_anchor", "2020-12-02"))
    interval = int(get_setting(conn, "payday_interval_days", "14"))
    return anchor, max(1, interval)


def paydays_between(conn, start, end):
    anchor, interval = pay_schedule(conn)
    moved = {r[0]: r[1] for r in conn.execute("SELECT scheduled_date, actual_date FROM paydays_moved")}
    lo, hi = start - timedelta(days=45), end + timedelta(days=45)
    if hi < anchor:
        return []
    d = anchor
    if lo > anchor:
        d = anchor + timedelta(days=((lo - anchor).days // interval) * interval)
    found = set()
    step = timedelta(days=interval)
    while d <= hi:
        iso = d.isoformat()
        if iso in moved:
            if moved[iso] is None:
                d += step
                continue
            actual = dates.parse_date(moved[iso])
        else:
            actual = d
        if start <= actual <= end:
            found.add(actual)
        d += step
    return sorted(found)


def paydays_in_month(conn, mk):
    first, last = dates.month_bounds(mk)
    return paydays_between(conn, first, last)


def next_payday(conn, today):
    _, interval = pay_schedule(conn)
    upcoming = paydays_between(conn, today, today + timedelta(days=interval * 3 + 45))
    return upcoming[0] if upcoming else None


# ---------------------------------------------------------------- drinks tracker

def drinks_week(conn, today):
    cat_id = get_setting(conn, "drinks_category_id")
    if not cat_id:
        return None
    weekly = int(get_setting(conn, "drinks_weekly_cents", "1700"))
    start = dates.parse_date(get_setting(conn, "drinks_start", "2021-01-01"))
    week_start = get_setting(conn, "week_start", "mon")
    wstart, wend = dates.week_bounds(today, week_start)
    name_row = conn.execute("SELECT name FROM categories WHERE id = ?", (cat_id,)).fetchone()
    info = {"weekly": weekly, "starts": start, "week_start": wstart, "week_end": wend,
            "category": name_row["name"] if name_row else "Drinks"}
    if today < start:
        return dict(info, active=False)
    eff_start = max(wstart, start)
    spent = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM transactions "
        "WHERE category_id = ? AND date BETWEEN ? AND ? AND reimbursable = 0",
        (cat_id, eff_start.isoformat(), wend.isoformat()),
    ).fetchone()[0]
    return dict(info, active=True, spent=spent, left=weekly - spent,
                status=status_for(spent, weekly), pct=pct(spent, weekly))


# ---------------------------------------------------------------- trips

def active_trip(conn, d):
    return conn.execute(
        "SELECT * FROM trips WHERE start_date <= ? AND end_date >= ? ORDER BY start_date LIMIT 1",
        (d.isoformat(), d.isoformat()),
    ).fetchone()


# ---------------------------------------------------------------- goals

def goals_overview(conn, today, include_hidden=False):
    out = []
    for g in conn.execute("SELECT * FROM goals WHERE archived = 0 ORDER BY sort_order, id"):
        if not include_hidden and g["show_until"] and g["show_until"] < today.isoformat():
            continue
        latest = conn.execute(
            "SELECT * FROM goal_entries WHERE goal_id = ? ORDER BY date DESC, id DESC LIMIT 1",
            (g["id"],),
        ).fetchone()
        item = {"goal": g, "latest": latest, "target": g["target_cents"], "auto": None}
        linked = _linked_balances(conn, g)
        if linked:
            item["auto"] = linked
        if g["kind"] == "balance" and linked:
            current = linked["balance"]
            item.update(current=current, remaining=max(0, g["target_cents"] - current),
                        pct=min(100, pct(max(current, 0), g["target_cents"])), met=current >= g["target_cents"])
        elif g["kind"] == "cash_after_cards" and linked:
            left = linked["cash"] - linked["owed"]
            item.update(cash=linked["cash"], owed=linked["owed"], current=left,
                        remaining=max(0, g["target_cents"] - left),
                        pct=min(100, pct(max(left, 0), g["target_cents"])), met=left >= g["target_cents"])
        elif g["kind"] == "balance":
            current = latest["balance_cents"] if latest else 0
            item.update(current=current, remaining=max(0, g["target_cents"] - current),
                        pct=min(100, pct(current, g["target_cents"])), met=current >= g["target_cents"])
        else:
            cash = latest["balance_cents"] if latest else 0
            owed = latest["cards_owed_cents"] if latest else 0
            left = cash - owed
            item.update(cash=cash, owed=owed, current=left, remaining=max(0, g["target_cents"] - left),
                        pct=min(100, pct(max(left, 0), g["target_cents"])),
                        met=latest is not None and left >= g["target_cents"])
        out.append(item)
    return out


def _linked_balances(conn, goal):
    """Live balances from synced bank accounts, if this goal uses them."""
    if "auto_from_accounts" not in goal.keys() or not goal["auto_from_accounts"]:
        return None
    if goal["kind"] == "balance":
        rows = conn.execute("SELECT * FROM sfin_accounts WHERE goal_id = ? AND kind = 'savings' "
                            "AND balance_cents IS NOT NULL", (goal["id"],)).fetchall()
        if not rows:
            return None
        return {"balance": sum(r["balance_cents"] for r in rows), "accounts": rows,
                "as_of": max(r["balance_date"] or "" for r in rows)}
    rows = conn.execute("SELECT * FROM sfin_accounts WHERE kind IN ('checking', 'credit') "
                        "AND balance_cents IS NOT NULL").fetchall()
    if not rows:
        return None
    cash = sum(r["balance_cents"] for r in rows if r["kind"] == "checking")
    # SimpleFIN reports what you owe on a card as a negative balance.
    owed = sum(max(0, -r["balance_cents"]) for r in rows if r["kind"] == "credit")
    return {"cash": cash, "owed": owed, "accounts": rows, "as_of": max(r["balance_date"] or "" for r in rows)}


def needs_review_count(conn):
    try:
        return conn.execute("SELECT COUNT(*) FROM transactions WHERE needs_review = 1").fetchone()[0]
    except Exception:
        return 0


# ---------------------------------------------------------------- review

def review_months(conn, start_mk, end_mk):
    cache = {}
    out = []
    for mk in dates.month_iter(start_mk, end_mk):
        summary = month_summary(conn, mk, cache)
        pays = paydays_in_month(conn, mk)
        out.append({"summary": summary, "paydays": pays, "extra_payday": len(pays) >= 3})
    return out
