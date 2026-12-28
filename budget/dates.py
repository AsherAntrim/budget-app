"""Date helpers. The app's clock is America/New_York regardless of the server's timezone."""
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

APP_TZ = ZoneInfo(os.environ.get("BUDGET_TZ", "America/New_York"))

MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def now():
    return datetime.now(APP_TZ)


def today():
    return now().date()


def now_iso():
    return now().isoformat(timespec="seconds")


def parse_date(value):
    """Parse YYYY-MM-DD. Raises ValueError."""
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def month_of(d):
    return f"{d.year:04d}-{d.month:02d}"


def parse_month(value):
    """Validate YYYY-MM and return it normalized. Raises ValueError."""
    s = str(value).strip()
    y, m = s.split("-")
    y, m = int(y), int(m)
    if not (1 <= m <= 12 and 1900 <= y <= 2999):
        raise ValueError("bad month")
    return f"{y:04d}-{m:02d}"


def month_bounds(mk):
    y, m = (int(x) for x in mk.split("-"))
    first = date(y, m, 1)
    nxt = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
    return first, nxt - timedelta(days=1)


def add_months(mk, n):
    y, m = (int(x) for x in mk.split("-"))
    idx = y * 12 + (m - 1) + n
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def month_iter(start_mk, end_mk):
    mk = start_mk
    while mk <= end_mk:
        yield mk
        mk = add_months(mk, 1)


def month_label(mk):
    y, m = mk.split("-")
    return f"{MONTH_NAMES[int(m) - 1]} {y}"


def week_bounds(d, week_start="mon"):
    """Return (first_day, last_day) of the week containing d."""
    offset = d.weekday() if week_start == "mon" else (d.weekday() + 1) % 7
    start = d - timedelta(days=offset)
    return start, start + timedelta(days=6)


def short_date(d):
    d = parse_date(d)
    return f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"
