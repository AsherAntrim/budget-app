# Budget App

[![tests](https://github.com/AsherAntrim/budget-app/actions/workflows/tests.yml/badge.svg)](https://github.com/AsherAntrim/budget-app/actions/workflows/tests.yml)

A self-hosted personal budget app that replaced my spreadsheet. It pulls purchases from the bank, sorts them into categories, and sends a short summary each morning. Python (Flask) and SQLite, served over HTTPS by Caddy, in Docker.

It's built to stay private: it runs on your own network, never sees your bank login, and loads nothing from third parties.

![Dashboard with sample data](docs/dashboard.png)

*All names and amounts in this repo are made up.*

## Features

- **Bank sync** through [SimpleFIN](https://www.simplefin.org/), read-only, about every six hours. Pending charges are added right away and updated when they post, including changed amounts such as tips
- **Duplicate handling:** a purchase you typed in is linked to the bank's copy, while two equal purchases the bank lists separately are both kept
- **Learned categories:** pick a category once and the app remembers the merchant
- **History that stays put:** changing a limit never rewrites past months
- **Set-asides** for irregular bills, so an insurance bill doesn't count twice
- **Reimbursements and splits**, left out of your totals until they're repaid
- **Trips** with their own budget and a "left per day" figure
- **Subscription detection** with price-increase and "charged after cancelling" alerts
- **Goals, paydays, CSV import and export**
- **Morning summary** as a phone notification through Pushover
- **Backups:** a verified SQLite snapshot every night, with restore and practice-restore scripts

## Security

| Area | Approach |
|---|---|
| Network | Caddy only answers clients in `BUDGET_ALLOWED_NETS` (your LAN and VPN), and refuses anything relayed by a Cloudflare tunnel |
| HTTPS | Always on, with Caddy's private certificate authority. The app container has no published port |
| Login | scrypt password hashes, lockout after 5 failed attempts, `__Host-` session cookie, and a password change signs out other devices |
| Requests | CSRF token on every POST, open redirects blocked |
| Browser | Strict Content-Security-Policy, no inline scripts, no CDNs |
| Secrets | None in the code. Keys and tokens live in files only the app user can read, outside the database and its backups |
| Card data | Card and account numbers are never read, and long digit runs in descriptions are masked |
| Containers | Non-root, all Linux capabilities dropped, `no-new-privileges` |

## Quick start

```bash
git clone https://github.com/AsherAntrim/budget-app.git
cd budget-app
cp .env.example .env          # set your server's address and allowed networks
mkdir -p data backups         # must be writable by uid 1000
docker compose up -d --build
docker compose exec app python -m budget.manage create-user demo
```

Then open `https://<your-server>:8443`. The certificate comes from Caddy's own authority, so each device needs to trust it once:

```bash
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt budget-root-ca.crt
```

The first start creates sample categories and limits. Change them in Settings, or edit `budget/seed.py` beforehand.

**Bank sync:** connect your bank at SimpleFIN Bridge, create a setup token, and paste it under Settings → Bank sync.

## How it fits together

```mermaid
flowchart LR
  phone[Browser] -- HTTPS, LAN or VPN only --> caddy[Caddy]
  caddy --> app[Flask app]
  app --> db[(SQLite)]
  sync[Sync worker] -- read-only --> sf[SimpleFIN]
  sync --> db
  sync -- morning summary --> po[Pushover]
  backup[Backup worker] --> db
  backup --> files[(Verified snapshots)]
```

| Path | What it does |
|---|---|
| `budget/logic.py` | Totals, limits, set-asides, goals, paydays |
| `budget/simplefin.py` | Bank sync, pending charges, classification |
| `budget/importer.py` | CSV parsing, duplicate detection, category rules |
| `budget/digest.py`, `budget/subs.py` | Morning summary, subscription detection |
| `budget/backup.py` | Snapshots, verification, retention, restore |
| `tests/` | 108 tests |

## Tests

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest
```

`docker build --target test .` runs them inside the production image.

## Backup and restore

```bash
scripts/restore-drill.sh      # restores the newest backup into a scratch database and checks it
scripts/restore.sh            # restores for real, keeping the old database
```

## License

[MIT](LICENSE)
