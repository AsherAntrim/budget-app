from datetime import date

import pytest

from budget import importer
from conftest import add_tx, cat_id

CHASE = """Transaction Date,Post Date,Description,Category,Type,Amount,Memo
01/10/2021,01/11/2021,KROGER #543 CINCINNATI OH,Groceries,Sale,-45.67,
01/12/2021,01/13/2021,STARBUCKS STORE 12345,Food & Drink,Sale,-6.25,
01/12/2021,01/13/2021,STARBUCKS STORE 12345,Food & Drink,Sale,-6.25,
01/14/2021,01/14/2021,Payment Thank You-Mobile,,Payment,500.00,
01/15/2021,01/16/2021,AMAZON.COM RETURN,Shopping,Return,19.99,
"""

AMEX = """Date,Description,Card Member,Account #,Amount
01/08/2021,NETFLIX.COM 866-579-7172 CA,ALEX EXAMPLE,-99999,15.49
01/09/2021,AUTOPAY PAYMENT - THANK YOU,ALEX EXAMPLE,-99999,-812.33
01/11/2021,UBER EATS REF 4111111111111111,ALEX EXAMPLE,-99999,23.10
"""

CAPONE = """Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit
2021-01-03,2021-01-04,1111,SHELL OIL 0003,Gas/Automotive,38.20,
2021-01-05,2021-01-05,1111,CAPITAL ONE MOBILE PYMT,Payment/Credit,,250.00
2021-01-06,2021-01-07,1111,TOTAL WINE AND MORE,Merchandise,14.99,
"""


def test_chase_layout_signs_payments_refunds():
    out = importer.parse_csv(CHASE)
    assert out["detected_flip"] is True          # Chase shows purchases as negative
    rows = out["rows"]
    assert [r["amount_cents"] for r in rows] == [4567, 625, 625, -50000, -1999]
    assert [r["kind"] for r in rows] == ["purchase", "purchase", "purchase", "payment", "refund"]
    assert rows[0]["date"] == date(2021, 1, 10)
    assert rows[0]["merchant"] == "Kroger"


def test_amex_layout_ignores_card_member_and_account_numbers():
    out = importer.parse_csv(AMEX)
    assert out["detected_flip"] is False
    rows = out["rows"]
    assert [r["kind"] for r in rows] == ["purchase", "payment", "purchase"]
    flat = repr(rows)
    assert "ALEX" not in flat and "99999" not in flat      # never read
    assert "4111111111111111" not in flat                     # long digit run masked
    assert "•••" in rows[2]["description"]


def test_capital_one_debit_credit_columns():
    rows = importer.parse_csv(CAPONE)["rows"]
    assert [(r["amount_cents"], r["kind"]) for r in rows] == [(3820, "purchase"), (-25000, "payment"), (1499, "purchase")]
    assert "1111" not in repr(rows)


def test_forced_flip_and_bad_files():
    assert importer.parse_csv(CHASE, flip=False)["rows"][0]["amount_cents"] == -4567
    with pytest.raises(importer.ImportError_):
        importer.parse_csv("hello,world\n1,2\n")
    bad = importer.parse_csv("Date,Description,Amount\nnot-a-date,X,5\n01/02/2021,Y,abc\n01/03/2021,Z,4\n")
    assert [r["kind"] for r in bad["rows"]] == ["error", "error", "purchase"]


def test_merchant_keys():
    assert importer.merchant_keys("KROGER #543 CINCINNATI OH") == ("kroger", "kroger cincinnati")
    assert importer.merchant_keys("SQ *BLUE BOTTLE COFFEE") == ("blue", "blue bottle")
    assert importer.merchant_keys("AMAZON MKTPL*AB12CD")[0] == "amazon"
    assert importer.merchant_keys("") == ("", "")


def _stage(conn, text, name="card.csv"):
    bid = importer.stage(conn, name, text)
    rows = conn.execute("SELECT * FROM import_rows WHERE batch_id = ? ORDER BY row_no", (bid,)).fetchall()
    return bid, rows


