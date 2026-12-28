"""Daily SQLite backups: consistent snapshot, integrity check, gzip, pruning, restore.

Run as a long-lived process:   python -m budget.backup daemon
One-off backup:                python -m budget.backup now
"""
import gzip
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta

from . import dates

PREFIX = "budget-"
SUFFIX = ".sqlite3.gz"


def _paths():
    db_path = os.environ.get("BUDGET_DB", "/data/budget.sqlite3")
    backup_dir = os.environ.get("BUDGET_BACKUP_DIR", "/backups")
    return db_path, backup_dir


def check_sqlite_file(path):
    """Return (ok, details) for an uncompressed SQLite file."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                return False, f"integrity_check: {result}"
            tx = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            cats = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
            users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            return True, {"transactions": tx, "categories": cats, "users": users}
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return False, str(exc)


def _gunzip_to(src_gz, dest):
    with gzip.open(src_gz, "rb") as fin, open(dest, "wb") as fout:
        shutil.copyfileobj(fin, fout)


def verify_backup(path):
    """Decompress a backup to a temp file and check it. Returns (ok, details)."""
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "check.sqlite3")
        try:
            _gunzip_to(path, target)
        except (OSError, EOFError) as exc:
            return False, f"cannot decompress: {exc}"
        return check_sqlite_file(target)


def make_backup(db_path=None, backup_dir=None, when=None):
    """Snapshot the live database with SQLite's online backup API. Returns the file path."""
    env_db, env_dir = _paths()
    db_path = db_path or env_db
    backup_dir = backup_dir or env_dir
    os.makedirs(backup_dir, exist_ok=True)
    when = when or dates.now()
    name = f"{PREFIX}{when.strftime('%Y%m%d-%H%M%S')}{SUFFIX}"
    final = os.path.join(backup_dir, name)

    with tempfile.TemporaryDirectory(dir=backup_dir) as tmp:
        raw = os.path.join(tmp, "snapshot.sqlite3")
        src = sqlite3.connect(db_path, timeout=30)
        dst = sqlite3.connect(raw)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        ok, details = check_sqlite_file(raw)
        if not ok:
            raise RuntimeError(f"backup failed verification: {details}")
        partial = os.path.join(tmp, name)
        with open(raw, "rb") as fin, gzip.open(partial, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        ok, details = verify_backup(partial)
        if not ok:
            raise RuntimeError(f"compressed backup failed verification: {details}")
        with open(partial, "rb") as f:
            os.fsync(f.fileno())
        os.replace(partial, final)

    _write_status(backup_dir, {"ok": True, "file": name, "at": when.isoformat(timespec="seconds"),
                               "details": details, "size": os.path.getsize(final)})
    return final


def _write_status(backup_dir, status):
    path = os.path.join(backup_dir, "last_backup.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(status, f)
    os.replace(tmp, path)


def read_status(backup_dir=None):
    backup_dir = backup_dir or _paths()[1]
    try:
        with open(os.path.join(backup_dir, "last_backup.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def list_backups(backup_dir=None):
    backup_dir = backup_dir or _paths()[1]
    try:
        names = sorted(n for n in os.listdir(backup_dir) if n.startswith(PREFIX) and n.endswith(SUFFIX))
    except FileNotFoundError:
        return []
    return [os.path.join(backup_dir, n) for n in names]


def _stamp(path):
    base = os.path.basename(path)[len(PREFIX):-len(SUFFIX)]
    return datetime.strptime(base, "%Y%m%d-%H%M%S")


def prune(backup_dir=None, keep_daily=30, keep_monthly=12):
    """Keep the newest backup per day for 30 days and per month for 12 months."""
    files = list_backups(backup_dir)
    keep, seen_days, seen_months = set(), [], []
    for path in sorted(files, reverse=True):
        st = _stamp(path)
        day, month = st.date(), (st.year, st.month)
        if day not in seen_days and len(seen_days) < keep_daily:
            seen_days.append(day)
            keep.add(path)
        if month not in seen_months and len(seen_months) < keep_monthly:
            seen_months.append(month)
            keep.add(path)
    removed = []
    for path in files:
        if path not in keep:
            os.remove(path)
            removed.append(path)
    return removed


def restore(backup_path, db_path=None):
    """Replace the database with a backup. Stop the app first (see scripts/restore.sh).

    The current database is kept next to it as budget.sqlite3.pre-restore-<time>.
    """
    db_path = db_path or _paths()[0]
    ok, details = verify_backup(backup_path)
    if not ok:
        raise RuntimeError(f"refusing to restore a bad backup: {details}")
    directory = os.path.dirname(os.path.abspath(db_path))
    staged = os.path.join(directory, ".restore.sqlite3")
    _gunzip_to(backup_path, staged)
    ok, details = check_sqlite_file(staged)
    for ext in ("-wal", "-shm"):  # side files SQLite created while checking the staged copy
        if os.path.exists(staged + ext):
            os.remove(staged + ext)
    if not ok:
        os.remove(staged)
        raise RuntimeError(f"restored file failed verification: {details}")
    if os.path.exists(db_path):
        # Fold any WAL contents into the old file before setting it aside.
        try:
            c = sqlite3.connect(db_path)
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            c.close()
        except sqlite3.DatabaseError:
            pass
        os.replace(db_path, f"{db_path}.pre-restore-{dates.now().strftime('%Y%m%d-%H%M%S')}")
    for ext in ("-wal", "-shm"):
        if os.path.exists(db_path + ext):
            os.remove(db_path + ext)
    os.replace(staged, db_path)
    return details


def _next_run(now, hhmm):
    hour, minute = (int(x) for x in hhmm.split(":"))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def run_once(log=print):
    path = make_backup()
    removed = prune()
    log(f"[backup] wrote {path}; pruned {len(removed)} old file(s)")


def daemon():
    hhmm = os.environ.get("BUDGET_BACKUP_TIME", "03:15")
    db_path, backup_dir = _paths()
    log = lambda msg: print(msg, flush=True)  # noqa: E731
    while not os.path.exists(db_path):
        log("[backup] waiting for the database to be created...")
        time.sleep(30)
    status = read_status(backup_dir)
    if not status or (dates.now() - datetime.fromisoformat(status["at"])) > timedelta(hours=24):
        try:
            run_once(log)
        except Exception as exc:  # keep the daemon alive; record the failure
            _write_status(backup_dir, {"ok": False, "at": dates.now_iso(), "error": str(exc)})
            log(f"[backup] FAILED: {exc}")
    while True:
        nxt = _next_run(dates.now(), hhmm)
        log(f"[backup] next backup at {nxt.isoformat(timespec='minutes')}")
        time.sleep(max(1, (nxt - dates.now()).total_seconds()))
        try:
            run_once(log)
        except Exception as exc:
            _write_status(backup_dir, {"ok": False, "at": dates.now_iso(), "error": str(exc)})
            log(f"[backup] FAILED: {exc}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "now"
    if cmd == "daemon":
        daemon()
    elif cmd == "now":
        run_once()
    else:
        sys.exit("usage: python -m budget.backup [daemon|now]")
