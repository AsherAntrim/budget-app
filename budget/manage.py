"""Admin commands. Run inside the app container, e.g.

  docker compose exec app python -m budget.manage create-user demo
  docker compose exec app python -m budget.manage set-password demo
  docker compose exec app python -m budget.manage list-backups
  docker compose exec app python -m budget.manage verify-backup /backups/budget-....sqlite3.gz
  docker compose run --rm --no-deps app python -m budget.manage restore /backups/budget-....sqlite3.gz

Passwords are read interactively (never from the command line) unless --stdin is given.
"""
import argparse
import getpass
import os
import sys

from . import backup, dates
from .auth import MIN_PASSWORD_LENGTH, hash_password
from .db import connect, ensure_schema


def _db_path():
    return os.environ.get("BUDGET_DB", "/data/budget.sqlite3")


def _read_password(use_stdin):
    if use_stdin:
        pw = sys.stdin.readline().rstrip("\n")
    else:
        pw = getpass.getpass("New password: ")
        if getpass.getpass("Repeat password: ") != pw:
            sys.exit("Passwords don't match.")
    if len(pw) < MIN_PASSWORD_LENGTH:
        sys.exit(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    return pw


def create_user(username, use_stdin):
    ensure_schema(_db_path())
    conn = connect(_db_path())
    if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
        sys.exit(f"User {username!r} already exists. Use set-password instead.")
    pw = _read_password(use_stdin)
    conn.execute(
        "INSERT INTO users(username, password_hash, created_at) VALUES (?, ?, ?)",
        (username, hash_password(pw), dates.now_iso()),
    )
    conn.commit()
    print(f"Created user {username!r}.")


def set_password(username, use_stdin):
    conn = connect(_db_path())
    row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    if not row:
        sys.exit(f"No user named {username!r}.")
    pw = _read_password(use_stdin)
    conn.execute(
        "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
        (hash_password(pw), row["id"]),
    )
    conn.commit()
    print(f"Password updated for {username!r}. All existing sessions are signed out.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m budget.manage")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("create-user", "set-password"):
        sp = sub.add_parser(name)
        sp.add_argument("username")
        sp.add_argument("--stdin", action="store_true", help="read the password from stdin")
    sub.add_parser("backup-now")
    sub.add_parser("list-backups")
    sub.add_parser("glance-token", help="create/show the read-only token for the desk screen (/api/glance)")
    vp = sub.add_parser("verify-backup")
    vp.add_argument("path")
    rp = sub.add_parser("restore")
    rp.add_argument("path")
    rp.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    args = p.parse_args(argv)

    if args.cmd == "create-user":
        create_user(args.username, args.stdin)
    elif args.cmd == "set-password":
        set_password(args.username, args.stdin)
    elif args.cmd == "backup-now":
        print(backup.make_backup())
        backup.prune()
    elif args.cmd == "glance-token":
        from . import create_glance_token
        data_dir = os.path.dirname(os.path.abspath(os.environ.get("BUDGET_DB", "/data/budget.sqlite3")))
        print(create_glance_token(data_dir))
    elif args.cmd == "list-backups":
        for path in backup.list_backups():
            print(f"{os.path.getsize(path):>10,}  {path}")
    elif args.cmd == "verify-backup":
        ok, details = backup.verify_backup(args.path)
        print(("OK " if ok else "FAILED ") + str(details))
        sys.exit(0 if ok else 1)
    elif args.cmd == "restore":
        ok, details = backup.verify_backup(args.path)
        if not ok:
            sys.exit(f"Backup failed verification: {details}")
        print(f"Backup looks good: {details}")
        if not args.yes and input("Replace the current database with it? Type yes: ").strip() != "yes":
            sys.exit("Cancelled.")
        details = backup.restore(args.path)
        print(f"Restored. {details}")


if __name__ == "__main__":
    main()
