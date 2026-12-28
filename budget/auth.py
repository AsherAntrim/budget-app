"""Single-user login with scrypt password hashes, CSRF protection and lockout."""
import functools
import hmac
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from flask import (Blueprint, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from . import dates
from .db import get_db

bp = Blueprint("auth", __name__)

MAX_FAILURES = 5
LOCKOUT = timedelta(minutes=15)
MIN_PASSWORD_LENGTH = 12
# Used to keep timing similar when the username doesn't exist.
_DUMMY_HASH = generate_password_hash(secrets.token_urlsafe(16))


def hash_password(password):
    return generate_password_hash(password)  # scrypt with a random salt


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def check_csrf():
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    expected = session.get("csrf", "")
    if not expected or not hmac.compare_digest(sent, expected):
        abort(400, description="Your form expired. Go back, refresh the page and try again.")


def load_user():
    g.user = None
    uid = session.get("uid")
    if not uid:
        return
    user = get_db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if user is None or user["session_version"] != session.get("sv"):
        session.clear()
        return
    g.user = user


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)
    return wrapped


def _client_ip():
    return request.remote_addr or "unknown"


def _locked_out(conn, ip):
    since = (dates.now() - LOCKOUT).isoformat(timespec="seconds")
    n = conn.execute(
        "SELECT COUNT(*) FROM login_failures WHERE ip = ? AND ts >= ?", (ip, since)
    ).fetchone()[0]
    return n >= MAX_FAILURES


def _safe_next(target):
    if not target:
        return url_for("main.dashboard")
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return url_for("main.dashboard")
    return target


@bp.route("/login", methods=["GET", "POST"])
def login():
    conn = get_db()
    has_user = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None
    if request.method == "POST":
        ip = _client_ip()
        if _locked_out(conn, ip):
            flash("Too many failed attempts. Wait 15 minutes and try again.", "error")
            return render_template("login.html", has_user=has_user), 429
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        ok = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password)
        if user and ok:
            conn.execute("DELETE FROM login_failures WHERE ip = ?", (ip,))
            conn.commit()
            session.clear()
            session.permanent = request.form.get("remember") == "on"
            session["uid"] = user["id"]
            session["sv"] = user["session_version"]
            csrf_token()
            return redirect(_safe_next(request.args.get("next")))
        conn.execute("INSERT INTO login_failures(ip, ts) VALUES (?, ?)", (ip, dates.now_iso()))
        cutoff = (dates.now() - timedelta(days=1)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM login_failures WHERE ts < ?", (cutoff,))
        conn.commit()
        flash("Wrong username or password.", "error")
        return render_template("login.html", has_user=has_user), 401
    if g.get("user"):
        return redirect(url_for("main.dashboard"))
    return render_template("login.html", has_user=has_user)


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


def change_password(conn, user, current, new, confirm):
    """Returns an error message, or None on success."""
    if not check_password_hash(user["password_hash"], current):
        return "Your current password is wrong."
    if new != confirm:
        return "The new passwords don't match."
    if len(new) < MIN_PASSWORD_LENGTH:
        return f"Use at least {MIN_PASSWORD_LENGTH} characters."
    conn.execute(
        "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
        (hash_password(new), user["id"]),
    )
    conn.commit()
    # Keep this session signed in; every other session is signed out.
    session["sv"] = user["session_version"] + 1
    return None