def test_duplicates_against_quick_add_and_reimport(conn):
    manual = add_tx(conn, "2021-01-09", 4567, "Groceries", "Kroger")        # logged by hand a day earlier
    add_tx(conn, "2021-01-12", 625, "Dining out", "Coffee with Jo")         # same amount, by hand
    bid, rows = _stage(conn, CHASE)
    by_no = {r["row_no"]: r for r in rows}
    assert (by_no[1]["dup_status"], by_no[1]["dup_tx_id"]) == ("likely", manual)
    assert by_no[2]["dup_status"] == "likely"            # matched the hand-entered coffee
    # The second coffee isn't matched to the same hand entry twice; it's only flagged as
    # identical to another row in the file, and stays checked.
    assert by_no[3]["dup_status"] == "in_file"
    assert by_no[4]["kind"] == "payment"
    assert [importer.default_include(by_no[n]) for n in (1, 2, 3, 4, 5)] == [False, False, True, False, True]

    # Save the default selection, then import the same file again.
    choices = {n: by_no[n]["suggested_category_id"] for n in (3, 5)}
    assert importer.confirm(conn, bid, choices) == 2
    _, again = _stage(conn, CHASE)
    again = {r["row_no"]: r for r in again}
    assert again[3]["dup_status"] == "imported" and again[5]["dup_status"] == "imported"
    assert not importer.default_include(again[3])
    # Payments are never saved.
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE amount_cents = -50000").fetchone()[0] == 0


def test_same_amount_different_imported_merchant_is_not_a_duplicate(conn):
    add_tx(conn, "2021-01-10", 4567, "Misc", "Home Depot", source="import", raw="HOME DEPOT #12")
    _, rows = _stage(conn, CHASE)
    assert rows[0]["dup_status"] == ""


def test_identical_rows_in_one_file_are_flagged_but_kept(conn):
    _, rows = _stage(conn, CHASE)
    assert rows[1]["dup_status"] == "" and rows[2]["dup_status"] == "in_file"
    assert rows[1]["fingerprint"] != rows[2]["fingerprint"]
    assert importer.default_include(rows[2])


def test_corrections_are_remembered(conn):
    text = "Date,Description,Amount\n01/04/2021,SQ *BLUE BOTTLE COFFEE,12.00\n"
    bid, rows = _stage(conn, text)
    assert rows[0]["suggested_category_id"] == cat_id(conn, "Dining out")   # keyword guess
    importer.confirm(conn, bid, {1: cat_id(conn, "Groceries")})              # user corrects it
    _, rows = _stage(conn, "Date,Description,Amount\n02/04/2021,SQ *BLUE BOTTLE COFFEE 2,9.00\n")
    assert rows[0]["suggested_category_id"] == cat_id(conn, "Groceries")
    assert rows[0]["suggestion_source"] == "learned"


def test_trip_dates_suggest_trip_categories(conn):
    text = ("Date,Description,Amount\n"
            "12/20/2020,LAWSON SHIBUYA TOKYO,8.40\n"
            "12/21/2020,APA HOTEL SHINJUKU,180.00\n"
            "12/14/2020,JAPAN AIRLINES,950.00\n"
            "12/31/2020,LAWSON SHIBUYA TOKYO,5.00\n")
    _, rows = _stage(conn, text)
    got = [r["suggested_category_id"] for r in rows]
    assert got[0] == cat_id(conn, "Vacation spending")
    assert got[1] == cat_id(conn, "Vacation lodging")
    assert got[2] != cat_id(conn, "Vacation spending")     # flights aren't trip spending
    assert got[3] != cat_id(conn, "Vacation spending")     # after the trip


def test_sign_choice_is_remembered_per_layout(conn):
    text = "Date,Description,Amount\n01/04/2021,THING ONE,10.00\n01/05/2021,THING TWO,20.00\n"
    bid, _ = _stage(conn, text)
    importer.restage_with_flip(conn, bid, True)          # user flips: these were credits
    rows = conn.execute("SELECT amount_cents FROM import_rows WHERE batch_id = ?", (bid,)).fetchall()
    assert [r[0] for r in rows] == [-1000, -2000]
    importer.confirm(conn, bid, {})
    _, rows2 = _stage(conn, "Date,Description,Amount\n02/04/2021,THING THREE,30.00\n")
    assert rows2[0]["amount_cents"] == -3000
