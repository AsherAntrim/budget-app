"""Card CSV import: parse, classify, suggest categories, detect duplicates, stage, confirm.

Only date, description, amount (or debit/credit) and type columns are read.
Every other column -- card number, account, member name, address -- is ignored
and never stored. Long digit runs in descriptions are masked too.
"""
import csv
import hashlib
import io
import re
from datetime import datetime, timedelta

from . import dates
from .money import MoneyError, parse_money


class ImportError_(ValueError):
    pass


ALIASES = {
    "date": ("transaction date", "trans. date", "trans date", "date", "transaction_date"),
    "posted": ("post date", "posted date", "posting date", "post_date"),
    "description": ("description", "merchant", "merchant name", "payee", "name",
                    "details", "transaction description", "memo"),
    "amount": ("amount", "transaction amount", "amount (usd)"),
    "debit": ("debit", "debit amount", "withdrawal", "withdrawals", "charges"),
    "credit": ("credit", "credit amount", "payments/credits", "deposit", "deposits"),
    "type": ("type", "transaction type"),
}
DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%m-%d-%Y", "%Y/%m/%d", "%d %b %Y", "%b %d, %Y")
MAX_ROWS = 5000

PAYMENT_RE = re.compile(r"\b(payment|payments|autopay|auto[- ]pay|pymt|pmt|thank you)\b"
                        r"|\bach deposit\b|\binternet transfer\b|\btransfer from (account|acct|checking)", re.I)
PROCESSOR_PREFIX = re.compile(
    r"^(sq|tst|sp|pp|paypal|py|ic|cke|bt|wpy|fs|ppl|squ|pos)\s*\*\s*", re.I)
STOP = {"the", "inc", "llc", "ltd", "co", "corp", "store", "stores", "purchase", "pos", "debit",
        "card", "online", "www", "com", "us", "usa", "and", "of", "recurring", "payment",
        # Bank-statement noise and person-to-person apps: learn the recipient, not "zelle".
        "zelle", "venmo", "cashapp", "cash", "app", "to", "from", "ach", "web", "id", "ppd", "pmt",
        "pymt", "withdrawal", "transfer", "checkcard", "visa", "dbt", "pos"}
STATES = set(
    "al ak az ar ca co ct de fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh nj nm "
    "ny nc nd oh ok or pa ri sc sd tn tx ut vt va wa wv wi wy dc".split())

KEYWORDS = [
    ("Drinks", ["liquor", "wine", "beer", "brewing", "brewery", "spirits", "tavern",
                           "bottle shop", "monster energy", "total wine",
                           # gas-station and vending stops; change these if you buy fuel there
                           "shell ", "speedway", "sheetz", "wawa", "marathon", "exxon", "mobil ", "flying j",
                           "pilot travel", "love's", "loves travel", "circle k", "sunoco", "casey's", "caseys",
                           "kwik", "quickstop", "bp#", " bp ", "citgo", "valero", "gas station", "vending",
                           "ctlp*", "canteen"]),
    ("Groceries", ["wm supercenter", "walmart supercenter", "kroger", "aldi", "meijer", "publix", "trader joe", "whole foods", "safeway",
                   "costco", "sams club", "sam's club", "food lion", "giant eagle", "jungle jim",
                   "grocery", "supermarket", "hy-vee", "wegmans", " lidl", "fresh thyme"]),
    ("Dining out", ["restaurant", "cafe", "coffee", "starbucks", "dunkin", "mcdonald", "chipotle",
                    "chick-fil-a", "chickfila", "wendy", "burger", "taco", "pizza", "doordash",
                    "uber eats", "ubereats", "grubhub", "panera", "subway", "sushi", "ramen",
                    "grill", "diner", "bakery", "kitchen", "skyline chili", "gold star"]),
    ("Travel", ["chargepoint", "ev connect", "electrify america", "evgo", "supercharger",
                "nayax ev", "ev vehicle char", "blink charging", "flo ev"]),
    ("Subscriptions", ["google one", "google *google", "audible", "plexinc", "plex pass", "crunchyroll", 
                       "quizlet",
                       "netflix", "spotify", "hulu", "disney plus", "disneyplus", "youtube",
                       "apple.com/bill", "icloud", "prime video", "amazon prime", "patreon",
                       "max.com", "hbo", "paramount", "peacock", "openai", "chatgpt", "anthropic",
                       "adobe", "microsoft 365", "game pass", "playstation plus", "nintendo online"]),
    ("Investing", ["robinhood", "rh brokerage", "fidelity", "vanguard", "schwab", "betterment", "acorns",
                   "wealthfront", "m1 finance", "e*trade", "etrade"]),
    ("Entertainment", ["electronic arts", " ea *", "epic games", "riot games", "blizzard",
                       "steam", "valve", "playstation", "nintendo", "xbox", "cinema", "theater", "theatre",
                       " amc ", "regal", "ticketmaster", "stubhub", "bowling", "topgolf"]),
    ("Car insurance set-aside", ["geico", "progressive", "state farm", "allstate", "usaa",
                                 "liberty mutual", "nationwide ins"]),
    ("Card annual fee set-aside", ["annual fee", "annual membership fee"]),
    ("Car payment", ["auto loan", "car payment", "toyota financial", "honda financial", "ally auto"]),
    ("Internet", ["spectrum", "xfinity", "comcast", "altafiber", "cincinnati bell", "fios"]),
    ("Electric", ["duke energy", "duke-energy", "electric", " aep ", "firstenergy"]),
    ("Gas (home heating)", ["columbia gas", "dominion energy", "vectren", "natural gas"]),
    ("Water + sewage", ["water works", "water dept", "sewer", "sewage", "water utility"]),
    ("Renter's insurance", ["lemonade", "renters insurance", "renter's insurance", "assurant"]),
    ("Giving", ["church", "tithe", "tithely", "pushpay", "bible", "parish", "ministries"]),
    ("Travel", ["airbnb", "hotel", "marriott", "hilton", "hyatt", "delta air", "united air",
                "american air", "southwest air", "expedia", "booking.com", "cot*flt", "capital one travel"]),
]
LODGING = ["hotel", " inn", "ryokan", "hostel", "airbnb", "booking.com", "agoda", "apa hotel",
           "toyoko", "marriott", "hilton", "hyatt", "guesthouse", "guest house", "expedia"]
