"""Money parsing and formatting. Amounts are integer cents."""
import re
from decimal import ROUND_HALF_UP, Decimal

MAX_CENTS = 10_000_000_00  # $10M sanity cap


class MoneyError(ValueError):
    pass


def parse_money(text):
    """Parse '12.34', '$1,234.5', '-3', '(4.00)' into cents."""
    if text is None:
        raise MoneyError("Enter an amount.")
    s = str(text).strip().replace(",", "").replace("$", "").replace(" ", "")
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1]
    if s.startswith("-"):
        negative, s = (not negative), s[1:]
    elif s.startswith("+"):
        s = s[1:]
    if not s or not re.fullmatch(r"\d+(\.\d*)?|\.\d+", s):
        raise MoneyError(f"“{text}” isn't a valid amount.")
    cents = int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if cents > MAX_CENTS:
        raise MoneyError("That amount is too large.")
    return -cents if negative else cents


def fmt(cents):
    """$1,234.56 / -$5.00"""
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}${c // 100:,}.{c % 100:02d}"


def fmt_whole(cents):
    """$1,235 (rounded) for compact displays."""
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    dollars = (abs(cents) + 50) // 100
    return f"{sign}${dollars:,}"


def plain(cents):
    """12.34 / -5.00 for form fields and CSV."""
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}{c // 100}.{c % 100:02d}"
