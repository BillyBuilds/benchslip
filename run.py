"""Start BenchSlip on this computer.

    python run.py          your own workspace, kept in data/
    python run.py --demo   a made-up repair shop, kept in data-demo/

Only this computer can open it (it listens on 127.0.0.1).
"""
import argparse
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import webbrowser
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def saved_secret(path):
    """A random key that keeps people signed in across restarts. Never goes in git."""
    if not path.exists():
        path.write_text(secrets.token_urlsafe(48), encoding="ascii")
    return path.read_text(encoding="ascii").strip()


def main():
    parser = argparse.ArgumentParser(description="Start BenchSlip on this computer.")
    parser.add_argument("--demo", action="store_true", help="open a made-up repair shop")
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = parser.parse_args()

    data = ROOT / ("data-demo" if args.demo else "data")
    login_file = data / "demo-login.txt"
    if args.demo and not login_file.exists():
        subprocess.run([sys.executable, str(ROOT / "tools" / "make_demo_data.py")], check=True)
    data.mkdir(exist_ok=True)

    setup_token = secrets.token_urlsafe(32)
    os.environ.update({
        "BENCHSLIP_ENV": "development",
        "BENCHSLIP_DATA_DIR": str(data),
        "BENCHSLIP_SECRET_KEY": saved_secret(data / "secret-key.txt"),
        "BENCHSLIP_BOOTSTRAP_TOKEN": setup_token,
    })
    from waitress import serve
    from webapp import app

    with closing(sqlite3.connect(app.config["DATABASE"])) as db:
        has_admin = db.execute("SELECT 1 FROM web_users WHERE role='admin' LIMIT 1").fetchone()
    address = f"http://127.0.0.1:{args.port}/"
    if not has_admin:
        address += "setup"
        print(f"\nFirst run. Create your admin account with this setup token:\n\n    {setup_token}\n")
    elif args.demo:
        print("\n" + login_file.read_text(encoding="utf-8"))
    print(f"BenchSlip is running at {address}\nKeep this window open. Press Ctrl+C to stop.", flush=True)
    if not args.no_browser:
        threading.Timer(1, webbrowser.open, (address,)).start()
    serve(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
