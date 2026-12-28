import re
from datetime import date

import pytest

from budget import create_app, dates
from budget.auth import hash_password
from budget.db import connect, ensure_schema

PASSWORD = "correct horse battery staple"


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "data" / "budget.sqlite3")
    ensure_schema(path)
    return path


@pytest.fixture
def conn(db_path):
    c = connect(db_path)
    yield c
    c.close()


def cat_id(conn, name):
    return conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()["id"]


def add_tx(conn, day, amount_cents, category, place="", reimbursable=0, source="manual", raw="", repaid=None):
    now = "2021-01-01T00:00:00"
    cur = conn.execute(
        "INSERT INTO transactions(date, amount_cents, category_id, place, reimbursable, reimbursed_on, source, "
        "raw_description, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (day, amount_cents, cat_id(conn, category), place, reimbursable, repaid, source, raw, now, now))
    conn.commit()
    return cur.lastrowid


@pytest.fixture
def freeze(monkeypatch):
    """freeze(date(2021, 1, 15)) makes the app think that is today."""
    def _freeze(d):
        monkeypatch.setattr(dates, "today", lambda: d)
    _freeze(date(2021, 1, 15))
    return _freeze


@pytest.fixture
def app(db_path, tmp_path, freeze):
    application = create_app({
        "TESTING": True,
        "DB_PATH": db_path,
        "BACKUP_DIR": str(tmp_path / "backups"),
        "SECRET_KEY": "test-only-secret",
        "SESSION_COOKIE_SECURE": False,
        "SESSION_COOKIE_NAME": "budget",
    })
    c = connect(db_path)
    c.execute("INSERT INTO users(username, password_hash, created_at) VALUES ('demo', ?, '2021-01-01')",
              (hash_password(PASSWORD),))
    c.commit()
    c.close()
    return application


def csrf_of(client):
    client.get("/login")
    with client.session_transaction() as s:
        return s["csrf"]


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def auth_client(client):
    token = csrf_of(client)
    resp = client.post("/login", data={"username": "demo", "password": PASSWORD, "csrf_token": token,
                                       "remember": "on"})
    assert resp.status_code == 302
    with client.session_transaction() as s:
        client.csrf = s["csrf"]
    return client


def text_of(resp):
    import html as _html
    raw = resp.get_data(as_text=True)
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", raw)))