FLIGHTS = ["airline", "air lines", "japan airlines", " jal ", " ana ", "all nippon", "delta air",
           "united air", "american air", "zipair"]


# ---------------------------------------------------------------- text helpers

def clean_description(text):
    s = re.sub(r"\s+", " ", text or "").strip()
    s = re.sub(r"\d{8,}", "•••", s)               # possible card/account numbers
    s = re.sub(r"(?i)\b[x*]{2,}\d{2,6}\b", "•••", s)  # masked card references like XXXX1234
    return s[:200]


def _strip_processor(text):
    t = text.strip()
    m = PROCESSOR_PREFIX.match(t)
    if m:
        return t[m.end():]
    if "*" in t:
        return t.split("*", 1)[0]
    return t


def merchant_keys(text):
    """Return (one_word_key, two_word_key) used to learn categories."""
    base = _strip_processor(text or "").lower()
    tokens = [t for t in re.findall(r"[a-z][a-z'&]+", base) if t not in STOP]
    if len(tokens) > 1 and tokens[-1] in STATES:
        tokens = tokens[:-1]
    if not tokens:
        return "", ""
    return tokens[0], " ".join(tokens[:2])


def merchant_display(text):
    base = _strip_processor(text or "")
    base = re.split(r"\s{2,}|#|\d{3,}|•••", base)[0].strip(" -*.,")
    return (base.title() if base.isupper() or base.islower() else base)[:60] or (text or "")[:60]


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def fingerprint(d, amount, desc, occurrence):
    raw = f"{d}|{amount}|{_norm(desc)}|{occurrence}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def looks_like_payment(desc, type_value=""):
    if type_value and type_value.strip().lower() in ("payment", "payments", "pmt"):
        return True
    return bool(PAYMENT_RE.search(desc or ""))


def _parse_date(text):
    s = (text or "").strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date “{s}”")


# ---------------------------------------------------------------- parsing

def _find_header(rows):
    for idx, row in enumerate(rows[:15]):
        cells = [c.strip().lower() for c in row]
        cols = {}
        for field, names in ALIASES.items():
            for name in names:
                if name in cells:
                    cols[field] = cells.index(name)
                    break
        if "date" not in cols and "posted" in cols:
            cols["date"] = cols["posted"]
        if "date" in cols and "description" in cols and ("amount" in cols or "debit" in cols or "credit" in cols):
            return idx, cols, cells
    raise ImportError_(
        "Couldn't find the column headers. The file needs columns for date, description and "
        "amount (or debit/credit).")


