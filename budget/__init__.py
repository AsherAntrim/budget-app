"""Self-hosted personal budget app."""
import os
import secrets
from datetime import timedelta

from flask import Flask, g, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

from . import auth, dates, db, money


def _load_secret_key(data_dir):
    """Session signing key: from BUDGET_SECRET_KEY, else a random key kept in the data volume."""
    env = os.environ.get("BUDGET_SECRET_KEY")
    if env:
        return env
    path = os.path.join(data_dir, "secret_key")
    for _ in range(2):
        try:
            with open(path) as f:
                key = f.read().strip()
            if key:
                return key
        except FileNotFoundError:
            pass
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue  # another worker just created it; read it on the next pass
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "font-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; object-src 'none'")


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.update(
        DB_PATH=os.environ.get("BUDGET_DB", "/data/budget.sqlite3"),
        BACKUP_DIR=os.environ.get("BUDGET_BACKUP_DIR", "/backups"),
        MAX_CONTENT_LENGTH=5 * 1024 * 1024,
        SESSION_COOKIE_NAME="__Host-budget",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        SESSION_REFRESH_EACH_REQUEST=True,
    )
    if test_config:
        app.config.update(test_config)
    os.makedirs(os.path.dirname(os.path.abspath(app.config["DB_PATH"])), exist_ok=True)
    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = _load_secret_key(os.path.dirname(os.path.abspath(app.config["DB_PATH"])))

    db.init_app(app)
    # Exactly one proxy (Caddy) sits in front of the app.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    app.register_blueprint(auth.bp)
    from . import views
    app.register_blueprint(views.bp)

    app.jinja_env.filters["money"] = money.fmt
    app.jinja_env.filters["money0"] = money.fmt_whole
    app.jinja_env.filters["plain"] = money.plain
    app.jinja_env.filters["shortdate"] = dates.short_date
    app.jinja_env.filters["monthlabel"] = dates.month_label
    app.jinja_env.globals["csrf_token"] = auth.csrf_token

    @app.before_request
    def _before():
        auth.load_user()
        if request.method == "POST":
            auth.check_csrf()

    @app.context_processor
    def _ctx():
        return {"theme": request.cookies.get("theme", "auto"), "user": g.get("user"),
                "today": dates.today()}

    @app.after_request
    def _headers(resp):
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), interest-cohort=()"
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(400)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def _err(exc):
        code = getattr(exc, "code", 500)
        msg = {404: "That page doesn't exist.", 413: "That file is too big (5 MB limit)."}.get(
            code, getattr(exc, "description", "Something went wrong."))
        return render_template("error.html", code=code, message=msg), code

    @app.route("/healthz")
    def healthz():
        return {"ok": True}

    @app.route("/api/glance")
    def glance():
        """Read-only one-line headline for the desk screen. Needs `Authorization: Bearer <token>`.

        The token lives in <data dir>/glance_token (0600, created with `manage glance-token`).
        No token file = endpoint disabled. Returns only the headline numbers, no transactions.
        """
        import hmac
        from . import digest, logic
        data_dir = os.path.dirname(os.path.abspath(app.config["DB_PATH"]))
        expected = read_glance_token(data_dir)
        sent = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not expected or not hmac.compare_digest(sent.encode(), expected.encode()):
            return {"error": "unauthorized"}, 401
        conn = db.get_db()
        today = dates.today()
        title, msg, _prio = digest.build(conn, today, data_dir, app.config["BACKUP_DIR"])
        nxt = logic.next_payday(conn, today)
        return {"headline": title, "payday_in_days": (nxt - today).days if nxt else None,
                "as_of": today.isoformat(), **digest.glance_extras(conn, today, msg)}

    return app


def glance_token_path(data_dir):
    return os.path.join(data_dir, "glance_token")


def read_glance_token(data_dir):
    try:
        with open(glance_token_path(data_dir)) as f:
            return f.read().strip()
    except OSError:
        return ""


def create_glance_token(data_dir):
    """Create (or return the existing) desk-screen token, readable only by the app user."""
    existing = read_glance_token(data_dir)
    if existing:
        return existing
    tok = secrets.token_urlsafe(32)
    fd = os.open(glance_token_path(data_dir), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    return tok
