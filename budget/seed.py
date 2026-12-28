"""Sample data for a brand-new database: categories, budget periods, paydays, goals.

Only runs once, when the database is first created. Everything here can be
changed later in Settings.
"""
from . import dates

CATEGORIES = [
    # (name, kind)
    ("Rent", "spending"),
    ("Gas (home heating)", "spending"),
    ("Electric", "spending"),
    ("Water + sewage", "spending"),
    ("Renter's insurance", "spending"),
    ("Internet", "spending"),
    ("Giving", "spending"),
    ("Subscriptions", "spending"),
    ("Groceries", "spending"),
    ("Dining out", "spending"),
    ("Drinks", "spending"),
    ("Entertainment", "spending"),
    ("Misc", "spending"),
    ("Car payment", "spending"),
    ("Car insurance set-aside", "setaside"),
    ("Card annual fee set-aside", "setaside"),
    ("Travel", "spending"),
    ("Vacation lodging", "spending"),
    ("Vacation spending", "spending"),
    ("Move-in", "spending"),
    ("Savings", "savings"),
    ("Investing", "investing"),
]

# Sample limits in whole dollars. Change them in Settings, or here before the first start.
FIRST_MONTH = {
    "Dining out": 100,
    "Drinks": 40,
    "Groceries": 150,
    "Entertainment": 60,
    "Misc": 100,
    "Subscriptions": 50,
    "Giving": 50,
    "Car payment": 350,
    "Car insurance set-aside": 97,
    "Vacation lodging": 400,
    "Vacation spending": 1000,
    "Move-in": 1500,
}

STANDARD_MONTH = {
    "Rent": 1200,
    "Gas (home heating)": 60,
    "Electric": 110,
    "Water + sewage": 70,
    "Renter's insurance": 15,
    "Internet": 60,
    "Giving": 50,
    "Subscriptions": 50,
    "Groceries": 400,
    "Dining out": 165,
    "Drinks": 75,
    "Car payment": 350,
    "Car insurance set-aside": 97,
    "Card annual fee set-aside": 33,
    "Travel": 150,
    "Savings": 300,
    "Investing": 300,
    "Misc": 170,
    "Entertainment": 110,
}

SETTINGS = {
    "payday_anchor": "2020-12-02",
    "payday_interval_days": "14",
    "budget_checks_per_month": "2",
    "normal_budget_cents": "376500",
    "drinks_weekly_cents": "1700",
    "drinks_start": "2021-01-01",
    "week_start": "mon",
}


def seed(conn):
    ids = {}
    for i, (name, kind) in enumerate(CATEGORIES):
        cur = conn.execute(
            "INSERT INTO categories(name, kind, sort_order) VALUES (?, ?, ?)",
            (name, kind, (i + 1) * 10),
        )
        ids[name] = cur.lastrowid

    for start, label, limits in (
        ("2020-12", "First month (temporary)", FIRST_MONTH),
        ("2021-01", "Standard monthly budget", STANDARD_MONTH),
    ):
        pid = conn.execute(
            "INSERT INTO budget_periods(start_month, label) VALUES (?, ?)", (start, label)
        ).lastrowid
        for name, dollars in limits.items():
            conn.execute(
                "INSERT INTO period_limits(period_id, category_id, limit_cents) VALUES (?, ?, ?)",
                (pid, ids[name], dollars * 100),
            )

    for key, value in SETTINGS.items():
        conn.execute("INSERT INTO settings(key, value) VALUES (?, ?)", (key, value))
    conn.execute(
        "INSERT INTO settings(key, value) VALUES ('drinks_category_id', ?)",
        (str(ids["Drinks"]),),
    )

    conn.execute(
        "INSERT INTO goals(name, kind, target_cents, sort_order, note) VALUES (?, 'balance', ?, 10, ?)",
        ("Emergency fund", 1000000, "Enter your savings balance to track progress."),
    )
    conn.execute(
        "INSERT INTO goals(name, kind, target_cents, show_until, sort_order, note) "
        "VALUES (?, 'cash_after_cards', ?, ?, 20, ?)",
        (
            "Cash after move-in",
            100000,
            "2021-01-31",
            "At least $1,000 cash left after move-in, with every card paid off.",
        ),
    )

    conn.execute(
        "INSERT INTO trips(name, start_date, end_date, spending_category_id, lodging_category_id) "
        "VALUES (?, ?, ?, ?, ?)",
        ("Vacation", "2020-12-14", "2020-12-29", ids["Vacation spending"], ids["Vacation lodging"]),
    )
    conn.execute(
        "INSERT INTO settings(key, value) VALUES ('created_at', ?)", (dates.now_iso(),)
    )