def decode(data):
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ImportError_("Couldn't read the file's text encoding.")


def parse_csv(text, flip=None):
    """Parse a card CSV. Amounts come back as 'spend' (positive = purchase).

    flip=None auto-detects the sign convention; True/False forces it.
    """
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise ImportError_("The file is empty.")
    header_idx, cols, cells = _find_header(rows)
    header_sig = hashlib.sha1("|".join(cells).encode()).hexdigest()[:16]
    single = "amount" in cols

    def cell(row, field):
        i = cols.get(field)
        return row[i].strip() if i is not None and i < len(row) else ""

    parsed = []
    for n, row in enumerate(rows[header_idx + 1:], start=1):
        if not any(c.strip() for c in row):
            continue
        if len(parsed) >= MAX_ROWS:
            raise ImportError_(f"That's more than {MAX_ROWS} rows. Split the file and try again.")
        item = {"row_no": n, "date": None, "raw": 0, "error": "",
                "description": clean_description(cell(row, "description")),
                "type": cell(row, "type")}
        try:
            item["date"] = _parse_date(cell(row, "date") or cell(row, "posted"))
            if single:
                item["raw"] = parse_money(cell(row, "amount"))
            else:
                debit = abs(parse_money(cell(row, "debit"))) if cell(row, "debit") else 0
                credit = abs(parse_money(cell(row, "credit"))) if cell(row, "credit") else 0
                item["raw"] = debit - credit
        except (ValueError, MoneyError) as exc:
            item["error"] = str(exc)
        parsed.append(item)

    good = [p for p in parsed if not p["error"] and p["raw"] != 0]
    if single:
        pays = [p for p in good if looks_like_payment(p["description"], p["type"])]
        if pays:
            purchases_positive = sum(p["raw"] < 0 for p in pays) * 2 >= len(pays)
        else:
            purchases_positive = sum(p["raw"] > 0 for p in good) * 2 >= len(good)
        detected_flip = not purchases_positive
    else:
        detected_flip = False
    use_flip = detected_flip if flip is None else bool(flip)

    out = []
    for p in parsed:
        spend = -p["raw"] if use_flip else p["raw"]
        if p["error"]:
            kind = "error"
        elif spend == 0:
            kind, p["error"] = "error", "Zero amount"
        elif spend < 0 and looks_like_payment(p["description"], p["type"]):
            kind = "payment"
        elif p["type"].strip().lower() in ("payment", "payments"):
            kind = "payment"
        elif spend < 0:
            kind = "refund"
        else:
            kind = "purchase"
        out.append({
            "row_no": p["row_no"],
            "date": p["date"],
            "amount_cents": spend,
            "description": p["description"],
            "merchant": merchant_display(p["description"]),
            "kind": kind,
            "error": p["error"],
        })
    return {"header_sig": header_sig, "detected_flip": detected_flip, "flip": use_flip, "rows": out}


# ---------------------------------------------------------------- suggestions & rules

def load_rules(conn):
    return {r["merchant_key"]: r["category_id"] for r in conn.execute(
        "SELECT merchant_key, category_id FROM merchant_rules r "
        "JOIN categories c ON c.id = r.category_id WHERE c.archived = 0")}


def suggest_category(conn, desc, d, kind, rules=None, catmap=None, trips=None):
    """Return (category_id or None, source)."""
    if kind in ("payment", "error"):
        return None, kind
    rules = load_rules(conn) if rules is None else rules
    if catmap is None:
        catmap = {r["name"].lower(): r["id"] for r in conn.execute(
            "SELECT id, name FROM categories WHERE archived = 0")}
    if trips is None:
        trips = conn.execute("SELECT * FROM trips").fetchall()
    one, two = merchant_keys(desc)
    for key in (two, one):
        if key and len(key) >= 3 and key in rules:
            return rules[key], "learned"
    text = f" {(desc or '').lower()} "
    if d is not None:
        iso = d.isoformat()
        for t in trips:
            if t["start_date"] <= iso <= t["end_date"]:
                if t["lodging_category_id"] and any(k in text for k in LODGING):
                    return t["lodging_category_id"], "trip"
                if t["spending_category_id"] and not any(k in text for k in FLIGHTS):
                    return t["spending_category_id"], "trip"
    for name, words in KEYWORDS:
        cid = catmap.get(name.lower())
        if cid and any(w in text for w in words):
            return cid, "keyword"
    return catmap.get("misc"), "default"


