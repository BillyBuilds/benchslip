# BenchSlip

A repair desk for an equipment repair shop. It follows each machine from the moment it comes in until it goes back to the customer, and keeps the quotes, parts, manuals and team messages in one place.

Built with Python (Flask) and SQLite. The pages are plain HTML, CSS and JavaScript with no build step.

![Dashboard with active repairs, the longest waits and a to-do list](docs/dashboard.png)

## What it does

- **Repair board.** Six stages, from diagnosing to ready to return. Drag a card or use its menu to move it.
- **Repair records.** Customer, machine, problem, diagnosis, work done, parts, labor, photos and PDFs.
- **Quotes and reports.** Print them, save them as PDF, download a spreadsheet or copy them into Google Sheets.
- **Parts inventory.** Stock goes down when a part is used on a repair, and back up if it's removed.
- **Reference library.** Service manuals and vendor price lists, stored as PDFs.
- **Search everywhere.** Press Ctrl+K to find a repair, customer, serial number, part or manual.
- **Team.** Accounts, private messages and group conversations.
- **Phone friendly.** The same pages work on a small screen.

| Repair board | Printable quote | Phone |
|---|---|---|
| ![Repair board](docs/board.png) | ![Repair quote](docs/quote.png) | ![Repair record on a phone](docs/phone.png) |

## Try it

You need [Python](https://www.python.org/downloads/) 3.12 or newer. The demo opens a made-up shop with 33 repairs. Every customer, person, machine brand and price in it is invented.

**Windows (PowerShell):**

```powershell
.\start.ps1 -Demo
```

If Windows says running scripts is disabled, use `powershell -ExecutionPolicy Bypass -File .\start.ps1 -Demo`.

**Mac or Linux:**

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python run.py --demo
```

The window shows the demo usernames and passwords, which are created at random on your computer. `Demo.Admin` sees everything. `Demo.Sales` shows the limited, read-only view.

To start with an empty shop, leave off `-Demo` (or `--demo`). The first run shows a setup token for creating your admin account. Your records are kept in `data/`, which git ignores.

## Security

- Every page needs a sign-in, except the sign-in, first-time setup and health check pages.
- Passwords are hashed with scrypt. Repeated wrong passwords are blocked for a while.
- Admin, member and salesman access is checked on the server. A salesman can open only an approved list of pages, and only their own repairs.
- Forms are protected against cross-site requests, and a content security policy blocks outside scripts.
- Uploads are checked for type and size.
- Text that looks like a formula is exported to spreadsheets as plain text, so it can't run.

`run.py` listens on your own computer only. To host BenchSlip for other people, run `webapp:app` with Gunicorn behind HTTPS and set these:

| Setting | What it's for |
|---|---|
| `BENCHSLIP_ENV` | `production` turns on the strict startup checks |
| `BENCHSLIP_SECRET_KEY` | Random value, 32 characters or more |
| `BENCHSLIP_BOOTSTRAP_TOKEN` | Random value, 32 characters or more, for creating the first admin |
| `BENCHSLIP_DATA_DIR` | Folder for the database and uploads |
| `BENCHSLIP_COOKIE_SECURE` | `1`, so sign-in cookies travel only over HTTPS |
| `BENCHSLIP_TRUST_PROXY` | `1` only when it sits behind your own reverse proxy |

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

The tests use temporary databases, so they never touch your records.

## Finding your way around

| Path | What's there |
|---|---|
| `webapp.py` | The server: database setup, pages and access rules |
| `templates/`, `static/` | Pages, styles and scripts |
| `run.py`, `start.ps1` | Start the app on your computer |
| `tools/` | Make the demo shop and the spreadsheet template |
| `tests/` | Automated tests |

The salesman names are a short list near the top of `webapp.py` (`SALESMEN`). Change them to your own.

## How it was built

AI agents wrote nearly all of the code. I decided what it should do, directed the work and tested it.

## License

[MIT](LICENSE)
