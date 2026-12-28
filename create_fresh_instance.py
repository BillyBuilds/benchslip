import argparse
import os
import secrets
import sqlite3
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Create a fresh BenchSlip database with existing users only.")
    parser.add_argument("--source", type=Path, default=Path("data/benchslip.db"))
    parser.add_argument("--target", type=Path, default=Path("data_fresh"))
    args = parser.parse_args()

    source = args.source.resolve()
    target_dir = args.target.resolve()
    target = target_dir / "benchslip.db"
    if not source.exists():
        raise SystemExit(f"Source database not found: {source}")
    if target.exists():
        raise SystemExit(
            f"Target database already exists; refusing to erase it: {target}\n"
            "Use the fresh instance's admin menu to clear its data, or choose a new target."
        )
    target_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source) as source_db:
        source_db.row_factory = sqlite3.Row
        user_columns = {
            row[1] for row in source_db.execute("PRAGMA table_info(web_users)")
        }
        current_accounts = "WHERE removed_at=''" if "removed_at" in user_columns else ""
        users = source_db.execute(
            "SELECT username, password_hash, password_salt, role, active, created_at "
            f"FROM web_users {current_accounts} ORDER BY id"
        ).fetchall()

    os.environ["BENCHSLIP_DATA_DIR"] = str(target_dir)
    os.environ["BENCHSLIP_SECRET_KEY"] = secrets.token_urlsafe(48)
    from webapp import _init_db

    _init_db(target)
    with sqlite3.connect(target) as target_db:
        target_db.executemany(
            "INSERT INTO web_users "
            "(username, password_hash, password_salt, role, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [tuple(user) for user in users],
        )
        target_db.commit()
    print(f"Created {target} with {len(users)} user account(s) and no other records.")


if __name__ == "__main__":
    main()
