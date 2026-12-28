"""All signed-in pages."""
import csv
import io
import os
from datetime import timedelta
from urllib.parse import urlsplit

from flask import (Blueprint, Response, abort, current_app, flash, g, jsonify, redirect,
                   render_template, request, send_file, url_for)

from . import auth, backup, dates, importer, logic, simplefin
from .db import get_db
from .money import MoneyError, fmt, parse_money, plain

bp = Blueprint("main", __name__)


@bp.before_request
def _require_login():
    if g.get("user") is None:
        return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))


# ---------------------------------------------------------------- helpers

def current_month():
    return dates.month_of(dates.today())


def default_month(conn):
    """Before the budget starts (November 2020), show the first budget month."""
    cur = current_month()
    first = logic.first_budget_month(conn)
    return max(cur, first) if first else cur


def month_arg(name, default):
    value = request.args.get(name)
    if not value:
        return default
    try:
        return dates.parse_month(value)
    except ValueError:
        return default


def safe_next(default):
    target = request.form.get("next") or request.args.get("next") or ""
    parts = urlsplit(target)
    if target.startswith("/") and not target.startswith("//") and not parts.netloc:
        return target
    return default


def category_or_none(conn, raw, allow_archived=False):
    try:
        cid = int(raw)
    except (TypeError, ValueError):
        return None
    row = conn.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone()
    if row is None or (row["archived"] and not allow_archived):
        return None
    return row


def form_date(raw, default):
    if not raw:
        return default
    return dates.parse_date(raw)


def quick_categories(conn, today):
    """Categories ordered for fastest tapping: active trip first, then most used lately."""
    mk = dates.month_of(today)
    limits = logic.limits_for_month(conn, max(mk, logic.first_budget_month(conn) or mk))
    since = (today - timedelta(days=90)).isoformat()
    usage = {r[0]: r[1] for r in conn.execute(
        "SELECT category_id, COUNT(*) FROM transactions WHERE date >= ? GROUP BY category_id", (since,))}
    trip = logic.active_trip(conn, today)
    cats = logic.categories(conn)

    def rank(c):
        is_trip = trip is not None and c["id"] == trip["spending_category_id"]
        return (0 if is_trip else 1, -usage.get(c["id"], 0), c["sort_order"])

    ordered = sorted(cats, key=rank)
    primary = [c for c in ordered if limits.get(c["id"], 0) > 0 or usage.get(c["id"])]
    more = [c for c in ordered if c not in primary]
    return primary, more, trip


def recent_places(conn):
    return [r[0] for r in conn.execute(
        "SELECT place FROM transactions WHERE place != '' GROUP BY place "
        "ORDER BY MAX(date) DESC, COUNT(*) DESC LIMIT 60")]


def data_dir():
    return os.path.dirname(os.path.abspath(current_app.config["DB_PATH"]))


