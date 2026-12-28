import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
from copy import copy
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import timedelta
from functools import wraps
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.routing import IntegerConverter
from werkzeug.utils import secure_filename


logger = logging.getLogger(__name__)
APP_DIR = Path(__file__).resolve().parent
REPAIR_FIELDS = (
    "customer", "slip_number", "received_date", "machine_type", "manufacturer",
    "model", "serial_number", "problem", "problem_details", "charger",
    "squeegee", "notes", "return_notes", "parts_included", "accessories_included",
    "special_requests", "diagnosis", "tests", "findings", "repairs_performed",
    "parts_used", "recommendations", "final_test", "status", "repair_status",
    "completed_date", "follow_up_date", "labor_hours",
)
MACHINE_FIELDS = (
    "nickname", "machine_type", "manufacturer", "model", "serial_number",
    "notes",
)
WORKFLOW_STATES = (
    "Diagnosing", "Needs approval from customer", "Parts ready for order",
    "Parts on way", "On the workbench", "OK to return",
)
# Dashboard board columns (workflow state, short label, css key)
# and the to-do list helpers.
BOARD_COLUMNS = (
    ("Diagnosing", "Diagnosing", "diagnosing"),
    ("Needs approval from customer", "Needs approval", "approval"),
    ("Parts ready for order", "Parts to order", "order"),
    ("Parts on way", "Parts on way", "parts"),
    ("On the workbench", "On the bench", "bench"),
    ("OK to return", "OK to return", "ready"),
)
# Labor is charged per hour at the customer's own rate, or at
# the standard rate (changeable on the Customers page; this is its starting value).
DEFAULT_LABOR_RATE = Decimal("75.00")
MAX_LABOR_RATE = Decimal("9999.99")
TODO_BACKUPS_KEPT = 30
TODO_MAX_SIZE = 200_000
_TODO_UNESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!])")
_TODO_CHECKBOX = re.compile(r"(?:[-*+]|\\-)\s*\[([ xX])\]\s*(.*)")
_TODO_BULLET = re.compile(r"(?:[-*+]\s+|\\-\s*)(.*)")
_TODO_HEADING = re.compile(r"#{1,6}\s+(.*)")


def _todo_segments(text):
    """Split a to-do line into (text, bold) pieces on **markers**."""
    pieces = _TODO_UNESCAPE.sub(r"\1", text).split("**")
    if len(pieces) % 2 == 0:  # an unclosed ** stays as plain text
        pieces[-2:] = ["**".join(pieces[-2:])]
    return [(piece, index % 2 == 1) for index, piece in enumerate(pieces) if piece]


def _parse_todo(text):
    """Turn the to-do markdown into display items. Checkbox items keep their line number."""
    items = []
    blank_run = 0
    for number, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line:
            blank_run += 1
            continue
        heading = _TODO_HEADING.fullmatch(line)
        checkbox = _TODO_CHECKBOX.fullmatch(line)
        bullet = _TODO_BULLET.fullmatch(line)
        # One blank line is just spacing in the file; two or more (or one before a
        # heading) starts a new section on screen.
        if items and (blank_run >= 2 or (blank_run and heading)):
            items.append({"kind": "gap"})
        blank_run = 0
        if heading:
            items.append({"kind": "heading", "segments": _todo_segments(heading.group(1))})
        elif checkbox:
            items.append({
                "kind": "check", "done": checkbox.group(1) != " ",
                "segments": _todo_segments(checkbox.group(2)), "line": number, "raw": raw,
            })
        elif bullet:
            items.append({"kind": "bullet", "segments": _todo_segments(bullet.group(1))})
        else:
            items.append({"kind": "text", "segments": _todo_segments(line)})
    return items


def _read_todo(path):
    try:
        return Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""


def _write_todo(path, text, backup_dir):
    """Save the to-do file, first keeping a timestamped copy of the old one in backup_dir."""
    path = Path(path)
    old_bytes = path.read_bytes() if path.exists() else b""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if old_bytes:
        if old_bytes.decode("utf-8-sig", "replace").replace("\r\n", "\n") == text:
            return
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        (backup_dir / f"{path.stem}-{stamp}{path.suffix}").write_bytes(old_bytes)
        for old_backup in sorted(backup_dir.glob(f"{path.stem}-*{path.suffix}"))[:-TODO_BACKUPS_KEPT]:
            old_backup.unlink()
    newline = "\n" if old_bytes and b"\r\n" not in old_bytes else "\r\n"
    data = text.replace("\n", newline).encode("utf-8")
    if old_bytes.startswith(b"\xef\xbb\xbf"):
        data = b"\xef\xbb\xbf" + data
    temporary = path.with_name(path.name + ".saving")
    temporary.write_bytes(data)
    os.replace(temporary, path)
REPAIR_SORT_OPTIONS = (
    ("customer_asc", "Customer A–Z"),
    ("customer_desc", "Customer Z–A"),
    ("date_asc", "Date ascending"),
    ("date_desc", "Date descending"),
)
REPAIR_SORT_SQL = {
    "customer_asc": (
        "CASE WHEN trim(customer)='' THEN 1 ELSE 0 END, "
        "customer COLLATE NOCASE ASC, id DESC"
    ),
    "customer_desc": (
        "CASE WHEN trim(customer)='' THEN 1 ELSE 0 END, "
        "customer COLLATE NOCASE DESC, id DESC"
    ),
    "date_asc": (
        "CASE WHEN trim(received_date)='' THEN 1 ELSE 0 END, "
        "received_date ASC, id ASC"
    ),
    "date_desc": (
        "CASE WHEN trim(received_date)='' THEN 1 ELSE 0 END, "
        "received_date DESC, id DESC"
    ),
}
# The salesman roster (invented names: put your own here). A repair can carry more than one, and a salesman account
# sees a repair when its own salesman is among them.
SALESMEN = ("Morgan Hale", "Casey Brooks", "Riley Stone")
# Stands in for "this salesman account has no salesman set". It matches no row,
# so such an account sees nothing. An empty string would show it everything.
UNASSIGNED_SALESMAN = "(no salesman assigned)"
# Which build of the app an account sees. 'repair_center' is the full app;
# 'salesman' is the read-only cut described by SALESMAN_ENDPOINTS.
APP_VIEWS = ("repair_center", "salesman")
# Fail closed. A salesman account may reach only these endpoints; any route
# added later is denied to them until it is listed here deliberately. That is
# the point -- a new admin route must not quietly become visible to a salesman.
SALESMAN_ENDPOINTS = frozenset({
    "static", "login", "logout", "global_search",
    # Repairs: read and export only. repair_form and repair_delete are absent
    # on purpose, so a salesman cannot create, edit or delete.
    "repairs", "repair_detail", "repair_quote",
    "completed_repair_report", "completed_repair_spreadsheet",
    # Photos and files on their own repairs. view_attachment_file scopes these
    # per salesman; delete_attachment is absent, so they cannot remove any.
    "view_attachment", "download_attachment",
    "directory",
    "messages", "conversation", "start_direct_message",
    "create_group_conversation", "confirm_conversation_read",
    "hide_conversation", "hide_message",
    "account",
})
MANUAL_TYPES = (
    "Service Manual", "Operator Manual", "Parts Manual", "Wiring Diagram",
    "Troubleshooting Guide", "Other",
)
ATTACHMENT_TYPES = {
    ".pdf": ("application/pdf", "pdf"),
    ".jpg": ("image/jpeg", "jpeg"),
    ".jpeg": ("image/jpeg", "jpeg"),
    ".png": ("image/png", "png"),
    ".gif": ("image/gif", "gif"),
    ".webp": ("image/webp", "webp"),
}
MAX_ATTACHMENT_SIZE = 20 * 1024 * 1024
MAX_ATTACHMENTS_PER_UPLOAD = 5
MAX_LOGIN_REQUEST_SIZE = 16 * 1024
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _display_date(value):
    """Render stored ISO dates consistently for people and exports."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text[:10]).strftime("%m/%d/%Y")
    except ValueError:
        return text


def _display_datetime(value):
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.strftime("%m/%d/%Y %I:%M %p").lstrip("0")
    except ValueError:
        return _display_date(text)
SQLITE_MAX_INTEGER = 2**63 - 1
MAX_PART_QUANTITY = 999_999


class SQLiteIdConverter(IntegerConverter):
    """Keep URL ids inside SQLite's signed INTEGER range."""

    def __init__(self, url_map):
        super().__init__(url_map, min=1, max=SQLITE_MAX_INTEGER)