# One-word keys that would sweep up unrelated merchants ("DEPT OF MOTOR VEHICLES", "PAID PARKING").
GENERIC_KEYS = {"dept", "paid", "daily", "deposit", "first", "community", "new", "market", "markets", "family",
                "car", "national", "american", "united", "city", "state", "bank", "service", "services", "shop",
                "center", "general", "international", "global", "north", "south", "east", "west", "big", "best",
                "great", "super", "express", "auto", "home", "flying", "golden", "royal", "pay", "debit", "credit",
                "mobile", "digital", "health", "medical", "county", "school", "university", "college", "club"}


def learn_rule(conn, text, category_id, correction=False):
    """Remember that this merchant belongs in this category."""
    one, two = merchant_keys(text)
    now = dates.now_iso()
    if two and len(two) >= 3:
        conn.execute(
            "INSERT INTO merchant_rules(merchant_key, category_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(merchant_key) DO UPDATE SET category_id = excluded.category_id, "
            "updated_at = excluded.updated_at", (two, category_id, now))
    if one and len(one) >= 3 and one != two and one not in GENERIC_KEYS:
        existing = conn.execute(
            "SELECT category_id FROM merchant_rules WHERE merchant_key = ?", (one,)).fetchone()
        if existing is None or correction:
            conn.execute(
                "INSERT INTO merchant_rules(merchant_key, category_id, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(merchant_key) DO UPDATE SET category_id = excluded.category_id, "
                "updated_at = excluded.updated_at", (one, category_id, now))


# ---------------------------------------------------------------- duplicates

def _similar(desc, other_text):
    a1, _ = merchant_keys(desc)
    b1, _ = merchant_keys(other_text)
    if not a1 or not b1:
        return False
    return a1 == b1 or a1 in _norm(other_text) or b1 in _norm(desc)


def detect_duplicates(conn, rows, window_days=3, bank_ids=frozenset()):
    """Annotate rows with fingerprint, dup_status ('', imported, likely, in_file) and dup_tx_id.

    bank_ids: every transaction id in the current bank response. A purchase already tied to one of
    them is a different purchase the bank lists separately (two equal Metro top-ups two days apart),
    so it is never a duplicate of a new row.
    """
    seen = {}
    used = set()
    for r in rows:
        r.setdefault("dup_status", "")
        r.setdefault("dup_tx_id", None)
        r.setdefault("fingerprint", None)
        if r["kind"] in ("error", "payment"):
            continue
        key = (r["date"], r["amount_cents"], _norm(r["description"]))
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        r["fingerprint"] = fingerprint(r["date"].isoformat(), r["amount_cents"], r["description"], occurrence)
        hit = conn.execute(
            "SELECT id, external_id FROM transactions WHERE import_fingerprint = ?", (r["fingerprint"],)).fetchone()
        if hit and hit["external_id"] not in bank_ids:
            r["dup_status"], r["dup_tx_id"] = "imported", hit["id"]
            used.add(hit["id"])
            continue
        lo = (r["date"] - timedelta(days=window_days)).isoformat()
        hi = (r["date"] + timedelta(days=window_days)).isoformat()
        candidates = conn.execute(
            "SELECT id, date, place, raw_description, source, external_id FROM transactions "
            "WHERE amount_cents = ? AND date BETWEEN ? AND ? "
            "ORDER BY ABS(julianday(date) - julianday(?)), id",
            (r["amount_cents"], lo, hi, r["date"].isoformat())).fetchall()
        for c in candidates:
            if c["id"] in used or c["external_id"] in bank_ids:
                continue
            other = f"{c['place']} {c['raw_description']}"
            # A hand-entered purchase with the same amount a few days apart is almost
            # always the same purchase; imported ones must also look like the same merchant.
            if c["source"] == "manual" or _similar(r["description"], other):
                r["dup_status"], r["dup_tx_id"] = "likely", c["id"]
                used.add(c["id"])
                break
        if not r["dup_status"] and occurrence > 0:
            r["dup_status"] = "in_file"
    return rows


# ---------------------------------------------------------------- staging

