"""The morning summary: how the month is going, where there's room, what to slow down on,
and anything that needs attention. Sent through Pushover.

Credentials (an application token and your user key from pushover.net) are kept in
data/pushover.json (mode 600), never in the database, backups or code.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import re
from datetime import datetime, timedelta

from . import backup, dates, logic, simplefin, subs
from .money import fmt, fmt_whole

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
PUSHOVER_VALIDATE_URL = "https://api.pushover.net/1/users/validate.json"
MAX_LEN = 1024
# Bills that land once a month; pace doesn't apply to them.
FIXED = {"Rent", "Gas (home heating)", "Electric", "Water + sewage", "Renter's insurance", "Internet", "Giving",
         "Subscriptions", "Car payment", "Move-in", "Vacation lodging", "Student loans"}


class NotifyError(Exception):
    pass


# ---------------------------------------------------------------- credentials

def _cred_path(data_dir):
    return os.path.join(data_dir, "pushover.json")


def load_creds(data_dir):
    try:
        with open(_cred_path(data_dir)) as f:
            c = json.load(f)
        return c if c.get("token") and c.get("user") else None
    except (OSError, ValueError):
        return None


def save_creds(data_dir, token, user):
    path = _cred_path(data_dir)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"token": token.strip(), "user": user.strip()}, f)
    os.replace(tmp, path)


def remove_creds(data_dir):
    try:
        os.remove(_cred_path(data_dir))
    except FileNotFoundError:
        pass


def _post(url, fields, http=None):
    body = urllib.parse.urlencode(fields).encode()
    if http:
        return http("POST", url, {"Content-Type": "application/x-www-form-urlencoded"}, body)
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"User-Agent": simplefin.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise NotifyError(f"Couldn't reach Pushover: {getattr(e, 'reason', e)}") from None


def validate(token, user, http=None):
    status, body = _post(PUSHOVER_VALIDATE_URL, {"token": token, "user": user}, http)
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        data = {}
    if status != 200 or data.get("status") != 1:
        errs = "; ".join(data.get("errors") or []) or f"HTTP {status}"
        raise NotifyError(f"Pushover didn't accept those keys: {errs}")


def send(data_dir, title, message, priority=0, url=None, http=None):
    creds = load_creds(data_dir)
    if not creds:
        raise NotifyError("Pushover isn't set up.")
    fields = {"token": creds["token"], "user": creds["user"], "title": title[:250],
              "message": message[:MAX_LEN], "priority": priority, "html": 1}
    if url:
        fields.update(url=url, url_title="Open budget")
    status, body = _post(PUSHOVER_URL, fields, http)
    if status != 200:
        try:
            errs = "; ".join(json.loads(body).get("errors") or [])
        except ValueError:
            errs = ""
        raise NotifyError(f"Pushover returned HTTP {status}. {errs}".strip())


# ---------------------------------------------------------------- the summary

def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def build(conn, today, data_dir, backup_dir):
    """Return (title, html_message, priority)."""
    mk = dates.month_of(today)
    s = logic.month_summary(conn, mk)
    first, last = dates.month_bounds(mk)
    dim = last.day
    days_left = dim - today.day + 1                  # including today
    elapsed = (today.day - 1) / dim                  # morning: today hasn't happened yet
    alerts, slow, room, lines = [], [], [], []

    # ---- needs attention
    bank = simplefin.status(conn, data_dir)
    if bank["connected"] and bank["last_error"]:
        alerts.append(f"⚠️ Bank sync: {_esc(bank['last_error'])}")
    elif bank["connected"] and bank["last_success"]:
        age = dates.now() - datetime.fromisoformat(bank["last_success"])
        if age > timedelta(hours=26):
            alerts.append(f"⚠️ Bank sync hasn't worked in {age.days or 1} day(s)")
    for m in (bank.get("result") or {}).get("messages", [])[:2]:
        alerts.append(f"⚠️ SimpleFIN: {_esc(m)}")
    bstat = backup.read_status(backup_dir)
    if not bstat or not bstat.get("ok"):
        alerts.append("⚠️ Last backup failed" if bstat else "⚠️ No backup yet")
    elif dates.now() - datetime.fromisoformat(bstat["at"]) > timedelta(hours=36):
        alerts.append("⚠️ No backup in over a day")
    n_check = logic.needs_review_count(conn)
    if n_check:
        alerts.append(f"🗂 {n_check} purchase{'s' if n_check != 1 else ''} to check")
    owed_rows, owed = logic.reimbursements_owed(conn)
    if owed_rows:
        oldest = (today - dates.parse_date(owed_rows[0]["date"])).days
        alerts.append(f"💸 {fmt(owed)} waiting to be repaid ({len(owed_rows)} item{'s' if len(owed_rows) != 1 else ''}"
                      f"{f', oldest {oldest} days' if oldest >= 14 else ''})")
    recurring = subs.detect(conn, today)
    for x in recurring:
        if x["charged_after_cancel"]:
            alerts.append(f"🚫 {_esc(x['name'])} charged {fmt(x['last_amount'])} after you cancelled it")
        elif x["increase_from"] and (today - x["last_date"]).days <= 7:
            alerts.append(f"📈 {_esc(x['name'])} went up: {fmt(x['increase_from'])} → {fmt(x['last_amount'])}")
    due = [x for x in recurring if x["is_subscription"] and not x["cancelled_since"] and x["next_due"]
           and today <= x["next_due"] <= today + timedelta(days=3)]
    if due:
        alerts.append("🔁 Coming up: " + ", ".join(
            f"{_esc(x['name'])} {fmt(x['typical'])} {dates.short_date(x['next_due']).split(', ')[1]}" for x in due[:4]))

    # ---- yesterday
    y = today - timedelta(days=1)
    yrows = conn.execute(
        "SELECT t.amount_cents, t.place, t.pending FROM transactions t JOIN categories c ON c.id = t.category_id "
        "WHERE t.date = ? AND t.reimbursable = 0 AND c.kind IN ('spending', 'setaside') ORDER BY t.amount_cents DESC",
        (y.isoformat(),)).fetchall()
    if yrows:
        top = ", ".join(f"{_esc(r['place'] or '?')} {fmt(r['amount_cents'])}" for r in yrows[:3])
        lines.append(f"Yesterday: {fmt(sum(r['amount_cents'] for r in yrows))} ({top}"
                     f"{' …' if len(yrows) > 3 else ''})")
    else:
        lines.append("Yesterday: no spending")

    # ---- pace of flexible spending
    trip = logic.active_trip(conn, today)
    trip_title = None
    flex_budget = flex_spent = 0
    for r in s["spending"]:
        if r["name"] in FIXED or r["limit"] <= 0:
            continue
        name = _esc(r["name"])
        left = r["limit"] - r["spent"]
        if trip and r["id"] == trip["spending_category_id"]:
            trip_days_left = (dates.parse_date(trip["end_date"]) - today).days + 1
            per_day = left / max(1, trip_days_left)
            lines.append(f"✈️ {name}: {fmt_whole(left)} left for {trip_days_left} trip days (~{fmt_whole(per_day)}/day)")
            trip_name = r["name"].replace(" spending", "")
            trip_title = (f"✈️ {trip_name}: over by {fmt_whole(-left)}" if left < 0 else
                          f"✈️ {trip_name}: {fmt_whole(left)} left · ~{fmt_whole(per_day)}/day")
            continue
        flex_budget += r["limit"]
        flex_spent += r["spent"]
        expected = r["limit"] * elapsed
        per_day = left / days_left
        daily = days_left > 3  # a per-day figure is silly in the last few days of a month
        if r["status"] == "over":
            slow.append(f"{name} over by {fmt_whole(-left)}")
        elif r["status"] in ("at_limit", "close") or (r["spent"] > expected * 1.2 and r["spent"] - expected >= 1000):
            slow.append(f"{name}: {fmt_whole(left)} left" + (f" (~{fmt(per_day)}/day)" if daily else ""))
        elif r["spent"] < expected * 0.75 and left >= 2000:
            room.append(f"{name}: {fmt_whole(left)} left" + (f" (~{fmt_whole(per_day)}/day)" if daily else ""))

    # The lock screen shows the title + the first few lines, so the title carries the verdict.
    title = f"💰 Budget · {dates.short_date(today)}"
    details = []
    if flex_budget:
        pace = flex_spent / flex_budget if flex_budget else 0
        flex_left = flex_budget - flex_spent
        verdict = ("on track" if abs(pace - elapsed) <= 0.08 else
                   "ahead of pace, ease up" if pace > elapsed else "under pace, nice")
        if flex_left < 0:
            title = f"🔴 Over budget by {fmt_whole(-flex_left)}"
        elif pace > elapsed + 0.08:
            title = f"🟠 Spending fast · {fmt_whole(flex_left)} left for {days_left} days"
        else:
            title = f"🟢 {'On track' if pace >= elapsed - 0.08 else 'Under pace'} · {fmt_whole(flex_left)} left for {days_left} days"
        details.append(f"<b>{s['label']}</b>: flexible spending {fmt_whole(flex_spent)} of {fmt_whole(flex_budget)} "
                       f"({round(pace * 100)}%) with {round(elapsed * 100)}% of the month gone, {verdict}. "
                       f"Total incl. bills {fmt_whole(s['total']['spent'])} of {fmt_whole(s['total']['budget'])}.")
    if trip_title:
        title = trip_title          # during a trip, trip money is what matters day to day
    if s.get("comparison"):
        details.insert(0, "<i>Your budget starts December 1; this month is compared with the standard budget.</i>")

    drinks = logic.drinks_week(conn, today)
    if drinks and drinks["active"]:
        lines.append(f"🥤 {_esc(drinks['category'])} this week: {fmt(drinks['spent'])} of {fmt_whole(drinks['weekly'])}"
                     f"{' (over)' if drinks['status'] == 'over' else ''}")

    nxt = logic.next_payday(conn, today)
    if nxt:
        dleft = (nxt - today).days
        lines.append("💵 Payday today" if dleft == 0 else f"💵 Payday in {dleft} day{'s' if dleft != 1 else ''}")
    for g in logic.goals_overview(conn, today):
        if g["goal"]["kind"] == "cash_after_cards" and (g.get("latest") or g.get("auto")):
            lines.append(f"🎯 {_esc(g['goal']['name'])}: {fmt_whole(g['current'])} vs {fmt_whole(g['target'])} goal"
                         f"{' ✓' if g['met'] else ''}")
        elif g["goal"]["kind"] == "balance" and (g.get("latest") or g.get("auto")):
            lines.append(f"🎯 {_esc(g['goal']['name'])}: {g['pct']}% ({fmt_whole(g['current'])})")

    # Order = what you can read on the lock screen first:
    # urgent problems → yesterday → slow down / room → other to-dos → trip/payday/goals → full breakdown.
    urgent = [a for a in alerts if a.startswith(("⚠️", "🚫"))]
    other = [a for a in alerts if a not in urgent]
    yesterday = lines.pop(0)                     # always the "Yesterday: …" line
    top = urgent + [yesterday]
    if slow:
        top.append("<b>Slow down:</b> " + "; ".join(slow))
    if room:
        top.append("<b>Room:</b> " + "; ".join(room))
    parts = ["\n".join(top)]
    if other:
        parts.append("\n".join(other))
    if lines:
        parts.append("\n".join(lines))
    if details:
        parts.append("\n".join(details))
    msg = "\n\n".join(parts)
    if len(msg) > MAX_LEN:
        msg = msg[:MAX_LEN - 1] + "…"
    priority = 1 if urgent else 0
    if urgent:
        title = "⚠️ " + title.split(" ", 1)[1]   # flag it, keep the money verdict
    return title, msg, priority


def glance_extras(conn, today, msg):
    """Small, read-only facts for the bedside screen: bills due soon, yesterday's spending, urgent warnings.

    `msg` is the already-built morning summary (its first block holds the urgent ⚠️/🚫 lines).
    Amounts are in cents; dates are ISO strings.
    """
    soon = []
    for x in subs.detect(conn, today):
        if x["cancelled_since"] or not x["next_due"]:
            continue
        if today <= x["next_due"] <= today + timedelta(days=3):
            soon.append({"name": x["name"], "amount_cents": x["typical"], "due": x["next_due"].isoformat()})
    # Rent: the budget knows next month's rent even before any payment has been seen.
    if today.day >= 26:
        nxt_mk = dates.add_months(dates.month_of(today), 1)
        for r in logic.month_summary(conn, nxt_mk)["spending"]:
            if r["name"].lower() == "rent" and r["limit"] > 0 and not any("rent" in s["name"].lower() for s in soon):
                first, _ = dates.month_bounds(nxt_mk)
                soon.append({"name": "Rent", "amount_cents": r["limit"], "due": first.isoformat()})
    soon.sort(key=lambda s: s["due"])
    y = today - timedelta(days=1)
    spent_y = conn.execute(
        "SELECT COALESCE(SUM(t.amount_cents), 0) FROM transactions t JOIN categories c ON c.id = t.category_id "
        "WHERE t.date = ? AND t.reimbursable = 0 AND c.kind IN ('spending', 'setaside')", (y.isoformat(),)).fetchone()[0]
    urgent = [line for line in msg.split("\n\n")[0].split("\n") if line.startswith(("⚠️", "🚫"))]
    plain = [re.sub(r"<[^>]+>", "", u).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">") for u in urgent]
    return {"due_soon": soon[:4], "yesterday_cents": spent_y, "urgent": plain[:2],
            "to_check": logic.needs_review_count(conn)}


def app_url(conn):
    return logic.get_setting(conn, "app_url", "") or None


def send_daily(conn, today, data_dir, backup_dir, http=None, force=False):
    """Send today's summary once. Returns True if sent."""
    if not load_creds(data_dir):
        return False
    if not force and logic.get_setting(conn, "digest_last_sent", "") == today.isoformat():
        return False
    title, msg, priority = build(conn, today, data_dir, backup_dir)
    send(data_dir, title, msg, priority, url=app_url(conn), http=http)
    logic.set_setting(conn, "digest_last_sent", today.isoformat())
    logic.set_setting(conn, "digest_last_error", "")
    conn.commit()
    return True