def _safe_local_redirect(value):
    """Accept only well-formed absolute paths on this application."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return False
    if "\\" in value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        return False
    parsed = urlsplit(value)
    return not parsed.scheme and not parsed.netloc and parsed.path.startswith("/")


def _anonymize_user(db, user_id):
    """Revoke an account while retaining records that reference its internal id."""
    db.execute(
        """
        UPDATE web_conversations
        SET title='Former user'
        WHERE kind='direct' AND id IN (
            SELECT conversation_id FROM web_conversation_members
            WHERE user_id=?
        )
        """,
        (user_id,),
    )
    db.execute(
        "DELETE FROM web_conversation_members WHERE user_id=?",
        (user_id,),
    )
    removed_username = f"removed-user-{user_id}-{secrets.token_hex(4)}"
    db.execute(
        """
        UPDATE web_users
        SET username=?, password_hash=?, password_salt=?, role='member',
            active=0, session_version=session_version+1,
            removed_at=CURRENT_TIMESTAMP
        WHERE id=? AND removed_at=''
        """,
        (
            removed_username,
            secrets.token_hex(64),
            secrets.token_hex(16),
            user_id,
        ),
    )


def _clear_fresh_instance(database_path, expected_database_path):
    database_path = Path(database_path).resolve()
    expected_database_path = Path(expected_database_path)
    if (
        expected_database_path.resolve() != expected_database_path.absolute()
        or database_path != expected_database_path.resolve()
    ):
        raise ValueError("The data reset is only available for the dedicated fresh database.")

    data_directory = expected_database_path.parent
    file_roots = [
        data_directory / "manuals",
        data_directory / "attachments",
        data_directory / "price_lists",
    ]
    files_to_remove = []
    for root in file_roots:
        if root.is_symlink():
            raise ValueError(f"Refusing to clear linked data folder: {root.name}.")
        if not root.exists():
            continue
        for child in root.iterdir():
            if child.is_dir() and not child.is_symlink():
                raise ValueError(
                    f"Refusing to clear unexpected subfolder in {root.name}: {child.name}."
                )
            files_to_remove.append(child)

    with closing(sqlite3.connect(database_path, timeout=10)) as db:
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute("BEGIN IMMEDIATE")
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "web_users" not in tables or not db.execute(
            "SELECT 1 FROM web_users WHERE role='admin' AND active=1 LIMIT 1"
        ).fetchone():
            raise ValueError("The fresh database must have an active admin account.")
        # Only reset current app data. Older copies can contain retired tables
        # whose records and next IDs must survive even a fresh-instance reset.
        reset_tables = {
            "web_login_limits", "web_conversations", "web_conversation_members",
            "web_messages", "web_message_read_receipts", "web_message_hidden",
            "web_conversation_hidden", "machines", "machine_manuals", "web_attachments",
            "inventory_price_lists", "demo_data_records", "repair_jobs", "customers",
            "app_settings", "repair_job_parts", "parts_inventory",
            "repair_inventory_usage", "repair_salesmen",
        }
        for table in reset_tables & tables:
            db.execute(f'DELETE FROM "{table}"')
            if "sqlite_sequence" in tables:
                db.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
        db.commit()

    failed_files = []
    for path in files_to_remove:
        try:
            path.unlink()
        except OSError:
            logger.exception("Could not remove fresh-instance file %s", path)
            failed_files.append(path.name)
    return len(files_to_remove) - len(failed_files), failed_files


def _database_path():
    data_dir = Path(os.environ.get("BENCHSLIP_DATA_DIR", APP_DIR / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "benchslip.db"


def _connect_db():
    if "database" not in g:
        connection = sqlite3.connect(g.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        g.database = connection
    return g.database


def _init_db(database_path):
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database_path) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'member')),
                active INTEGER NOT NULL DEFAULT 1,
                session_version INTEGER NOT NULL DEFAULT 0,
                removed_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        user_columns = {
            row[1] for row in db.execute("PRAGMA table_info(web_users)").fetchall()
        }
        if "session_version" not in user_columns:
            db.execute(
                "ALTER TABLE web_users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0"
            )
        if "removed_at" not in user_columns:
            db.execute(
                "ALTER TABLE web_users ADD COLUMN removed_at TEXT NOT NULL DEFAULT ''"
            )
        for name, declaration in (
            ("app_view", "TEXT NOT NULL DEFAULT 'repair_center'"),
            ("salesman", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in user_columns:
                db.execute(f"ALTER TABLE web_users ADD COLUMN {name} {declaration}")
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_login_limits (
                attempt_key TEXT PRIMARY KEY,
                failures INTEGER NOT NULL DEFAULT 0,
                window_started REAL NOT NULL,
                blocked_until REAL NOT NULL DEFAULT 0
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_web_login_limits_expiry
            ON web_login_limits (window_started, blocked_until)
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL CHECK (kind IN ('direct', 'group')),
                title TEXT NOT NULL DEFAULT '',
                created_by INTEGER NOT NULL REFERENCES web_users(id),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_conversation_members (
                conversation_id INTEGER NOT NULL REFERENCES web_conversations(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES web_users(id),
                last_read_message_id INTEGER NOT NULL DEFAULT 0,
                joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (conversation_id, user_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL REFERENCES web_conversations(id) ON DELETE CASCADE,
                sender_id INTEGER NOT NULL REFERENCES web_users(id),
                body TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_message_read_receipts (
                message_id INTEGER NOT NULL REFERENCES web_messages(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES web_users(id),
                confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (message_id, user_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_message_hidden (
                message_id INTEGER NOT NULL REFERENCES web_messages(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES web_users(id),
                hidden_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (message_id, user_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_conversation_hidden (
                conversation_id INTEGER NOT NULL REFERENCES web_conversations(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES web_users(id),
                hidden_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (conversation_id, user_id)
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_web_messages_conversation
            ON web_messages (conversation_id, id)
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_web_conversation_members_user
            ON web_conversation_members (user_id, conversation_id)
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_web_message_hidden_user
            ON web_message_hidden (user_id, message_id)
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_web_conversation_hidden_user
            ON web_conversation_hidden (user_id, conversation_id)
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS machines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nickname TEXT NOT NULL DEFAULT '',
                machine_type TEXT NOT NULL,
                manufacturer TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT '',
                serial_number TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS machine_manuals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                machine_id INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                document_type TEXT NOT NULL DEFAULT 'Service Manual',
                original_filename TEXT NOT NULL DEFAULT '',
                stored_path TEXT NOT NULL,
                added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS web_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attachment_type TEXT NOT NULL
                    CHECK (attachment_type IN ('machine', 'repair', 'message')),
                parent_id INTEGER NOT NULL,
                uploaded_by INTEGER NOT NULL REFERENCES web_users(id),
                original_filename TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                caption TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS inventory_price_lists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                brand TEXT NOT NULL,
                title TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                uploaded_by INTEGER NOT NULL REFERENCES web_users(id),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_inventory_price_lists_brand
            ON inventory_price_lists (brand COLLATE NOCASE, title COLLATE NOCASE, id)
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS demo_data_records (
                record_type TEXT NOT NULL
                    CHECK (record_type IN ('customer', 'machine', 'repair')),
                record_id INTEGER NOT NULL,
                PRIMARY KEY (record_type, record_id)
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_web_attachments_parent
            ON web_attachments (attachment_type, parent_id, id)
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS repair_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer TEXT NOT NULL DEFAULT '',
                slip_number TEXT NOT NULL DEFAULT '',
                received_date TEXT NOT NULL DEFAULT '',
                machine_type TEXT NOT NULL DEFAULT '',
                manufacturer TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                serial_number TEXT NOT NULL DEFAULT '',
                problem TEXT NOT NULL DEFAULT '',
                charger TEXT NOT NULL DEFAULT 'Unknown',
                squeegee TEXT NOT NULL DEFAULT 'Unknown',
                notes TEXT NOT NULL DEFAULT '',
                return_notes TEXT NOT NULL DEFAULT '',
                parts_included TEXT NOT NULL DEFAULT '',
                accessories_included TEXT NOT NULL DEFAULT '',
                special_requests TEXT NOT NULL DEFAULT '',
                diagnosis TEXT NOT NULL DEFAULT '',
                tests TEXT NOT NULL DEFAULT '',
                findings TEXT NOT NULL DEFAULT '',
                repairs_performed TEXT NOT NULL DEFAULT '',
                parts_used TEXT NOT NULL DEFAULT '',
                recommendations TEXT NOT NULL DEFAULT '',
                final_test TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Active',
                completed_date TEXT NOT NULL DEFAULT '',
                follow_up_date TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                problem_details TEXT NOT NULL DEFAULT '',
                repair_status TEXT NOT NULL DEFAULT 'Diagnosing'
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS customers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                customer_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for customer_row in db.execute(
            "SELECT customer FROM repair_jobs WHERE trim(customer) <> ''"
        ).fetchall():
            customer_name = (customer_row[0] or "").strip()
            db.execute(
                "INSERT OR IGNORE INTO customers (customer_name, customer_key) VALUES (?, ?)",
                (customer_name, customer_name.casefold()),
            )
        # Each customer's own labor rate ('' = use the standard
        # rate) and a small settings table that holds the standard rate.
        customer_columns = {row[1] for row in db.execute("PRAGMA table_info(customers)")}
        if "labor_rate" not in customer_columns:
            db.execute("ALTER TABLE customers ADD COLUMN labor_rate TEXT NOT NULL DEFAULT ''")
        db.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL DEFAULT ''
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS repair_job_parts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repair_job_id INTEGER NOT NULL,
                part_number TEXT NOT NULL DEFAULT '',
                part_name TEXT NOT NULL DEFAULT '',
                quantity INTEGER NOT NULL DEFAULT 1,
                our_cost REAL NOT NULL DEFAULT 0,
                list_price REAL NOT NULL DEFAULT 0
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS parts_inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                part_number TEXT NOT NULL DEFAULT '',
                part_name TEXT NOT NULL,
                quantity_on_hand INTEGER NOT NULL DEFAULT 0,
                our_cost REAL NOT NULL DEFAULT 0,
                list_price REAL NOT NULL DEFAULT 0,
                supplier TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS repair_inventory_usage (
                repair_id INTEGER NOT NULL,
                inventory_id INTEGER NOT NULL,
                requested INTEGER NOT NULL DEFAULT 0,
                deducted INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (repair_id, inventory_id)
            )
        """)
        inventory_columns = {row[1] for row in db.execute("PRAGMA table_info(parts_inventory)")}
        for name, declaration in (
            ("brand", "TEXT NOT NULL DEFAULT ''"),
            ("machine", "TEXT NOT NULL DEFAULT ''"),
            ("our_cost", "REAL NOT NULL DEFAULT 0"),
            ("list_price", "REAL NOT NULL DEFAULT 0"),
        ):
            if name not in inventory_columns:
                db.execute(f"ALTER TABLE parts_inventory ADD COLUMN {name} {declaration}")
        repair_columns = {
            row[1] for row in db.execute("PRAGMA table_info(repair_jobs)").fetchall()
        }
        for name, declaration in (
            ("problem_details", "TEXT NOT NULL DEFAULT ''"),
            ("repair_status", "TEXT NOT NULL DEFAULT 'Diagnosing'"),
            ("follow_up_date", "TEXT NOT NULL DEFAULT ''"),
            ("labor_hours", "TEXT NOT NULL DEFAULT ''"),
            ("return_notes", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in repair_columns:
                db.execute(f"ALTER TABLE repair_jobs ADD COLUMN {name} {declaration}")
                if name == "repair_status":
                    db.execute("""
                        UPDATE repair_jobs
                        SET repair_status = CASE
                            WHEN status = 'Completed' THEN 'OK to return'
                            ELSE 'Diagnosing'
                        END
                    """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS repair_salesmen (
                repair_id INTEGER NOT NULL
                    REFERENCES repair_jobs(id) ON DELETE CASCADE,
                salesman TEXT NOT NULL,
                PRIMARY KEY (repair_id, salesman)
            )
        """)
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_repair_salesmen_salesman "
            "ON repair_salesmen (salesman)"
        )
        db.execute("""
            CREATE TABLE IF NOT EXISTS app_migrations (
                migration_key TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        inventory_prices_migration = "2026-10-28-inventory-cost-list-fields"
        if not db.execute(
            "SELECT 1 FROM app_migrations WHERE migration_key=?",
            (inventory_prices_migration,),
        ).fetchone():
            # Older inventory imports stored prices as `Cost - ...` and `List - ...`
            # lines in Notes. Preserve those values in the dedicated price columns.
            for row in db.execute(
                "SELECT id, notes, our_cost, list_price FROM parts_inventory"
            ).fetchall():
                prices = {
                    "cost": Decimal(str(row[2] or 0)),
                    "list": Decimal(str(row[3] or 0)),
                }
                remaining_notes = []
                for line in (row[1] or "").splitlines():
                    match = re.fullmatch(
                        r"\s*(Cost|List)\s*[-:]\s*\$?\s*(.*?)\s*",
                        line,
                        flags=re.IGNORECASE,
                    )
                    if not match:
                        remaining_notes.append(line)
                        continue
                    raw_amount = match.group(2).strip()
                    if raw_amount and raw_amount not in {"-", "—"}:
                        try:
                            amount = Decimal(raw_amount.replace(",", ""))
                            if (
                                amount.is_finite()
                                and Decimal("0") <= amount <= Decimal("999999999.99")
                            ):
                                prices[match.group(1).casefold()] = amount.quantize(
                                    Decimal("0.01"), rounding=ROUND_HALF_UP
                                )
                            else:
                                remaining_notes.append(line)
                        except InvalidOperation:
                            remaining_notes.append(line)
                db.execute(
                    "UPDATE parts_inventory SET our_cost=?, list_price=?, notes=? WHERE id=?",
                    (
                        float(prices["cost"]),
                        float(prices["list"]),
                        "\n".join(remaining_notes).strip(),
                        row[0],
                    ),
                )
            db.execute(
                "INSERT INTO app_migrations (migration_key) VALUES (?)",
                (inventory_prices_migration,),
            )
    db.close()


def _hash_password(password, salt=None):
    salt_bytes = bytes.fromhex(salt) if salt else secrets.token_bytes(16)
    password_hash = hashlib.scrypt(
        password.encode("utf-8"), salt=salt_bytes,
        n=2**15, r=8, p=1, dklen=64, maxmem=64 * 1024 * 1024,
    )
    return password_hash.hex(), salt_bytes.hex()


def _password_is_valid(password):
    return (
        isinstance(password, str)
        and len(password) >= 14
        and len(password) <= 1024
        and any(character.isalpha() for character in password)
        and any(character.isdigit() for character in password)
    )


def _sync_repair_inventory(db, repair_id, parts, old_parts):
    """Apply only changes in repair quantities; never create inventory entries."""
    def totals(rows):
        result = {}
        for row in rows:
            key = (row['part_number'] or '').strip().casefold()
            if key:
                result[key] = result.get(key, 0) + int(row['quantity'])
        return result

    desired, previous = totals(parts), totals(old_parts)
    warnings = []
    inventory = db.execute("SELECT id, part_number, quantity_on_hand FROM parts_inventory").fetchall()
    matches = {}
    for item in inventory:
        key = item['part_number'].strip().casefold()
        if key:
            matches.setdefault(key, []).append(item)
    usage = {row['inventory_id']: row for row in db.execute(
        "SELECT * FROM repair_inventory_usage WHERE repair_id=?", (repair_id,))}
    for key, items in matches.items():
        if len(items) != 1:
            if key in desired:
                warnings.append(f"Stock unchanged for {items[0]['part_number']}: multiple inventory entries match.")
            continue
        item = items[0]
        old = usage.get(item['id'])
        requested = old['requested'] if old else previous.get(key, 0)
        deducted = old['deducted'] if old else 0
        target = desired.get(key, 0)
        delta = target - requested
        if delta > 0:
            amount = min(delta, item['quantity_on_hand'])
            deducted += amount
            stock = item['quantity_on_hand'] - amount
            if amount < delta:
                warnings.append(f"{item['part_number']}: only {amount} of {delta} additional units were in stock; inventory is now zero.")
        else:
            returned = min(-delta, deducted)
            deducted -= returned
            stock = item['quantity_on_hand'] + returned
        db.execute("UPDATE parts_inventory SET quantity_on_hand=? WHERE id=?", (stock, item['id']))
        db.execute("INSERT INTO repair_inventory_usage (repair_id, inventory_id, requested, deducted) "
                   "VALUES (?, ?, ?, ?) ON CONFLICT(repair_id, inventory_id) DO UPDATE SET "
                   "requested=excluded.requested, deducted=excluded.deducted",
                   (repair_id, item['id'], target, deducted))
    return warnings


def _parse_repair_parts(form):
    field_names = ("part_number", "part_name", "quantity", "our_cost", "list_price")
    columns = {
        field: form.getlist(f"part_{field}") for field in field_names
    }
    row_count = max((len(values) for values in columns.values()), default=0)
    if row_count > 200 or any(len(values) != row_count for values in columns.values()):
        raise ValueError("Submit no more than 200 complete parts rows.")

    parts = []
    for row_number in range(row_count):
        values = {
            field: columns[field][row_number].strip()
            for field in field_names
        }
        if not values["part_number"] and not values["part_name"]:
            continue
        if len(values["part_number"]) > 200 or len(values["part_name"]) > 200:
            raise ValueError(f"Part number and name must be 200 characters or fewer (row {row_number + 1}).")
        try:
            quantity = int(values["quantity"] or "1")
            if quantity < 1 or quantity > MAX_PART_QUANTITY:
                raise ValueError
        except ValueError as exc:
            raise ValueError(
                f"Quantity must be a whole number from 1 to {MAX_PART_QUANTITY:,} "
                f"(row {row_number + 1})."
            ) from exc

        prices = {}
        for field in ("our_cost", "list_price"):
            try:
                amount = Decimal(values[field] or "0")
                if not amount.is_finite() or amount < 0 or amount > Decimal("999999999.99"):
                    raise InvalidOperation
                prices[field] = float(
                    amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                )
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(
                    f"Enter a non-negative price up to 999,999,999.99 (row {row_number + 1})."
                ) from exc
        parts.append({
            "part_number": values["part_number"],
            "part_name": values["part_name"],
            "quantity": quantity,
            "our_cost": prices["our_cost"],
            "list_price": prices["list_price"],
        })
    return parts


def _price_repair_parts(parts):
    priced_parts = []
    total_cost = Decimal("0.00")
    total_list = Decimal("0.00")
    for part in parts:
        quantity = int(part["quantity"])
        cost = Decimal(str(part["our_cost"] or 0))
        list_price = Decimal(str(part["list_price"] or 0))
        line_cost = (cost * quantity).quantize(Decimal("0.01"))
        line_list = (list_price * quantity).quantize(Decimal("0.01"))
        total_cost += line_cost
        total_list += line_list
        priced_parts.append({
            "part_number": part["part_number"],
            "part_name": part["part_name"],
            "quantity": quantity,
            "our_cost": cost,
            "list_price": list_price,
            "line_cost": line_cost,
            "line_list": line_list,
        })
    return priced_parts, total_cost, total_list


def _parse_labor_rate(text):
    """Check a typed labor rate.

    Returns (value, error): '' for blank, '110.00' for a good rate, or
    ('', message) when it can't be used.
    """
    text = (text or "").strip().lstrip("$").strip().replace(",", "")
    if not text:
        return "", None
    try:
        rate = Decimal(text)
    except InvalidOperation:
        return "", "Labor rate must be a dollar amount, like 75 or 112.50."
    if not rate.is_finite() or rate <= 0 or rate > MAX_LABOR_RATE:
        return "", "Labor rate must be between $0.01 and $9,999.99 per hour."
    return format(rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f"), None


def _standard_labor_rate(db):
    row = db.execute(
        "SELECT setting_value FROM app_settings WHERE setting_key='standard_labor_rate'"
    ).fetchone()
    value, _ = _parse_labor_rate(row[0] if row else "")
    return Decimal(value) if value else DEFAULT_LABOR_RATE


def _customer_labor_rate(db, customer_name):
    """The customer's own rate if they have one, otherwise the standard rate."""
    row = db.execute(
        "SELECT labor_rate FROM customers WHERE customer_key=?",
        ((customer_name or "").strip().casefold(),),
    ).fetchone()
    own, _ = _parse_labor_rate(row[0] if row else "")
    if own:
        return Decimal(own), True
    return _standard_labor_rate(db), False


def _repair_labor(db, record):
    """Labor hours, the rate charged and the labor charge for a repair."""
    rate, custom_rate = _customer_labor_rate(db, record["customer"])
    charge = None
    if record["labor_hours"]:
        try:
            hours = Decimal(str(record["labor_hours"]))
        except InvalidOperation:
            hours = None
        if hours is not None and hours.is_finite():
            charge = (hours * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {"rate": rate, "custom_rate": custom_rate, "charge": charge}


def _repair_export_is_report(record):
    """Ready-to-return work is a report whether or not it has left the shop."""
    return record["repair_status"] == "OK to return"


def _repair_spreadsheet_payload(record, parts, labor=None):
    record = dict(record)
    machine = " ".join(
        value.strip()
        for value in (record.get("manufacturer", ""), record.get("model", ""))
        if value and value.strip()
    ) or (record.get("machine_type") or "").strip()
    def combine(*keys):
        return "\n".join(
            str(record.get(key) or "").strip()
            for key in keys
            if str(record.get(key) or "").strip()
        )

    def intake_choice(key):
        value = str(record.get(key) or "").strip()
        return "" if value.casefold() == "unknown" else value

    def combine_inline(*keys):
        return " ".join(
            str(record.get(key) or "").strip().replace("\n", " ")
            for key in keys
            if str(record.get(key) or "").strip()
        )

    closeout = []
    if record.get("labor_hours"):
        labor_text = f"Labor: {record['labor_hours']} hours"
        if labor and labor["charge"] is not None:
            labor_text += f" × ${labor['rate']:,.2f}/hr = ${labor['charge']:,.2f}"
        closeout.append(labor_text)
    if record.get("completed_date"):
        closeout.append(f"Completed: {_display_date(record['completed_date'])}")

    return {
        "repair_id": record["id"],
        "customer": record.get("customer") or "",
        "slip_number": record.get("slip_number") or "",
        "received_date": _display_date(record.get("received_date")),
        "machine": machine,
        "serial_number": record.get("serial_number") or "",
        "problem": record.get("problem") or "",
        "charger": intake_choice("charger"),
        "squeegee": intake_choice("squeegee"),
        "diagnosis": combine("problem_details", "diagnosis", "findings"),
        "recommendations": combine("recommendations"),
        "repairs_performed": combine("repairs_performed", "parts_used"),
        "final_test": combine_inline("tests", "final_test"),
        "closeout": " · ".join(closeout),
        "parts": [
            {
                "part_number": part["part_number"] or "",
                "description": part["part_name"] or "",
                "quantity": int(part["quantity"]),
                "cost": float(part["our_cost"] or 0),
                "list": float(part["list_price"] or 0),
            }
            for part in parts
        ],
    }


def _set_sheet_text(cell, value):
    """Write typed-in text to a cell as text, never as a live formula.

    openpyxl turns any string starting with "=" into a formula, so a customer
    name like "=HYPERLINK(...)" would run when the export is opened.
    """
    cell.value = value
    if isinstance(value, str) and cell.data_type == "f":
        cell.data_type = "s"


def _clipboard_text(value):
    """Make typed-in text safe to paste into Google Sheets or Excel.

    Pasted text starting with = + - or @ is run as a formula. A leading
    apostrophe is the spreadsheet's own "this is plain text" marker. Tabs
    would spill into the next cell, so they become spaces.
    """
    text = str(value).replace("\t", " ").replace("\r", "")
    if text.lstrip()[:1] in ("=", "+", "-", "@"):
        return "'" + text
    return text


def _repair_spreadsheet_file(record, parts, labor=None):
    from openpyxl import load_workbook
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont

    payload = _repair_spreadsheet_payload(record, parts, labor)
    template_path = (
        APP_DIR / "report_templates" / "repair-worksheet.xlsx"
    )
    workbook = load_workbook(template_path)
    sheet = workbook["Worksheet"]

    for address, value in (
        ("B2", payload["customer"]),
        ("F2", payload["slip_number"]),
        ("B3", payload["received_date"]),
        ("B4", payload["machine"]),
        ("B5", payload["serial_number"]),
        ("B6", payload["problem"]),
        ("D8", payload["charger"]),
        ("H8", payload["squeegee"]),
        ("A12", payload["final_test"]),
        ("A13", payload["closeout"]),
    ):
        _set_sheet_text(sheet[address], value)

    label_font = InlineFont(rFont="Arial", sz=8, b=True)
    body_font = InlineFont(rFont="Arial", sz=8)
    for address, label, value in (
        ("A9", "Diagnosis:", payload["diagnosis"]),
        ("A10", "Recommendations:", payload["recommendations"]),
        ("A11", "Repairs performed:", payload["repairs_performed"]),
    ):
        content = CellRichText([TextBlock(label_font, label)])
        if value:
            content.extend(["\n", TextBlock(body_font, value)])
        sheet[address] = content

    part_count = len(payload["parts"])
    last_part_row = max(33, 21 + part_count)
    for row in range(34, last_part_row + 1):
        sheet.row_dimensions[row].height = sheet.row_dimensions[33].height
        for column in range(1, 9):
            source = sheet.cell(row=33, column=column)
            target = sheet.cell(row=row, column=column)
            target._style = copy(source._style)
            target.alignment = copy(source.alignment)
            target.border = copy(source.border)
            target.fill = copy(source.fill)
            target.font = copy(source.font)
            target.number_format = source.number_format
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
        sheet.merge_cells(start_row=row, start_column=3, end_row=row, end_column=5)

    for row in range(22, last_part_row + 1):
        for column in (1, 3, 6, 7, 8):
            sheet.cell(row=row, column=column).value = None
    for row, part in enumerate(payload["parts"], start=22):
        _set_sheet_text(sheet.cell(row=row, column=1), part["part_number"])
        _set_sheet_text(sheet.cell(row=row, column=3), part["description"])
        sheet.cell(row=row, column=6).value = part["quantity"]
        sheet.cell(row=row, column=7).value = part["cost"]
        sheet.cell(row=row, column=8).value = part["list"]

    sheet.sheet_view.showGridLines = False
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_LETTER
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 1
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.print_area = f"A1:H{last_part_row}"

    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return output, payload


def _repair_spreadsheet_clipboard(payload):
    # Everything below is pasted into a spreadsheet, so neutralise formulas in
    # each typed-in value first. (The narrative cells start with a fixed label
    # such as "Diagnosis:", so only their tabs need handling.)
    labelled = ("diagnosis", "recommendations", "repairs_performed")
    payload = {
        key: (
            value.replace("\t", " ").replace("\r", "") if key in labelled
            else _clipboard_text(value) if isinstance(value, str)
            else value
        )
        for key, value in payload.items()
    }
    payload["parts"] = [
        {
            **part,
            "part_number": _clipboard_text(part["part_number"]),
            "description": _clipboard_text(part["description"]),
        }
        for part in payload["parts"]
    ]
    row_count = max(33, 21 + len(payload["parts"]))
    grid = [[""] * 8 for _ in range(row_count)]
    grid[0][0] = "REPAIR WORKSHEET"
    grid[1][0], grid[1][1] = "Customer:", payload["customer"]
    grid[1][4], grid[1][5] = "Work order:", payload["slip_number"]
    grid[2][0], grid[2][1] = "Received:", payload["received_date"]
    grid[2][4] = "Parts ordered:"
    grid[3][0], grid[3][1] = "Machine:", payload["machine"]
    grid[4][0], grid[4][1] = "Serial number:", payload["serial_number"]
    grid[5][0], grid[5][1] = "Reported problem:", payload["problem"]
    grid[6][0] = "WORK PERFORMED"
    grid[7][0], grid[7][3] = "Charger included?", payload["charger"]
    grid[7][4], grid[7][7] = "Squeegee included?", payload["squeegee"]
    grid[8][0] = "Diagnosis:" + (f"\n{payload['diagnosis']}" if payload["diagnosis"] else "")
    grid[9][0] = "Recommendations:" + (
        f"\n{payload['recommendations']}" if payload["recommendations"] else ""
    )
    grid[10][0] = "Repairs performed:" + (
        f"\n{payload['repairs_performed']}" if payload["repairs_performed"] else ""
    )
    grid[11][0] = payload["final_test"]
    grid[12][0] = payload["closeout"]
    grid[19][0] = "PARTS"
    grid[20] = ["Part number", "", "Description", "", "", "Quantity", "Unit cost", "Unit price"]
    for index, part in enumerate(payload["parts"]):
        grid[21 + index] = [
            part["part_number"], "", part["description"], "", "",
            str(part["quantity"]), f"{part['cost']:.2f}", f"{part['list']:.2f}",
        ]
    tsv = "\n".join(
        "\t".join(str(value).replace("\n", " ") for value in row)
        for row in grid
    )

    base_style = (
        "border:1px solid #000;padding:2px 4px;height:26px;"
        "font-family:Arial,sans-serif;font-size:10pt;vertical-align:middle;"
    )

    def cell(value="", colspan=1, style=""):
        text = escape(str(value)).replace("\n", "<br>")
        span = f' colspan="{colspan}"' if colspan > 1 else ""
        return f'<td{span} style="{base_style}{style}">{text}</td>'

    def row(*cells):
        return "<tr>" + "".join(cells) + "</tr>"

    gray_header = "background:#d7ebe6;font-weight:bold;text-align:left;"
    label_style = "font-weight:bold;text-align:left;"
    centered = "font-weight:bold;text-align:center;"

    def narrative_cell(label, value, height):
        label_html = f"<strong>{escape(label)}</strong>"
        body_html = escape(str(value)).replace("\n", "<br>")
        content = label_html + (f"<br>{body_html}" if body_html else "")
        return (
            f'<td colspan="8" style="{base_style}height:{height}px;'
            f'vertical-align:top;white-space:normal">{content}</td>'
        )

    html_rows = [
        row(cell(grid[0][0], 8, gray_header + "font-size:10pt;height:37px;")),
        row(cell(grid[1][0], style=label_style), cell(grid[1][1], 3),
            cell(grid[1][4], style=label_style), cell(grid[1][5], 3)),
        row(cell(grid[2][0], style=label_style), cell(grid[2][1], 3),
            cell(grid[2][4], style=label_style), cell("", 3)),
        row(cell(grid[3][0], style=label_style), cell(grid[3][1], 7)),
        row(cell(grid[4][0], style=label_style), cell(grid[4][1], 7)),
        row(cell(grid[5][0], style=label_style), cell(grid[5][1], 7)),
        row(cell(grid[6][0], 8, gray_header + "height:35px;")),
        row(cell(grid[7][0], 3), cell(grid[7][3], style="text-align:center;"),
            cell(grid[7][4], 3), cell(grid[7][7], style="text-align:center;")),
        row(narrative_cell("Diagnosis:", payload["diagnosis"], 76)),
        row(narrative_cell("Recommendations:", payload["recommendations"], 73)),
        row(narrative_cell("Repairs performed:", payload["repairs_performed"], 72)),
        row(cell(payload["final_test"], 8, "background:#fff0c9;font-size:16pt;font-weight:bold;height:28px;")),
        row(cell(payload["closeout"], 8, "font-size:14pt;font-weight:bold;height:31px;")),
    ]
    html_rows.extend(
        row('<td colspan="8" style="height:26px"></td>') for _ in range(6)
    )
    html_rows.append(row(cell(grid[19][0], 8, gray_header + "text-align:center;height:28px;")))
    html_rows.append(row(
        cell("Part number", 2, centered), cell("Description", 3, centered),
        cell("Quantity", style=centered), cell("Unit cost", style=centered),
        cell("Unit price", style=centered),
    ))
    for row_index in range(21, row_count):
        values = grid[row_index]
        html_rows.append(row(
            cell(values[0], 2, "text-align:center;"),
            cell(values[2], 3, "text-align:center;"),
            cell(values[5], style="text-align:center;"),
            cell(values[6], style="text-align:center;mso-number-format:'$#,##0.00';"),
            cell(values[7], style="text-align:center;mso-number-format:'$#,##0.00';"),
        ))
    html = (
        '<table style="border-collapse:collapse;table-layout:fixed">'
        '<colgroup><col style="width:135px"><col style="width:77px">'
        '<col style="width:77px"><col style="width:76px">'
        '<col style="width:164px"><col style="width:75px">'
        '<col style="width:75px"><col style="width:71px"></colgroup>'
        + "".join(html_rows) + "</table>"
    )
    return tsv, html


def _resolve_manual_path(database_path, stored_path):
    normalized = str(stored_path or "").replace("\\", "/").strip()
    if not normalized:
        return None
    relative = Path(normalized)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        return None

    parts = relative.parts
    manuals_index = next(
        (
            index for index in range(len(parts) - 1)
            if parts[index:index + 2] == ("data", "manuals")
        ),
        None,
    )
    if manuals_index is not None:
        suffix = Path(*parts[manuals_index + 2:])
    elif parts[0] == "manuals":
        suffix = Path(*parts[1:])
    else:
        suffix = relative

    manuals_root = (Path(database_path).resolve().parent / "manuals").resolve()
    resolved = (manuals_root / suffix).resolve()
    try:
        resolved.relative_to(manuals_root)
    except ValueError:
        return None
    return resolved


def _resolve_attachment_path(database_path, stored_path):
    normalized = str(stored_path or "").replace("\\", "/").strip()
    if not normalized:
        return None
    relative = Path(normalized)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        return None
    if len(relative.parts) != 2 or relative.parts[0] != "attachments":
        return None
    attachments_root = (Path(database_path).resolve().parent / "attachments").resolve()
    resolved = (attachments_root / relative.parts[1]).resolve()
    try:
        resolved.relative_to(attachments_root)
    except ValueError:
        return None
    return resolved


def _resolve_price_list_path(database_path, stored_path):
    normalized = str(stored_path or "").replace("\\", "/").strip()
    if not normalized:
        return None
    relative = Path(normalized)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        return None
    if len(relative.parts) != 2 or relative.parts[0] != "price_lists":
        return None
    price_lists_root = (Path(database_path).resolve().parent / "price_lists").resolve()
    resolved = (price_lists_root / relative.parts[1]).resolve()
    try:
        resolved.relative_to(price_lists_root)
    except ValueError:
        return None
    return resolved


def _business_data_exists(db):
    tables = (
        "customers", "machines", "machine_manuals", "repair_jobs",
        "repair_job_parts", "web_attachments",
    )
    return any(
        db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
        for table in tables
    )


def _seed_demo_data(db):
    db.execute("BEGIN IMMEDIATE")
    if db.execute("SELECT 1 FROM demo_data_records LIMIT 1").fetchone() or _business_data_exists(db):
        raise ValueError("Demo data can only be loaded into an empty workspace.")

    today = date.today()
    customer_names = (
        "DEMO - Northside Facilities",
        "DEMO - Harborview Community College",
    )
    for name in customer_names:
        cursor = db.execute(
            "INSERT INTO customers (customer_name, customer_key) VALUES (?, ?)",
            (name, name.casefold()),
        )
        db.execute(
            "INSERT INTO demo_data_records (record_type, record_id) VALUES ('customer', ?)",
            (cursor.lastrowid,),
        )

    machines = (
        ("Demo scrubber A", "Floor Scrubber", "Example Equipment", "DemoScrub 20", "DEMO-SN-001"),
        ("Demo burnisher B", "Burnisher", "Example Equipment", "DemoShine 17", "DEMO-SN-002"),
        ("Demo sweeper C", "Sweeper", "Example Equipment", "DemoSweep 24", "DEMO-SN-003"),
    )
    for machine in machines:
        cursor = db.execute(
            """
            INSERT INTO machines
                (nickname, machine_type, manufacturer, model, serial_number, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (*machine, "DEMO DATA - Fictional machine for presentation only."),
        )
        db.execute(
            "INSERT INTO demo_data_records (record_type, record_id) VALUES ('machine', ?)",
            (cursor.lastrowid,),
        )

    repairs = (
        {
            "customer": customer_names[0], "slip_number": "DEMO-1001",
            "received_date": (today - timedelta(days=2)).isoformat(),
            "machine_type": "Floor Scrubber", "manufacturer": "Example Equipment",
            "model": "DemoScrub 20", "serial_number": "DEMO-SN-001",
            "problem": "DEMO: Recovery tank is not picking up water.",
            "problem_details": "Fictional presentation record. Inspect recovery hose and float assembly.",
            "diagnosis": "Demo inspection found a blocked recovery hose.",
            "findings": "Fictional data only; no real customer or machine information.",
            "status": "Active", "repair_status": "On the workbench",
        },
        {
            "customer": customer_names[1], "slip_number": "DEMO-1002",
            "received_date": (today - timedelta(days=1)).isoformat(),
            "machine_type": "Burnisher", "manufacturer": "Example Equipment",
            "model": "DemoShine 17", "serial_number": "DEMO-SN-002",
            "problem": "DEMO: Machine loses power during operation.",
            "problem_details": "Fictional presentation record. Check battery connections and charging system.",
            "diagnosis": "Demo inspection is waiting for a replacement connector.",
            "findings": "Fictional data only; no real customer or machine information.",
            "status": "Active", "repair_status": "Parts on way",
        },
        {
            "customer": customer_names[0], "slip_number": "DEMO-1003",
            "received_date": (today - timedelta(days=5)).isoformat(),
            "machine_type": "Sweeper", "manufacturer": "Example Equipment",
            "model": "DemoSweep 24", "serial_number": "DEMO-SN-003",
            "problem": "DEMO: Side brush does not rotate.",
            "problem_details": "Fictional presentation record. Check brush motor and drive belt.",
            "diagnosis": "Demo drive belt was worn.",
            "findings": "Fictional data only; no real customer or machine information.",
            "repairs_performed": "Replaced demo drive belt and cleaned brush housing.",
            "final_test": "Demo test passed.",
            "status": "Completed", "repair_status": "OK to return",
            "completed_date": (today - timedelta(days=3)).isoformat(),
            "labor_hours": "1.5",
        },
        {
            "customer": customer_names[1], "slip_number": "DEMO-1004",
            "received_date": today.isoformat(),
            "machine_type": "Floor Scrubber", "manufacturer": "Example Equipment",
            "model": "DemoScrub 20", "serial_number": "DEMO-SN-004",
            "problem": "DEMO: Routine inspection and preventive maintenance.",
            "problem_details": "Fictional presentation record with a customer quote.",
            "diagnosis": "Demo estimate prepared; awaiting customer approval.",
            "findings": "Fictional data only; no real customer or machine information.",
            "status": "Active", "repair_status": "Needs approval from customer",
        },
    )
    repair_ids = []
    for repair in repairs:
        columns = tuple(repair)
        cursor = db.execute(
            f"INSERT INTO repair_jobs ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            tuple(repair[column] for column in columns),
        )
        repair_ids.append(cursor.lastrowid)
        db.execute(
            "INSERT INTO demo_data_records (record_type, record_id) VALUES ('repair', ?)",
            (cursor.lastrowid,),
        )
    db.execute(
        """
        INSERT INTO repair_job_parts
            (repair_job_id, part_number, part_name, quantity, our_cost, list_price)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (repair_ids[2], "DEMO-PART-01", "Demo drive belt", 1, 18.00, 32.00),
    )


def _remove_demo_data(db):
    db.execute("BEGIN IMMEDIATE")
    records = db.execute(
        "SELECT record_type, record_id FROM demo_data_records"
    ).fetchall()
    if not records:
        return []

    ids_by_type = {}
    for record in records:
        ids_by_type.setdefault(record["record_type"], []).append(record["record_id"])
    files = []
    repairs = ids_by_type.get("repair", [])
    machines = ids_by_type.get("machine", [])

    if repairs:
        placeholders = ",".join("?" for _ in repairs)
        files.extend(
            ("attachment", row["stored_path"])
            for row in db.execute(
                f"SELECT stored_path FROM web_attachments "
                f"WHERE attachment_type='repair' AND parent_id IN ({placeholders})",
                repairs,
            ).fetchall()
        )
        db.execute(
            f"DELETE FROM web_attachments WHERE attachment_type='repair' "
            f"AND parent_id IN ({placeholders})",
            repairs,
        )
        db.execute(
            f"DELETE FROM repair_job_parts WHERE repair_job_id IN ({placeholders})",
            repairs,
        )
        db.execute(f"DELETE FROM repair_jobs WHERE id IN ({placeholders})", repairs)

    if machines:
        placeholders = ",".join("?" for _ in machines)
        files.extend(
            ("attachment", row["stored_path"])
            for row in db.execute(
                f"SELECT stored_path FROM web_attachments "
                f"WHERE attachment_type='machine' AND parent_id IN ({placeholders})",
                machines,
            ).fetchall()
        )
        files.extend(
            ("manual", row["stored_path"])
            for row in db.execute(
                f"SELECT stored_path FROM machine_manuals WHERE machine_id IN ({placeholders})",
                machines,
            ).fetchall()
        )
        db.execute(
            f"DELETE FROM web_attachments WHERE attachment_type='machine' "
            f"AND parent_id IN ({placeholders})",
            machines,
        )
        db.execute(
            f"DELETE FROM machine_manuals WHERE machine_id IN ({placeholders})",
            machines,
        )
        db.execute(f"DELETE FROM machines WHERE id IN ({placeholders})", machines)

    customer_ids = ids_by_type.get("customer", [])
    if customer_ids:
        placeholders = ",".join("?" for _ in customer_ids)
        customers = db.execute(
            f"SELECT id, customer_name FROM customers WHERE id IN ({placeholders})",
            customer_ids,
        ).fetchall()
        for customer in customers:
            if not db.execute(
                "SELECT 1 FROM repair_jobs WHERE customer=? LIMIT 1",
                (customer["customer_name"],),
            ).fetchone():
                db.execute("DELETE FROM customers WHERE id=?", (customer["id"],))

    db.execute("DELETE FROM demo_data_records")
    return [
        (file_type, stored_path)
        for file_type, stored_path in files
        if stored_path and not db.execute(
            "SELECT 1 FROM "
            + ("machine_manuals" if file_type == "manual" else "web_attachments")
            + " WHERE stored_path=? LIMIT 1",
            (stored_path,),
        ).fetchone()
    ]


def _validate_attachment(upload):
    filename = secure_filename(upload.filename or "")
    extension = Path(filename).suffix.casefold()
    details = ATTACHMENT_TYPES.get(extension)
    if not filename or not details or len(filename) > 255:
        raise ValueError("Choose a PDF, JPEG, PNG, GIF, or WebP file with a valid filename.")
    mime_type, signature_type = details
    signature = upload.stream.read(12)
    upload.stream.seek(0)
    valid_signature = {
        "pdf": lambda data: data.startswith(b"%PDF-"),
        "jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
        "png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
        "gif": lambda data: data.startswith((b"GIF87a", b"GIF89a")),
        "webp": lambda data: (
            data.startswith(b"RIFF") and data[8:12] == b"WEBP"
        ),
    }[signature_type](signature)
    if not valid_signature:
        raise ValueError(f"{filename} does not appear to be a valid {extension[1:].upper()} file.")
    return filename, mime_type


def _save_attachments(database_path, uploads, attachment_type, parent_id, uploaded_by, caption=""):
    if len(uploads) > MAX_ATTACHMENTS_PER_UPLOAD:
        raise ValueError(f"Attach no more than {MAX_ATTACHMENTS_PER_UPLOAD} files at once.")
    if len(caption) > 240:
        raise ValueError("Attachment caption must be 240 characters or fewer.")

    validated = []
    for upload in uploads:
        if not upload or not upload.filename:
            continue
        filename, mime_type = _validate_attachment(upload)
        validated.append((upload, filename, mime_type))
    if not validated:
        return []

    attachments_root = Path(database_path).resolve().parent / "attachments"
    attachments_root.mkdir(parents=True, exist_ok=True)
    saved = []
    try:
        for upload, filename, mime_type in validated:
            stored_name = f"{uuid.uuid4().hex}{Path(filename).suffix.casefold()}"
            destination = attachments_root / stored_name
            upload.save(destination)
            size_bytes = destination.stat().st_size
            if size_bytes > MAX_ATTACHMENT_SIZE:
                raise ValueError(
                    f"{filename} exceeds the 20 MB per-file attachment limit."
                )
            if size_bytes == 0:
                raise ValueError(f"{filename} is empty.")
            saved.append({
                "attachment_type": attachment_type,
                "parent_id": parent_id,
                "uploaded_by": uploaded_by,
                "original_filename": filename,
                "stored_path": str(Path("attachments") / stored_name),
                "mime_type": mime_type,
                "size_bytes": size_bytes,
                "caption": caption,
                "path": destination,
            })
    except (OSError, ValueError):
        _remove_attachment_files(saved)
        if "destination" in locals() and destination.exists():
            try:
                destination.unlink()
            except OSError:
                logger.exception("Could not remove rejected attachment %s", destination)
        raise
    return saved


def _remove_attachment_files(attachments):
    for attachment in attachments:
        path = attachment.get("path")
        if path and path.exists():
            try:
                path.unlink()
            except OSError:
                logger.exception("Could not remove attachment %s", path)


def _insert_attachments(db, attachments):
    db.executemany(
        """
        INSERT INTO web_attachments
            (attachment_type, parent_id, uploaded_by, original_filename,
             stored_path, mime_type, size_bytes, caption)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                attachment["attachment_type"], attachment["parent_id"],
                attachment["uploaded_by"], attachment["original_filename"],
                attachment["stored_path"], attachment["mime_type"],
                attachment["size_bytes"], attachment["caption"],
            )
            for attachment in attachments
        ],
    )


def _manual_file(manual_id):
    with _connect_db() as db:
        manual = db.execute(
            """
            SELECT id, machine_id, title, original_filename, stored_path
            FROM machine_manuals WHERE id=?
            """,
            (manual_id,),
        ).fetchone()
    if not manual:
        abort(404)
    path = _resolve_manual_path(g.database_path, manual["stored_path"])
    if not path or not path.is_file():
        abort(404, description="The saved PDF could not be found.")
    download_name = (
        secure_filename(manual["original_filename"])
        or secure_filename(manual["title"])
        or f"manual-{manual_id}.pdf"
    )
    return manual, path, download_name


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.jinja_env.filters["display_date"] = _display_date
    app.jinja_env.filters["display_datetime"] = _display_datetime
    app.url_map.converters["int"] = SQLiteIdConverter
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("BENCHSLIP_SECRET_KEY"),
        DATABASE=str(_database_path()),
        BOOTSTRAP_TOKEN=os.environ.get("BENCHSLIP_BOOTSTRAP_TOKEN", ""),
        ENVIRONMENT=os.environ.get("BENCHSLIP_ENV", "development"),
        TRUST_PROXY=os.environ.get("BENCHSLIP_TRUST_PROXY", "0") == "1",
        SESSION_COOKIE_SECURE=os.environ.get("BENCHSLIP_COOKIE_SECURE", "").lower()
        in ("1", "true", "yes"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=MAX_ATTACHMENT_SIZE * MAX_ATTACHMENTS_PER_UPLOAD + 1024 * 1024,
        FRESH_INSTANCE=os.environ.get("BENCHSLIP_FRESH_INSTANCE", "0") == "1",
        # The shop to-do list on the dashboard. Blank means todo.md beside the database.
        TODO_FILE=os.environ.get("BENCHSLIP_TODO_FILE", ""),
    )
    if test_config:
        app.config.update(test_config)
    if app.config["ENVIRONMENT"] == "production":
        if not app.config["SECRET_KEY"] or len(app.config["SECRET_KEY"]) < 32:
            raise RuntimeError("Set BENCHSLIP_SECRET_KEY to a random value of at least 32 characters.")
        if not app.config["SESSION_COOKIE_SECURE"]:
            raise RuntimeError("Set BENCHSLIP_COOKIE_SECURE=1 for production HTTPS.")
        if not os.environ.get("BENCHSLIP_DATA_DIR"):
            raise RuntimeError("Set BENCHSLIP_DATA_DIR to the host's persistent storage mount.")
    elif not app.config["SECRET_KEY"]:
        app.config["SECRET_KEY"] = secrets.token_bytes(32)

    app.config["DATABASE"] = str(Path(app.config["DATABASE"]).resolve())
    database_path = Path(app.config["DATABASE"])
    if not app.config["TODO_FILE"]:
        app.config["TODO_FILE"] = str(database_path.parent / "todo.md")
    fresh_database_path = APP_DIR / "data_fresh" / "benchslip.db"
    _init_db(database_path)
    if app.config["TRUST_PROXY"]:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0, x_port=0)

    @app.before_request
    def load_user():
        g.user = None
        user_id = session.get("user_id")
        if user_id is not None:
            with closing(sqlite3.connect(app.config["DATABASE"])) as db:
                db.row_factory = sqlite3.Row
                g.user = db.execute(
                    "SELECT id, username, role, active, session_version, "
                    "removed_at, app_view, salesman "
                    "FROM web_users WHERE id=?",
                    (user_id,),
                ).fetchone()
            if (
                not g.user
                or not g.user["active"]
                or g.user["removed_at"]
                or session.get("session_version") != g.user["session_version"]
            ):
                session.clear()
                g.user = None
        g.database_path = app.config["DATABASE"]

    @app.teardown_appcontext
    def close_database(_error=None):
        db = g.pop("database", None)
        if db is not None:
            db.close()

    def _viewer_salesman():
        """The salesman this account is limited to, or '' for the full app.

        A salesman account with no salesman set gets a sentinel that matches no
        row, so it sees nothing. Returning '' there would show it everything.
        """
        if g.user is None or g.user["app_view"] != "salesman":
            return ""
        return g.user["salesman"] or UNASSIGNED_SALESMAN

    def _home_endpoint(user):
        """Return the first page available in the account's app version."""
        return "repairs" if user and user["app_view"] == "salesman" else "dashboard"

    def _deny_unless_salesman_may_see(db, repair_id):
        """403 when a salesman account asks for a repair that is not theirs."""
        salesman = _viewer_salesman()
        if not salesman:
            return
        owned = db.execute(
            "SELECT 1 FROM repair_salesmen WHERE repair_id=? AND salesman=?",
            (repair_id, salesman),
        ).fetchone()
        if not owned:
            abort(404)

    @app.before_request
    def restrict_salesman_view():
        """Hold salesman accounts to SALESMAN_ENDPOINTS, whatever the URL."""
        if g.user is None or g.user["app_view"] != "salesman":
            return
        if request.endpoint and request.endpoint not in SALESMAN_ENDPOINTS:
            abort(403)

    @app.before_request
    def protect_post_requests():
        if request.endpoint == "login":
            request.max_content_length = MAX_LOGIN_REQUEST_SIZE
        if request.method != "POST":
            return
        # A nonexistent address has no form handler. Keep its 404 even on POST.
        if getattr(request.routing_exception, "code", None) == 404:
            abort(404)
        token = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not hmac.compare_digest(token, expected):
            abort(400, description="Invalid or expired form token. Refresh and try again.")

    @app.after_request
    def security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
        )
        if request.endpoint == "manual_pdf_content":
            response.headers.pop("X-Frame-Options", None)
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        if request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.context_processor
    def template_context():
        if not session.get("csrf_token"):
            session["csrf_token"] = secrets.token_urlsafe(32)
        unread_messages = 0
        if g.user:
            unread_messages = _connect_db().execute(
                """
                SELECT COUNT(*)
                FROM web_messages AS message
                JOIN web_conversation_members AS member
                  ON member.conversation_id=message.conversation_id
                WHERE member.user_id=? AND message.id > member.last_read_message_id
                  AND message.sender_id != ?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_message_hidden AS hidden
                      WHERE hidden.message_id=message.id
                        AND hidden.user_id=member.user_id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM web_conversation_hidden AS hidden_conversation
                      WHERE hidden_conversation.conversation_id=message.conversation_id
                        AND hidden_conversation.user_id=member.user_id
                  )
                """,
                (g.user["id"], g.user["id"]),
            ).fetchone()[0]
        return {
            "csrf_token": session["csrf_token"],
            "unread_messages": unread_messages,
            "fresh_instance": (
                app.config["FRESH_INSTANCE"]
                and fresh_database_path.resolve() == fresh_database_path.absolute()
                and database_path == fresh_database_path.resolve()
            ),
        }

    def require_login(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not g.user:
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)
        return wrapped

    def require_admin(view):
        @wraps(view)
        @require_login
        def wrapped(*args, **kwargs):
            if g.user["role"] != "admin":
                abort(403)
            return view(*args, **kwargs)
        return wrapped

    def login_attempt_key(username):
        value = f"{request.remote_addr or 'unknown'}\0{username[:64].casefold()}"
        return hmac.new(
            app.config["SECRET_KEY"] if isinstance(app.config["SECRET_KEY"], bytes)
            else app.config["SECRET_KEY"].encode(),
            value.encode(), hashlib.sha256,
        ).hexdigest()

    def allowed_login_attempt(key, now):
        with _connect_db() as db:
            db.execute(
                """
                DELETE FROM web_login_limits
                WHERE window_started <= ? AND blocked_until <= ?
                """,
                (now - 900, now),
            )
            row = db.execute(
                "SELECT failures, window_started, blocked_until FROM web_login_limits WHERE attempt_key=?",
                (key,),
            ).fetchone()
            if not row:
                return True
            if row["window_started"] <= now - 900 and row["blocked_until"] <= now:
                db.execute("DELETE FROM web_login_limits WHERE attempt_key=?", (key,))
                return True
            return row["blocked_until"] <= now

    def record_login_failure(key, now):
        with _connect_db() as db:
            row = db.execute(
                "SELECT failures, window_started FROM web_login_limits WHERE attempt_key=?",
                (key,),
            ).fetchone()
            if not row or row["window_started"] < now - 900:
                db.execute(
                    "INSERT OR REPLACE INTO web_login_limits "
                    "(attempt_key, failures, window_started, blocked_until) VALUES (?, 1, ?, 0)",
                    (key, now),
                )
                return
            failures = row["failures"] + 1
            blocked_until = now + 900 if failures >= 10 else 0
            db.execute(
                "UPDATE web_login_limits SET failures=?, blocked_until=? WHERE attempt_key=?",
                (failures, blocked_until, key),
            )

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        with _connect_db() as db:
            exists = db.execute(
                "SELECT 1 FROM web_users WHERE role='admin' LIMIT 1"
            ).fetchone()
        if exists:
            abort(404)
        if request.method == "POST":
            token = request.form.get("bootstrap_token", "")
            expected = app.config["BOOTSTRAP_TOKEN"]
            if len(expected) < 32 or not hmac.compare_digest(token, expected):
                flash("Setup token is invalid.", "error")
                return render_template("setup.html"), 403
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", username):
                flash("Use 3–64 letters, numbers, dots, dashes, or underscores for the username.", "error")
            elif not _password_is_valid(password):
                flash("Use a password of 14–1024 characters containing letters and numbers.", "error")
            else:
                hashed, salt = _hash_password(password)
                try:
                    with _connect_db() as db:
                        db.execute("BEGIN IMMEDIATE")
                        exists = db.execute(
                            "SELECT 1 FROM web_users WHERE role='admin' LIMIT 1"
                        ).fetchone()
                        if exists:
                            flash("Initial setup has already been completed.", "error")
                            return redirect(url_for("login"))
                        db.execute(
                            "INSERT INTO web_users (username, password_hash, password_salt, role) "
                            "VALUES (?, ?, ?, 'admin')",
                            (username, hashed, salt),
                        )
                    flash("Admin account created. Sign in to continue.", "success")
                    return redirect(url_for("login"))
                except sqlite3.IntegrityError:
                    flash("That username is already in use.", "error")
        return render_template("setup.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for(_home_endpoint(g.user)))
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            key = login_attempt_key(username)
            now = time.time()
            if not allowed_login_attempt(key, now):
                flash("Sign-in is temporarily unavailable for this account and connection.", "error")
                return render_template("login.html"), 429
            if len(username) > 64 or len(password) > 1024:
                record_login_failure(key, now)
                flash("Username or password is incorrect.", "error")
                return render_template("login.html")
            with _connect_db() as db:
                user = db.execute(
                    "SELECT * FROM web_users WHERE username=? COLLATE NOCASE",
                    (username,),
                ).fetchone()
            valid = False
            if user and user["active"]:
                candidate, _ = _hash_password(password, user["password_salt"])
                valid = hmac.compare_digest(candidate, user["password_hash"])
            else:
                _hash_password(password, "00112233445566778899aabbccddeeff")
            if not valid:
                record_login_failure(key, now)
                flash("Username or password is incorrect.", "error")
            else:
                with _connect_db() as db:
                    db.execute("DELETE FROM web_login_limits WHERE attempt_key=?", (key,))
                session.clear()
                session["user_id"] = user["id"]
                session["session_version"] = user["session_version"]
                session.permanent = True
                session["csrf_token"] = secrets.token_urlsafe(32)
                next_url = request.args.get("next", "")
                if _safe_local_redirect(next_url) and not (
                    user["app_view"] == "salesman" and next_url == "/"
                ):
                    return redirect(next_url)
                return redirect(url_for(_home_endpoint(user)))
        return render_template("login.html")

    @app.post("/logout")
    @require_login
    def logout():
        session.clear()
        flash("You have been signed out.", "success")
        return redirect(url_for("login"))

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/search")
    @require_login
    def global_search():
        query = request.args.get("q", "").strip()[:240]
        salesman = _viewer_salesman()
        results = []

        def add(kind, title, detail, endpoint, **values):
            results.append({
                "kind": kind, "title": title, "detail": detail,
                "url": url_for(endpoint, **values),
            })

        def shortcut(kind, title, detail, endpoint, **values):
            if query.casefold() in (title + " " + detail).casefold():
                add(kind, title, detail, endpoint, **values)

        if not salesman:
            shortcut("action", "New repair intake", "Start a work order", "repair_form")
            shortcut("page", "Dashboard", "Shop at a glance", "dashboard")
            shortcut("page", "Active repair queue", "Board and list", "dashboard", _anchor="board")
            if g.user["role"] == "admin":
                shortcut("page", "To-do list", "Shop tasks", "dashboard", _anchor="todo")
        shortcut("page", "Repairs", "Active and completed repairs", "repairs")
        if not salesman:
            shortcut("page", "Customers", "Repair history and labor rates", "customers")
            shortcut("page", "Machines", "Models and manuals", "machines")
            shortcut("action", "Add machine", "New machine reference", "machine_form")
            shortcut("page", "Parts inventory", "Stock and pricing", "parts_inventory")
            shortcut("page", "Price list PDFs", "Vendor price lists", "inventory_price_lists")
            if g.user["role"] == "admin":
                shortcut("action", "Add part", "New inventory part", "inventory_form")
                shortcut("action", "Set standard labor rate", "Customers", "customers", _anchor="labor-rate")
                shortcut("page", "User accounts", "Manage team access", "users")
        shortcut("page", "People", "Team directory", "directory")
        shortcut("page", "Messages", "Private conversations", "messages")
        shortcut("page", "My account", "Change password", "account")
        if not query:
            return {"results": results}

        # Keep matches literal (including % and _) and limit each group so
        # a popular model never crowds out its manuals or parts.
        db = _connect_db()
        number = re.fullmatch(r"(?:repair\s*)?#?\s*([0-9]{1,19})", query, re.I)
        params = {"q": query, "number": number[1] if number else None, "salesman": salesman}
        for row in db.execute("""
            SELECT id, customer, slip_number, manufacturer, model, serial_number, status, repair_status
            FROM repair_jobs
            WHERE status IN ('Active', 'Completed')
              AND (:salesman = '' OR id IN (
                    SELECT repair_id FROM repair_salesmen WHERE salesman = :salesman
                  ))
              AND (id = :number OR instr(lower(customer), lower(:q))
                   OR instr(lower(slip_number), lower(:q)) OR instr(lower(serial_number), lower(:q))
                   OR instr(lower(manufacturer || ' ' || model), lower(:q)))
            ORDER BY id = :number DESC,
                     (slip_number = :q COLLATE NOCASE OR serial_number = :q COLLATE NOCASE) DESC,
                     status = 'Active' DESC, id DESC LIMIT 6
        """, params):
            stage = "Completed" if row["status"] == "Completed" else row["repair_status"]
            details = [f"{row['manufacturer']} {row['model']}".strip(), stage]
            if row["slip_number"]:
                details.append("Slip " + row["slip_number"])
            if row["serial_number"]:
                details.append("S/N " + row["serial_number"])
            add("repair", f"#{row['id']} · {row['customer']}", " · ".join(filter(None, details)),
                "repair_detail", repair_id=row["id"])
        if salesman:
            return {"results": results}

        for row in db.execute("""
            SELECT id, customer_name FROM customers WHERE instr(customer_key, ?)
            ORDER BY customer_key LIMIT 4
        """, (query.casefold(),)):
            add("customer", row["customer_name"], "Repair history", "customer_detail", customer_id=row["id"])

        for row in db.execute("""
            SELECT id, nickname, machine_type, manufacturer, model, serial_number FROM machines
            WHERE instr(lower(manufacturer || ' ' || model), lower(:q))
               OR instr(lower(nickname), lower(:q)) OR instr(lower(machine_type), lower(:q))
               OR instr(lower(serial_number), lower(:q))
            ORDER BY manufacturer, model, id DESC LIMIT 4
        """, params):
            details = [row["nickname"], row["machine_type"], row["serial_number"]]
            add("machine", f"{row['manufacturer']} {row['model']}".strip(), " · ".join(filter(None, details)),
                "machine_form", machine_id=row["id"])

        for row in db.execute("""
            SELECT m.id, m.title, m.original_filename, m.document_type, machine.manufacturer, machine.model
            FROM machine_manuals m JOIN machines machine ON machine.id = m.machine_id
            WHERE instr(lower(m.title), lower(:q)) OR instr(lower(m.original_filename), lower(:q))
               OR instr(lower(m.document_type), lower(:q))
               OR instr(lower(machine.manufacturer || ' ' || machine.model), lower(:q))
            ORDER BY m.id DESC LIMIT 4
        """, params):
            add("manual", row["title"] or row["original_filename"],
                f"{row['manufacturer']} {row['model']} · {row['document_type']}", "view_manual", manual_id=row["id"])

        for row in db.execute("""
            SELECT id, part_name, part_number, brand, machine FROM parts_inventory
            WHERE instr(lower(part_number), lower(:q)) OR instr(lower(part_name), lower(:q))
               OR instr(lower(brand), lower(:q)) OR instr(lower(machine), lower(:q))
            ORDER BY part_number = :q COLLATE NOCASE DESC, part_name, id DESC LIMIT 4
        """, params):
            details = [row["part_number"], row["brand"], row["machine"]]
            add("part", row["part_name"] or f"Part #{row['id']}", " · ".join(filter(None, details)),
                "inventory_detail", part_id=row["id"])
        return {"results": results}

    @app.route("/parts-inventory", methods=["GET", "POST"])
    @require_login
    def parts_inventory():
        if request.method == "POST":
            return inventory_form()
        filters = {key: request.args.get(key, "").strip()[:200]
                   for key in ("part_number", "part_name", "brand", "machine")}
        conditions, parameters = [], []
        for key, value in filters.items():
            if value:
                conditions.append(f"instr(lower({key}), lower(?)) > 0")
                parameters.append(value)
        with _connect_db() as db:
            filter_options = {
                key: [row[0] for row in db.execute(
                    f"SELECT DISTINCT trim({key}) COLLATE NOCASE FROM parts_inventory "
                    f"WHERE trim({key}) <> '' ORDER BY trim({key}) COLLATE NOCASE"
                ).fetchall()]
                for key in ("brand", "machine")
            }
            inventory = db.execute(
                "SELECT * FROM parts_inventory "
                + ("WHERE " + " AND ".join(conditions) if conditions else "")
                + " ORDER BY part_name COLLATE NOCASE, id", parameters
            ).fetchall()
        return render_template("parts_inventory.html", inventory=inventory, filters=filters,
                               filter_options=filter_options)

    @app.get("/parts-inventory/price-lists")
    @require_login
    def inventory_price_lists():
        search = request.args.get("q", "").strip()[:200]
        parameters = []
        condition = ""
        if search:
            condition = (
                "WHERE instr(lower(brand), lower(?)) > 0 "
                "OR instr(lower(title), lower(?)) > 0 "
                "OR instr(lower(original_filename), lower(?)) > 0"
            )
            parameters = [search, search, search]
        with _connect_db() as db:
            price_lists = db.execute(
                "SELECT * FROM inventory_price_lists " + condition
                + " ORDER BY brand COLLATE NOCASE, title COLLATE NOCASE, id DESC",
                parameters,
            ).fetchall()
        return render_template(
            "inventory_price_lists.html", price_lists=price_lists, search=search
        )

    @app.post("/parts-inventory/price-lists/upload")
    @require_admin
    def upload_inventory_price_list():
        brand = request.form.get("brand", "").strip()
        title = request.form.get("title", "").strip()
        upload = request.files.get("price_list")
        if not brand or len(brand) > 200:
            flash("Brand is required and must be 200 characters or fewer.", "error")
            return redirect(url_for("inventory_price_lists"))
        if not upload or not upload.filename:
            flash("Choose a price list PDF to upload.", "error")
            return redirect(url_for("inventory_price_lists"))
        try:
            filename, mime_type = _validate_attachment(upload)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("inventory_price_lists"))
        if mime_type != "application/pdf":
            flash("Choose a PDF file for the price list.", "error")
            return redirect(url_for("inventory_price_lists"))
        title = title or Path(filename).stem
        if len(title) > 240:
            flash("Price list title must be 240 characters or fewer.", "error")
            return redirect(url_for("inventory_price_lists"))

        price_lists_root = Path(g.database_path).resolve().parent / "price_lists"
        price_lists_root.mkdir(parents=True, exist_ok=True)
        stored_name = f"{uuid.uuid4().hex}.pdf"
        destination = price_lists_root / stored_name
        try:
            upload.save(destination)
            size_bytes = destination.stat().st_size
            if not size_bytes:
                raise ValueError(f"{filename} is empty.")
            if size_bytes > MAX_ATTACHMENT_SIZE:
                raise ValueError(f"{filename} exceeds the 20 MB per-file limit.")
            with _connect_db() as db:
                db.execute(
                    """
                    INSERT INTO inventory_price_lists
                        (brand, title, original_filename, stored_path, size_bytes, uploaded_by)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        brand, title, filename,
                        str(Path("price_lists") / stored_name), size_bytes, g.user["id"],
                    ),
                )
        except (OSError, sqlite3.Error, ValueError) as exc:
            if destination.exists():
                try:
                    destination.unlink()
                except OSError:
                    logger.exception("Could not remove rejected price list %s", destination)
            flash(f"Could not upload the price list: {exc}", "error")
            return redirect(url_for("inventory_price_lists"))
        flash(f"{brand} price list uploaded.", "success")
        return redirect(url_for("inventory_price_lists"))

    def inventory_price_list_file(price_list_id):
        with _connect_db() as db:
            price_list = db.execute(
                "SELECT * FROM inventory_price_lists WHERE id=?", (price_list_id,)
            ).fetchone()
        if not price_list:
            abort(404)
        path = _resolve_price_list_path(g.database_path, price_list["stored_path"])
        if not path or not path.is_file():
            abort(404, description="The saved price list PDF could not be found.")
        download_name = secure_filename(price_list["original_filename"]) or (
            f"price-list-{price_list_id}.pdf"
        )
        return price_list, path, download_name

    @app.get("/parts-inventory/price-lists/<int:price_list_id>/view")
    @require_login
    def view_inventory_price_list(price_list_id):
        _, path, download_name = inventory_price_list_file(price_list_id)
        return send_file(
            path, mimetype="application/pdf", as_attachment=False,
            download_name=download_name, conditional=True,
        )

    @app.get("/parts-inventory/price-lists/<int:price_list_id>/download")
    @require_login
    def download_inventory_price_list(price_list_id):
        _, path, download_name = inventory_price_list_file(price_list_id)
        return send_file(
            path, mimetype="application/pdf", as_attachment=True,
            download_name=download_name, conditional=True,
        )

    @app.post("/parts-inventory/price-lists/<int:price_list_id>/delete")
    @require_admin
    def delete_inventory_price_list(price_list_id):
        with _connect_db() as db:
            price_list = db.execute(
                "SELECT * FROM inventory_price_lists WHERE id=?", (price_list_id,)
            ).fetchone()
            if not price_list:
                abort(404)
            db.execute("DELETE FROM inventory_price_lists WHERE id=?", (price_list_id,))
        path = _resolve_price_list_path(g.database_path, price_list["stored_path"])
        if path and path.is_file():
            try:
                path.unlink()
            except OSError as exc:
                flash(
                    f"Price list record removed, but its PDF could not be deleted: {exc}",
                    "error",
                )
                return redirect(url_for("inventory_price_lists"))
        flash("Price list removed.", "success")
        return redirect(url_for("inventory_price_lists"))

    @app.get("/parts-inventory/<int:part_id>")
    @require_login
    def inventory_detail(part_id):
        with _connect_db() as db:
            part = db.execute("SELECT * FROM parts_inventory WHERE id=?", (part_id,)).fetchone()
        if part is None:
            abort(404)
        return render_template("inventory_detail.html", part=part)

    @app.route("/parts-inventory/new", methods=["GET", "POST"])
    @app.route("/parts-inventory/<int:part_id>/edit", methods=["GET", "POST"])
    @require_admin
    def inventory_form(part_id=None):
        if g.user["role"] != "admin":
            abort(403)
        with _connect_db() as db:
            part = db.execute("SELECT * FROM parts_inventory WHERE id=?", (part_id,)).fetchone() if part_id else None
            if part_id and part is None:
                abort(404)
            values = dict(part) if part else {}
            duplicate = None
            if request.method == "POST":
                limits = {"part_number": 100, "part_name": 200, "brand": 200, "machine": 200,
                          "supplier": 200, "notes": 1000}
                values = {key: request.form.get(key, "").strip() for key in limits}
                values.update({key: request.form.get(key, "").strip()
                               for key in ("quantity_on_hand", "our_cost", "list_price")})
                error = None
                try:
                    quantity = int(values["quantity_on_hand"] or "0")
                    if quantity < 0 or quantity > 2147483647:
                        raise ValueError
                except ValueError:
                    error = "Quantity in stock must be a nonnegative whole number up to 2147483647."
                prices = {}
                for key in ("our_cost", "list_price"):
                    try:
                        amount = Decimal(values[key] or "0")
                        if (
                            not amount.is_finite()
                            or amount < 0
                            or amount > Decimal("999999999.99")
                        ):
                            raise InvalidOperation
                        prices[key] = float(
                            amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        )
                    except (InvalidOperation, ValueError):
                        error = "Cost and list price must be nonnegative amounts up to 999,999,999.99."
                if any(len(values[key]) > limit for key, limit in limits.items()):
                    error = "One or more fields exceed their maximum length."
                if values["part_number"]:
                    duplicate = db.execute(
                        "SELECT id, part_name FROM parts_inventory WHERE part_number=? COLLATE NOCASE "
                        "AND id<>? ORDER BY id LIMIT 1", (values["part_number"], part_id or 0)
                    ).fetchone()
                if error:
                    flash(error, "error")
                elif duplicate and request.form.get("allow_duplicate") != "1":
                    flash("This part number already exists. Review the existing part or confirm a separate entry below.", "error")
                else:
                    parameters = tuple(values[key] for key in ("part_number", "part_name", "brand", "machine")) + (quantity, prices["our_cost"], prices["list_price"], values["supplier"], values["notes"])
                    if part_id:
                        db.execute("UPDATE parts_inventory SET part_number=?, part_name=?, brand=?, machine=?, "
                                   "quantity_on_hand=?, our_cost=?, list_price=?, supplier=?, notes=? WHERE id=?", parameters + (part_id,))
                    else:
                        part_id = db.execute("INSERT INTO parts_inventory "
                            "(part_number, part_name, brand, machine, quantity_on_hand, our_cost, list_price, supplier, notes) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", parameters).lastrowid
                    flash("Inventory part saved.", "success")
                    return redirect(url_for("inventory_detail", part_id=part_id))
        return render_template("inventory_form.html", values=values, part_id=part_id, duplicate=duplicate)

    @app.post("/parts-inventory/<int:part_id>/delete")
    @require_admin
    def inventory_delete(part_id):
        with _connect_db() as db:
            if not db.execute("SELECT id FROM parts_inventory WHERE id=?", (part_id,)).fetchone():
                abort(404)
            db.execute("DELETE FROM parts_inventory WHERE id=?", (part_id,))
        flash("Inventory part removed.", "success")
        return redirect(url_for("parts_inventory"))

    @app.get("/")
    @require_login
    def dashboard():
        today_iso = date.today().isoformat()
        with _connect_db() as db:
            demo_data_present = db.execute(
                "SELECT 1 FROM demo_data_records LIMIT 1"
            ).fetchone() is not None
            can_load_demo_data = (
                g.user["role"] == "admin"
                and not demo_data_present
                and not _business_data_exists(db)
            )
            counts = {
                "active": db.execute(
                    "SELECT COUNT(*) FROM repair_jobs WHERE status='Active'"
                ).fetchone()[0],
                "attention": db.execute(
                    """
                    SELECT COUNT(*) FROM repair_jobs
                    WHERE status='Active' AND (
                        (trim(follow_up_date)<>'' AND follow_up_date < ?)
                        OR repair_status IN (
                            'Needs approval from customer',
                            'Parts ready for order'
                        )
                    )
                    """,
                    (today_iso,),
                ).fetchone()[0],
                "ready": db.execute(
                    "SELECT COUNT(*) FROM repair_jobs "
                    "WHERE status='Active' AND repair_status='OK to return'"
                ).fetchone()[0],
            }
            attention = {
                "overdue": db.execute(
                    "SELECT COUNT(*) FROM repair_jobs "
                    "WHERE status='Active' AND trim(follow_up_date)<>'' "
                    "AND follow_up_date < ?",
                    (today_iso,),
                ).fetchone()[0],
                "approval": db.execute(
                    "SELECT COUNT(*) FROM repair_jobs WHERE status='Active' "
                    "AND repair_status='Needs approval from customer'"
                ).fetchone()[0],
                "parts_ready": db.execute(
                    "SELECT COUNT(*) FROM repair_jobs WHERE status='Active' "
                    "AND repair_status='Parts ready for order'"
                ).fetchone()[0],
                "ready": counts["ready"],
            }
            active_queue = db.execute(
                """
                SELECT id, customer, slip_number, manufacturer, model,
                       machine_type, received_date, follow_up_date, repair_status
                FROM repair_jobs
                WHERE status='Active'
                ORDER BY
                    CASE
                        WHEN trim(follow_up_date)<>'' AND follow_up_date < ? THEN 0
                        WHEN repair_status='OK to return' THEN 1
                        WHEN repair_status='Needs approval from customer' THEN 2
                        WHEN repair_status='Parts ready for order' THEN 3
                        WHEN repair_status='Parts on way' THEN 4
                        WHEN repair_status='On the workbench' THEN 5
                        ELSE 6
                    END,
                    CASE WHEN trim(received_date)='' THEN 1 ELSE 0 END,
                    received_date,
                    id
                """,
                (today_iso,),
            ).fetchall()
            # Cards for the machine board, oldest first in each column.
            board_rows = db.execute(
                """
                SELECT r.id, r.customer, r.manufacturer, r.model, r.machine_type,
                       r.received_date, r.follow_up_date, r.repair_status,
                       r.labor_hours, r.notes,
                       COALESCE((SELECT SUM(p.quantity * p.our_cost)
                                 FROM repair_job_parts p
                                 WHERE p.repair_job_id = r.id), 0) AS parts_total
                FROM repair_jobs r
                WHERE r.status='Active'
                ORDER BY CASE WHEN trim(r.received_date)='' THEN 1 ELSE 0 END,
                         r.received_date, r.id
                """
            ).fetchall()
        board = {state: [] for state, _label, _key in BOARD_COLUMNS}
        today = date.today()
        for row in board_rows:
            card = dict(row)
            try:
                received = date.fromisoformat((row["received_date"] or "").strip())
                card["days_in_shop"] = max((today - received).days, 0)
            except ValueError:
                card["days_in_shop"] = None
            card["overdue"] = bool(
                (row["follow_up_date"] or "").strip() and row["follow_up_date"] < today_iso
            )
            notes = (row["notes"] or "").strip()
            card["note"] = notes.splitlines()[0] if notes else ""
            try:
                card["labor"] = f"{float(row['labor_hours']):g} h" if row["labor_hours"] else ""
            except (TypeError, ValueError):
                card["labor"] = str(row["labor_hours"])
            state = row["repair_status"] if row["repair_status"] in board else "Diagnosing"
            card["state"] = state
            board[state].append(card)
        all_cards = [card for cards in board.values() for card in cards]
        longest = sorted(
            (card for card in all_cards if card["days_in_shop"] is not None),
            key=lambda card: card["days_in_shop"], reverse=True,
        )[:4]
        counts["waiting_parts"] = len(board["Parts ready for order"]) + len(board["Parts on way"])
        # Only admins can change the list, so only they see it.
        todo_file = app.config["TODO_FILE"] if g.user["role"] == "admin" else ""
        todo_text = _read_todo(todo_file) if todo_file else ""
        return render_template(
            "dashboard.html",
            counts=counts,
            attention=attention,
            active_queue=active_queue,
            workflow_states=WORKFLOW_STATES,
            today_iso=today_iso,
            demo_data_present=demo_data_present,
            can_load_demo_data=can_load_demo_data,
            board=board,
            board_columns=BOARD_COLUMNS,
            longest=longest,
            todo_file=todo_file,
            todo_name=Path(todo_file).name if todo_file else "",
            todo_text=todo_text,
            todo_items=_parse_todo(todo_text),
        )

    # --- The dashboard to-do list (a Markdown file beside the database) --------
    def _todo_backup_dir():
        return Path(app.config["DATABASE"]).parent / "todo-backups"

    def _back_to_todo():
        return redirect(url_for("dashboard") + "#todo")

    @app.post("/todo/toggle")
    @require_admin
    def todo_toggle():
        todo_file = app.config["TODO_FILE"]
        text = _read_todo(todo_file)
        lines = text.splitlines()
        try:
            number = int(request.form.get("line", ""))
        except ValueError:
            abort(400)
        if not 0 <= number < len(lines) or lines[number] != request.form.get("raw", ""):
            flash("The to-do list changed since this page loaded. This is the latest version.", "error")
            return _back_to_todo()
        lines[number] = re.sub(
            r"\[([ xX])\]", lambda match: "[ ]" if match.group(1) != " " else "[x]",
            lines[number], count=1,
        )
        _write_todo(todo_file, "\n".join(lines) + "\n", _todo_backup_dir())
        return _back_to_todo()

    @app.post("/todo/add")
    @require_admin
    def todo_add():
        todo_file = app.config["TODO_FILE"]
        item = " ".join(request.form.get("item", "").split())[:300]
        if item:
            text = _read_todo(todo_file).rstrip()
            last_line = text.splitlines()[-1].strip() if text else ""
            if text:
                text += "\n" if _TODO_CHECKBOX.fullmatch(last_line) else "\n\n"
            _write_todo(todo_file, f"{text}- [ ] {item}\n", _todo_backup_dir())
        return _back_to_todo()

    @app.post("/todo/save")
    @require_admin
    def todo_save():
        todo_file = app.config["TODO_FILE"]
        content = request.form.get("content", "")
        if len(content) > TODO_MAX_SIZE:
            abort(400, description="The to-do list is too long to save.")
        _write_todo(todo_file, content.rstrip() + "\n", _todo_backup_dir())
        flash("To-do list saved.", "success")
        return _back_to_todo()

    @app.post("/repairs/<int:repair_id>/workflow-status")
    @require_admin
    def dashboard_repair_status(repair_id):
        repair_status = request.form.get("repair_status", "")
        if repair_status not in WORKFLOW_STATES:
            abort(400, description="Choose a valid repair workflow status.")
        with _connect_db() as db:
            repair = db.execute(
                "SELECT id FROM repair_jobs WHERE id=? AND status='Active'",
                (repair_id,),
            ).fetchone()
            if not repair:
                abort(404)
            db.execute(
                "UPDATE repair_jobs SET repair_status=? WHERE id=?",
                (repair_status, repair_id),
            )
        if request.headers.get("X-Requested-With") == "fetch":
            return ("", 204)  # the dashboard board moved the card itself
        flash("Repair workflow updated.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/admin/demo-data/load")
    @require_admin
    def load_demo_data():
        try:
            with _connect_db() as db:
                _seed_demo_data(db)
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash("Fictional demo records loaded. Every sample is labeled DEMO.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/admin/demo-data/clear")
    @require_admin
    def clear_demo_data():
        with _connect_db() as db:
            files = _remove_demo_data(db)
        failed_files = []
        for file_type, stored_path in files:
            path = (
                _resolve_manual_path(g.database_path, stored_path)
                if file_type == "manual"
                else _resolve_attachment_path(g.database_path, stored_path)
            )
            if not path:
                logger.error("Invalid path while removing demo file: %s", stored_path)
                failed_files.append(Path(stored_path).name or "unknown")
                continue
            if path and path.is_file():
                try:
                    path.unlink()
                except OSError:
                    logger.exception("Could not remove demo file %s", path)
                    failed_files.append(path.name)
        if failed_files:
            flash(
                f"Demo records were removed, but {len(failed_files)} uploaded file(s) "
                "could not be removed.",
                "error",
            )
        else:
            flash("Demo records and their uploaded files were removed.", "success")
        return redirect(url_for("dashboard"))

    @app.get("/repairs")
    @require_login
    def repairs():
        query = request.args.get("q", "").strip()[:120]
        pattern = f"%{query}%"
        sort_key = request.args.get("sort", "date_desc")
        if sort_key not in REPAIR_SORT_SQL:
            sort_key = "date_desc"
        requested_statuses = set(request.args.getlist("status"))
        selected_statuses = tuple(
            status for status in WORKFLOW_STATES if status in requested_statuses
        )
        status_clause = ""
        if selected_statuses:
            placeholders = ", ".join("?" for _ in selected_statuses)
            status_clause = f"AND repair_status IN ({placeholders})"
        # Empty for the full app, so the filter below is a no-op for admins.
        salesman = _viewer_salesman()
        with _connect_db() as db:
            matching_repairs = db.execute(
                f"""
                SELECT id, customer, slip_number, received_date, manufacturer, model,
                       machine_type, serial_number, problem, notes, status, repair_status
                FROM repair_jobs
                WHERE (? = '' OR customer LIKE ? OR slip_number LIKE ?
                       OR machine_type LIKE ? OR manufacturer LIKE ? OR model LIKE ?
                       OR serial_number LIKE ? OR problem LIKE ? OR notes LIKE ?)
                  AND status IN ('Active', 'Completed')
                  {status_clause}
                  AND (? = '' OR id IN (
                        SELECT repair_id FROM repair_salesmen WHERE salesman = ?
                      ))
                ORDER BY {REPAIR_SORT_SQL[sort_key]}
                """,
                [
                    query, pattern, pattern, pattern, pattern, pattern, pattern,
                    pattern, pattern, *selected_statuses, salesman, salesman,
                ],
            ).fetchall()
        active_records = [item for item in matching_repairs if item["status"] == "Active"]
        completed_records = [
            item for item in matching_repairs if item["status"] == "Completed"
        ]
        return render_template(
            "repairs.html",
            active_records=active_records,
            completed_records=completed_records,
            query=query,
            sort_key=sort_key,
            sort_options=REPAIR_SORT_OPTIONS,
            workflow_states=WORKFLOW_STATES,
            selected_statuses=selected_statuses,
            filters_active=bool(query or selected_statuses),
        )

    @app.get("/repairs/<int:repair_id>")
    @require_login
    def repair_detail(repair_id):
        with _connect_db() as db:
            record = db.execute(
                "SELECT * FROM repair_jobs WHERE id=?", (repair_id,)
            ).fetchone()
            if not record:
                abort(404)
            _deny_unless_salesman_may_see(db, repair_id)
            history = None
            if not _viewer_salesman() and record["customer"]:
                history = db.execute(
                    "SELECT id FROM customers WHERE customer_key=?",
                    (record["customer"].strip().casefold(),),
                ).fetchone()
            parts = db.execute(
                """
                SELECT part_number, part_name, quantity, our_cost, list_price
                FROM repair_job_parts WHERE repair_job_id=? ORDER BY id
                """,
                (repair_id,),
            ).fetchall()
            attachments = db.execute(
                """
                SELECT id, original_filename, mime_type, size_bytes, caption,
                       uploaded_by, created_at
                FROM web_attachments
                WHERE attachment_type='repair' AND parent_id=?
                ORDER BY id
                """,
                (repair_id,),
            ).fetchall()
        _, total_cost, total_list = _price_repair_parts(parts)
        customer_id = request.args.get("from_customer", type=int)
        return render_template(
            "repair_detail.html", record=record, parts=parts,
            total_cost=total_cost, total_list=total_list,
            customer_id=customer_id, attachments=attachments,
            history_id=history["id"] if history else None,
            overdue=(record["status"] == "Active" and record["follow_up_date"]
                     and record["follow_up_date"] < date.today().isoformat()),
            workflow_states=WORKFLOW_STATES,
            workflow_index=(
                WORKFLOW_STATES.index(record["repair_status"])
                if record["repair_status"] in WORKFLOW_STATES
                else None
            ),
        )

    @app.get("/repairs/<int:repair_id>/quote")
    @require_login
    def repair_quote(repair_id):
        with _connect_db() as db:
            record = db.execute(
                "SELECT * FROM repair_jobs WHERE id=?", (repair_id,)
            ).fetchone()
            if not record or _repair_export_is_report(record):
                abort(404)
            _deny_unless_salesman_may_see(db, repair_id)
            parts = db.execute(
                """
                SELECT part_number, part_name, quantity, our_cost, list_price
                FROM repair_job_parts WHERE repair_job_id=? ORDER BY id
                """,
                (repair_id,),
            ).fetchall()
            labor = _repair_labor(db, record)
        quote_parts, total_cost, total_list = _price_repair_parts(parts)
        sheet_payload = _repair_spreadsheet_payload(record, parts, labor)
        sheet_clipboard_tsv, sheet_clipboard_html = _repair_spreadsheet_clipboard(
            sheet_payload
        )
        return render_template(
            "repair_quote.html",
            record=record,
            parts=quote_parts,
            total_cost=total_cost,
            total_list=total_list,
            labor=labor,
            sheet_clipboard_tsv=sheet_clipboard_tsv,
            sheet_clipboard_html=sheet_clipboard_html,
        )

    @app.get("/repairs/<int:repair_id>/report")
    @require_login
    def completed_repair_report(repair_id):
        with _connect_db() as db:
            record = db.execute(
                "SELECT * FROM repair_jobs WHERE id=?", (repair_id,)
            ).fetchone()
            if not record or not _repair_export_is_report(record):
                abort(404)
            _deny_unless_salesman_may_see(db, repair_id)
            parts = db.execute(
                """
                SELECT part_number, part_name, quantity, our_cost, list_price
                FROM repair_job_parts WHERE repair_job_id=? ORDER BY id
                """,
                (repair_id,),
            ).fetchall()
            labor = _repair_labor(db, record)
        report_parts, total_cost, total_list = _price_repair_parts(parts)
        sheet_payload = _repair_spreadsheet_payload(record, parts, labor)
        sheet_clipboard_tsv, sheet_clipboard_html = _repair_spreadsheet_clipboard(
            sheet_payload
        )
        return render_template(
            "completed_repair_report.html",
            record=record,
            parts=report_parts,
            total_cost=total_cost,
            total_list=total_list,
            labor=labor,
            sheet_clipboard_tsv=sheet_clipboard_tsv,
            sheet_clipboard_html=sheet_clipboard_html,
        )

    @app.get("/repairs/<int:repair_id>/spreadsheet")
    @require_login
    def completed_repair_spreadsheet(repair_id):
        with _connect_db() as db:
            record = db.execute(
                "SELECT * FROM repair_jobs WHERE id=?", (repair_id,)
            ).fetchone()
            if not record:
                abort(404)
            _deny_unless_salesman_may_see(db, repair_id)
            parts = db.execute(
                """
                SELECT part_number, part_name, quantity, our_cost, list_price
                FROM repair_job_parts WHERE repair_job_id=? ORDER BY id
                """,
                (repair_id,),
            ).fetchall()
            labor = _repair_labor(db, record)
        spreadsheet, payload = _repair_spreadsheet_file(record, parts, labor)
        filename_stem = secure_filename(payload["slip_number"]) or f"repair-{repair_id}"
        report_kind = (
            "repair-report" if _repair_export_is_report(record) else "repair-quote"
        )
        return send_file(
            spreadsheet,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=f"{filename_stem}-{report_kind}.xlsx",
        )

    @app.route("/repairs/new", methods=["GET", "POST"])
    @app.route("/repairs/<int:repair_id>/edit", methods=["GET", "POST"])
    @require_login
    def repair_form(repair_id=None):
        with _connect_db() as db:
            record = db.execute(
                "SELECT * FROM repair_jobs WHERE id=?", (repair_id,)
            ).fetchone() if repair_id else None
            if repair_id and not record:
                abort(404)
            parts = db.execute(
                "SELECT * FROM repair_job_parts WHERE repair_job_id=? ORDER BY id",
                (repair_id,),
            ).fetchall() if repair_id else []
            selected_salesmen = [
                row["salesman"] for row in db.execute(
                    "SELECT salesman FROM repair_salesmen WHERE repair_id=?",
                    (repair_id,),
                ).fetchall()
            ] if repair_id else []
        if request.method == "POST":
            # Keep only names on the roster, so a hand-crafted POST cannot
            # invent a salesman and hide a repair from everyone.
            selected_salesmen = [
                name for name in request.form.getlist("salesmen") if name in SALESMEN
            ]
            values = {
                field: request.form.get(
                    field,
                    record[field] if record is not None else "",
                ).strip()
                for field in REPAIR_FIELDS
            }
            try:
                parts = _parse_repair_parts(request.form)
            except ValueError as exc:
                part_fields = (
                    "part_number", "part_name", "quantity", "our_cost", "list_price"
                )
                submitted = {
                    field: request.form.getlist(f"part_{field}")
                    for field in part_fields
                }
                row_count = max(
                    (len(values) for values in submitted.values()), default=0
                )
                parts = [
                    {
                        field: submitted[field][row_index]
                        if row_index < len(submitted[field]) else ""
                        for field in part_fields
                    }
                    for row_index in range(row_count)
                ]
                flash(str(exc), "error")
                return render_template(
                    "repair_form.html", record=values, parts=parts,
                    states=WORKFLOW_STATES, salesmen=SALESMEN,
                    selected_salesmen=selected_salesmen,
                )
            if values["status"] not in ("Active", "Completed"):
                values["status"] = "Active"
            if values["repair_status"] not in WORKFLOW_STATES:
                values["repair_status"] = "Diagnosing"
            if values["labor_hours"]:
                try:
                    labor_hours = Decimal(values["labor_hours"])
                    if (
                        not labor_hours.is_finite()
                        or labor_hours < 0
                        or labor_hours > Decimal("9999.99")
                    ):
                        raise InvalidOperation
                    values["labor_hours"] = format(
                        labor_hours.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                        "f",
                    )
                except (InvalidOperation, ValueError) as exc:
                    flash("Estimated labor must be between 0 and 9,999.99 hours.", "error")
                    return render_template(
                        "repair_form.html", record=values, parts=parts,
                        states=WORKFLOW_STATES, salesmen=SALESMEN,
                        selected_salesmen=selected_salesmen,
                    )
            for date_field in ("received_date", "completed_date", "follow_up_date"):
                if values[date_field]:
                    try:
                        if not DATE_PATTERN.fullmatch(values[date_field]):
                            raise ValueError
                        date.fromisoformat(values[date_field])
                    except ValueError:
                        flash("Dates must be valid dates in mm/dd/yyyy format.", "error")
                        return render_template(
                            "repair_form.html", record=values, parts=parts,
                            states=WORKFLOW_STATES, salesmen=SALESMEN,
                            selected_salesmen=selected_salesmen,
                        )
            if any(len(value) > 5000 for value in values.values()):
                flash("Each repair field must be 5,000 characters or fewer.", "error")
                return render_template(
                    "repair_form.html", record=values, parts=parts,
                    states=WORKFLOW_STATES, salesmen=SALESMEN,
                    selected_salesmen=selected_salesmen,
                )
            if not values["customer"] or not values["manufacturer"] or not values["model"]:
                flash("Customer, manufacturer, and model are required.", "error")
                return render_template(
                    "repair_form.html", record=values, parts=parts,
                    states=WORKFLOW_STATES, salesmen=SALESMEN,
                    selected_salesmen=selected_salesmen,
                )
            values["customer"] = values["customer"][:200]
            values["manufacturer"] = values["manufacturer"][:120]
            values["model"] = values["model"][:120]
            with _connect_db() as db:
                if repair_id:
                    set_clause = ", ".join(f"{field}=?" for field in REPAIR_FIELDS)
                    db.execute(
                        f"UPDATE repair_jobs SET {set_clause} WHERE id=?",
                        (*[values[field] for field in REPAIR_FIELDS], repair_id),
                    )
                else:
                    columns = ", ".join(REPAIR_FIELDS)
                    placeholders = ", ".join("?" for _ in REPAIR_FIELDS)
                    cursor = db.execute(
                        f"INSERT INTO repair_jobs ({columns}) VALUES ({placeholders})",
                        [values[field] for field in REPAIR_FIELDS],
                    )
                    repair_id = cursor.lastrowid
                db.execute(
                    "DELETE FROM repair_salesmen WHERE repair_id=?", (repair_id,)
                )
                db.executemany(
                    "INSERT OR IGNORE INTO repair_salesmen (repair_id, salesman) "
                    "VALUES (?, ?)",
                    [(repair_id, name) for name in selected_salesmen],
                )
                customer = values["customer"].strip()
                db.execute(
                    "INSERT OR IGNORE INTO customers (customer_name, customer_key) VALUES (?, ?)",
                    (customer, customer.casefold()),
                )
                machine_exists = db.execute(
                    """
                    SELECT 1 FROM machines
                    WHERE lower(trim(machine_type))=lower(?)
                      AND lower(trim(manufacturer))=lower(?)
                      AND lower(trim(model))=lower(?)
                      AND trim(serial_number)=''
                    LIMIT 1
                    """,
                    (values["machine_type"], values["manufacturer"], values["model"]),
                ).fetchone()
                if not machine_exists and values["machine_type"]:
                    db.execute(
                        "INSERT INTO machines (nickname, machine_type, manufacturer, model) "
                        "VALUES ('', ?, ?, ?)",
                        (values["machine_type"], values["manufacturer"], values["model"]),
                    )
                old_parts = db.execute("SELECT part_number, quantity FROM repair_job_parts WHERE repair_job_id=?", (repair_id,)).fetchall()
                inventory_warnings = _sync_repair_inventory(db, repair_id, parts, old_parts)
                db.execute(
                    "DELETE FROM repair_job_parts WHERE repair_job_id=?",
                    (repair_id,),
                )
                db.executemany(
                    """
                    INSERT INTO repair_job_parts
                        (repair_job_id, part_number, part_name, quantity, our_cost, list_price)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            repair_id, part["part_number"], part["part_name"],
                            part["quantity"], part["our_cost"], part["list_price"],
                        )
                        for part in parts
                    ],
                )
            flash("Repair saved.", "success")
            for warning in inventory_warnings:
                flash(warning, "error")
            return redirect(url_for("repairs"))
        return render_template(
            "repair_form.html", record=record, parts=parts,
            states=WORKFLOW_STATES, salesmen=SALESMEN,
            selected_salesmen=selected_salesmen,
        )

    @app.post("/repairs/<int:repair_id>/delete")
    @require_admin
    def delete_repair(repair_id):
        with _connect_db() as db:
            attachments = db.execute(
                """
                SELECT stored_path FROM web_attachments
                WHERE attachment_type='repair' AND parent_id=?
                """,
                (repair_id,),
            ).fetchall()
            db.execute("DELETE FROM repair_job_parts WHERE repair_job_id=?", (repair_id,))
            db.execute(
                "DELETE FROM web_attachments WHERE attachment_type='repair' AND parent_id=?",
                (repair_id,),
            )
            result = db.execute("DELETE FROM repair_jobs WHERE id=?", (repair_id,))
            if not result.rowcount:
                abort(404)
        cleanup_failed = False
        for attachment in attachments:
            path = _resolve_attachment_path(g.database_path, attachment["stored_path"])
            if path and path.is_file():
                try:
                    path.unlink()
                except OSError:
                    cleanup_failed = True
                    logger.exception("Could not remove repair attachment %s", path)
        if cleanup_failed:
            flash(
                "Repair record deleted, but one or more attachment files could not be removed. "
                "Contact the server administrator.",
                "error",
            )
        else:
            flash("Repair record and attached files deleted.", "success")
        return redirect(url_for("repairs"))

    @app.post("/repairs/<int:repair_id>/attachments")
    @require_login
    def upload_repair_attachments(repair_id):
        with _connect_db() as db:
            if not db.execute(
                "SELECT 1 FROM repair_jobs WHERE id=?", (repair_id,)
            ).fetchone():
                abort(404)
        uploads = request.files.getlist("attachments")
        caption = request.form.get("caption", "").strip()
        saved = []
        try:
            saved = _save_attachments(
                g.database_path, uploads, "repair", repair_id, g.user["id"], caption
            )
            if not saved:
                raise ValueError("Choose at least one photo or PDF to attach.")
            with _connect_db() as db:
                _insert_attachments(db, saved)
        except (ValueError, OSError, sqlite3.Error) as exc:
            _remove_attachment_files(saved)
            flash(f"Could not attach files: {exc}", "error")
            return redirect(url_for("repair_detail", repair_id=repair_id))
        flash(f"Attached {len(saved)} file(s) to the repair.", "success")
        return redirect(url_for("repair_detail", repair_id=repair_id))

    @app.post("/machines/<int:machine_id>/attachments")
    @require_login
    def upload_machine_attachments(machine_id):
        with _connect_db() as db:
            if not db.execute(
                "SELECT 1 FROM machines WHERE id=?", (machine_id,)
            ).fetchone():
                abort(404)
        uploads = request.files.getlist("attachments")
        caption = request.form.get("caption", "").strip()
        saved = []
        try:
            saved = _save_attachments(
                g.database_path, uploads, "machine", machine_id, g.user["id"], caption
            )
            if not saved:
                raise ValueError("Choose at least one photo or PDF to add.")
            with _connect_db() as db:
                _insert_attachments(db, saved)
        except (ValueError, OSError, sqlite3.Error) as exc:
            _remove_attachment_files(saved)
            flash(f"Could not add files to the machine library: {exc}", "error")
            return redirect(url_for("machine_manuals", machine_id=machine_id))
        flash(f"Added {len(saved)} file(s) to the machine library.", "success")
        return redirect(url_for("machine_manuals", machine_id=machine_id))

    @app.get("/machines")
    @require_login
    def machines():
        query = request.args.get("q", "").strip()[:120]
        pattern = f"%{query}%"
        with _connect_db() as db:
            records = db.execute(
                """
                SELECT id, nickname, machine_type, manufacturer, model, serial_number,
                       (SELECT COUNT(*) FROM machine_manuals mm
                        WHERE mm.machine_id=machines.id)
                       + (SELECT COUNT(*) FROM web_attachments attachment
                          WHERE attachment.attachment_type='machine'
                            AND attachment.parent_id=machines.id) AS file_count
                FROM machines
                WHERE ?='' OR nickname LIKE ? OR machine_type LIKE ?
                   OR manufacturer LIKE ? OR model LIKE ? OR serial_number LIKE ?
                ORDER BY manufacturer, model, id DESC LIMIT 500
                """,
                (query, pattern, pattern, pattern, pattern, pattern),
            ).fetchall()
        return render_template("machines.html", records=records, query=query)

    @app.route("/machines/<int:machine_id>/manuals", methods=["GET", "POST"])
    @require_login
    def machine_manuals(machine_id):
        with _connect_db() as db:
            machine = db.execute(
                "SELECT * FROM machines WHERE id=?", (machine_id,)
            ).fetchone()
            if not machine:
                abort(404)
            if request.method == "GET":
                manuals = db.execute(
                    """
                    SELECT id, title, document_type, original_filename, stored_path, added_at
                    FROM machine_manuals WHERE machine_id=?
                    ORDER BY document_type, title COLLATE NOCASE, id
                    """,
                    (machine_id,),
                ).fetchall()
                attachments = db.execute(
                    """
                    SELECT id, original_filename, mime_type, size_bytes, caption,
                           uploaded_by, created_at
                    FROM web_attachments
                    WHERE attachment_type='machine' AND parent_id=?
                    ORDER BY id DESC
                    """,
                    (machine_id,),
                ).fetchall()
                return render_template(
                    "manuals.html", machine=machine, manuals=manuals,
                    document_types=MANUAL_TYPES, attachments=attachments,
                )

        upload = request.files.get("manual")
        if not upload or not upload.filename:
            flash("Choose a PDF file to attach.", "error")
            return redirect(url_for("machine_manuals", machine_id=machine_id))
        filename = secure_filename(upload.filename)
        if not filename or Path(filename).suffix.casefold() != ".pdf":
            flash("Choose a PDF file.", "error")
            return redirect(url_for("machine_manuals", machine_id=machine_id))
        if len(filename) > 255:
            flash("The PDF filename must be 255 characters or fewer.", "error")
            return redirect(url_for("machine_manuals", machine_id=machine_id))
        title = request.form.get("title", "").strip() or Path(filename).stem
        document_type = request.form.get("document_type", "")
        if len(title) > 240:
            flash("Manual title must be 240 characters or fewer.", "error")
            return redirect(url_for("machine_manuals", machine_id=machine_id))
        if document_type not in MANUAL_TYPES:
            flash("Choose a valid document type.", "error")
            return redirect(url_for("machine_manuals", machine_id=machine_id))
        signature = upload.stream.read(5)
        upload.stream.seek(0)
        if signature != b"%PDF-":
            flash("That file does not appear to be a PDF.", "error")
            return redirect(url_for("machine_manuals", machine_id=machine_id))

        manuals_root = Path(g.database_path).resolve().parent / "manuals"
        manuals_root.mkdir(parents=True, exist_ok=True)
        stored_name = f"{uuid.uuid4().hex}.pdf"
        destination = manuals_root / stored_name
        try:
            upload.save(destination)
            if destination.stat().st_size > 50 * 1024 * 1024:
                try:
                    destination.unlink()
                except OSError:
                    logger.exception("Could not remove oversized uploaded manual %s", destination)
                    flash(
                        "PDF exceeds the 50 MB limit, and its partial copy could not be removed. "
                        "Contact the server administrator.",
                        "error",
                    )
                    return redirect(url_for("machine_manuals", machine_id=machine_id))
                flash("PDF files must be 50 MB or smaller.", "error")
                return redirect(url_for("machine_manuals", machine_id=machine_id))
            with _connect_db() as db:
                db.execute(
                    """
                    INSERT INTO machine_manuals
                        (machine_id, title, document_type, original_filename, stored_path)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        machine_id, title, document_type, filename,
                        str(Path("manuals") / stored_name),
                    ),
                )
        except (OSError, sqlite3.Error) as exc:
            cleanup_failed = False
            if destination.exists():
                try:
                    destination.unlink()
                except OSError:
                    cleanup_failed = True
                    logger.exception("Could not remove failed uploaded manual %s", destination)
            message = f"Could not attach the PDF: {exc}"
            if cleanup_failed:
                message += " The partial copy could not be removed; contact the server administrator."
            flash(message, "error")
            return redirect(url_for("machine_manuals", machine_id=machine_id))
        flash("PDF manual attached.", "success")
        return redirect(url_for("machine_manuals", machine_id=machine_id))

    @app.get("/manuals/<int:manual_id>/view")
    @require_login
    def view_manual(manual_id):
        manual, _, _ = _manual_file(manual_id)
        return render_template("manual_viewer.html", manual=manual)

    @app.get("/manuals/<int:manual_id>/content")
    @require_login
    def manual_pdf_content(manual_id):
        _, path, download_name = _manual_file(manual_id)
        return send_file(
            path,
            mimetype="application/pdf",
            as_attachment=False,
            download_name=download_name,
            conditional=True,
        )

    @app.get("/manuals/<int:manual_id>/download")
    @require_login
    def download_manual(manual_id):
        _, path, download_name = _manual_file(manual_id)
        return send_file(
            path,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=download_name,
            conditional=True,
        )

    @app.post("/manuals/<int:manual_id>/edit")
    @require_login
    def edit_manual(manual_id):
        title = request.form.get("title", "").strip()
        document_type = request.form.get("document_type", "")
        if not title or len(title) > 240:
            flash("Manual title is required and must be 240 characters or fewer.", "error")
        elif document_type not in MANUAL_TYPES:
            flash("Choose a valid document type.", "error")
        else:
            with _connect_db() as db:
                manual = db.execute(
                    "SELECT machine_id FROM machine_manuals WHERE id=?",
                    (manual_id,),
                ).fetchone()
                if not manual:
                    abort(404)
                db.execute(
                    "UPDATE machine_manuals SET title=?, document_type=? WHERE id=?",
                    (title, document_type, manual_id),
                )
            flash("Manual details updated.", "success")
        with _connect_db() as db:
            manual = db.execute(
                "SELECT machine_id FROM machine_manuals WHERE id=?",
                (manual_id,),
            ).fetchone()
        if not manual:
            abort(404)
        return redirect(url_for("machine_manuals", machine_id=manual["machine_id"]))

    @app.post("/manuals/<int:manual_id>/delete")
    @require_login
    def delete_manual(manual_id):
        with _connect_db() as db:
            manual = db.execute(
                "SELECT machine_id, stored_path FROM machine_manuals WHERE id=?",
                (manual_id,),
            ).fetchone()
            if not manual:
                abort(404)
            db.execute("DELETE FROM machine_manuals WHERE id=?", (manual_id,))
        path = _resolve_manual_path(g.database_path, manual["stored_path"])
        if path and path.is_file():
            try:
                path.unlink()
            except OSError as exc:
                flash(f"Manual record removed, but the PDF copy could not be deleted: {exc}", "error")
                return redirect(url_for("machine_manuals", machine_id=manual["machine_id"]))
        flash("Manual and its BenchSlip PDF copy removed.", "success")
        return redirect(url_for("machine_manuals", machine_id=manual["machine_id"]))

    @app.get("/customers")
    @require_login
    def customers():
        query = request.args.get("q", "").strip()[:120]
        with _connect_db() as db:
            customer_rows = db.execute(
                """
                SELECT id, customer_name, labor_rate FROM customers
                ORDER BY customer_name COLLATE NOCASE, id
                """
            ).fetchall()
            repair_rows = db.execute(
                "SELECT customer, received_date FROM repair_jobs WHERE trim(customer) <> ''"
            ).fetchall()
            standard_rate = _standard_labor_rate(db)
        summaries = {}
        for repair in repair_rows:
            key = repair["customer"].strip().casefold()
            count, latest = summaries.get(key, (0, ""))
            summaries[key] = (
                count + 1,
                max(latest, repair["received_date"] or ""),
            )
        query_key = query.casefold()
        records = []
        for customer in customer_rows:
            if query_key and query_key not in customer["customer_name"].casefold():
                continue
            count, latest = summaries.get(
                customer["customer_name"].strip().casefold(), (0, "")
            )
            own_rate, _ = _parse_labor_rate(customer["labor_rate"])
            records.append({
                "id": customer["id"],
                "customer_name": customer["customer_name"],
                "repair_count": count,
                "latest_intake": latest,
                "labor_rate": Decimal(own_rate) if own_rate else None,
            })
        return render_template(
            "customers.html", records=records, query=query, standard_rate=standard_rate
        )

    @app.post("/customers/labor-rate")
    @require_admin
    def standard_labor_rate_save():
        value, error = _parse_labor_rate(request.form.get("labor_rate", ""))
        if error or not value:
            flash(error or "Enter the standard labor rate, like 75.", "error")
        else:
            with _connect_db() as db:
                db.execute(
                    """
                    INSERT INTO app_settings (setting_key, setting_value)
                    VALUES ('standard_labor_rate', ?)
                    ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value
                    """,
                    (value,),
                )
            flash(f"Standard labor rate saved: ${Decimal(value):,.2f}/hr.", "success")
        return redirect(url_for("customers"))

    @app.get("/customers/<int:customer_id>")
    @require_login
    def customer_detail(customer_id):
        with _connect_db() as db:
            customer = db.execute(
                "SELECT id, customer_name, created_at FROM customers WHERE id=?",
                (customer_id,),
            ).fetchone()
            if not customer:
                abort(404)
            repairs = db.execute(
                """
                SELECT id, customer, received_date, slip_number, status, manufacturer, model,
                       serial_number, repair_status
                FROM repair_jobs WHERE trim(customer) <> ''
                """,
            ).fetchall()
            labor_rate, custom_rate = _customer_labor_rate(db, customer["customer_name"])
        customer_key = customer["customer_name"].strip().casefold()
        history = [
            repair for repair in repairs
            if repair["customer"].strip().casefold() == customer_key
        ]
        history.sort(key=lambda repair: (
            (repair["manufacturer"] or "").strip().casefold(),
            (repair["model"] or "").strip().casefold(),
            not bool((repair["received_date"] or "").strip()),
            (repair["received_date"] or "").strip(),
            (repair["serial_number"] or "").strip().casefold(),
            repair["id"],
        ))
        return render_template(
            "customer_detail.html", customer=customer, records=history,
            labor_rate=labor_rate, custom_rate=custom_rate,
        )

    @app.route("/customers/<int:customer_id>/edit", methods=["GET", "POST"])
    @require_admin
    def customer_edit(customer_id):
        with _connect_db() as db:
            customer = db.execute(
                "SELECT id, customer_name, labor_rate FROM customers WHERE id=?",
                (customer_id,),
            ).fetchone()
            if not customer:
                abort(404)
            standard_rate = _standard_labor_rate(db)
            other_customers = db.execute(
                """
                SELECT id, customer_name FROM customers
                WHERE id<>? ORDER BY customer_name COLLATE NOCASE, id
                """,
                (customer_id,),
            ).fetchall()

            if request.method == "POST":
                action = request.form.get("action", "")
                if action == "rename":
                    customer_name = request.form.get("customer_name", "").strip()
                    if not customer_name or len(customer_name) > 200:
                        flash("Customer name is required and must be 200 characters or fewer.", "error")
                    else:
                        duplicate = next(
                            (
                                other for other in other_customers
                                if other["customer_name"].strip().casefold()
                                == customer_name.casefold()
                            ),
                            None,
                        )
                        if duplicate:
                            flash(
                                "That customer already exists. Use Merge customers to combine their repair histories.",
                                "error",
                            )
                        else:
                            repair_ids = [
                                row["id"]
                                for row in db.execute(
                                    "SELECT id, customer FROM repair_jobs WHERE trim(customer)<>''"
                                ).fetchall()
                                if row["customer"].strip().casefold()
                                == customer["customer_name"].strip().casefold()
                            ]
                            db.execute(
                                "UPDATE customers SET customer_name=?, customer_key=? WHERE id=?",
                                (customer_name, customer_name.casefold(), customer_id),
                            )
                            db.executemany(
                                "UPDATE repair_jobs SET customer=? WHERE id=?",
                                [(customer_name, repair_id) for repair_id in repair_ids],
                            )
                            flash("Customer name updated; repair history was preserved.", "success")
                            return redirect(url_for("customer_detail", customer_id=customer_id))
                elif action == "labor_rate":
                    value, error = _parse_labor_rate(request.form.get("labor_rate", ""))
                    if error:
                        flash(error, "error")
                    else:
                        db.execute(
                            "UPDATE customers SET labor_rate=? WHERE id=?", (value, customer_id)
                        )
                        if value:
                            flash(f"Labor rate saved: ${Decimal(value):,.2f}/hr for this customer.", "success")
                        else:
                            flash(
                                f"This customer now uses the standard labor rate (${standard_rate:,.2f}/hr).",
                                "success",
                            )
                        return redirect(url_for("customer_detail", customer_id=customer_id))
                elif action == "merge":
                    target_id = request.form.get("target_customer_id", type=int)
                    target = next(
                        (item for item in other_customers if item["id"] == target_id),
                        None,
                    )
                    if not target:
                        flash("Choose a valid customer to receive this repair history.", "error")
                    else:
                        source_key = customer["customer_name"].strip().casefold()
                        repair_ids = [
                            row["id"]
                            for row in db.execute(
                                "SELECT id, customer FROM repair_jobs WHERE trim(customer)<>''"
                            ).fetchall()
                            if row["customer"].strip().casefold() == source_key
                        ]
                        db.executemany(
                            "UPDATE repair_jobs SET customer=? WHERE id=?",
                            [(target["customer_name"], repair_id) for repair_id in repair_ids],
                        )
                        db.execute("DELETE FROM customers WHERE id=?", (customer_id,))
                        flash(
                            f"Customer merged into {target['customer_name']}; "
                            f"{len(repair_ids)} repair record(s) were preserved.",
                            "success",
                        )
                        return redirect(url_for("customer_detail", customer_id=target["id"]))
                else:
                    abort(400, description="Unknown customer action.")

        return render_template(
            "customer_edit.html",
            customer=customer,
            other_customers=other_customers,
            standard_rate=standard_rate,
        )

    @app.route("/machines/new", methods=["GET", "POST"])
    @app.route("/machines/<int:machine_id>/edit", methods=["GET", "POST"])
    @require_login
    def machine_form(machine_id=None):
        with _connect_db() as db:
            record = db.execute(
                "SELECT * FROM machines WHERE id=?", (machine_id,)
            ).fetchone() if machine_id else None
            if machine_id and not record:
                abort(404)
        if request.method == "POST":
            values = {
                field: request.form.get(field, "").strip()[:1000]
                for field in MACHINE_FIELDS
            }
            if not values["machine_type"] or not values["manufacturer"]:
                flash("Machine type and manufacturer are required.", "error")
                return render_template("machine_form.html", record=values)
            with _connect_db() as db:
                if machine_id:
                    set_clause = ", ".join(f"{field}=?" for field in MACHINE_FIELDS)
                    db.execute(
                        f"UPDATE machines SET {set_clause} WHERE id=?",
                        (*[values[field] for field in MACHINE_FIELDS], machine_id),
                    )
                else:
                    columns = ", ".join(MACHINE_FIELDS)
                    placeholders = ", ".join("?" for _ in MACHINE_FIELDS)
                    db.execute(
                        f"INSERT INTO machines ({columns}) VALUES ({placeholders})",
                        [values[field] for field in MACHINE_FIELDS],
                    )
            flash("Machine saved.", "success")
            return redirect(url_for("machines"))
        return render_template("machine_form.html", record=record)

    @app.post("/machines/<int:machine_id>/delete")
    @require_admin
    def delete_machine(machine_id):
        with _connect_db() as db:
            exists = db.execute(
                "SELECT 1 FROM machines WHERE id=?", (machine_id,)
            ).fetchone()
            if not exists:
                abort(404)
            manuals_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='machine_manuals'"
            ).fetchone()
            if manuals_table and db.execute(
                "SELECT 1 FROM machine_manuals WHERE machine_id=? LIMIT 1",
                (machine_id,),
            ).fetchone():
                flash(
                    "This machine has attached manuals. Remove those links before deleting it.",
                    "error",
                )
                return redirect(url_for("machines"))
            if db.execute(
                """
                SELECT 1 FROM web_attachments
                WHERE attachment_type='machine' AND parent_id=? LIMIT 1
                """,
                (machine_id,),
            ).fetchone():
                flash(
                    "This machine has attached files. Remove those files before deleting it.",
                    "error",
                )
                return redirect(url_for("machines"))
            result = db.execute("DELETE FROM machines WHERE id=?", (machine_id,))
        flash("Machine reference deleted.", "success")
        return redirect(url_for("machines"))

    @app.route("/account", methods=["GET", "POST"])
    @require_login
    def account():
        if request.method == "POST":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")
            with _connect_db() as db:
                credentials = db.execute(
                    "SELECT password_hash, password_salt FROM web_users WHERE id=?",
                    (g.user["id"],),
                ).fetchone()
                candidate, _ = _hash_password(
                    current_password, credentials["password_salt"]
                )
                if not hmac.compare_digest(candidate, credentials["password_hash"]):
                    flash("Current password is incorrect.", "error")
                elif not _password_is_valid(new_password):
                    flash(
                        "Use a new password of 14–1024 characters containing letters and numbers.",
                        "error",
                    )
                elif not hmac.compare_digest(new_password, confirm_password):
                    flash("The new passwords do not match.", "error")
                else:
                    hashed, salt = _hash_password(new_password)
                    db.execute(
                        "UPDATE web_users SET password_hash=?, password_salt=?, "
                        "session_version=session_version+1 WHERE id=?",
                        (hashed, salt, g.user["id"]),
                    )
                    session.clear()
                    flash("Password changed. Sign in with your new password.", "success")
                    return redirect(url_for("login"))
        return render_template("account.html")

    @app.get("/directory")
    @require_login
    def directory():
        with _connect_db() as db:
            records = db.execute(
                """
                SELECT id, username, role
                FROM web_users
                WHERE active=1 AND removed_at=''
                ORDER BY username COLLATE NOCASE
                """
            ).fetchall()
        return render_template("directory.html", records=records)

    @app.get("/messages")
    @require_login
    def messages():
        with _connect_db() as db:
            conversations = db.execute(
                """
                WITH visible_messages AS (
                    SELECT message.*
                    FROM web_messages AS message
                    WHERE NOT EXISTS (
                        SELECT 1 FROM web_message_hidden AS hidden
                        WHERE hidden.message_id=message.id AND hidden.user_id=?
                    )
                )
                SELECT conversation.id, conversation.kind, conversation.title,
                       CASE conversation.kind
                           WHEN 'group' THEN conversation.title
                           ELSE COALESCE((
                               SELECT other.username
                               FROM web_conversation_members AS participant
                               JOIN web_users AS other ON other.id=participant.user_id
                               WHERE participant.conversation_id=conversation.id
                                 AND participant.user_id != ?
                                 AND other.removed_at=''
                               ORDER BY other.username COLLATE NOCASE
                               LIMIT 1
                           ), NULLIF(conversation.title, ''), 'Former user')
                       END AS display_name,
                       (SELECT message.body FROM visible_messages AS message
                        WHERE message.conversation_id=conversation.id
                        ORDER BY message.id DESC LIMIT 1) AS last_message,
                       (SELECT message.created_at FROM visible_messages AS message
                        WHERE message.conversation_id=conversation.id
                        ORDER BY message.id DESC LIMIT 1) AS last_message_at,
                       (SELECT COUNT(*) FROM visible_messages AS message
                        WHERE message.conversation_id=conversation.id
                          AND message.id > membership.last_read_message_id
                          AND message.sender_id != ?) AS unread_count
                FROM web_conversations AS conversation
                JOIN web_conversation_members AS membership
                  ON membership.conversation_id=conversation.id
                WHERE membership.user_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_conversation_hidden AS hidden_conversation
                      WHERE hidden_conversation.conversation_id=conversation.id
                        AND hidden_conversation.user_id=membership.user_id
                  )
                ORDER BY COALESCE((
                    SELECT MAX(message.id) FROM visible_messages AS message
                    WHERE message.conversation_id=conversation.id
                ), conversation.id) DESC
                """,
                (g.user["id"], g.user["id"], g.user["id"], g.user["id"]),
            ).fetchall()
        return render_template("messages.html", conversations=conversations)

    @app.post("/messages/direct/<int:user_id>")
    @require_login
    def start_direct_message(user_id):
        if user_id == g.user["id"]:
            abort(400, description="You cannot start a conversation with yourself.")
        with _connect_db() as db:
            # Serialize the lookup and insert so concurrent requests cannot create
            # duplicate direct conversations for the same pair of accounts.
            db.execute("BEGIN IMMEDIATE")
            recipient = db.execute(
                "SELECT id FROM web_users WHERE id=? AND active=1 AND removed_at=''",
                (user_id,),
            ).fetchone()
            if not recipient:
                abort(404)
            conversation = db.execute(
                """
                SELECT conversation.id
                FROM web_conversations AS conversation
                JOIN web_conversation_members AS own
                  ON own.conversation_id=conversation.id AND own.user_id=?
                JOIN web_conversation_members AS other
                  ON other.conversation_id=conversation.id AND other.user_id=?
                WHERE conversation.kind='direct'
                  AND (SELECT COUNT(*) FROM web_conversation_members AS member
                       WHERE member.conversation_id=conversation.id)=2
                ORDER BY conversation.id DESC
                LIMIT 1
                """,
                (g.user["id"], user_id),
            ).fetchone()
            if conversation:
                conversation_id = conversation["id"]
                db.execute(
                    "DELETE FROM web_conversation_hidden WHERE conversation_id=? AND user_id=?",
                    (conversation_id, g.user["id"]),
                )
            else:
                cursor = db.execute(
                    "INSERT INTO web_conversations (kind, created_by) VALUES ('direct', ?)",
                    (g.user["id"],),
                )
                conversation_id = cursor.lastrowid
                db.executemany(
                    """
                    INSERT INTO web_conversation_members (conversation_id, user_id)
                    VALUES (?, ?)
                    """,
                    ((conversation_id, g.user["id"]), (conversation_id, user_id)),
                )
        return redirect(url_for("conversation", conversation_id=conversation_id))

    @app.post("/messages/groups")
    @require_admin
    def create_group_conversation():
        title = request.form.get("title", "").strip()
        if not title or len(title) > 80:
            flash("Group name is required and must be 80 characters or fewer.", "error")
            return redirect(url_for("directory"))

        raw_ids = request.form.getlist("participant_ids")
        try:
            participant_ids = {int(value) for value in raw_ids}
        except ValueError:
            flash("Choose valid active accounts for the group.", "error")
            return redirect(url_for("directory"))
        if (
            len(raw_ids) > 500
            or any(value < 1 or value > SQLITE_MAX_INTEGER for value in participant_ids)
        ):
            flash("Choose valid active accounts for the group.", "error")
            return redirect(url_for("directory"))
        participant_ids.discard(g.user["id"])
        if not participant_ids:
            flash("Choose at least one other account for the group.", "error")
            return redirect(url_for("directory"))

        placeholders = ",".join("?" for _ in participant_ids)
        with _connect_db() as db:
            active_ids = {
                row["id"] for row in db.execute(
                    f"SELECT id FROM web_users "
                    f"WHERE active=1 AND removed_at='' AND id IN ({placeholders})",
                    tuple(participant_ids),
                ).fetchall()
            }
            if active_ids != participant_ids:
                flash("One or more selected accounts are unavailable.", "error")
                return redirect(url_for("directory"))
            cursor = db.execute(
                """
                INSERT INTO web_conversations (kind, title, created_by)
                VALUES ('group', ?, ?)
                """,
                (title, g.user["id"]),
            )
            conversation_id = cursor.lastrowid
            db.executemany(
                """
                INSERT INTO web_conversation_members (conversation_id, user_id)
                VALUES (?, ?)
                """,
                (
                    (conversation_id, participant_id)
                    for participant_id in sorted(participant_ids | {g.user["id"]})
                ),
            )
        return redirect(url_for("conversation", conversation_id=conversation_id))

    @app.post("/messages/<int:conversation_id>/confirm-read")
    @require_login
    def confirm_conversation_read(conversation_id):
        with _connect_db() as db:
            membership = db.execute(
                """
                SELECT 1 FROM web_conversation_members
                WHERE conversation_id=? AND user_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_conversation_hidden AS hidden_conversation
                      WHERE hidden_conversation.conversation_id=?
                        AND hidden_conversation.user_id=?
                  )
                """,
                (conversation_id, g.user["id"], conversation_id, g.user["id"]),
            ).fetchone()
            if not membership:
                abort(404)
            confirmed = db.execute(
                """
                INSERT OR IGNORE INTO web_message_read_receipts
                    (message_id, user_id)
                SELECT message.id, ?
                FROM web_messages AS message
                WHERE message.conversation_id=? AND message.sender_id != ?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_message_hidden AS hidden
                      WHERE hidden.message_id=message.id AND hidden.user_id=?
                  )
                """,
                (g.user["id"], conversation_id, g.user["id"], g.user["id"]),
            )
            confirmed_count = confirmed.rowcount
        if confirmed_count:
            flash("Read confirmation sent to the message sender.", "success")
        else:
            flash("There are no new messages to confirm.", "success")
        return redirect(url_for("conversation", conversation_id=conversation_id))

    @app.post("/messages/<int:conversation_id>/delete")
    @require_login
    def hide_conversation(conversation_id):
        with _connect_db() as db:
            membership = db.execute(
                """
                SELECT 1 FROM web_conversation_members
                WHERE conversation_id=? AND user_id=?
                """,
                (conversation_id, g.user["id"]),
            ).fetchone()
            if not membership:
                abort(404)
            db.execute(
                "INSERT OR IGNORE INTO web_conversation_hidden "
                "(conversation_id, user_id) VALUES (?, ?)",
                (conversation_id, g.user["id"]),
            )
            db.execute(
                """
                INSERT OR IGNORE INTO web_message_hidden (message_id, user_id)
                SELECT id, ? FROM web_messages WHERE conversation_id=?
                """,
                (g.user["id"], conversation_id),
            )
        flash(
            "Conversation deleted from your inbox. Other participants still have their copy.",
            "success",
        )
        return redirect(url_for("messages"))

    @app.post("/messages/<int:conversation_id>/<int:message_id>/delete")
    @require_login
    def hide_message(conversation_id, message_id):
        with _connect_db() as db:
            message = db.execute(
                """
                SELECT message.id
                FROM web_messages AS message
                JOIN web_conversation_members AS member
                  ON member.conversation_id=message.conversation_id
                WHERE message.id=? AND message.conversation_id=?
                  AND member.user_id=?
                """,
                (message_id, conversation_id, g.user["id"]),
            ).fetchone()
            if not message:
                abort(404)
            db.execute(
                "INSERT OR IGNORE INTO web_message_hidden (message_id, user_id) VALUES (?, ?)",
                (message_id, g.user["id"]),
            )
        flash(
            "Message deleted from your inbox. Other participants still have their copy.",
            "success",
        )
        return redirect(url_for("conversation", conversation_id=conversation_id))

    @app.route("/messages/<int:conversation_id>", methods=["GET", "POST"])
    @require_login
    def conversation(conversation_id):
        with _connect_db() as db:
            membership = db.execute(
                """
                SELECT conversation.id, conversation.kind, conversation.title
                FROM web_conversations AS conversation
                JOIN web_conversation_members AS membership
                  ON membership.conversation_id=conversation.id
                WHERE conversation.id=? AND membership.user_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_conversation_hidden AS hidden_conversation
                      WHERE hidden_conversation.conversation_id=conversation.id
                        AND hidden_conversation.user_id=membership.user_id
                  )
                """,
                (conversation_id, g.user["id"]),
            ).fetchone()
            if not membership:
                abort(404)
            if request.method == "POST":
                if membership["kind"] == "direct" and not db.execute(
                    """
                    SELECT 1
                    FROM web_conversation_members AS member
                    WHERE member.conversation_id=? AND member.user_id != ?
                    """,
                    (conversation_id, g.user["id"]),
                ).fetchone():
                    flash("This conversation is closed because the other account was removed.", "error")
                    return redirect(url_for("conversation", conversation_id=conversation_id))
                body = request.form.get("body", "").strip()
                uploads = [
                    upload for upload in request.files.getlist("attachments")
                    if upload and upload.filename
                ]
                if len(body) > 5000:
                    flash("Messages must be 5,000 characters or fewer.", "error")
                elif not body and not uploads:
                    flash("Write a message or attach a file.", "error")
                else:
                    saved = []
                    try:
                        cursor = db.execute(
                            """
                            INSERT INTO web_messages (conversation_id, sender_id, body)
                            VALUES (?, ?, ?)
                            """,
                            (conversation_id, g.user["id"], body),
                        )
                        saved = _save_attachments(
                            g.database_path, uploads, "message",
                            cursor.lastrowid, g.user["id"],
                        )
                        _insert_attachments(db, saved)
                        db.execute(
                            """
                            UPDATE web_conversation_members
                            SET last_read_message_id=?
                            WHERE conversation_id=? AND user_id=?
                            """,
                            (cursor.lastrowid, conversation_id, g.user["id"]),
                        )
                        db.execute(
                            "DELETE FROM web_conversation_hidden "
                            "WHERE conversation_id=? AND user_id != ?",
                            (conversation_id, g.user["id"]),
                        )
                    except (ValueError, OSError, sqlite3.Error) as exc:
                        db.rollback()
                        _remove_attachment_files(saved)
                        flash(f"Could not send message: {exc}", "error")
                    else:
                        return redirect(
                            url_for("conversation", conversation_id=conversation_id)
                        )
            participants = db.execute(
                """
                SELECT user.id, user.username, user.role
                FROM web_conversation_members AS membership
                JOIN web_users AS user ON user.id=membership.user_id
                WHERE membership.conversation_id=?
                ORDER BY user.username COLLATE NOCASE
                """,
                (conversation_id,),
            ).fetchall()
            last_message_id = db.execute(
                "SELECT COALESCE(MAX(id), 0) FROM web_messages WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
            db.execute(
                """
                UPDATE web_conversation_members SET last_read_message_id=?
                WHERE conversation_id=? AND user_id=?
                """,
                (last_message_id, conversation_id, g.user["id"]),
            )
            message_rows = db.execute(
                """
                SELECT message.id, message.sender_id, message.body,
                       message.created_at,
                       CASE WHEN sender.removed_at='' THEN sender.username
                            ELSE 'Former user' END AS sender_name
                FROM web_messages AS message
                JOIN web_users AS sender ON sender.id=message.sender_id
                WHERE message.conversation_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_message_hidden AS hidden
                      WHERE hidden.message_id=message.id AND hidden.user_id=?
                  )
                ORDER BY message.id
                """,
                (conversation_id, g.user["id"]),
            ).fetchall()
            message_attachments = db.execute(
                """
                SELECT attachment.id, attachment.parent_id AS message_id,
                       attachment.original_filename, attachment.mime_type,
                       attachment.size_bytes, attachment.uploaded_by,
                       attachment.caption
                FROM web_attachments AS attachment
                JOIN web_messages AS message ON message.id=attachment.parent_id
                WHERE attachment.attachment_type='message'
                  AND message.conversation_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_message_hidden AS hidden
                      WHERE hidden.message_id=message.id AND hidden.user_id=?
                  )
                ORDER BY attachment.id
                """,
                (conversation_id, g.user["id"]),
            ).fetchall()
            read_receipts = db.execute(
                """
                SELECT receipt.message_id,
                       CASE WHEN user.removed_at='' THEN user.username
                            ELSE 'Former user' END AS username,
                       receipt.confirmed_at
                FROM web_message_read_receipts AS receipt
                JOIN web_messages AS message ON message.id=receipt.message_id
                JOIN web_users AS user ON user.id=receipt.user_id
                WHERE message.conversation_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_message_hidden AS hidden
                      WHERE hidden.message_id=message.id AND hidden.user_id=?
                  )
                ORDER BY receipt.message_id, user.username COLLATE NOCASE
                """,
                (conversation_id, g.user["id"]),
            ).fetchall()
            pending_confirmations = db.execute(
                """
                SELECT COUNT(*)
                FROM web_messages AS message
                WHERE message.conversation_id=? AND message.sender_id != ?
                  AND NOT EXISTS (
                      SELECT 1 FROM web_message_hidden AS hidden
                      WHERE hidden.message_id=message.id AND hidden.user_id=?
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM web_message_read_receipts AS receipt
                      WHERE receipt.message_id=message.id AND receipt.user_id=?
                  )
                """,
                (conversation_id, g.user["id"], g.user["id"], g.user["id"]),
            ).fetchone()[0]
        receipts_by_message = {}
        for receipt in read_receipts:
            receipts_by_message.setdefault(receipt["message_id"], []).append(
                receipt["username"]
            )
        attachments_by_message = {}
        for attachment in message_attachments:
            attachments_by_message.setdefault(attachment["message_id"], []).append(
                attachment
            )
        rendered_messages = [
            {
                **dict(message),
                "confirmed_by": receipts_by_message.get(message["id"], []),
                "attachments": attachments_by_message.get(message["id"], []),
            }
            for message in message_rows
        ]
        if membership["kind"] == "group":
            title = membership["title"]
        else:
            title = next(
                (
                    participant["username"]
                    for participant in participants
                    if participant["id"] != g.user["id"]
                ),
                membership["title"] or "Former user",
            )
        can_send = membership["kind"] == "group" or len(participants) > 1
        return render_template(
            "conversation.html",
            conversation=membership,
            title=title,
            participants=participants,
            messages=rendered_messages,
            pending_confirmations=pending_confirmations,
            can_send=can_send,
        )

    @app.get("/attachments/<int:attachment_id>/view")
    @require_login
    def view_attachment(attachment_id):
        return view_attachment_file(attachment_id, inline=True)

    @app.get("/attachments/<int:attachment_id>/download")
    @require_login
    def download_attachment(attachment_id):
        response = view_attachment_file(attachment_id, inline=False)
        return response

    def view_attachment_file(attachment_id, inline):
        with _connect_db() as db:
            attachment = db.execute(
                "SELECT * FROM web_attachments WHERE id=?", (attachment_id,)
            ).fetchone()
            if not attachment:
                abort(404)
            if attachment["attachment_type"] == "message":
                allowed = db.execute(
                    """
                    SELECT 1
                    FROM web_messages AS message
                    JOIN web_conversation_members AS member
                      ON member.conversation_id=message.conversation_id
                    WHERE message.id=? AND member.user_id=?
                      AND NOT EXISTS (
                          SELECT 1 FROM web_message_hidden AS hidden
                          WHERE hidden.message_id=message.id AND hidden.user_id=?
                      )
                    """,
                    (attachment["parent_id"], g.user["id"], g.user["id"]),
                ).fetchone()
            else:
                parent_table = (
                    "machines" if attachment["attachment_type"] == "machine"
                    else "repair_jobs"
                )
                allowed = db.execute(
                    f"SELECT 1 FROM {parent_table} WHERE id=?",
                    (attachment["parent_id"],),
                ).fetchone()
                # The parent row existing is enough for the full app, but a
                # salesman reaches a file only through a repair tagged to them.
                # Machine attachments are not theirs to see at all.
                salesman = _viewer_salesman()
                if allowed and salesman:
                    allowed = db.execute(
                        "SELECT 1 FROM repair_salesmen "
                        "WHERE repair_id=? AND salesman=?",
                        (attachment["parent_id"], salesman),
                    ).fetchone() if attachment["attachment_type"] == "repair" else None
        if not allowed:
            abort(404)
        path = _resolve_attachment_path(g.database_path, attachment["stored_path"])
        if not path or not path.is_file():
            abort(404, description="The saved attachment could not be found.")
        return send_file(
            path,
            mimetype=attachment["mime_type"],
            as_attachment=not inline,
            download_name=attachment["original_filename"],
            conditional=True,
        )

    @app.post("/attachments/<int:attachment_id>/delete")
    @require_login
    def delete_attachment(attachment_id):
        with _connect_db() as db:
            attachment = db.execute(
                "SELECT * FROM web_attachments WHERE id=?", (attachment_id,)
            ).fetchone()
            if not attachment:
                abort(404)
            if attachment["attachment_type"] == "message":
                membership = db.execute(
                    """
                    SELECT 1 FROM web_messages AS message
                    JOIN web_conversation_members AS member
                      ON member.conversation_id=message.conversation_id
                    WHERE message.id=? AND member.user_id=?
                      AND NOT EXISTS (
                          SELECT 1 FROM web_message_hidden AS hidden
                          WHERE hidden.message_id=message.id AND hidden.user_id=?
                      )
                    """,
                    (attachment["parent_id"], g.user["id"], g.user["id"]),
                ).fetchone()
                if not membership:
                    abort(404)
                if (
                    attachment["uploaded_by"] != g.user["id"]
                    and g.user["role"] != "admin"
                ):
                    abort(403)
            result = db.execute(
                "DELETE FROM web_attachments WHERE id=?", (attachment_id,)
            )
            if not result.rowcount:
                abort(404)
        path = _resolve_attachment_path(g.database_path, attachment["stored_path"])
        if path and path.is_file():
            try:
                path.unlink()
            except OSError as exc:
                flash(
                    f"Attachment record removed, but its file could not be deleted: {exc}",
                    "error",
                )
                return _attachment_parent_redirect(attachment)
        flash("Attachment removed.", "success")
        return _attachment_parent_redirect(attachment)

    def _attachment_parent_redirect(attachment):
        if attachment["attachment_type"] == "machine":
            return redirect(
                url_for("machine_manuals", machine_id=attachment["parent_id"])
            )
        if attachment["attachment_type"] == "repair":
            return redirect(url_for("repair_detail", repair_id=attachment["parent_id"]))
        with _connect_db() as db:
            message = db.execute(
                "SELECT conversation_id FROM web_messages WHERE id=?",
                (attachment["parent_id"],),
            ).fetchone()
        if not message:
            return redirect(url_for("messages"))
        return redirect(
            url_for("conversation", conversation_id=message["conversation_id"])
        )

    @app.get("/users")
    @require_admin
    def users():
        with _connect_db() as db:
            records = db.execute(
                "SELECT id, username, role, active, created_at, app_view, salesman "
                "FROM web_users WHERE removed_at='' ORDER BY username"
            ).fetchall()
        return render_template(
            "users.html", records=records,
            app_views=APP_VIEWS, salesmen=SALESMEN,
        )

    @app.post("/users/new")
    @require_admin
    def create_user():
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        role = request.form.get("role", "")
        app_view = request.form.get("app_view", "repair_center")
        salesman = request.form.get("salesman", "")
        # A salesman account that is not tied to a salesman would see nothing,
        # which looks like a broken app rather than a configuration mistake.
        if app_view != "salesman":
            salesman = ""
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", username):
            flash("Use 3–64 letters, numbers, dots, dashes, or underscores for the username.", "error")
        elif not _password_is_valid(password):
            flash("Use a password of 14–1024 characters containing letters and numbers.", "error")
        elif role not in ("admin", "member"):
            flash("Choose a valid account role.", "error")
        elif app_view not in APP_VIEWS:
            flash("Choose a valid app version.", "error")
        elif app_view == "salesman" and salesman not in SALESMEN:
            flash("Choose which salesman this account belongs to.", "error")
        else:
            hashed, salt = _hash_password(password)
            try:
                with _connect_db() as db:
                    db.execute(
                        "INSERT INTO web_users "
                        "(username, password_hash, password_salt, role, app_view, salesman) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (username, hashed, salt, role, app_view, salesman),
                    )
                flash("User account created.", "success")
            except sqlite3.IntegrityError:
                flash("That username is already in use.", "error")
        return redirect(url_for("users"))

    @app.post("/admin/fresh-data/clear")
    @require_admin
    def clear_fresh_data():
        if not (
            app.config["FRESH_INSTANCE"]
            and fresh_database_path.resolve() == fresh_database_path.absolute()
            and database_path == fresh_database_path.resolve()
        ):
            abort(404)
        try:
            removed_count, failed_files = _clear_fresh_instance(
                database_path, fresh_database_path
            )
        except (OSError, sqlite3.Error, ValueError) as exc:
            flash(f"Fresh data could not be cleared: {exc}", "error")
            return redirect(url_for("users"))
        if failed_files:
            flash(
                f"Fresh records were cleared, but {len(failed_files)} uploaded file(s) "
                "could not be removed. Contact the server administrator.",
                "error",
            )
        else:
            flash(
                f"Fresh records and {removed_count} uploaded file(s) were cleared. "
                "User accounts were kept.",
                "success",
            )
        return redirect(url_for("users"))

    @app.post("/users/<int:user_id>/app-view")
    @require_admin
    def set_user_app_view(user_id):
        app_view = request.form.get("app_view", "")
        salesman = request.form.get("salesman", "")
        if app_view != "salesman":
            salesman = ""
        if app_view not in APP_VIEWS:
            flash("Choose a valid app version.", "error")
        elif app_view == "salesman" and salesman not in SALESMEN:
            flash("Choose which salesman this account belongs to.", "error")
        elif user_id == g.user["id"] and app_view == "salesman":
            flash("You cannot move your own account to the Salesman view.", "error")
        elif user_id == g.user["id"]:
            flash("Your current account already uses the Repair centre view.", "success")
        else:
            with _connect_db() as db:
                db.execute(
                    "UPDATE web_users SET app_view=?, salesman=?, "
                    "session_version=session_version+1 WHERE id=? AND removed_at=''",
                    (app_view, salesman, user_id),
                )
            flash("App version updated. That account signs in again to continue.", "success")
        return redirect(url_for("users"))

    @app.post("/users/<int:user_id>/toggle")
    @require_admin
    def toggle_user(user_id):
        with _connect_db() as db:
            # Keep the last-admin check and update in one serialized transaction.
            db.execute("BEGIN IMMEDIATE")
            target = db.execute(
                "SELECT id, role, active FROM web_users WHERE id=? AND removed_at=''",
                (user_id,),
            ).fetchone()
            if not target:
                abort(404)
            if user_id == g.user["id"] and target["active"]:
                flash("You cannot disable your own account.", "error")
                return redirect(url_for("users"))
            if target["role"] == "admin" and target["active"]:
                admins = db.execute(
                    "SELECT COUNT(*) FROM web_users WHERE role='admin' AND active=1"
                ).fetchone()[0]
                if admins <= 1:
                    flash("The last active admin account cannot be disabled.", "error")
                    return redirect(url_for("users"))
            db.execute(
                "UPDATE web_users SET active=?, session_version=session_version+1 WHERE id=?",
                (0 if target["active"] else 1, user_id),
            )
        flash("User account updated.", "success")
        return redirect(url_for("users"))

    @app.post("/users/<int:user_id>/remove")
    @require_admin
    def remove_user(user_id):
        with _connect_db() as db:
            db.execute("BEGIN IMMEDIATE")
            target = db.execute(
                "SELECT id, username, role, active FROM web_users "
                "WHERE id=? AND removed_at=''",
                (user_id,),
            ).fetchone()
            if not target:
                abort(404)
            if user_id == g.user["id"]:
                flash("You cannot remove your own account.", "error")
                return redirect(url_for("users"))
            if target["role"] == "admin" and target["active"]:
                active_admins = db.execute(
                    "SELECT COUNT(*) FROM web_users "
                    "WHERE role='admin' AND active=1 AND removed_at=''"
                ).fetchone()[0]
                if active_admins <= 1:
                    flash("The last active admin account cannot be removed.", "error")
                    return redirect(url_for("users"))

            _anonymize_user(db, user_id)
        flash(f"{target['username']} was removed.", "success")
        return redirect(url_for("users"))

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def handle_client_error(error):
        # Browsers may prefer an image format over HTML. Compare only the
        # two responses we can actually send, keeping JSON for API clients.
        if request.accept_mimetypes.best_match(["application/json", "text/html"]) == "text/html":
            return render_template(
                "error.html", code=error.code, message=error.description
            ), error.code
        return {"error": error.description}, error.code

    if app.config["ENVIRONMENT"] == "production":
        with sqlite3.connect(app.config["DATABASE"]) as db:
            admin_count = db.execute(
                "SELECT COUNT(*) FROM web_users WHERE role='admin'"
            ).fetchone()[0]
        if not admin_count and len(app.config["BOOTSTRAP_TOKEN"]) < 32:
            raise RuntimeError(
                "Set BENCHSLIP_BOOTSTRAP_TOKEN to a random value of at least 32 characters "
                "before initial admin setup."
            )
    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
