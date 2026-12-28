"""Find subscriptions and other recurring charges from your transactions."""
from collections import defaultdict
from datetime import timedelta
from statistics import median

from . import dates, importer

CADENCES = [  # (label, typical days, tolerance)
    ("weekly", 7, 2),
    ("every 2 weeks", 14, 3),
    ("monthly", 30, 6),
    ("every 3 months", 91, 12),
    ("every 6 months", 182, 20),
    ("yearly", 365, 30),
]
LOOKBACK_DAYS = 400


def _key(row):
    one, two = importer.merchant_keys(row["raw_description"] or row["place"])
    return two or one or (row["place"] or "").strip().lower()


def _cadence(gaps):
    if not gaps:
        return None, None
    m = median(gaps)
    for label, days, tol in CADENCES:
        if abs(m - days) <= tol and all(abs(g - days) <= tol * 1.6 for g in gaps):
            return label, days
    return None, m


def detect(conn, today):
    """Return recurring charges, newest-first, with typical amount, cadence and next expected date."""
    since = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
    rows = conn.execute(
        "SELECT t.*, c.name AS category_name, c.kind AS category_kind FROM transactions t "
        "JOIN categories c ON c.id = t.category_id "
        "WHERE t.date >= ? AND t.amount_cents > 0 AND t.reimbursable = 0 AND c.kind IN ('spending', 'setaside') "
        "AND c.archived = 0 "
        "ORDER BY t.date", (since,)).fetchall()
    flags = {r["merchant_key"]: r for r in conn.execute("SELECT * FROM subscription_flags")}
    groups = defaultdict(list)
    for r in rows:
        groups[_key(r)].append(r)

    found = []
    for key, rs in groups.items():
        if not key or (key in flags and flags[key]["status"] == "ignore"):
            continue
        is_sub_cat = any(r["category_name"] == "Subscriptions" for r in rs)
        # one charge per day is enough to read the rhythm
        by_day = {}
        for r in rs:
            by_day.setdefault(r["date"], r)
        charges = list(by_day.values())
        days = [dates.parse_date(r["date"]) for r in charges]
        gaps = [(b - a).days for a, b in zip(days, days[1:])]
        amounts = [r["amount_cents"] for r in charges]
        cadence, step = _cadence(gaps)
        steady = max(amounts) - min(amounts) <= max(300, min(amounts) // 4)
        # Outside Subscriptions, two charges can be a coincidence (two eBay orders); require three.
        if cadence and len(charges) >= (2 if is_sub_cat else 3) and (steady or is_sub_cat):
            kind = "fixed" if steady else "varies"
        elif is_sub_cat:
            cadence, kind = ("usage-based" if len(charges) >= 3 else "not enough history"), "varies"
            step = None
        else:
            continue
        last = charges[-1]
        span_months = max(1.0, (days[-1] - days[0]).days / 30.4) if len(days) > 1 else 1.0
        if step and cadence not in ("usage-based", "not enough history"):
            monthly = round(median(amounts[-3:]) * 30.4 / step)
            next_due = days[-1] + timedelta(days=round(step))
        else:
            monthly = round(sum(amounts) / span_months) if len(days) > 1 else amounts[-1]
            next_due = None
        prev = amounts[-2] if len(amounts) > 1 else None
        increase = prev is not None and kind == "fixed" and amounts[-1] > prev + max(100, prev // 10)
        flag = flags.get(key)
        cancelled_since = flag["since"] if flag and flag["status"] == "cancelled" else None
        charged_after_cancel = bool(cancelled_since and last["date"] > cancelled_since)
        found.append({
            "key": key,
            "name": last["place"] or last["raw_description"][:40],
            "category": last["category_name"],
            "is_subscription": is_sub_cat,
            "cadence": cadence,
            "kind": kind,
            "count": len(charges),
            "last_date": days[-1],
            "last_amount": amounts[-1],
            "typical": round(median(amounts)),
            "monthly": monthly,
            "next_due": next_due,
            "overdue": bool(next_due and next_due < today - timedelta(days=5)),
            "increase_from": prev if increase else None,
            "cancelled_since": cancelled_since,
            "charged_after_cancel": charged_after_cancel,
        })
    found.sort(key=lambda x: (not x["is_subscription"], -x["monthly"]))
    return found


def monthly_total(items, subscriptions_only=True):
    return sum(i["monthly"] for i in items
               if (i["is_subscription"] or not subscriptions_only) and not i["cancelled_since"])


def set_flag(conn, key, status, today):
    if status in ("ignore", "cancelled"):
        conn.execute("INSERT INTO subscription_flags(merchant_key, status, since) VALUES (?, ?, ?) "
                     "ON CONFLICT(merchant_key) DO UPDATE SET status = excluded.status, since = excluded.since",
                     (key, status, today.isoformat()))
    else:
        conn.execute("DELETE FROM subscription_flags WHERE merchant_key = ?", (key,))
    conn.commit()