def stage(conn, filename, text, flip=None):
    """Parse and store a preview. Returns the batch id."""
    first = parse_csv(text)
    if flip is None:
        profile = conn.execute(
            "SELECT flip_sign FROM import_profiles WHERE header_sig = ?", (first["header_sig"],)).fetchone()
        result = parse_csv(text, flip=bool(profile["flip_sign"])) if profile else first
    else:
        result = parse_csv(text, flip=flip)

    cutoff = (dates.now() - timedelta(days=2)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM import_batches WHERE status = 'preview' AND created_at < ?", (cutoff,))

    batch_id = conn.execute(
        "INSERT INTO import_batches(filename, created_at, header_sig, flip_sign, raw_csv) VALUES (?, ?, ?, ?, ?)",
        (filename[:120], dates.now_iso(), result["header_sig"], int(result["flip"]), text)).lastrowid
    _store_rows(conn, batch_id, result["rows"])
    conn.commit()
    return batch_id


def _store_rows(conn, batch_id, rows):
    rules = load_rules(conn)
    catmap = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM categories WHERE archived = 0")}
    trips = conn.execute("SELECT * FROM trips").fetchall()
    detect_duplicates(conn, rows)
    conn.execute("DELETE FROM import_rows WHERE batch_id = ?", (batch_id,))
    for r in rows:
        cid, source = suggest_category(conn, r["description"], r["date"], r["kind"], rules, catmap, trips)
        conn.execute(
            "INSERT INTO import_rows(batch_id, row_no, date, amount_cents, description, merchant, kind, error, "
            "fingerprint, suggested_category_id, suggestion_source, dup_status, dup_tx_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (batch_id, r["row_no"], r["date"].isoformat() if r["date"] else None, r["amount_cents"],
             r["description"], r["merchant"], r["kind"], r["error"], r["fingerprint"], cid, source,
             r["dup_status"], r["dup_tx_id"]))


def restage_with_flip(conn, batch_id, flip):
    batch = conn.execute("SELECT * FROM import_batches WHERE id = ? AND status = 'preview'", (batch_id,)).fetchone()
    if not batch or batch["raw_csv"] is None:
        raise ImportError_("That import preview has expired. Upload the file again.")
    result = parse_csv(batch["raw_csv"], flip=flip)
    conn.execute("UPDATE import_batches SET flip_sign = ? WHERE id = ?", (int(result["flip"]), batch_id))
    _store_rows(conn, batch_id, result["rows"])
    conn.commit()


def default_include(row):
    return row["kind"] in ("purchase", "refund") and row["dup_status"] in ("", "in_file")


def confirm(conn, batch_id, choices):
    """choices: {row_no: category_id} for rows to import. Returns number imported."""
    batch = conn.execute("SELECT * FROM import_batches WHERE id = ? AND status = 'preview'", (batch_id,)).fetchone()
    if not batch:
        raise ImportError_("That import preview has expired or was already saved.")
    valid = {r["id"] for r in conn.execute("SELECT id FROM categories")}
    rows = {r["row_no"]: r for r in conn.execute("SELECT * FROM import_rows WHERE batch_id = ?", (batch_id,))}
    now = dates.now_iso()
    count = 0
    for row_no, cid in choices.items():
        r = rows.get(row_no)
        if r is None or r["kind"] in ("error",) or cid not in valid:
            continue
        conn.execute(
            "INSERT INTO transactions(date, amount_cents, category_id, place, note, source, raw_description, "
            "import_batch_id, import_fingerprint, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, '', 'import', ?, ?, ?, ?, ?)",
            (r["date"], r["amount_cents"], cid, r["merchant"], r["description"], batch_id,
             r["fingerprint"], now, now))
        if r["kind"] != "payment":
            learn_rule(conn, r["description"], cid, correction=(cid != r["suggested_category_id"]))
        count += 1
    conn.execute(
        "INSERT INTO import_profiles(header_sig, flip_sign, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(header_sig) DO UPDATE SET flip_sign = excluded.flip_sign, updated_at = excluded.updated_at",
        (batch["header_sig"], batch["flip_sign"], now))
    conn.execute("UPDATE import_batches SET status = 'done', imported_count = ?, raw_csv = NULL WHERE id = ?",
                 (count, batch_id))
    conn.execute("DELETE FROM import_rows WHERE batch_id = ?", (batch_id,))
    conn.commit()
    return count


def discard(conn, batch_id):
    conn.execute("UPDATE import_batches SET status = 'discarded', raw_csv = NULL WHERE id = ? AND status = 'preview'",
                 (batch_id,))
    conn.execute("DELETE FROM import_rows WHERE batch_id = ?", (batch_id,))
    conn.commit()