def csv_safe(value):
    """Stop spreadsheet apps from treating text as a formula."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


# ---------------------------------------------------------------- dashboard

@bp.route("/")
def dashboard():
    conn = get_db()
    today = dates.today()
    mk = month_arg("m", default_month(conn))
    summary = logic.month_summary(conn, mk)
    nxt = logic.next_payday(conn, today)
    owed_rows, owed_total = logic.reimbursements_owed(conn)
    return render_template(
        "dashboard.html",
        s=summary,
        mk=mk,
        is_current=(mk == current_month()),
        before_start=(current_month() < (logic.first_budget_month(conn) or current_month())),
        prev_mk=dates.add_months(mk, -1),
        next_mk=dates.add_months(mk, 1),
        next_payday=nxt,
        days_to_payday=(nxt - today).days if nxt else None,
        paydays=logic.paydays_in_month(conn, mk),
        checks=int(logic.get_setting(conn, "budget_checks_per_month", "2")),
        drinks=logic.drinks_week(conn, today),
        goals=logic.goals_overview(conn, today),
        owed_rows=owed_rows,
        owed_total=owed_total,
        trip=logic.active_trip(conn, today),
        labels=logic.STATUS_LABELS,
        review_count=logic.needs_review_count(conn),
        bank=simplefin.status(conn, data_dir()),
    )


@bp.route("/more")
def more():
    return render_template("more.html")


# ---------------------------------------------------------------- quick add

@bp.route("/add", methods=["GET", "POST"])
def add():
    conn = get_db()
    today = dates.today()
    form = request.form if request.method == "POST" else {}
    errors = []
    if request.method == "POST":
        try:
            amount = parse_money(form.get("amount"))
            if amount == 0:
                raise MoneyError("Enter an amount.")
        except MoneyError as exc:
            errors.append(str(exc))
        cat = category_or_none(conn, form.get("category"))
        if cat is None:
            errors.append("Pick a category.")
        try:
            d = form_date(form.get("date"), today)
        except ValueError:
            errors.append("That date isn't valid.")
        if not errors:
            place = form.get("place", "").strip()[:80]
            note = form.get("note", "").strip()[:500]
            reimb = 1 if form.get("reimbursable") else 0
            now = dates.now_iso()
            tid = conn.execute(
                "INSERT INTO transactions(date, amount_cents, category_id, place, note, reimbursable, "
                "source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'manual', ?, ?)",
                (d.isoformat(), amount, cat["id"], place, note, reimb, now, now)).lastrowid
            if place:
                importer.learn_rule(conn, place, cat["id"])
            # If the bank already reported this purchase, warn so it isn't counted twice.
            twin = conn.execute(
                "SELECT t.date, t.place FROM transactions t WHERE t.external_id IS NOT NULL AND t.source = 'import' "
                "AND t.amount_cents = ? AND t.date BETWEEN ? AND ? AND t.id != ? LIMIT 1",
                (amount, (d - timedelta(days=3)).isoformat(), (d + timedelta(days=3)).isoformat(), tid)).fetchone()
            conn.commit()
            extra = " (reimbursable)" if reimb else ""
            flash(f"Added {fmt(amount)} to {cat['name']}{extra}.", "ok")
            if twin:
                flash(f"Your bank already sent a {fmt(amount)} purchase at {twin['place'] or 'a merchant'} on "
                      f"{dates.short_date(twin['date'])}. If that's this one, tap Undo so it isn't counted twice.",
                      "error")
            return redirect(url_for(".add", added=tid))
    primary, more, trip = quick_categories(conn, today)
    added = None
    if request.args.get("added", "").isdigit():
        added = conn.execute("SELECT id FROM transactions WHERE id = ?", (int(request.args["added"]),)).fetchone()
    selected = form.get("category") or (str(trip["spending_category_id"]) if trip and trip["spending_category_id"] else "")
    return render_template("add.html", primary=primary, more=more, trip=trip, form=form, errors=errors,
                           places=recent_places(conn), added=added, selected=selected,
                           status=400 if errors else 200), (400 if errors else 200)


@bp.route("/api/suggest")
def api_suggest():
    conn = get_db()
    place = request.args.get("place", "")[:80]
    if len(place.strip()) < 2:
        return jsonify(category_id=None)
    cid, source = importer.suggest_category(conn, place, dates.today(), "purchase")
    return jsonify(category_id=cid if source in ("learned", "keyword", "trip") else None, source=source)


# ---------------------------------------------------------------- transactions

FLAGS = {
    "": "All",
    "owed": "Reimbursable – not repaid",
    "reimbursable": "All reimbursable",
    "refunds": "Refunds",
    "imported": "Imported",
    "bank": "From bank sync",
    "review": "Needs a category check",
    "pending": "Pending (not posted yet)",
    "manual": "Added by hand",
}


@bp.route("/transactions")
def transactions():
    conn = get_db()
    args = request.args
    where, params = [], []
    q = args.get("q", "").strip()
    if q:
        like = f"%{q}%"
        where.append("(t.place LIKE ? OR t.note LIKE ? OR t.raw_description LIKE ? OR c.name LIKE ?)")
        params += [like, like, like, like]
        try:
            cents = parse_money(q)
            where[-1] = where[-1][:-1] + " OR ABS(t.amount_cents) = ?)"
            params.append(abs(cents))
        except MoneyError:
            pass
    cat = args.get("category", "")
    if cat.isdigit():
        where.append("t.category_id = ?")
        params.append(int(cat))
    month = args.get("month", "")
    if month:
        try:
            first, last = dates.month_bounds(dates.parse_month(month))
            where.append("t.date BETWEEN ? AND ?")
            params += [first.isoformat(), last.isoformat()]
        except ValueError:
            month = ""
    for key, op in (("from", ">="), ("to", "<=")):
        val = args.get(key, "")
        if val:
            try:
                where.append(f"t.date {op} ?")
                params.append(dates.parse_date(val).isoformat())
            except ValueError:
                pass
    flag = args.get("flag", "")
    flag_sql = {
        "owed": "t.reimbursable = 1 AND t.reimbursed_on IS NULL",
        "reimbursable": "t.reimbursable = 1",
        "refunds": "t.amount_cents < 0",
        "imported": "t.source = 'import'",
        "bank": "t.external_id IS NOT NULL AND t.source = 'import'",
        "review": "t.needs_review = 1",
        "pending": "t.pending = 1",
        "manual": "t.source = 'manual'",
    }.get(flag)
    if flag_sql:
        where.append(flag_sql)
    batch = args.get("batch", "")
    if batch.isdigit():
        where.append("t.import_batch_id = ?")
        params.append(int(batch))
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    page = max(1, int(args.get("page", "1")) if args.get("page", "1").isdigit() else 1)
    per = 100
    rows = conn.execute(
        "SELECT t.*, c.name AS category_name, c.kind AS category_kind FROM transactions t "
        f"JOIN categories c ON c.id = t.category_id{sql_where} "
        "ORDER BY t.date DESC, t.id DESC LIMIT ? OFFSET ?", params + [per + 1, (page - 1) * per]).fetchall()
    stats = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(t.amount_cents), 0), "
        "COALESCE(SUM(CASE WHEN t.reimbursable = 0 THEN t.amount_cents ELSE 0 END), 0) "
        f"FROM transactions t JOIN categories c ON c.id = t.category_id{sql_where}", params).fetchone()
    filters = {k: v for k, v in args.items() if k != "page"}
    export_args = {k: args[k] for k in ("from", "to") if args.get(k)}
    if month and not export_args:
        first, last = dates.month_bounds(dates.parse_month(month))
        export_args = {"from": first.isoformat(), "to": last.isoformat()}
    return render_template("transactions.html", rows=rows[:per], has_more=len(rows) > per, page=page,
                           export_args=export_args,
                           count=stats[0], total=stats[1], counted=stats[2], q=q, cat=cat, month=month,
                           flag=flag, flags=FLAGS, categories=logic.categories(conn, include_archived=True),
                           filters=filters, date_from=args.get("from", ""), date_to=args.get("to", ""))


def _tx_or_404(conn, tid):
    row = conn.execute(
        "SELECT t.*, c.name AS category_name FROM transactions t JOIN categories c ON c.id = t.category_id "
        "WHERE t.id = ?", (tid,)).fetchone()
    if row is None:
        abort(404)
    return row


@bp.route("/tx/<int:tid>/edit", methods=["GET", "POST"])
def tx_edit(tid):
    conn = get_db()
    tx = _tx_or_404(conn, tid)
    errors = []
    if request.method == "POST":
        f = request.form
        try:
            amount = parse_money(f.get("amount"))
            if amount == 0:
                raise MoneyError("Enter an amount.")
        except MoneyError as exc:
            errors.append(str(exc))
        cat = category_or_none(conn, f.get("category"), allow_archived=True)
        if cat is None:
            errors.append("Pick a category.")
        try:
            d = form_date(f.get("date"), None)
            if d is None:
                raise ValueError
        except ValueError:
            errors.append("That date isn't valid.")
        reimb = 1 if f.get("reimbursable") else 0
        repaid_on = None
        if reimb and f.get("repaid"):
            try:
                repaid_on = form_date(f.get("repaid_on"), dates.today()).isoformat()
            except ValueError:
                errors.append("The repaid date isn't valid.")
        if not errors:
            conn.execute(
                "UPDATE transactions SET date = ?, amount_cents = ?, category_id = ?, place = ?, note = ?, "
                "reimbursable = ?, reimbursed_on = ?, needs_review = 0, updated_at = ? WHERE id = ?",
                (d.isoformat(), amount, cat["id"], f.get("place", "").strip()[:80],
                 f.get("note", "").strip()[:500], reimb, repaid_on, dates.now_iso(), tid))
            if cat["id"] != tx["category_id"]:
                text = tx["raw_description"] or f.get("place", "")
                if text:
                    importer.learn_rule(conn, text, cat["id"], correction=True)
            conn.commit()
            flash("Saved.", "ok")
            return redirect(safe_next(url_for(".transactions")))
    return render_template("tx_edit.html", tx=tx, errors=errors, form=request.form if errors else None,
                           categories=logic.categories(conn, include_archived=True),
                           next=safe_next(url_for(".transactions"))), (400 if errors else 200)


@bp.post("/tx/<int:tid>/delete")
def tx_delete(tid):
    conn = get_db()
    tx = _tx_or_404(conn, tid)
    conn.execute("DELETE FROM transactions WHERE id = ?", (tid,))
    conn.commit()
    flash(f"Deleted {fmt(tx['amount_cents'])} · {tx['category_name']}.", "ok")
    return redirect(safe_next(url_for(".transactions")))


@bp.post("/tx/<int:tid>/split")
def tx_split(tid):
    conn = get_db()
    _tx_or_404(conn, tid)
    try:
        owed = parse_money(request.form.get("owed"))
        new_id = logic.split_transaction(conn, tid, owed, request.form.get("who", ""), dates.now_iso())
    except (MoneyError, ValueError) as exc:
        flash(str(exc), "error")
        return redirect(url_for(".tx_edit", tid=tid, next=safe_next(url_for(".transactions"))))
    conn.commit()
    flash(f"Split: {fmt(owed)} is now reimbursable and waiting to be repaid.", "ok")
    return redirect(safe_next(url_for(".transactions")))


@bp.post("/tx/<int:tid>/repaid")
def tx_repaid(tid):
    conn = get_db()
    tx = _tx_or_404(conn, tid)
    if not tx["reimbursable"]:
        abort(400, description="That transaction isn't marked reimbursable.")
    new = None if tx["reimbursed_on"] else dates.today().isoformat()
    conn.execute("UPDATE transactions SET reimbursed_on = ?, updated_at = ? WHERE id = ?",
                 (new, dates.now_iso(), tid))
    conn.commit()
    flash("Marked repaid." if new else "Marked not repaid.", "ok")
    return redirect(safe_next(url_for(".dashboard")))


# ---------------------------------------------------------------- import

@bp.route("/import", methods=["GET", "POST"])
def import_upload():
    conn = get_db()
    if request.method == "POST":
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose a CSV file first.", "error")
            return redirect(url_for(".import_upload"))
        try:
            text = importer.decode(f.read())
            bid = importer.stage(conn, os.path.basename(f.filename), text)
        except importer.ImportError_ as exc:
            flash(str(exc), "error")
            return redirect(url_for(".import_upload"))
        return redirect(url_for(".import_preview", bid=bid))
    batches = conn.execute(
        "SELECT * FROM import_batches WHERE status != 'discarded' ORDER BY id DESC LIMIT 15").fetchall()
    return render_template("import_upload.html", batches=batches)


@bp.route("/import/<int:bid>")
def import_preview(bid):
    conn = get_db()
    batch = conn.execute("SELECT * FROM import_batches WHERE id = ?", (bid,)).fetchone()
    if batch is None:
        abort(404)
    if batch["status"] != "preview":
        flash("That import was already saved.", "ok")
        return redirect(url_for(".transactions", batch=bid))
    rows = conn.execute(
        "SELECT r.*, t.date AS dup_date, t.place AS dup_place, t.amount_cents AS dup_amount, "
        "t.source AS dup_source FROM import_rows r LEFT JOIN transactions t ON t.id = r.dup_tx_id "
        "WHERE r.batch_id = ? ORDER BY r.date DESC, r.row_no", (bid,)).fetchall()
    counts = {"new": 0, "imported": 0, "likely": 0, "payment": 0, "error": 0, "in_file": 0}
    for r in rows:
        if r["kind"] == "error":
            counts["error"] += 1
        elif r["kind"] == "payment":
            counts["payment"] += 1
        elif r["dup_status"] in ("imported", "likely"):
            counts[r["dup_status"]] += 1
        else:
            counts["new"] += 1
            if r["dup_status"] == "in_file":
                counts["in_file"] += 1
    total_new = sum(r["amount_cents"] for r in rows if importer.default_include(r))
    return render_template("import_preview.html", batch=batch, rows=rows, counts=counts, total_new=total_new,
                           categories=logic.categories(conn), include=importer.default_include)


@bp.post("/import/<int:bid>/flip")
def import_flip(bid):
    conn = get_db()
    batch = conn.execute("SELECT * FROM import_batches WHERE id = ?", (bid,)).fetchone()
    if batch is None:
        abort(404)
    try:
        importer.restage_with_flip(conn, bid, not batch["flip_sign"])
        flash("Flipped purchases and credits.", "ok")
    except importer.ImportError_ as exc:
        flash(str(exc), "error")
    return redirect(url_for(".import_preview", bid=bid))


@bp.post("/import/<int:bid>/confirm")
def import_confirm(bid):
    conn = get_db()
    choices = {}
    for raw in request.form.getlist("include"):
        if raw.isdigit():
            cat = request.form.get(f"cat_{raw}", "")
            if cat.isdigit():
                choices[int(raw)] = int(cat)
    try:
        n = importer.confirm(conn, bid, choices)
    except importer.ImportError_ as exc:
        flash(str(exc), "error")
        return redirect(url_for(".import_upload"))
    flash(f"Imported {n} transaction{'s' if n != 1 else ''}.", "ok")
    return redirect(url_for(".transactions", batch=bid))


@bp.post("/import/<int:bid>/discard")
def import_discard(bid):
    importer.discard(get_db(), bid)
    flash("Import discarded.", "ok")
    return redirect(url_for(".import_upload"))


# ---------------------------------------------------------------- goals

@bp.route("/goals")
def goals():
    conn = get_db()
    today = dates.today()
    overview = logic.goals_overview(conn, today, include_hidden=True)
    history = {}
    for item in overview:
        history[item["goal"]["id"]] = conn.execute(
            "SELECT * FROM goal_entries WHERE goal_id = ? ORDER BY date DESC, id DESC LIMIT 8",
            (item["goal"]["id"],)).fetchall()
    archived = conn.execute("SELECT * FROM goals WHERE archived = 1 ORDER BY name").fetchall()
    return render_template("goals.html", overview=overview, history=history, archived=archived)


def _goal_or_404(conn, gid):
    goal = conn.execute("SELECT * FROM goals WHERE id = ?", (gid,)).fetchone()
    if goal is None:
        abort(404)
    return goal


@bp.post("/goals/<int:gid>/entry")
def goal_entry(gid):
    conn = get_db()
    goal = _goal_or_404(conn, gid)
    try:
        balance = parse_money(request.form.get("balance"))
        owed = parse_money(request.form.get("owed") or "0") if goal["kind"] == "cash_after_cards" else 0
        d = form_date(request.form.get("date"), dates.today())
    except (MoneyError, ValueError) as exc:
        flash(str(exc) or "That date isn't valid.", "error")
        return redirect(url_for(".goals"))
    conn.execute(
        "INSERT INTO goal_entries(goal_id, date, balance_cents, cards_owed_cents, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (gid, d.isoformat(), balance, abs(owed), request.form.get("note", "").strip()[:200], dates.now_iso()))
    conn.commit()
    flash(f"Updated {goal['name']}.", "ok")
    return redirect(safe_next(url_for(".goals")))


@bp.post("/goals/entry/<int:eid>/delete")
def goal_entry_delete(eid):
    conn = get_db()
    conn.execute("DELETE FROM goal_entries WHERE id = ?", (eid,))
    conn.commit()
    flash("Entry deleted.", "ok")
    return redirect(url_for(".goals"))


@bp.post("/goals/new")
def goal_new():
    conn = get_db()
    name = request.form.get("name", "").strip()[:60]
    kind = request.form.get("kind", "balance")
    try:
        target = parse_money(request.form.get("target"))
    except MoneyError as exc:
        flash(str(exc), "error")
        return redirect(url_for(".goals"))
    if not name or kind not in ("balance", "cash_after_cards") or target < 0:
        flash("Give the goal a name and a target.", "error")
        return redirect(url_for(".goals"))
    conn.execute("INSERT INTO goals(name, kind, target_cents, sort_order) VALUES (?, ?, ?, 100)",
                 (name, kind, target))
    conn.commit()
    flash(f"Added goal “{name}”.", "ok")
    return redirect(url_for(".goals"))


@bp.post("/goals/<int:gid>/update")
def goal_update(gid):
    conn = get_db()
    goal = _goal_or_404(conn, gid)
    f = request.form
    try:
        target = parse_money(f.get("target")) if f.get("target") else goal["target_cents"]
        show_until = dates.parse_date(f["show_until"]).isoformat() if f.get("show_until") else None
    except (MoneyError, ValueError):
        flash("Check the target and date.", "error")
        return redirect(url_for(".goals"))
    conn.execute("UPDATE goals SET name = ?, target_cents = ?, show_until = ?, archived = ?, "
                 "auto_from_accounts = ? WHERE id = ?",
                 ((f.get("name") or goal["name"]).strip()[:60], max(0, target), show_until,
                  1 if f.get("archived") else 0, 1 if f.get("auto") else 0, gid))
    conn.commit()
    flash("Goal saved.", "ok")
    return redirect(url_for(".goals"))


# ---------------------------------------------------------------- review & export

def _review_range(conn):
    first = logic.first_any_month(conn) or current_month()
    end_default = max(current_month(), first)
    start = month_arg("from", max(first, dates.add_months(end_default, -11)))
    end = month_arg("to", end_default)
    if end < start:
        start, end = end, start
    if len(list(dates.month_iter(start, end))) > 36:
        start = dates.add_months(end, -35)
    return start, end


@bp.route("/review")
def review():
    conn = get_db()
    start, end = _review_range(conn)
    months = logic.review_months(conn, start, end)
    upcoming_from = max(current_month(), logic.first_budget_month(conn) or current_month())
    upcoming = []
    for mk in dates.month_iter(upcoming_from, dates.add_months(upcoming_from, 11)):
        pays = logic.paydays_in_month(conn, mk)
        upcoming.append({"month": mk, "paydays": pays, "extra": len(pays) >= 3})
    return render_template("review.html", months=list(reversed(months)), start=start, end=end,
                           tx_from=dates.month_bounds(start)[0].isoformat(),
                           tx_to=dates.month_bounds(end)[1].isoformat(),
                           upcoming=upcoming, labels=logic.STATUS_LABELS,
                           checks=int(logic.get_setting(conn, "budget_checks_per_month", "2")))


def _csv_response(rows, filename):
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow(row)
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@bp.route("/export/transactions.csv")
def export_transactions():
    conn = get_db()
    where, params = [], []
    for key, op in (("from", ">="), ("to", "<=")):
        if request.args.get(key):
            try:
                where.append(f"t.date {op} ?")
                params.append(dates.parse_date(request.args[key]).isoformat())
            except ValueError:
                abort(400, description="Bad date.")
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    rows = [["date", "amount", "category", "category_type", "place", "note", "reimbursable",
             "repaid_on", "source"]]
    for r in conn.execute(
            "SELECT t.*, c.name AS cname, c.kind AS ckind FROM transactions t JOIN categories c "
            f"ON c.id = t.category_id{sql_where} ORDER BY t.date, t.id", params):
        rows.append([r["date"], plain(r["amount_cents"]), csv_safe(r["cname"]), r["ckind"],
                     csv_safe(r["place"]), csv_safe(r["note"]), "yes" if r["reimbursable"] else "no",
                     r["reimbursed_on"] or "", r["source"]])
    return _csv_response(rows, f"transactions-{dates.today().isoformat()}.csv")


@bp.route("/export/review.csv")
def export_review():
    conn = get_db()
    start, end = _review_range(conn)
    rows = [["month", "category", "category_type", "budget", "actual", "difference", "status",
             "setaside_fund", "paydays_in_month"]]
    for m in logic.review_months(conn, start, end):
        s = m["summary"]
        n = len(m["paydays"])
        for r in s["spending"]:
            rows.append([s["month"], csv_safe(r["name"]), r["kind"], plain(r["limit"]), plain(r["spent"]),
                         plain(r["left"]), logic.STATUS_LABELS[r["status"]], "", n])
        for r in s["setasides"]:
            rows.append([s["month"], csv_safe(r["name"]), r["kind"], plain(r["limit"]), plain(r["spent"]),
                         "", logic.STATUS_LABELS[r["status"]], "" if r["fund"] is None else plain(r["fund"]), n])
        for r in s["saving"]:
            rows.append([s["month"], csv_safe(r["name"]), r["kind"], plain(r["limit"]), plain(r["spent"]),
                         plain(r["left"]), "", "", n])
        t = s["total"]
        rows.append([s["month"], "TOTAL SPENDING", "", plain(t["budget"]), plain(t["spent"]), plain(t["left"]),
                     logic.STATUS_LABELS[t["status"]], "", n])
    return _csv_response(rows, f"budget-review-{start}-to-{end}.csv")


# ---------------------------------------------------------------- settings

@bp.route("/settings")
def settings():
    conn = get_db()
    cur = current_month()
    plist = logic.periods(conn)
    anchor, interval = logic.pay_schedule(conn)
    status = backup.read_status(current_app.config["BACKUP_DIR"])
    files = backup.list_backups(current_app.config["BACKUP_DIR"])
    return render_template(
        "settings.html",
        categories=logic.categories(conn, include_archived=True),
        kinds=logic.KIND_LABELS,
        periods=plist,
        current_mk=cur,
        locked={p["id"]: logic.period_is_locked(p, cur) for p in plist},
        has_comparison=any(p["is_comparison"] for p in plist),
        real_periods=[p for p in plist if not p["is_comparison"]],
        first_real=logic.first_budget_month(conn),
        compare_default=dates.month_of(dates.parse_date(
            logic.get_setting(conn, "sfin_import_from", "") or simplefin.DEFAULT_IMPORT_FROM)),
        in_effect=(logic.period_for_month(conn, cur) or {"id": None})["id"],
        anchor=anchor, interval=interval,
        checks=logic.get_setting(conn, "budget_checks_per_month", "2"),
        normal_budget=int(logic.get_setting(conn, "normal_budget_cents", "0")),
        moved=conn.execute("SELECT * FROM paydays_moved ORDER BY scheduled_date").fetchall(),
        upcoming_paydays=logic.paydays_between(conn, dates.today(), dates.today() + timedelta(days=120)),
        drinks_cat=logic.get_setting(conn, "drinks_category_id", ""),
        drinks_weekly=int(logic.get_setting(conn, "drinks_weekly_cents", "1700")),
        drinks_start=logic.get_setting(conn, "drinks_start", ""),
        week_start=logic.get_setting(conn, "week_start", "mon"),
        trips=conn.execute("SELECT * FROM trips ORDER BY start_date").fetchall(),
        backup_status=status,
        backup_count=len(files),
        bank=simplefin.status(conn, data_dir()),
        notify_ready=__import__("budget.digest", fromlist=["load_creds"]).load_creds(data_dir()) is not None,
        digest_time=logic.get_setting(conn, "digest_time", "08:00") or "08:00",
        digest_enabled=logic.get_setting(conn, "digest_enabled", "1") == "1",
        digest_last_sent=logic.get_setting(conn, "digest_last_sent", ""),
        digest_last_error=logic.get_setting(conn, "digest_last_error", ""),
        bank_accounts=simplefin.accounts(conn),
        bank_kinds=simplefin.KIND_LABELS,
        balance_goals=conn.execute("SELECT id, name FROM goals WHERE kind = 'balance' AND archived = 0 "
                                   "ORDER BY sort_order, id").fetchall(),
    )


@bp.post("/settings/categories/new")
def category_new():
    conn = get_db()
    name = request.form.get("name", "").strip()[:60]
    kind = request.form.get("kind", "spending")
    if not name or kind not in logic.KIND_LABELS:
        flash("Give the category a name and type.", "error")
    elif conn.execute("SELECT 1 FROM categories WHERE name = ?", (name,)).fetchone():
        flash("A category with that name already exists.", "error")
    else:
        top = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM categories").fetchone()[0]
        conn.execute("INSERT INTO categories(name, kind, sort_order) VALUES (?, ?, ?)", (name, kind, top + 10))
        conn.commit()
        flash(f"Added {name}. Set its limit under Budget periods.", "ok")
    return redirect(url_for(".settings") + "#categories")


@bp.post("/settings/categories/<int:cid>")
def category_update(cid):
    conn = get_db()
    cat = category_or_none(conn, cid, allow_archived=True)
    if cat is None:
        abort(404)
    f = request.form
    name = (f.get("name") or cat["name"]).strip()[:60]
    kind = f.get("kind", cat["kind"])
    if kind not in logic.KIND_LABELS:
        kind = cat["kind"]
    try:
        sort_order = int(f.get("sort_order", cat["sort_order"]))
        opening = parse_money(f.get("opening")) if f.get("opening") else cat["setaside_opening_cents"]
    except (ValueError, MoneyError):
        flash("Check the order and opening balance.", "error")
        return redirect(url_for(".settings") + "#categories")
    clash = conn.execute("SELECT 1 FROM categories WHERE name = ? AND id != ?", (name, cid)).fetchone()
    if clash:
        flash("Another category already has that name.", "error")
        return redirect(url_for(".settings") + "#categories")
    conn.execute("UPDATE categories SET name = ?, kind = ?, sort_order = ?, archived = ?, "
                 "setaside_opening_cents = ? WHERE id = ?",
                 (name, kind, sort_order, 1 if f.get("archived") else 0, opening, cid))
    conn.commit()
    flash(f"Saved {name}.", "ok")
    return redirect(url_for(".settings") + "#categories")


@bp.route("/settings/periods/<int:pid>", methods=["GET", "POST"])
def period_edit(pid):
    conn = get_db()
    period = conn.execute("SELECT * FROM budget_periods WHERE id = ?", (pid,)).fetchone()
    if period is None:
        abort(404)
    cur = current_month()
    locked = logic.period_is_locked(period, cur)
    if request.method == "POST" and period["is_comparison"]:
        flash("Comparison periods can't be edited. Delete it and add a new one instead.", "error")
        return redirect(url_for(".period_edit", pid=pid))
    if request.method == "POST":
        new_limits, errors = {}, []
        for c in logic.categories(conn, include_archived=True):
            raw = request.form.get(f"limit_{c['id']}")
            if raw is None:
                continue
            try:
                cents = parse_money(raw or "0")
                if cents < 0:
                    raise MoneyError("Limits can't be negative.")
                new_limits[c["id"]] = cents
            except MoneyError as exc:
                errors.append(f"{c['name']}: {exc}")
        label = request.form.get("label", "").strip()[:80] or None
        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for(".period_edit", pid=pid))
        if locked:
            # History is never rewritten: changes start this month.
            old = logic.period_limits(conn, pid)
            changed = {cid: v for cid, v in new_limits.items() if old.get(cid, 0) != v}
            new_pid = logic.set_limits_from_month(conn, cur, changed)
            conn.commit()
            flash(f"Saved. The new limits apply from {dates.month_label(cur)} on; earlier months keep "
                  "their old limits.", "ok")
            return redirect(url_for(".period_edit", pid=new_pid))
        logic.set_limits_from_month(conn, period["start_month"], new_limits, label=label)
        conn.commit()
        flash("Limits saved.", "ok")
        return redirect(url_for(".period_edit", pid=pid))
    limits = logic.period_limits(conn, pid)
    nxt = conn.execute("SELECT * FROM budget_periods WHERE start_month > ? ORDER BY start_month LIMIT 1",
                       (period["start_month"],)).fetchone()
    cats = logic.categories(conn, include_archived=True)
    totals = {"spend": 0, "save": 0}
    for c in cats:
        key = "save" if c["kind"] in ("savings", "investing") else "spend"
        totals[key] += limits.get(c["id"], 0)
    return render_template("period_edit.html", period=period, limits=limits, categories=cats, locked=locked,
                           current_mk=cur, next_period=nxt, totals=totals, kinds=logic.KIND_LABELS,
                           normal_budget=int(logic.get_setting(conn, "normal_budget_cents", "0")))


@bp.post("/settings/periods/new")
def period_new():
    conn = get_db()
    try:
        mk = dates.parse_month(request.form.get("start_month", ""))
    except ValueError:
        flash("Pick a starting month.", "error")
        return redirect(url_for(".settings") + "#periods")
    if mk < current_month():
        flash("A new budget period can't start in the past.", "error")
        return redirect(url_for(".settings") + "#periods")
    if conn.execute("SELECT 1 FROM budget_periods WHERE start_month = ?", (mk,)).fetchone():
        flash("A period already starts that month.", "error")
        return redirect(url_for(".settings") + "#periods")
    pid = logic.set_limits_from_month(conn, mk, {}, label=request.form.get("label", "").strip()[:80] or None)
    conn.commit()
    flash(f"Created a period starting {dates.month_label(mk)}, copied from the limits in effect.", "ok")
    return redirect(url_for(".period_edit", pid=pid))


@bp.post("/settings/periods/<int:pid>/delete")
def period_delete(pid):
    conn = get_db()
    period = conn.execute("SELECT * FROM budget_periods WHERE id = ?", (pid,)).fetchone()
    if period is None:
        abort(404)
    if period["is_comparison"]:
        conn.execute("DELETE FROM budget_periods WHERE id = ?", (pid,))
        conn.commit()
        flash("Comparison removed. Past months now show without a budget.", "ok")
    elif logic.period_is_locked(period, current_month()) or period["start_month"] == current_month():
        flash("Periods already in effect can't be deleted.", "error")
    else:
        conn.execute("DELETE FROM budget_periods WHERE id = ?", (pid,))
        conn.commit()
        flash("Period deleted.", "ok")
    return redirect(url_for(".settings") + "#periods")


@bp.post("/settings/paydays")
def paydays_update():
    conn = get_db()
    f = request.form
    try:
        anchor = dates.parse_date(f.get("anchor", ""))
        interval = int(f.get("interval", "14"))
        checks = int(f.get("checks", "2"))
        normal = parse_money(f.get("normal_budget") or "0")
        if not (1 <= interval <= 62 and 1 <= checks <= 5):
            raise ValueError
    except (ValueError, MoneyError):
        flash("Check the payday settings.", "error")
        return redirect(url_for(".settings") + "#paydays")
    logic.set_setting(conn, "payday_anchor", anchor.isoformat())
    logic.set_setting(conn, "payday_interval_days", interval)
    logic.set_setting(conn, "budget_checks_per_month", checks)
    logic.set_setting(conn, "normal_budget_cents", normal)
    conn.commit()
    flash("Payday schedule saved.", "ok")
    return redirect(url_for(".settings") + "#paydays")


@bp.post("/settings/paydays/move")
def payday_move():
    conn = get_db()
    try:
        scheduled = dates.parse_date(request.form.get("scheduled", ""))
        actual = None if request.form.get("skip") else dates.parse_date(request.form.get("actual", ""))
    except ValueError:
        flash("Pick the scheduled payday and the new date.", "error")
        return redirect(url_for(".settings") + "#paydays")
    anchor, interval = logic.pay_schedule(conn)
    if scheduled < anchor or (scheduled - anchor).days % interval:
        flash("That date isn't one of your scheduled paydays.", "error")
        return redirect(url_for(".settings") + "#paydays")
    conn.execute("INSERT INTO paydays_moved(scheduled_date, actual_date) VALUES (?, ?) "
                 "ON CONFLICT(scheduled_date) DO UPDATE SET actual_date = excluded.actual_date",
                 (scheduled.isoformat(), actual.isoformat() if actual else None))
    conn.commit()
    flash("Payday updated.", "ok")
    return redirect(url_for(".settings") + "#paydays")


@bp.post("/settings/paydays/move/<scheduled>/delete")
def payday_move_delete(scheduled):
    conn = get_db()
    conn.execute("DELETE FROM paydays_moved WHERE scheduled_date = ?", (scheduled,))
    conn.commit()
    flash("Payday change removed.", "ok")
    return redirect(url_for(".settings") + "#paydays")


@bp.post("/settings/drinks")
def drinks_update():
    conn = get_db()
    f = request.form
    try:
        cat = category_or_none(conn, f.get("category"))
        weekly = parse_money(f.get("weekly"))
        start = dates.parse_date(f.get("start", ""))
        week_start = f.get("week_start", "mon")
        if cat is None or weekly < 0 or week_start not in ("mon", "sun"):
            raise ValueError
    except (ValueError, MoneyError):
        flash("Check the weekly tracker settings.", "error")
        return redirect(url_for(".settings") + "#drinks")
    logic.set_setting(conn, "drinks_category_id", cat["id"])
    logic.set_setting(conn, "drinks_weekly_cents", weekly)
    logic.set_setting(conn, "drinks_start", start.isoformat())
    logic.set_setting(conn, "week_start", week_start)
    conn.commit()
    flash("Weekly tracker saved.", "ok")
    return redirect(url_for(".settings") + "#drinks")


@bp.post("/settings/trips/<int:tid>")
def trip_update(tid):
    conn = get_db()
    f = request.form
    if f.get("delete"):
        conn.execute("DELETE FROM trips WHERE id = ?", (tid,))
        conn.commit()
        flash("Trip removed.", "ok")
        return redirect(url_for(".settings") + "#trips")
    try:
        start, end = dates.parse_date(f.get("start", "")), dates.parse_date(f.get("end", ""))
        if end < start:
            raise ValueError
    except ValueError:
        flash("Check the trip dates.", "error")
        return redirect(url_for(".settings") + "#trips")
    spend = category_or_none(conn, f.get("spending"))
    lodge = category_or_none(conn, f.get("lodging"))
    values = ((f.get("name") or "Trip").strip()[:60], start.isoformat(), end.isoformat(),
              spend["id"] if spend else None, lodge["id"] if lodge else None)
    if tid == 0:
        conn.execute("INSERT INTO trips(name, start_date, end_date, spending_category_id, lodging_category_id) "
                     "VALUES (?, ?, ?, ?, ?)", values)
    else:
        conn.execute("UPDATE trips SET name = ?, start_date = ?, end_date = ?, spending_category_id = ?, "
                     "lodging_category_id = ? WHERE id = ?", values + (tid,))
    conn.commit()
    flash("Trip saved.", "ok")
    return redirect(url_for(".settings") + "#trips")


@bp.post("/settings/theme")
def theme():
    value = request.form.get("theme", "auto")
    if value not in ("auto", "light", "dark"):
        value = "auto"
    resp = redirect(safe_next(url_for(".settings")))
    resp.set_cookie("theme", value, max_age=365 * 86400, secure=current_app.config["SESSION_COOKIE_SECURE"],
                    httponly=True, samesite="Lax")
    return resp


@bp.post("/settings/password")
def password():
    conn = get_db()
    err = auth.change_password(conn, g.user, request.form.get("current", ""), request.form.get("new", ""),
                               request.form.get("confirm", ""))
    flash(err or "Password changed. Other devices are signed out.", "error" if err else "ok")
    return redirect(url_for(".settings") + "#account")


@bp.post("/settings/backup")
def backup_now():
    try:
        path = backup.make_backup(current_app.config["DB_PATH"], current_app.config["BACKUP_DIR"])
        backup.prune(current_app.config["BACKUP_DIR"])
        flash(f"Backup saved: {os.path.basename(path)}", "ok")
    except Exception as exc:  # surface any disk/permission problem to the user
        flash(f"Backup failed: {exc}", "error")
    return redirect(url_for(".settings") + "#backups")


@bp.route("/settings/backup/latest")
def backup_download():
    files = backup.list_backups(current_app.config["BACKUP_DIR"])
    if not files:
        abort(404)
    return send_file(files[-1], as_attachment=True, download_name=os.path.basename(files[-1]),
                     mimetype="application/gzip")


# ---------------------------------------------------------------- automatic purchases: quick check

@bp.route("/check", methods=["GET", "POST"])
def check():
    """Purchases added automatically whose category was a guess. One screen to confirm them all."""
    conn = get_db()
    if request.method == "POST":
        done = 0
        for raw in request.form.getlist("tx"):
            if not raw.isdigit():
                continue
            tx = conn.execute("SELECT * FROM transactions WHERE id = ? AND needs_review = 1", (int(raw),)).fetchone()
            cat = category_or_none(conn, request.form.get(f"cat_{raw}"))
            if tx is None or cat is None:
                continue
            conn.execute("UPDATE transactions SET category_id = ?, needs_review = 0, updated_at = ? WHERE id = ?",
                         (cat["id"], dates.now_iso(), tx["id"]))
            text = tx["raw_description"] or tx["place"]
            if text:
                # You confirmed it, so remember it for this merchant next time.
                importer.learn_rule(conn, text, cat["id"], correction=True)
            done += 1
        conn.commit()
        more = simplefin.resuggest(conn)
        flash(f"Saved {done} purchase{'s' if done != 1 else ''}. Next time they'll be categorized automatically."
              + (f" That also sorted {more} other{'s' if more != 1 else ''} from the same places." if more else ""), "ok")
        return redirect(url_for(".check"))
    rows = conn.execute(
        "SELECT t.*, a.name AS account_name, a.org_name FROM transactions t "
        "LEFT JOIN sfin_seen s ON s.tx_id = t.id LEFT JOIN sfin_accounts a ON a.id = s.account_id "
        "WHERE t.needs_review = 1 ORDER BY t.date DESC, t.id DESC LIMIT 200").fetchall()
    return render_template("check.html", rows=rows, categories=logic.categories(conn))


# ---------------------------------------------------------------- bank sync (SimpleFIN)

@bp.post("/settings/bank/connect")
def bank_connect():
    conn = get_db()
    try:
        simplefin.claim(conn, data_dir(), request.form.get("token", ""))
    except simplefin.SyncError as exc:
        flash(str(exc), "error")
        return redirect(url_for(".settings") + "#bank")
    try:
        s = simplefin.sync(conn, data_dir())
        flash(f"Connected. Found {s['accounts']} account{'s' if s['accounts'] != 1 else ''}. Check each one's type "
              "below; purchases will be added automatically from now on.", "ok")
    except simplefin.SyncError as exc:
        flash(f"Connected, but the first sync failed: {exc}", "error")
    return redirect(url_for(".settings") + "#bank")


@bp.post("/settings/bank/sync")
def bank_sync():
    conn = get_db()
    try:
        s = simplefin.sync(conn, data_dir(), manual=True)
        msg = (f"Synced: {s['imported']} added, {s['matched']} already entered, {s['skipped']} skipped "
               "(payments, deposits, transfers).")
        if s["review"]:
            msg += f" {s['review']} need a quick category check."
        flash(msg, "ok")
        for m in s.get("messages", []):
            flash(f"SimpleFIN: {m}", "error")
    except simplefin.SyncError as exc:
        flash(str(exc), "error")
    return redirect(safe_next(url_for(".settings") + "#bank"))


@bp.post("/settings/bank/disconnect")
def bank_disconnect():
    simplefin.disconnect(get_db(), data_dir())
    flash("Disconnected. Also remove this app's access on the SimpleFIN site. Purchases already added are kept.", "ok")
    return redirect(url_for(".settings") + "#bank")


@bp.post("/settings/bank/options")
def bank_options():
    conn = get_db()
    try:
        start = dates.parse_date(request.form.get("import_from", ""))
    except ValueError:
        flash("Pick a valid start date.", "error")
        return redirect(url_for(".settings") + "#bank")
    earliest = dates.today() - timedelta(days=simplefin.MAX_WINDOW_DAYS)
    if start < earliest:
        flash(f"SimpleFIN only goes back about 90 days, so the earliest is {dates.short_date(earliest)}.", "error")
        start = earliest
    earlier = simplefin.set_import_from(conn, start)
    flash(f"Bank purchases on or after {dates.short_date(start)}, {start.year} will be added.", "ok")
    if earlier and simplefin.is_connected(data_dir()):
        try:
            s = simplefin.sync(conn, data_dir())
            flash(f"Added {s['imported']} past purchases ({s['matched']} you'd already entered, {s['skipped']} "
                  f"payments/deposits/transfers skipped). {s['review']} need a category check.", "ok")
            first = logic.first_budget_month(conn)
            if first and dates.month_of(start) < first and not conn.execute(
                    "SELECT 1 FROM budget_periods WHERE is_comparison = 1").fetchone():
                flash("To see how those months compare with your budget, add a comparison under "
                      "Budget periods below.", "ok")
        except simplefin.SyncError as exc:
            flash(f"Couldn't fetch past purchases yet: {exc}", "error")
    return redirect(url_for(".settings") + "#bank")


@bp.post("/settings/periods/compare")
def period_compare():
    conn = get_db()
    try:
        mk = dates.parse_month(request.form.get("start_month", ""))
        source = int(request.form.get("source", "0"))
        pid = logic.create_comparison_period(conn, mk, source)
        conn.commit()
    except ValueError as exc:
        flash(str(exc) or "Pick a month.", "error")
        return redirect(url_for(".settings") + "#periods")
    flash(f"Months from {dates.month_label(mk)} until your budget starts are now compared with that budget. "
          "See them on the dashboard (‹ arrow) or in Review.", "ok")
    return redirect(url_for(".review", **{"from": mk}))


@bp.post("/settings/bank/accounts/<path:aid>")
def bank_account(aid):
    conn = get_db()
    acct = conn.execute("SELECT * FROM sfin_accounts WHERE id = ?", (aid,)).fetchone()
    if acct is None:
        abort(404)
    kind = request.form.get("kind", acct["kind"])
    if kind not in simplefin.KIND_LABELS:
        kind = acct["kind"]
    goal = request.form.get("goal_id", "")
    goal_id = int(goal) if goal.isdigit() and conn.execute(
        "SELECT 1 FROM goals WHERE id = ? AND kind = 'balance'", (int(goal),)).fetchone() else None
    conn.execute("UPDATE sfin_accounts SET kind = ?, goal_id = ? WHERE id = ?",
                 (kind, goal_id if kind == "savings" else None, aid))
    conn.commit()
    changed = simplefin.reclassify(conn) if kind != acct["kind"] else {"removed": 0, "to_savings": 0}
    msg = f"Saved {acct['name']}."
    if changed["removed"]:
        msg += f" Removed {changed['removed']} earlier item{'s' if changed['removed'] != 1 else ''} that this type doesn't count."
    flash(msg, "ok")
    return redirect(url_for(".settings") + "#bank")


@bp.route("/bank/skipped")
def bank_skipped():
    conn = get_db()
    rows = conn.execute(
        "SELECT s.*, a.name AS account_name, a.org_name FROM sfin_seen s LEFT JOIN sfin_accounts a ON a.id = s.account_id "
        "WHERE s.status IN ('skipped', 'matched') AND s.reason != 'before the budget start date' "
        "ORDER BY s.date DESC, s.seen_at DESC LIMIT 200").fetchall()
    return render_template("bank_skipped.html", rows=rows)


@bp.post("/bank/skipped/add")
def bank_skipped_add():
    tx_id = simplefin.add_skipped_as_spending(get_db(), request.form.get("external_id", ""))
    if tx_id:
        flash("Added as spending. Check its category.", "ok")
        return redirect(url_for(".tx_edit", tid=tx_id, next=url_for(".bank_skipped")))
    flash("That item couldn't be added.", "error")
    return redirect(url_for(".bank_skipped"))


# ---------------------------------------------------------------- subscriptions

@bp.route("/subscriptions")
def subscriptions():
    from . import subs
    conn = get_db()
    items = subs.detect(conn, dates.today())
    return render_template("subscriptions.html", subs_items=[i for i in items if i["is_subscription"]],
                           other=[i for i in items if not i["is_subscription"]],
                           total=subs.monthly_total(items),
                           budget=logic.limits_for_month(conn, default_month(conn)).get(
                               (conn.execute("SELECT id FROM categories WHERE name = 'Subscriptions'").fetchone() or {"id": 0})["id"], 0))


@bp.post("/subscriptions/flag")
def subscription_flag():
    from . import subs
    conn = get_db()
    key = request.form.get("key", "")[:80]
    status = request.form.get("status", "")
    if key:
        subs.set_flag(conn, key, status, dates.today())
        flash({"cancelled": "Marked cancelled. You'll get an alert if it charges again.",
               "ignore": "Hidden from subscriptions."}.get(status, "Restored."), "ok")
    return redirect(url_for(".subscriptions"))


# ---------------------------------------------------------------- morning summary (Pushover)

@bp.route("/summary")
def summary_preview():
    from . import digest
    conn = get_db()
    title, msg, priority = digest.build(conn, dates.today(), data_dir(), current_app.config["BACKUP_DIR"])
    return render_template("summary.html", title=title, msg=msg, priority=priority)


@bp.post("/settings/notify")
def notify_settings():
    from . import digest
    conn = get_db()
    f = request.form
    if f.get("action") == "remove":
        digest.remove_creds(data_dir())
        flash("Pushover keys removed. No more morning summaries.", "ok")
        return redirect(url_for(".settings") + "#notify")
    token, user = f.get("token", "").strip(), f.get("user", "").strip()
    if token or user:
        try:
            digest.validate(token, user)
        except digest.NotifyError as exc:
            flash(str(exc), "error")
            return redirect(url_for(".settings") + "#notify")
        digest.save_creds(data_dir(), token, user)
        flash("Pushover connected.", "ok")
    hhmm = f.get("time", "08:00")
    try:
        h, m = (int(x) for x in hhmm.split(":"))
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError
        logic.set_setting(conn, "digest_time", f"{h:02d}:{m:02d}")
    except ValueError:
        flash("Pick a valid time.", "error")
    logic.set_setting(conn, "digest_enabled", "1" if f.get("enabled") else "0")
    logic.set_setting(conn, "app_url", request.host_url.rstrip("/"))
    conn.commit()
    if f.get("action") == "test":
        try:
            digest.send_daily(conn, dates.today(), data_dir(), current_app.config["BACKUP_DIR"], force=True)
            flash("Sent today's summary to your phone.", "ok")
        except digest.NotifyError as exc:
            flash(str(exc), "error")
    else:
        flash("Notification settings saved.", "ok")
    return redirect(url_for(".settings") + "#notify")
