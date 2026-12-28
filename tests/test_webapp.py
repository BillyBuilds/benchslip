import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch


_IMPORT_DATA = tempfile.TemporaryDirectory(prefix="benchslip-import-")
os.environ["BENCHSLIP_DATA_DIR"] = _IMPORT_DATA.name
os.environ["BENCHSLIP_ENV"] = "development"

import webapp  # noqa: E402
from webapp import create_app  # noqa: E402


def form_token(response):
    match = re.search(rb'name="csrf_token" value="([^"]+)"', response.data)
    if not match:
        raise AssertionError("CSRF token not found in form")
    return match.group(1).decode()


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="benchslip-test-")
        self.db_path = Path(self.temp_dir.name) / "benchslip.db"
        database_path = self.db_path
        if self._testMethodName == "test_fresh_instance_admin_can_clear_only_fresh_records_and_files":
            self._app_dir_patch = patch.object(webapp, "APP_DIR", Path(self.temp_dir.name))
            self._fresh_instance_patch = patch.dict(os.environ, {"BENCHSLIP_FRESH_INSTANCE": "1"})
            self._app_dir_patch.start()
            self._fresh_instance_patch.start()
            database_path = Path(self.temp_dir.name) / "data_fresh" / "benchslip.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret-key-that-is-long-enough-for-the-test",
            "DATABASE": str(database_path),
            "BOOTSTRAP_TOKEN": "setup-token-with-at-least-32-characters",
            "ENVIRONMENT": "development",
            "SESSION_COOKIE_SECURE": True,
        })
        self.client = self.app.test_client()

    def tearDown(self):
        try:
            self.temp_dir.cleanup()
        finally:
            if hasattr(self, "_fresh_instance_patch"):
                self._fresh_instance_patch.stop()
                self._app_dir_patch.stop()

    def setup_admin(self, username="owner", password="SecurePassphrase2026!"):
        page = self.client.get("/setup")
        token = form_token(page)
        response = self.client.post("/setup", data={
            "csrf_token": token,
            "bootstrap_token": self.app.config["BOOTSTRAP_TOKEN"],
            "username": username,
            "password": password,
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])
        return password

    def login(self, username, password):
        page = self.client.get("/login")
        return self.client.post("/login", data={
            "csrf_token": form_token(page),
            "username": username,
            "password": password,
        })

    def create_account(self, username, password, role="member"):
        page = self.client.get("/users")
        return self.client.post("/users/new", data={
            "csrf_token": form_token(page),
            "username": username,
            "password": password,
            "role": role,
        })

    def test_protected_pages_redirect_until_authenticated(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_global_search_requires_login_and_scopes_shortcuts(self):
        self.setup_admin()
        denied = self.client.get("/api/search?q=new")
        self.assertEqual(denied.status_code, 302)
        self.assertIn("/login", denied.location)
        self.login("owner", "SecurePassphrase2026!")
        response = self.client.get("/api/search")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertTrue(response.is_json)
        links = {item["url"] for item in response.get_json()["results"]}
        self.assertTrue({"/", "/users", "/parts-inventory/new", "/machines/new", "/customers#labor-rate"} <= links)
        self.assertIn("/#todo", links)
        intake = self.client.get("/api/search?q=NEW+REPAIR").get_json()["results"]
        self.assertEqual([(item["title"], item["url"]) for item in intake],
                         [("New repair intake", "/repairs/new")])
        self.create_account("helper", "AnotherPassphrase2026")
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/"))})
        self.login("helper", "AnotherPassphrase2026")
        links = {item["url"] for item in self.client.get("/api/search").get_json()["results"]}
        self.assertIn("/repairs/new", links)
        self.assertFalse(links & {"/users", "/parts-inventory/new", "/customers#labor-rate"})

    def test_global_search_finds_records_and_treats_special_characters_literally(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript("""
                INSERT INTO repair_jobs (id, customer, slip_number, manufacturer, model, serial_number, status)
                VALUES (77, 'Example Works', 'W-918', 'Sweep', 'MX40', 'AX-321', 'Completed');
                INSERT INTO customers (customer_name, customer_key) VALUES ('Example Works', 'example works');
                INSERT INTO machines (machine_type, manufacturer, model, nickname)
                VALUES ('Scrubber', 'Sweep', 'MX40', 'Sunrise');
                INSERT INTO machine_manuals (machine_id, title, original_filename, stored_path)
                VALUES (1, 'Brush setup', 'guide.pdf', 'manuals/private-path.pdf');
                INSERT INTO parts_inventory (part_number, part_name, machine)
                VALUES ('P_100%', 'Drive pulley', 'MX40');
            """)
            # Exact slip and serial matches must outrank newer partial matches, even if completed.
            db.executemany(
                "INSERT INTO repair_jobs (customer, model, slip_number, serial_number) VALUES (?, ?, ?, ?)",
                [("Example Works", "MX40", f"W-918{i}", f"AX-321{i}") for i in range(20)],
            )
            db.commit()

        def search(query):
            response = self.client.get("/api/search", query_string={"q": query})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b"private-path", response.data)
            return response.get_json()["results"]

        for query in ("#77", "77", "repair #77", "ax-321", "w-918"):
            with self.subTest(query=query):
                result = search(query)[0]
                self.assertEqual(result["url"], "/repairs/77")
                self.assertIn("Example Works", result["title"])
                self.assertIn("Completed", result["detail"])
        self.assertEqual({item["kind"] for item in search("example")}, {"customer", "repair"})
        model = search("mx40")
        self.assertEqual(sum(item["kind"] == "repair" for item in model), 6)
        self.assertEqual({item["kind"] for item in model}, {"machine", "manual", "repair", "part"})
        for query, url in (
            ("sunrise", "/machines/1/edit"), ("guide.pdf", "/manuals/1/view"),
            ("brush setup", "/manuals/1/view"), ("pulley", "/parts-inventory/1"),
            ("p_100%", "/parts-inventory/1"), ("%", "/parts-inventory/1"),
        ):
            with self.subTest(query=query):
                self.assertEqual([item["url"] for item in search(query)], [url])
        self.assertEqual(search("pZ100"), [])
        self.assertEqual(search("' OR 1=1 --"), [])
        self.assertEqual(search("9" * 1000), [])

    def test_browser_errors_render_html_and_api_errors_stay_json(self):
        browser = self.client.get("/not-a-page", headers={
            "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                       "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"),
        })
        self.assertEqual(browser.status_code, 404)
        self.assertEqual(browser.mimetype, "text/html")
        self.assertIn(b"404", browser.data)
        self.assertIn(b'href="/login"', browser.data)
        for accept in ("*/*", "application/json", "application/json,text/html;q=0.7"):
            api = self.client.get("/not-a-page", headers={"Accept": accept})
            self.assertEqual(api.status_code, 404)
            self.assertIn("error", api.get_json())

    def test_retired_addresses_and_navigation_are_gone(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        dashboard = self.client.get("/")
        shortcuts = self.client.get("/api/search")
        for base in ("/vehicles", "/lift-trucks"):
            self.assertNotIn(base.encode(), dashboard.data)
            self.assertNotIn(base.encode(), shortcuts.data)
            for suffix in ("", "/new", "/1", "/1/edit", "/1/delete", "/1/service-schedule",
                           "/1/service/new", "/1/service/1/edit"):
                path = base + suffix
                with self.subTest(path=path):
                    self.assertEqual(self.client.get(path).status_code, 404)
                    self.assertEqual(self.client.post(path).status_code, 404)
                    self.assertEqual(self.client.post(path, data={"csrf_token": form_token(dashboard)}).status_code, 404)

    def test_retired_tables_stay_untouched_on_upgrade_demo_and_reset(self):
        tables = ("vehicles", "lift_trucks", "fleet_service_records")
        with closing(sqlite3.connect(self.db_path)) as db:
            current = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse(current.intersection(tables))

        old = self.db_path.parent / "data_fresh" / "benchslip.db"
        old.parent.mkdir()
        with closing(sqlite3.connect(old)) as db:
            db.executescript("""
                CREATE TABLE vehicles (id INTEGER PRIMARY KEY AUTOINCREMENT, unit_number TEXT);
                CREATE TABLE lift_trucks (id INTEGER PRIMARY KEY AUTOINCREMENT, power_source TEXT, battery_type TEXT);
                CREATE TABLE fleet_service_records (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_id INTEGER REFERENCES vehicles(id) ON DELETE CASCADE, work_performed TEXT);
                CREATE INDEX service_work ON fleet_service_records(work_performed);
                INSERT INTO vehicles (unit_number) VALUES ('Test-07');
                INSERT INTO lift_trucks (power_source, battery_type) VALUES ('Electric', '');
                INSERT INTO fleet_service_records (vehicle_id, work_performed) VALUES (1, 'Service example');
            """)

        def snapshot():
            with closing(sqlite3.connect(old)) as db:
                return [(
                    db.execute("SELECT sql FROM sqlite_master WHERE tbl_name=? ORDER BY name", (table,)).fetchall(),
                    db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall(),
                    db.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone(),
                ) for table in tables]

        original = snapshot()
        webapp._init_db(old)
        webapp._init_db(old)
        self.assertEqual(snapshot(), original)
        with closing(sqlite3.connect(old)) as db:
            db.row_factory = sqlite3.Row
            self.assertFalse(webapp._business_data_exists(db))
            webapp._seed_demo_data(db)
            db.commit()
            webapp._remove_demo_data(db)
            db.execute("INSERT INTO web_users (username, password_hash, password_salt, role) "
                       "VALUES ('owner', 'test', 'test', 'admin')")
            db.commit()
        self.assertEqual(snapshot(), original)
        webapp._clear_fresh_instance(old, old)
        self.assertEqual(snapshot(), original)

    def test_login_redirect_and_database_ids_reject_malformed_values(self):
        self.setup_admin()
        for target in ("/\\\\example.com", "/\r\nLocation: https://example.com", "/\x00bad"):
            client = self.app.test_client()
            page = client.get("/login", query_string={"next": target})
            response = client.post(
                "/login",
                query_string={"next": target},
                data={
                    "csrf_token": form_token(page),
                    "username": "owner",
                    "password": "SecurePassphrase2026!",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/")

        client = self.app.test_client()
        page = client.get("/login", query_string={"next": "/messages?q=active"})
        response = client.post(
            "/login",
            query_string={"next": "/messages?q=active"},
            data={
                "csrf_token": form_token(page),
                "username": "owner",
                "password": "SecurePassphrase2026!",
            },
        )
        self.assertEqual(response.headers["Location"], "/messages?q=active")
        self.assertEqual(client.get("/repairs/" + "9" * 100).status_code, 404)

    def test_admin_can_load_and_remove_fictional_demo_records(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        dashboard = self.client.get("/")
        self.assertIn(b"Load demo data", dashboard.data)
        loaded = self.client.post("/admin/demo-data/load", data={
            "csrf_token": form_token(dashboard),
        })
        self.assertEqual(loaded.status_code, 302)

        dashboard = self.client.get("/")
        self.assertIn(b"Fictional sample records are loaded", dashboard.data)
        self.assertIn(b"DEMO - Harborview Community College", dashboard.data)
        self.assertIn(b"Remove demo data", dashboard.data)
        self.assertIn(b"DEMO-1001", self.client.get("/repairs").data)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM repair_jobs").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machines").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM repair_job_parts").fetchone()[0], 1)
            db.execute(
                "INSERT INTO customers (customer_name, customer_key) VALUES (?, ?)",
                ("Actual Customer", "actual customer"),
            )
            db.execute(
                "INSERT INTO repair_jobs (customer, slip_number) VALUES (?, ?)",
                ("Actual Customer", "REAL-1"),
            )
            db.commit()

        cleared = self.client.post("/admin/demo-data/clear", data={
            "csrf_token": form_token(dashboard),
        })
        self.assertEqual(cleared.status_code, 302)
        dashboard = self.client.get("/")
        self.assertNotIn(b"Fictional sample records are loaded", dashboard.data)
        self.assertNotIn(b"Load demo data", dashboard.data)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM repair_jobs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT customer FROM repair_jobs").fetchone()[0], "Actual Customer")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machines").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM repair_job_parts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_data_records").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT customer_name FROM customers").fetchone()[0], "Actual Customer")

    def test_demo_records_require_empty_workspace_and_admin(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        self.client.post("/logout", data={
            "csrf_token": form_token(self.client.get("/")),
        })
        self.login("technician", "DifferentMemberPass2026!")
        dashboard = self.client.get("/")
        self.assertNotIn(b"Load demo data", dashboard.data)
        denied = self.client.post("/admin/demo-data/load", data={
            "csrf_token": form_token(dashboard),
        })
        self.assertEqual(denied.status_code, 403)

        self.client.post("/logout", data={
            "csrf_token": form_token(self.client.get("/")),
        })
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "INSERT INTO repair_jobs (customer, slip_number) VALUES (?, ?)",
                ("Real Customer", "REAL-1"),
            )
            db.commit()
        dashboard = self.client.get("/")
        blocked = self.client.post("/admin/demo-data/load", data={
            "csrf_token": form_token(dashboard),
        }, follow_redirects=True)
        self.assertIn(b"Demo data can only be loaded into an empty workspace.", blocked.data)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM repair_jobs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM machines").fetchone()[0], 0)

    def test_secure_response_headers_and_cookie_flags(self):
        response = self.client.get("/login", base_url="https://localhost")
        cookie = response.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertIn("max-age=31536000", response.headers["Strict-Transport-Security"])

    def test_setup_creates_one_admin_then_closes(self):
        self.setup_admin()
        self.assertEqual(self.client.get("/setup").status_code, 404)
        self.login("owner", "SecurePassphrase2026!")
        response = self.client.get("/users")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"owner", response.data)
        dashboard = self.client.get("/")
        self.assertIn(b">User accounts</a>", dashboard.data)

    def test_admin_creates_member_and_member_cannot_manage_accounts(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        response = self.create_account("technician", "DifferentMemberPass2026!")
        self.assertEqual(response.status_code, 302)
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/"))})
        self.login("technician", "DifferentMemberPass2026!")
        dashboard = self.client.get("/")
        self.assertNotIn(b">Add account</a>", dashboard.data)
        self.assertNotIn(b">User accounts</a>", dashboard.data)
        self.assertEqual(self.client.get("/users").status_code, 403)
        self.assertEqual(self.client.get("/repairs").status_code, 200)

    def test_focus_queue_dashboard_and_admin_only_inline_workflow_updates(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        overdue_date = (date.today() - timedelta(days=1)).isoformat()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executemany(
                """
                INSERT INTO repair_jobs (
                    customer, manufacturer, model, received_date, follow_up_date,
                    status, repair_status
                ) VALUES (?, ?, ?, ?, ?, 'Active', ?)
                """,
                [
                    ("Normal Customer", "Example Works", "EW-300", "2026-10-01", "", "Diagnosing"),
                    ("Approval Customer", "Tidewell", "TD30", "2026-10-02", "", "Needs approval from customer"),
                    ("Ready Customer", "Ironbay", "IB50", "2026-10-03", "", "OK to return"),
                    ("Overdue Customer", "Arclight", "AR50", "2026-10-04", overdue_date, "Parts on way"),
                ],
            )
            repair_ids = dict(db.execute("SELECT customer, id FROM repair_jobs"))
            db.commit()

        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"What needs doing", dashboard.data)
        self.assertIn(b"Active repair queue", dashboard.data)
        self.assertIn(b"Overdue and actionable work appears first.", dashboard.data)
        self.assertIn(b"Need attention", dashboard.data)
        self.assertIn(b"Ready to return", dashboard.data)
        self.assertNotIn(b"Recent repairs", dashboard.data)
        self.assertNotIn(b"Machine references", dashboard.data)
        self.assertEqual(dashboard.data.count(b'class="dashboard-status-form"'), 4)
        # The list view (after the board) keeps the priority order...
        list_view = dashboard.data[dashboard.data.index(b"data-list-view"):]
        self.assertLess(list_view.index(b"Overdue Customer"), list_view.index(b"Ready Customer"))
        self.assertLess(list_view.index(b"Ready Customer"), list_view.index(b"Approval Customer"))
        self.assertLess(list_view.index(b"Approval Customer"), list_view.index(b"Normal Customer"))
        # ...and the board puts each card in its stage's column.
        board = dashboard.data[dashboard.data.index(b"data-board "):dashboard.data.index(b"data-list-view")]
        for customer, column in (
            (b"Normal Customer", b'id="col-diagnosing"'),
            (b"Approval Customer", b'id="col-approval"'),
            (b"Overdue Customer", b'id="col-parts"'),
            (b"Ready Customer", b'id="col-ready"'),
        ):
            column_html = board[board.index(column):]
            next_column = column_html.find(b'class="ldash-col ', 10)
            self.assertIn(customer, column_html[:next_column if next_column > 0 else None])
        self.assertEqual(board.count(b"data-stage-select"), 4)

        updated = self.client.post(
            f"/repairs/{repair_ids['Normal Customer']}/workflow-status",
            data={
                "csrf_token": form_token(dashboard),
                "repair_status": "On the workbench",
            },
        )
        self.assertEqual(updated.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT repair_status FROM repair_jobs WHERE id=?",
                    (repair_ids["Normal Customer"],),
                ).fetchone()[0],
                "On the workbench",
            )
        invalid = self.client.post(
            f"/repairs/{repair_ids['Normal Customer']}/workflow-status",
            data={"csrf_token": form_token(self.client.get("/")), "repair_status": "Made up"},
        )
        self.assertEqual(invalid.status_code, 400)

        self.create_account("dashboardtech", "DashboardMemberPass2026!")
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/"))})
        self.login("dashboardtech", "DashboardMemberPass2026!")
        member_dashboard = self.client.get("/")
        self.assertEqual(member_dashboard.status_code, 200)
        self.assertNotIn(b'dashboard-status-form', member_dashboard.data)
        self.assertIn(b'<span class="badge">On the workbench</span>', member_dashboard.data)
        denied = self.client.post(
            f"/repairs/{repair_ids['Normal Customer']}/workflow-status",
            data={
                "csrf_token": form_token(member_dashboard),
                "repair_status": "OK to return",
            },
        )
        self.assertEqual(denied.status_code, 403)

    def test_authenticated_pages_include_mobile_app_shell_and_manifest(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        for marker in (
            b"viewport-fit=cover",
            b'apple-mobile-web-app-capable" content="yes"',
            b'apple-mobile-web-app-status-bar-style" content="black-translucent"',
            b'rel="manifest"',
            b'class="mobile-tabbar"',
            b'id="mobile-menu"',
            b"data-mobile-menu-toggle",
        ):
            self.assertIn(marker, dashboard.data)

        manifest_response = self.client.get("/static/manifest.webmanifest")
        self.assertEqual(manifest_response.status_code, 200)
        manifest = json.loads(manifest_response.data)
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["start_url"], "/")
        self.assertEqual(manifest["scope"], "/")

    def test_admin_removes_user_access_and_preserves_history(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("former-member", "DifferentMemberPass2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            account_ids = dict(db.execute(
                "SELECT username, id FROM web_users WHERE username IN ('owner', 'former-member')"
            ))

        directory = self.client.get("/directory")
        started = self.client.post(
            f"/messages/direct/{account_ids['former-member']}",
            data={"csrf_token": form_token(directory)},
        )
        conversation_url = started.headers["Location"]

        member_client = self.app.test_client()
        member_login = member_client.get("/login")
        member_client.post("/login", data={
            "csrf_token": form_token(member_login),
            "username": "former-member",
            "password": "DifferentMemberPass2026!",
        })
        member_thread = member_client.get(conversation_url)
        member_client.post(conversation_url, data={
            "csrf_token": form_token(member_thread),
            "body": "Historical message from this account.",
        })
        denied = member_client.post(
            f"/users/{account_ids['owner']}/remove",
            data={"csrf_token": form_token(member_client.get("/"))},
        )
        self.assertEqual(denied.status_code, 403)

        users_page = self.client.get("/users")
        self.assertIn(b"Remove", users_page.data)
        self_remove = self.client.post(
            f"/users/{account_ids['owner']}/remove",
            data={"csrf_token": form_token(users_page)},
            follow_redirects=True,
        )
        self.assertIn(b"You cannot remove your own account.", self_remove.data)
        removed = self.client.post(
            f"/users/{account_ids['former-member']}/remove",
            data={"csrf_token": form_token(users_page)},
        )
        self.assertEqual(removed.status_code, 302)

        removed_page = self.client.get("/users")
        self.assertIn(b"former-member was removed.", removed_page.data)
        self.assertNotIn(b"<td>former-member</td>", removed_page.data)
        self.assertNotIn(b"former-member", self.client.get("/directory").data)
        closed_thread = self.client.get(conversation_url)
        self.assertIn(b"Former user", closed_thread.data)
        self.assertIn(b"Historical message from this account.", closed_thread.data)
        self.assertIn(b"This conversation is closed", closed_thread.data)
        self.assertNotIn(b'class="message-compose"', closed_thread.data)

        with closing(sqlite3.connect(self.db_path)) as db:
            removed_account = db.execute(
                "SELECT username, role, active, removed_at FROM web_users WHERE id=?",
                (account_ids["former-member"],),
            ).fetchone()
            self.assertTrue(removed_account[0].startswith("removed-user-"))
            self.assertEqual(removed_account[1:3], ("member", 0))
            self.assertTrue(removed_account[3])
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM web_conversation_members WHERE user_id=?",
                    (account_ids["former-member"],),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM web_messages WHERE sender_id=?",
                    (account_ids["former-member"],),
                ).fetchone()[0],
                1,
            )

        old_login = self.app.test_client()
        old_login_page = old_login.get("/login")
        rejected = old_login.post("/login", data={
            "csrf_token": form_token(old_login_page),
            "username": "former-member",
            "password": "DifferentMemberPass2026!",
        })
        self.assertEqual(rejected.status_code, 200)
        self.assertIn(b"Username or password is incorrect.", rejected.data)

        recreated = self.create_account("former-member", "ReplacementMemberPass2026!")
        self.assertEqual(recreated.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM web_users WHERE username='former-member' AND removed_at=''"
                ).fetchone()[0],
                1,
            )

    def test_fresh_instance_admin_can_clear_only_fresh_records_and_files(self):
        fresh_directory = Path(self.temp_dir.name) / "data_fresh"
        database_path = fresh_directory / "benchslip.db"
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        users_page = self.client.get("/users")
        self.assertIn(b"Clear fresh-instance data", users_page.data)

        manuals_directory = fresh_directory / "manuals"
        attachments_directory = fresh_directory / "attachments"
        manuals_directory.mkdir()
        attachments_directory.mkdir()
        manual_file = manuals_directory / "manual.pdf"
        attachment_file = attachments_directory / "photo.jpg"
        manual_file.write_bytes(b"%PDF-test")
        attachment_file.write_bytes(b"\xff\xd8\xff-test")

        with closing(sqlite3.connect(database_path)) as db:
            with db:
                owner_id = db.execute(
                    "SELECT id FROM web_users WHERE username='owner'"
                ).fetchone()[0]
                db.execute(
                    "INSERT INTO machines (machine_type, manufacturer) VALUES ('Scrubber', 'Arclight')"
                )
                db.execute(
                    "INSERT INTO repair_jobs (customer, manufacturer, model) "
                    "VALUES ('Acme', 'Arclight', 'ArcClean')"
                )
                repair_id = db.execute(
                    "SELECT id FROM repair_jobs"
                ).fetchone()[0]
                db.execute(
                    "INSERT INTO customers (customer_name, customer_key) VALUES ('Acme', 'acme')"
                )
                db.execute(
                    "INSERT INTO repair_job_parts (repair_job_id, part_name) VALUES (?, 'Brush')",
                    (repair_id,),
                )
                db.execute(
                    """
                    INSERT INTO machine_manuals
                        (machine_id, title, original_filename, stored_path)
                    VALUES (1, 'Manual', 'manual.pdf', 'manuals/manual.pdf')
                    """
                )
                db.execute(
                    """
                    INSERT INTO web_attachments
                        (attachment_type, parent_id, uploaded_by, original_filename,
                         stored_path, mime_type, size_bytes)
                    VALUES ('repair', ?, ?, 'photo.jpg', 'attachments/photo.jpg',
                            'image/jpeg', 8)
                    """,
                    (repair_id, owner_id),
                )
                db.execute(
                    "INSERT INTO web_login_limits (attempt_key, window_started) VALUES ('old-attempt', 1)"
                )
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "CREATE TABLE machines (machine_type TEXT, manufacturer TEXT)"
            )
            db.execute(
                "INSERT INTO machines (machine_type, manufacturer) "
                "VALUES ('Main machine', 'Main database')"
            )
            db.commit()

        response = self.client.post(
            "/admin/fresh-data/clear",
            data={"csrf_token": form_token(users_page)},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(manual_file.exists())
        self.assertFalse(attachment_file.exists())
        self.assertIn(b"User accounts were kept", self.client.get("/users").data)
        with closing(sqlite3.connect(database_path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM web_users").fetchone()[0], 2
            )
            for table in (
                "machines", "repair_jobs", "customers", "repair_job_parts",
                "machine_manuals", "web_attachments", "web_login_limits",
            ):
                self.assertEqual(
                    db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0],
                    0,
                    table,
                )
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM machines WHERE manufacturer='Main database'"
                ).fetchone()[0],
                1,
            )

    def test_fresh_data_reset_is_hidden_and_unavailable_for_regular_database(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        users_page = self.client.get("/users")
        self.assertNotIn(b"Clear fresh-instance data", users_page.data)
        response = self.client.post(
            "/admin/fresh-data/clear",
            data={"csrf_token": form_token(users_page)},
        )
        self.assertEqual(response.status_code, 404)

    def test_users_can_change_only_their_own_password(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/"))})
        self.login("technician", "DifferentMemberPass2026!")

        page = self.client.get("/account")
        self.assertNotIn(b"owner", page.data)
        wrong_current = self.client.post("/account", data={
            "csrf_token": form_token(page),
            "current_password": "WrongPassphrase2026!",
            "new_password": "AnotherStrongPass2026!",
            "confirm_password": "AnotherStrongPass2026!",
        })
        self.assertEqual(wrong_current.status_code, 200)
        self.assertIn(b"Current password is incorrect", wrong_current.data)

        page = self.client.get("/account")
        changed = self.client.post("/account", data={
            "csrf_token": form_token(page),
            "current_password": "DifferentMemberPass2026!",
            "new_password": "AnotherStrongPass2026!",
            "confirm_password": "AnotherStrongPass2026!",
        })
        self.assertEqual(changed.status_code, 302)
        self.assertIn("/login", changed.headers["Location"])
        self.assertEqual(
            self.login("technician", "DifferentMemberPass2026!").status_code,
            200,
        )
        self.assertEqual(self.login("technician", "AnotherStrongPass2026!").status_code, 302)

        admin_client = self.app.test_client()
        admin_page = admin_client.get("/login")
        admin_client.post("/login", data={
            "csrf_token": form_token(admin_page),
            "username": "owner",
            "password": "SecurePassphrase2026!",
        })
        self.assertEqual(admin_client.get("/users").status_code, 200)

    def test_directory_direct_messages_and_admin_group_chat(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        self.create_account("dispatcher", "AnotherMemberPass2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            account_ids = dict(db.execute(
                "SELECT username, id FROM web_users WHERE username IN ('owner', 'technician', 'dispatcher')"
            ))
        directory = self.client.get("/directory")
        self.assertIn(b"owner", directory.data)
        self.assertIn(b"technician", directory.data)
        self.assertIn(b"dispatcher", directory.data)
        direct = self.client.post(
            f"/messages/direct/{account_ids['technician']}",
            data={"csrf_token": form_token(directory)},
        )
        self.assertEqual(direct.status_code, 302)
        conversation_url = direct.headers["Location"]
        directory = self.client.get("/directory")
        duplicate_direct = self.client.post(
            f"/messages/direct/{account_ids['technician']}",
            data={"csrf_token": form_token(directory)},
        )
        self.assertEqual(duplicate_direct.headers["Location"], conversation_url)
        conversation_page = self.client.get(conversation_url)
        self.assertEqual(conversation_page.status_code, 200)
        sent = self.client.post(conversation_url, data={
            "csrf_token": form_token(conversation_page),
            "body": "The repair is ready for pickup.",
        })
        self.assertEqual(sent.status_code, 302)

        member_client = self.app.test_client()
        member_login = member_client.get("/login")
        member_client.post("/login", data={
            "csrf_token": form_token(member_login),
            "username": "technician",
            "password": "DifferentMemberPass2026!",
        })
        inbox = member_client.get("/messages")
        self.assertIn(b"The repair is ready for pickup.", inbox.data)
        self.assertIn(b"1 unread", inbox.data)
        self.assertIn(b'class="unread-indicator"', inbox.data)
        member_thread = member_client.get(conversation_url)
        self.assertEqual(member_thread.status_code, 200)
        self.assertIn(b"The repair is ready for pickup.", member_thread.data)
        self.assertIn(b">Confirm read</button>", member_thread.data)
        self.assertNotIn(b"Read confirmed by", conversation_page.data)
        confirm = member_client.post(
            f"{conversation_url}/confirm-read",
            data={"csrf_token": form_token(member_thread)},
        )
        self.assertEqual(confirm.status_code, 302)
        confirmed_thread = member_client.get(conversation_url)
        self.assertNotIn(b">Confirm read</button>", confirmed_thread.data)
        sender_thread = self.client.get(conversation_url)
        self.assertIn(b"Read confirmed by technician", sender_thread.data)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM web_message_read_receipts"
                ).fetchone()[0],
                1,
            )
        cleared_inbox = member_client.get("/messages")
        self.assertNotIn(b"1 unread", cleared_inbox.data)
        self.assertNotIn(b'class="unread-indicator"', cleared_inbox.data)
        reply = member_client.post(conversation_url, data={
            "csrf_token": form_token(confirmed_thread),
            "body": "I will let the customer know.",
        })
        self.assertEqual(reply.status_code, 302)
        self.assertIn(b"I will let the customer know.", self.client.get("/messages").data)

        dispatcher_client = self.app.test_client()
        dispatcher_login = dispatcher_client.get("/login")
        dispatcher_client.post("/login", data={
            "csrf_token": form_token(dispatcher_login),
            "username": "dispatcher",
            "password": "AnotherMemberPass2026!",
        })
        self.assertEqual(dispatcher_client.get(conversation_url).status_code, 404)
        forbidden_group = member_client.post("/messages/groups", data={
            "csrf_token": form_token(member_client.get("/directory")),
            "title": "Dispatch team",
            "participant_ids": [account_ids["dispatcher"]],
        })
        self.assertEqual(forbidden_group.status_code, 403)
        self.assertNotIn(b"Create group chat", member_client.get("/directory").data)

        invalid_group_page = self.client.get("/directory")
        invalid_group = self.client.post("/messages/groups", data={
            "csrf_token": form_token(invalid_group_page),
            "title": "Invalid group",
            "participant_ids": ["9" * 1000],
        })
        self.assertEqual(invalid_group.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM web_conversations WHERE kind='group'").fetchone()[0],
                0,
            )

        group_page = self.client.get("/directory")
        group = self.client.post("/messages/groups", data={
            "csrf_token": form_token(group_page),
            "title": "Dispatch team",
            "participant_ids": [account_ids["technician"], account_ids["dispatcher"]],
        })
        self.assertEqual(group.status_code, 302)
        group_thread = self.client.get(group.headers["Location"])
        self.assertEqual(group_thread.status_code, 200)
        self.assertIn(b"Dispatch team", group_thread.data)
        self.assertIn(b"dispatcher, owner, technician", group_thread.data)
        self.assertEqual(member_client.get(group.headers["Location"]).status_code, 200)
        self.assertEqual(dispatcher_client.get(group.headers["Location"]).status_code, 200)
        group_reply = self.client.post(group.headers["Location"], data={
            "csrf_token": form_token(group_thread),
            "body": "Please confirm the schedule.",
        })
        self.assertEqual(group_reply.status_code, 302)
        member_group_page = member_client.get(group.headers["Location"])
        self.assertIn(b">Confirm read</button>", member_group_page.data)
        member_confirm = member_client.post(
            f"{group.headers['Location']}/confirm-read",
            data={"csrf_token": form_token(member_group_page)},
        )
        self.assertEqual(member_confirm.status_code, 302)
        dispatcher_group_page = dispatcher_client.get(group.headers["Location"])
        dispatcher_confirm = dispatcher_client.post(
            f"{group.headers['Location']}/confirm-read",
            data={"csrf_token": form_token(dispatcher_group_page)},
        )
        self.assertEqual(dispatcher_confirm.status_code, 302)
        sender_group_page = self.client.get(group.headers["Location"])
        self.assertIn(
            b"Read confirmed by dispatcher, technician",
            sender_group_page.data,
        )

    def test_message_deletion_only_hides_the_deleting_users_copy(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        self.create_account("outsider", "AnotherMemberPass2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            account_ids = dict(db.execute(
                "SELECT username, id FROM web_users "
                "WHERE username IN ('owner', 'technician', 'outsider')"
            ))

        directory = self.client.get("/directory")
        started = self.client.post(
            f"/messages/direct/{account_ids['technician']}",
            data={"csrf_token": form_token(directory)},
        )
        conversation_url = started.headers["Location"]
        sender_thread = self.client.get(conversation_url)
        sent = self.client.post(conversation_url, data={
            "csrf_token": form_token(sender_thread),
            "body": "Archive this old message from my inbox.",
        })
        self.assertEqual(sent.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            message_id = db.execute("SELECT id FROM web_messages").fetchone()[0]

        technician_client = self.app.test_client()
        technician_login = technician_client.get("/login")
        technician_client.post("/login", data={
            "csrf_token": form_token(technician_login),
            "username": "technician",
            "password": "DifferentMemberPass2026!",
        })
        technician_thread = technician_client.get(conversation_url)
        self.assertIn(b"Archive this old message from my inbox.", technician_thread.data)
        self.assertIn(
            b'Delete this message from your inbox? Other participants will still see it.',
            technician_thread.data,
        )
        hidden = technician_client.post(
            f"{conversation_url}/{message_id}/delete",
            data={"csrf_token": form_token(technician_thread)},
        )
        self.assertEqual(hidden.status_code, 302)
        technician_thread = technician_client.get(conversation_url)
        self.assertNotIn(b"Archive this old message from my inbox.", technician_thread.data)
        self.assertNotIn(
            b"Archive this old message from my inbox.",
            technician_client.get("/messages").data,
        )
        self.assertNotIn(b">Confirm read</button>", technician_thread.data)

        sender_thread = self.client.get(conversation_url)
        self.assertIn(b"Archive this old message from my inbox.", sender_thread.data)
        sender_hidden = self.client.post(
            f"{conversation_url}/{message_id}/delete",
            data={"csrf_token": form_token(sender_thread)},
        )
        self.assertEqual(sender_hidden.status_code, 302)
        self.assertNotIn(
            b"Archive this old message from my inbox.",
            self.client.get(conversation_url).data,
        )

        outsider_client = self.app.test_client()
        outsider_login = outsider_client.get("/login")
        outsider_client.post("/login", data={
            "csrf_token": form_token(outsider_login),
            "username": "outsider",
            "password": "AnotherMemberPass2026!",
        })
        denied = outsider_client.post(
            f"{conversation_url}/{message_id}/delete",
            data={"csrf_token": form_token(outsider_client.get("/"))},
        )
        self.assertEqual(denied.status_code, 404)

        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM web_messages").fetchone()[0], 1)
            hidden_for = {
                row[0] for row in db.execute(
                    "SELECT user_id FROM web_message_hidden WHERE message_id=?",
                    (message_id,),
                )
            }
        self.assertEqual(hidden_for, {account_ids["owner"], account_ids["technician"]})

    def test_conversation_deletion_only_hides_it_for_the_deleting_user(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        self.create_account("outsider", "AnotherMemberPass2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            account_ids = dict(db.execute(
                "SELECT username, id FROM web_users "
                "WHERE username IN ('owner', 'technician', 'outsider')"
            ))

        directory = self.client.get("/directory")
        started = self.client.post(
            f"/messages/direct/{account_ids['technician']}",
            data={"csrf_token": form_token(directory)},
        )
        conversation_url = started.headers["Location"]
        conversation_id = int(conversation_url.rsplit("/", 1)[1])
        sender_thread = self.client.get(conversation_url)
        self.client.post(conversation_url, data={
            "csrf_token": form_token(sender_thread),
            "body": "Old conversation history.",
        })

        technician_client = self.app.test_client()
        technician_login = technician_client.get("/login")
        technician_client.post("/login", data={
            "csrf_token": form_token(technician_login),
            "username": "technician",
            "password": "DifferentMemberPass2026!",
        })
        technician_inbox = technician_client.get("/messages")
        self.assertIn(b"Old conversation history.", technician_inbox.data)
        self.assertIn(
            b'Delete this entire conversation from your inbox? Other participants will still see it.',
            technician_inbox.data,
        )
        deleted = technician_client.post(
            f"{conversation_url}/delete",
            data={"csrf_token": form_token(technician_inbox)},
        )
        self.assertEqual(deleted.status_code, 302)
        self.assertNotIn(
            b"Old conversation history.", technician_client.get("/messages").data
        )
        self.assertEqual(technician_client.get(conversation_url).status_code, 404)

        self.assertIn(b"Old conversation history.", self.client.get("/messages").data)
        self.assertIn(b"Old conversation history.", self.client.get(conversation_url).data)
        owner_thread = self.client.get(conversation_url)
        sent_again = self.client.post(conversation_url, data={
            "csrf_token": form_token(owner_thread),
            "body": "New message after deletion.",
        })
        self.assertEqual(sent_again.status_code, 302)

        restored_inbox = technician_client.get("/messages")
        self.assertIn(b"New message after deletion.", restored_inbox.data)
        restored_thread = technician_client.get(conversation_url)
        self.assertEqual(restored_thread.status_code, 200)
        self.assertIn(b"New message after deletion.", restored_thread.data)
        self.assertNotIn(b"Old conversation history.", restored_thread.data)

        outsider_client = self.app.test_client()
        outsider_login = outsider_client.get("/login")
        outsider_client.post("/login", data={
            "csrf_token": form_token(outsider_login),
            "username": "outsider",
            "password": "AnotherMemberPass2026!",
        })
        denied = outsider_client.post(
            f"{conversation_url}/delete",
            data={"csrf_token": form_token(outsider_client.get("/"))},
        )
        self.assertEqual(denied.status_code, 404)

        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM web_conversations").fetchone()[0], 1
            )
            self.assertEqual(db.execute("SELECT COUNT(*) FROM web_messages").fetchone()[0], 2)
            self.assertFalse(db.execute(
                "SELECT 1 FROM web_conversation_hidden "
                "WHERE conversation_id=? AND user_id=?",
                (conversation_id, account_ids["technician"]),
            ).fetchone())
            hidden_messages = db.execute(
                "SELECT COUNT(*) FROM web_message_hidden WHERE user_id=?",
                (account_ids["technician"],),
            ).fetchone()[0]
        self.assertEqual(hidden_messages, 1)

    def test_simultaneous_direct_message_starts_reuse_one_conversation(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            account_ids = dict(db.execute(
                "SELECT username, id FROM web_users WHERE username IN ('owner', 'technician')"
            ))

        technician_client = self.app.test_client()
        technician_login = technician_client.get("/login")
        technician_client.post("/login", data={
            "csrf_token": form_token(technician_login),
            "username": "technician",
            "password": "DifferentMemberPass2026!",
        })
        owner_token = form_token(self.client.get("/directory"))
        technician_token = form_token(technician_client.get("/directory"))

        with ThreadPoolExecutor(max_workers=2) as executor:
            owner_request = executor.submit(
                self.client.post,
                f"/messages/direct/{account_ids['technician']}",
                data={"csrf_token": owner_token},
            )
            technician_request = executor.submit(
                technician_client.post,
                f"/messages/direct/{account_ids['owner']}",
                data={"csrf_token": technician_token},
            )
            owner_response = owner_request.result()
            technician_response = technician_request.result()

        self.assertEqual(owner_response.status_code, 302)
        self.assertEqual(technician_response.status_code, 302)
        self.assertEqual(owner_response.headers["Location"], technician_response.headers["Location"])
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM web_conversations WHERE kind='direct'").fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM web_conversation_members").fetchone()[0],
                2,
            )

    def test_simultaneous_admin_disables_keep_one_active_admin(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("backupadmin", "DifferentAdminPass2026!", role="admin")
        with closing(sqlite3.connect(self.db_path)) as db:
            account_ids = dict(db.execute(
                "SELECT username, id FROM web_users WHERE role='admin'"
            ))

        backup_client = self.app.test_client()
        backup_login = backup_client.get("/login")
        backup_client.post("/login", data={
            "csrf_token": form_token(backup_login),
            "username": "backupadmin",
            "password": "DifferentAdminPass2026!",
        })
        owner_token = form_token(self.client.get("/users"))
        backup_token = form_token(backup_client.get("/users"))

        with ThreadPoolExecutor(max_workers=2) as executor:
            owner_request = executor.submit(
                self.client.post,
                f"/users/{account_ids['backupadmin']}/toggle",
                data={"csrf_token": owner_token},
            )
            backup_request = executor.submit(
                backup_client.post,
                f"/users/{account_ids['owner']}/toggle",
                data={"csrf_token": backup_token},
            )
            owner_response = owner_request.result()
            backup_response = backup_request.result()

        self.assertIn(owner_response.status_code, (302, 400))
        self.assertIn(backup_response.status_code, (302, 400))
        self.assertIn(302, (owner_response.status_code, backup_response.status_code))
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM web_users WHERE role='admin' AND active=1"
                ).fetchone()[0],
                1,
            )

    def test_message_attachments_are_visible_only_to_conversation_members(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        self.create_account("outsider", "AnotherMemberPass2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            account_ids = dict(db.execute(
                "SELECT username, id FROM web_users WHERE username IN ('technician', 'outsider')"
            ))
        directory = self.client.get("/directory")
        started = self.client.post(
            f"/messages/direct/{account_ids['technician']}",
            data={"csrf_token": form_token(directory)},
        )
        conversation_url = started.headers["Location"]
        page = self.client.get(conversation_url)
        sent = self.client.post(
            conversation_url,
            data={
                "csrf_token": form_token(page),
                "body": "Please check this photo.",
                "attachments": (io.BytesIO(b"\x89PNG\r\n\x1a\nimage data"), "broken_unit.PNG"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(sent.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            attachment_id, stored_path = db.execute(
                "SELECT id, stored_path FROM web_attachments WHERE attachment_type='message'"
            ).fetchone()
            message_id = db.execute(
                "SELECT parent_id FROM web_attachments WHERE id=?", (attachment_id,)
            ).fetchone()[0]
        image_path = self.db_path.parent / stored_path
        self.assertTrue(image_path.is_file())
        sender_thread = self.client.get(conversation_url)
        self.assertIn(b"Please check this photo.", sender_thread.data)
        self.assertIn(b"broken_unit.PNG", sender_thread.data)
        self.assertIn(
            f'/attachments/{attachment_id}/view'.encode(),
            sender_thread.data,
        )

        member_client = self.app.test_client()
        member_login = member_client.get("/login")
        member_client.post("/login", data={
            "csrf_token": form_token(member_login),
            "username": "technician",
            "password": "DifferentMemberPass2026!",
        })
        view = member_client.get(f"/attachments/{attachment_id}/view")
        self.assertEqual(view.status_code, 200)
        self.assertEqual(view.mimetype, "image/png")
        self.assertIn(b"\x89PNG\r\n\x1a\n", view.data)
        view.close()

        outsider_client = self.app.test_client()
        outsider_login = outsider_client.get("/login")
        outsider_client.post("/login", data={
            "csrf_token": form_token(outsider_login),
            "username": "outsider",
            "password": "AnotherMemberPass2026!",
        })
        self.assertEqual(
            outsider_client.get(f"/attachments/{attachment_id}/view").status_code,
            404,
        )
        self.assertEqual(
            outsider_client.post(
                f"/attachments/{attachment_id}/delete",
                data={"csrf_token": form_token(outsider_client.get("/"))},
            ).status_code,
            404,
        )
        delete = self.client.post(
            f"/attachments/{attachment_id}/delete",
            data={"csrf_token": form_token(sender_thread)},
        )
        self.assertEqual(delete.status_code, 302)
        self.assertFalse(image_path.exists())
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM web_messages WHERE id=?", (message_id,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM web_attachments WHERE id=?", (attachment_id,)).fetchone()[0],
                0,
            )

    def test_repair_and_machine_baseline_attachments(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    """
                    INSERT INTO repair_jobs (customer, manufacturer, model, machine_type)
                    VALUES ('Photo Customer', 'Arclight', 'ArcClean', 'Scrubber')
                    """
                )
                db.execute(
                    """
                    INSERT INTO machines (machine_type, manufacturer, model)
                    VALUES ('Scrubber', 'Arclight', 'ArcClean')
                    """
                )
            repair_id = db.execute("SELECT id FROM repair_jobs").fetchone()[0]
            machine_id = db.execute("SELECT id FROM machines").fetchone()[0]

        repair_detail = self.client.get(f"/repairs/{repair_id}")
        attached_repair = self.client.post(
            f"/repairs/{repair_id}/attachments",
            data={
                "csrf_token": form_token(repair_detail),
                "caption": "Cracked control panel",
                "attachments": (io.BytesIO(b"\xff\xd8\xffrepair photo"), "damage.JPG"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(attached_repair.status_code, 302)
        detail = self.client.get(f"/repairs/{repair_id}")
        self.assertIn(b"Repair photos and files", detail.data)
        self.assertIn(b"Cracked control panel", detail.data)
        self.assertIn(b"damage.JPG", detail.data)

        library = self.client.get(f"/machines/{machine_id}/manuals")
        machine_upload = self.client.post(
            f"/machines/{machine_id}/attachments",
            data={
                "csrf_token": form_token(library),
                "caption": "Machine before service",
                "attachments": [
                    (io.BytesIO(b"\x89PNG\r\n\x1a\nmachine photo"), "before.png"),
                    (io.BytesIO(b"%PDF-1.7\nspec sheet"), "spec.pdf"),
                ],
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(machine_upload.status_code, 302)
        updated_library = self.client.get(f"/machines/{machine_id}/manuals")
        self.assertIn(b"Machine baseline files", updated_library.data)
        self.assertIn(b"before.png", updated_library.data)
        self.assertIn(b"spec.pdf", updated_library.data)
        machines = self.client.get("/machines")
        self.assertIn(b"<th>Library</th>", machines.data)
        self.assertIn(b"2 files", machines.data)

        with closing(sqlite3.connect(self.db_path)) as db:
            machine_attachments = db.execute(
                """
                SELECT id, stored_path FROM web_attachments
                WHERE attachment_type='machine' AND parent_id=?
                """,
                (machine_id,),
            ).fetchall()
        for attachment_id, stored_path in machine_attachments:
            file_response = self.client.get(f"/attachments/{attachment_id}/download")
            self.assertEqual(file_response.status_code, 200)
            file_response.close()
            removed = self.client.post(
                f"/attachments/{attachment_id}/delete",
                data={"csrf_token": form_token(updated_library)},
            )
            self.assertEqual(removed.status_code, 302)
            self.assertFalse((self.db_path.parent / stored_path).exists())

    def test_attachments_reject_mismatched_file_signatures(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    """
                    INSERT INTO repair_jobs (customer, manufacturer, model)
                    VALUES ('Photo Customer', 'Arclight', 'ArcClean')
                    """
                )
            repair_id = db.execute("SELECT id FROM repair_jobs").fetchone()[0]
        page = self.client.get(f"/repairs/{repair_id}")
        response = self.client.post(
            f"/repairs/{repair_id}/attachments",
            data={
                "csrf_token": form_token(page),
                "attachments": (io.BytesIO(b"not really a png"), "fake.png"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(b"does not appear to be a valid PNG", self.client.get(response.headers["Location"]).data)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM web_attachments").fetchone()[0],
                0,
            )

    def test_repair_and_machine_workflows_share_existing_schema(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        page = self.client.get("/repairs")
        response = self.client.post("/repairs/new", data={
            "csrf_token": form_token(page),
            "customer": "Acme Service",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "machine_type": "Floor scrubber",
            "received_date": "2026-10-11",
            "status": "Active",
            "repair_status": "Diagnosing",
        })
        self.assertEqual(response.status_code, 302)
        listing = self.client.get("/repairs?q=Acme")
        self.assertIn(b"Acme Service", listing.data)
        self.assertIn(b"ArcClean", listing.data)
        customers = self.client.get("/customers")
        self.assertIn(b"Acme Service", customers.data)
        machines = self.client.get("/machines")
        self.assertIn(b"Arclight", machines.data)

    def test_parts_inventory_tracks_prices_stock_and_machine_without_reorder_level(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        inventory_page = self.client.get("/parts-inventory")
        created = self.client.post("/parts-inventory/new", data={
            "csrf_token": form_token(inventory_page),
            "part_number": "EX-2001",
            "part_name": "Example brush belt",
            "brand": "Example Works",
            "machine": "Example Works EW-300",
            "quantity_on_hand": "7",
            "our_cost": "12.00",
            "list_price": "20.00",
            "supplier": "Example Supply",
            "notes": "Shelf B",
        })
        self.assertEqual(created.status_code, 302)
        self.assertIn("/parts-inventory/1", created.headers["Location"])

        listing = self.client.get("/parts-inventory").data
        for text in (
            b"Machine / model", b"In stock", b"Cost", b"List",
            b"Example Works EW-300", b">7</td>", b"$12.00", b"$20.00",
        ):
            self.assertIn(text, listing)
        self.assertNotIn(b"Reorder at", listing)
        self.assertNotIn(b"Stock status", listing)

        detail = self.client.get("/parts-inventory/1").data
        self.assertIn(b"Quantity in stock", detail)
        self.assertIn(b"$12.00", detail)
        self.assertIn(b"$20.00", detail)
        self.assertNotIn(b"Reorder level", detail)
        with closing(sqlite3.connect(self.db_path)) as db:
            saved = db.execute(
                "SELECT quantity_on_hand, our_cost, list_price, machine, notes "
                "FROM parts_inventory WHERE id=1"
            ).fetchone()
        self.assertEqual(saved, (7, 12.0, 20.0, "Example Works EW-300", "Shelf B"))

    def test_inventory_price_migration_moves_legacy_note_values(self):
        legacy_dir = tempfile.TemporaryDirectory(prefix="benchslip-inventory-migration-")
        self.addCleanup(legacy_dir.cleanup)
        legacy_path = Path(legacy_dir.name) / "benchslip.db"
        with closing(sqlite3.connect(legacy_path)) as db:
            db.execute("""
                CREATE TABLE parts_inventory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    part_number TEXT NOT NULL DEFAULT '',
                    part_name TEXT NOT NULL,
                    quantity_on_hand INTEGER NOT NULL DEFAULT 0,
                    reorder_level INTEGER NOT NULL DEFAULT 0,
                    supplier TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute(
                "INSERT INTO parts_inventory "
                "(part_number, part_name, quantity_on_hand, reorder_level, notes) "
                "VALUES (?, ?, ?, ?, ?)",
                ("EX-2001", "Example brush belt", 0, 5,
                 "Cost - 12.00\nList - 20.00\nShelf B"),
            )
            db.commit()

        webapp._init_db(legacy_path)
        with closing(sqlite3.connect(legacy_path)) as db:
            migrated = db.execute(
                "SELECT our_cost, list_price, notes FROM parts_inventory"
            ).fetchone()
        self.assertEqual(migrated, (12.0, 20.0, "Shelf B"))

    def test_inventory_price_list_pdf_upload_search_download_and_remove(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        library = self.client.get("/parts-inventory/price-lists")
        self.assertEqual(library.status_code, 200)
        self.assertIn(b"Price list PDFs", library.data)
        self.assertIn(b"Inventory catalog", library.data)

        uploaded = self.client.post(
            "/parts-inventory/price-lists/upload",
            data={
                "csrf_token": form_token(library),
                "brand": "Tidewell",
                "title": "2026 Parts Price List",
                "price_list": (io.BytesIO(b"%PDF-1.7\nprice data"), "../../tidewell-prices.pdf"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 302)
        self.assertIn("/parts-inventory/price-lists", uploaded.headers["Location"])

        with closing(sqlite3.connect(self.db_path)) as db:
            price_list_id, filename, stored_path = db.execute(
                "SELECT id, original_filename, stored_path FROM inventory_price_lists"
            ).fetchone()
        self.assertEqual(filename, "tidewell-prices.pdf")
        pdf_path = self.db_path.parent / stored_path
        self.assertTrue(pdf_path.is_file())

        results = self.client.get("/parts-inventory/price-lists?q=Tidewell")
        self.assertIn(b"2026 Parts Price List", results.data)
        self.assertNotIn(b"No price lists match", results.data)
        self.assertIn(b"Price list PDFs", self.client.get("/parts-inventory").data)

        viewed = self.client.get(f"/parts-inventory/price-lists/{price_list_id}/view")
        self.assertEqual(viewed.status_code, 200)
        self.assertEqual(viewed.mimetype, "application/pdf")
        self.assertIn("inline", viewed.headers["Content-Disposition"])
        viewed.close()
        downloaded = self.client.get(
            f"/parts-inventory/price-lists/{price_list_id}/download"
        )
        self.assertIn("attachment", downloaded.headers["Content-Disposition"])
        downloaded.close()

        removed = self.client.post(
            f"/parts-inventory/price-lists/{price_list_id}/delete",
            data={"csrf_token": form_token(results)},
        )
        self.assertEqual(removed.status_code, 302)
        self.assertFalse(pdf_path.exists())
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inventory_price_lists").fetchone()[0], 0)

    def test_inventory_price_lists_reject_non_pdf_and_limit_changes_to_admin(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        library = self.client.get("/parts-inventory/price-lists")
        rejected = self.client.post(
            "/parts-inventory/price-lists/upload",
            data={
                "csrf_token": form_token(library),
                "brand": "Lumenox",
                "price_list": (io.BytesIO(b"not a pdf"), "prices.pdf"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(rejected.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inventory_price_lists").fetchone()[0], 0)

        self.create_account("technician", "MemberPassphrase2026!")
        token = form_token(self.client.get("/parts-inventory/price-lists"))
        self.client.post("/logout", data={"csrf_token": token})
        self.login("technician", "MemberPassphrase2026!")
        member_library = self.client.get("/parts-inventory/price-lists")
        self.assertEqual(member_library.status_code, 200)
        self.assertNotIn(b"Upload a brand price list", member_library.data)
        forbidden = self.client.post(
            "/parts-inventory/price-lists/upload",
            data={
                "csrf_token": form_token(member_library),
                "brand": "Lumenox",
                "price_list": (io.BytesIO(b"%PDF-1.7\ndata"), "prices.pdf"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(forbidden.status_code, 403)

    def test_active_repair_quote_lists_details_labor_and_part_totals(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        page = self.client.get("/repairs")
        saved = self.client.post("/repairs/new", data={
            "csrf_token": form_token(page),
            "customer": "Acme Service",
            "slip_number": "WO-42",
            "received_date": "2026-10-11",
            "machine_type": "Floor scrubber",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "serial_number": "SN-0042",
            "problem": "Brush motor stops",
            "problem_details": "Stops after a few minutes under load",
            "notes": "Customer reports intermittent noise",
            "return_notes": "Call customer before pickup",
            "diagnosis": "Motor bearing is worn",
            "findings": "Replace motor assembly",
            "repairs_performed": "Replaced and calibrated brush motor",
            "tests": "Load test passed",
            "final_test": "Passed",
            "status": "Active",
            "repair_status": "Diagnosing",
            "labor_hours": "2.75",
            "part_part_number": ["M-100", "B-200"],
            "part_part_name": ["Brush motor", "Drive belt"],
            "part_quantity": ["2", "1"],
            "part_our_cost": ["12.50", "7.00"],
            "part_list_price": ["24.00", "13.00"],
        })
        self.assertEqual(saved.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            repair_id, labor_hours = db.execute(
                "SELECT id, labor_hours FROM repair_jobs"
            ).fetchone()
        self.assertEqual(labor_hours, "2.75")

        detail = self.client.get(f"/repairs/{repair_id}")
        self.assertIn(b"Build quote", detail.data)
        for detail_text in (b"Call customer before pickup", b"Total our cost (parts)", b"$32.00", b"Total list price (parts)", b"$61.00"):
            self.assertIn(detail_text, detail.data)
        quote = self.client.get(f"/repairs/{repair_id}/quote")
        self.assertEqual(quote.status_code, 200)
        for detail_text in (
            b"Acme Service", b"Arclight", b"ArcClean", b"SN-0042",
            b"Brush motor stops", b"Stops after a few minutes under load",
            b"Customer reports intermittent noise", b"Motor bearing is worn",
            b"2.75 hours", b"$25.00", b"$48.00", b"$7.00", b"$13.00",
            b"$32.00", b"$61.00", b"Print / Save PDF",
            b"data-print-page",
        ):
            self.assertIn(detail_text, quote.data)
        self.assertNotIn(b"onclick=", quote.data)

        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "UPDATE repair_jobs SET status='Completed', repair_status='OK to return' "
                "WHERE id=?",
                (repair_id,),
            )
            db.commit()
        self.assertEqual(self.client.get(f"/repairs/{repair_id}/quote").status_code, 404)
        detail = self.client.get(f"/repairs/{repair_id}")
        self.assertIn(b"Export repair report", detail.data)
        report = self.client.get(f"/repairs/{repair_id}/report")
        self.assertEqual(report.status_code, 200)
        for report_text in (
            b"Completed repair report", b"Completed work and testing",
            b"Replaced and calibrated brush motor", b"Load test passed",
            b"Passed", b"Parts used and pricing", b"2.75 hours",
            b"$32.00", b"$61.00", b"Print / Save PDF", b"data-print-page",
        ):
            self.assertIn(report_text, report.data)
        self.assertNotIn(b"onclick=", report.data)
        self.assertNotIn(b"Customer estimate", report.data)

        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("UPDATE repair_jobs SET status='Active' WHERE id=?", (repair_id,))
            db.commit()
        detail = self.client.get(f"/repairs/{repair_id}")
        self.assertIn(b"Export repair report", detail.data)
        self.assertNotIn(b"Build quote", detail.data)
        self.assertEqual(self.client.get(f"/repairs/{repair_id}/report").status_code, 200)
        self.assertEqual(self.client.get(f"/repairs/{repair_id}/quote").status_code, 404)
        spreadsheet = self.client.get(f"/repairs/{repair_id}/spreadsheet")
        self.assertIn(
            "WO-42-repair-report.xlsx", spreadsheet.headers["Content-Disposition"]
        )

        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "UPDATE repair_jobs SET status='Completed', repair_status='Diagnosing' "
                "WHERE id=?",
                (repair_id,),
            )
            db.commit()
        detail = self.client.get(f"/repairs/{repair_id}")
        self.assertIn(b"Build quote", detail.data)
        self.assertNotIn(b"Export repair report", detail.data)
        self.assertEqual(self.client.get(f"/repairs/{repair_id}/quote").status_code, 200)
        self.assertEqual(self.client.get(f"/repairs/{repair_id}/report").status_code, 404)
        spreadsheet = self.client.get(f"/repairs/{repair_id}/spreadsheet")
        self.assertIn(
            "WO-42-repair-quote.xlsx", spreadsheet.headers["Content-Disposition"]
        )

    def test_repair_labor_hours_reject_invalid_estimates(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        page = self.client.get("/repairs")
        response = self.client.post("/repairs/new", data={
            "csrf_token": form_token(page),
            "customer": "Acme Service",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "status": "Active",
            "labor_hours": "-1",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Estimated labor must be between 0 and 9,999.99 hours", response.data)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM repair_jobs").fetchone()[0], 0)

    def test_labor_is_charged_at_standard_or_customer_rate(self):
        from openpyxl import load_workbook

        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        page = self.client.get("/repairs")
        self.client.post("/repairs/new", data={
            "csrf_token": form_token(page),
            "customer": "Acme Service",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "status": "Active",
            "repair_status": "Diagnosing",
            "labor_hours": "1.5",
        })
        with closing(sqlite3.connect(self.db_path)) as db:
            repair_id = db.execute("SELECT id FROM repair_jobs").fetchone()[0]
            customer_id = db.execute(
                "SELECT id FROM customers WHERE customer_key='acme service'"
            ).fetchone()[0]

        def quote():
            return self.client.get(f"/repairs/{repair_id}/quote").data.decode()

        # Starts at the standard $75/hr.
        self.assertIn("1.50 hours × $75.00/hr = $112.50", quote())
        customers = self.client.get("/customers")
        self.assertIn(b'value="75.00"', customers.data)
        self.assertIn(b"Standard", customers.data)

        # Changing the standard rate changes every customer without their own rate.
        saved = self.client.post("/customers/labor-rate", data={
            "csrf_token": form_token(customers), "labor_rate": "95",
        }, follow_redirects=True)
        self.assertIn(b"Standard labor rate saved: $95.00/hr.", saved.data)
        self.assertIn("1.50 hours × $95.00/hr = $142.50", quote())

        # A customer's own rate wins over the standard rate.
        edit = self.client.get(f"/customers/{customer_id}/edit")
        saved = self.client.post(f"/customers/{customer_id}/edit", data={
            "csrf_token": form_token(edit), "action": "labor_rate", "labor_rate": "120",
        }, follow_redirects=True)
        self.assertIn(b"Labor rate saved: $120.00/hr for this customer.", saved.data)
        self.assertIn(b"$120.00/hr", saved.data)  # customer page
        self.assertIn("1.50 hours × $120.00/hr = $180.00", quote())
        self.assertIn(b"$120.00/hr", self.client.get("/customers").data)

        # Bad amounts are refused and change nothing.
        for bad in ("-5", "0", "abc", "10000"):
            refused = self.client.post(f"/customers/{customer_id}/edit", data={
                "csrf_token": form_token(edit), "action": "labor_rate", "labor_rate": bad,
            })
            self.assertEqual(refused.status_code, 200)
            self.assertIn(b"Labor rate must be", refused.data)
        refused = self.client.post("/customers/labor-rate", data={
            "csrf_token": form_token(edit), "labor_rate": "",
        }, follow_redirects=True)
        self.assertIn(b"Enter the standard labor rate", refused.data)
        self.assertIn("1.50 hours × $120.00/hr = $180.00", quote())

        # The spreadsheet export carries the labor charge too.
        sheet = load_workbook(
            io.BytesIO(self.client.get(f"/repairs/{repair_id}/spreadsheet").data)
        )["Worksheet"]
        self.assertEqual(sheet["A13"].value, "Labor: 1.50 hours × $120.00/hr = $180.00")

        # Blank puts the customer back on the standard rate.
        saved = self.client.post(f"/customers/{customer_id}/edit", data={
            "csrf_token": form_token(edit), "action": "labor_rate", "labor_rate": "",
        }, follow_redirects=True)
        self.assertIn(b"now uses the standard labor rate ($95.00/hr)", saved.data)
        self.assertIn("1.50 hours × $95.00/hr = $142.50", quote())

        # The completed report shows the same charge.
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("UPDATE repair_jobs SET repair_status='OK to return' WHERE id=?", (repair_id,))
            db.commit()
        report = self.client.get(f"/repairs/{repair_id}/report").data.decode()
        self.assertIn("1.50 hours × $95.00/hr = $142.50", report)

    def test_repair_sheet_export_matches_compact_maintenance_request_layout(self):
        from openpyxl import load_workbook

        record = {
            "id": 1,
            "customer": "Example City Library",
            "slip_number": "",
            "received_date": "2026-10-28",
            "manufacturer": "Example Works",
            "model": "EW-300",
            "machine_type": "Floor Scrubber",
            "serial_number": "#8 - 000123",
            "problem": "Slow to start. - Leaves streaks",
            "problem_details": "",
            "diagnosis": (
                "Charger plug is loose.\nFront blade is worn.\n"
                "Tank latch is cracked.\nFilter is clogged."
            ),
            "findings": "",
            "recommendations": (
                "Replace charger plug.\nClean the filter.\n"
                "Replace tank latch.\nReplace front blade."
            ),
            "repairs_performed": (
                "Fitted a new charger plug.\nCleaned the filter.\n"
                "Replaced front blade.\nReplaced tank latch."
            ),
            "parts_used": "",
            "tests": "Ran for ten minutes.",
            "final_test": "Passed.",
            "labor_hours": "2.00",
            "completed_date": "2026-10-29",
            "charger": "Unknown",
            "squeegee": "Unknown",
        }
        parts = [{
            "part_number": "EX-1001",
            "part_name": "Front squeegee blade",
            "quantity": 1,
            "our_cost": 15.0,
            "list_price": 25.0,
        }]
        spreadsheet, payload = webapp._repair_spreadsheet_file(record, parts)
        workbook = load_workbook(spreadsheet, rich_text=True)
        sheet = workbook["Worksheet"]

        self.assertEqual(sheet.max_row, 33)
        self.assertEqual(sheet["B2"].value, "Example City Library")
        self.assertEqual(sheet["B3"].value, "10/28/2026")
        self.assertEqual(sheet["B4"].value, "Example Works EW-300")
        self.assertEqual(sheet["B5"].value, "#8 - 000123")
        self.assertIsNone(sheet["D8"].value)
        self.assertIsNone(sheet["H8"].value)
        self.assertIn("Diagnosis:\nCharger plug is loose.", str(sheet["A9"].value))
        self.assertIn("Recommendations:\nReplace charger plug.", str(sheet["A10"].value))
        self.assertIn("Repairs performed:\nFitted a new charger plug.", str(sheet["A11"].value))
        self.assertEqual(sheet["A12"].value, "Ran for ten minutes. Passed.")
        self.assertEqual(sheet["A12"].fill.fgColor.rgb, "FFFFF0C9")
        self.assertEqual(sheet["A13"].value, "Labor: 2.00 hours · Completed: 10/29/2026")
        self.assertEqual(sheet["A20"].value, "PARTS")
        self.assertEqual(sheet["A22"].value, "EX-1001")
        self.assertEqual(sheet["C22"].value, "Front squeegee blade")
        self.assertEqual(sheet["F22"].value, 1)
        self.assertEqual(sheet["G22"].value, 15.0)
        self.assertEqual(sheet["H22"].value, 25.0)
        self.assertEqual(sheet["G22"].number_format, '"$"#,##0.00')
        self.assertEqual(sheet["H22"].number_format, '"$"#,##0.00')
        self.assertEqual(sheet.print_area, "'Worksheet'!$A$1:$H$33")
        self.assertIn("A9:H9", {str(cell_range) for cell_range in sheet.merged_cells.ranges})

        clipboard_tsv, clipboard_html = webapp._repair_spreadsheet_clipboard(payload)
        self.assertEqual(len(clipboard_tsv.splitlines()), 33)
        self.assertIn("background:#fff0c9", clipboard_html)
        self.assertIn("height:76px", clipboard_html)
        self.assertIn("<strong>Diagnosis:</strong><br>Charger plug is loose.", clipboard_html)
        self.assertIn("Ran for ten minutes. Passed.", clipboard_html)
        self.assertIn("Labor: 2.00 hours · Completed: 10/29/2026", clipboard_html)
        self.assertIn("PARTS", clipboard_html)
        self.assertIn("EX-1001", clipboard_html)
        self.assertIn("Front squeegee blade", clipboard_html)

    def test_repair_sheet_exports_never_contain_live_formulas(self):
        from openpyxl import load_workbook

        record = {field: "" for field in webapp.REPAIR_FIELDS}
        record.update({
            "id": 1,
            "customer": '=HYPERLINK("http://example.invalid","x")',
            "slip_number": "+1+1",
            "manufacturer": "=A1",
            "model": "",
            "serial_number": "-2+3",
            "problem": "@SUM(1)",
            "diagnosis": "=2+2\tsecond cell",
            "final_test": "=3+3",
            "repair_status": "Diagnosing",
        })
        parts = [{
            "part_number": "=1+1",
            "part_name": "=cmd|' /C calc'!A0",
            "quantity": 1,
            "our_cost": 1.0,
            "list_price": 2.0,
        }]
        spreadsheet, payload = webapp._repair_spreadsheet_file(record, parts)
        sheet = load_workbook(spreadsheet)["Worksheet"]

        formulas = [
            cell.coordinate for row in sheet.iter_rows() for cell in row
            if cell.data_type == "f"
        ]
        self.assertEqual(formulas, [])
        # The text itself is kept exactly as typed.
        self.assertEqual(sheet["B2"].value, '=HYPERLINK("http://example.invalid","x")')
        self.assertEqual(sheet["A22"].value, "=1+1")
        self.assertEqual(sheet["C22"].value, "=cmd|' /C calc'!A0")

        clipboard_tsv, clipboard_html = webapp._repair_spreadsheet_clipboard(payload)
        rows = [line.split("\t") for line in clipboard_tsv.split("\n")]
        self.assertTrue(all(len(row) == 8 for row in rows))
        for row in rows:
            for value in row:
                self.assertNotIn(value[:1], ("=", "+", "-", "@"), value)
        self.assertEqual(rows[1][1], "'=HYPERLINK(\"http://example.invalid\",\"x\")")
        self.assertEqual(rows[1][5], "'+1+1")
        self.assertEqual(rows[21][0], "'=1+1")
        # No pasted cell may begin with a formula character either.
        self.assertIsNone(re.search(r"<td[^>]*>\s*[=+\-@]", clipboard_html))
        self.assertIn("&#x27;=3+3", clipboard_html)
        # Ordinary values are left alone.
        self.assertEqual(webapp._clipboard_text("#8 - 000123"), "#8 - 000123")
        self.assertEqual(webapp._clipboard_text("Example City Library"), "Example City Library")

    def test_repair_detail_displays_ordered_workflow_progress(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    """
                    INSERT INTO repair_jobs (manufacturer, model, status, repair_status)
                    VALUES ('Arclight', 'ArcClean', 'Active', 'Parts on way')
                    """
                )
            repair_id = db.execute("SELECT id FROM repair_jobs").fetchone()[0]

        response = self.client.get(f"/repairs/{repair_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'aria-label="Repair workflow progress"', response.data)
        self.assertIn(b'class="workflow-step is-complete"', response.data)
        self.assertIn(b'class="workflow-step is-current" aria-current="step"', response.data)
        self.assertIn(b'<span class="workflow-step-label">Parts on way</span>', response.data)
        progress = response.data.split(
            b'<ol class="workflow-progress" aria-label="Repair workflow progress">', 1
        )[1].split(b"</ol>", 1)[0]
        self.assertLess(progress.index(b"Diagnosing"), progress.index(b"Parts on way"))
        self.assertLess(progress.index(b"Parts on way"), progress.index(b"On the workbench"))

    def test_repairs_are_separated_by_active_and_completed_record_status(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.executemany(
                    """
                    INSERT INTO repair_jobs (
                        customer, slip_number, machine_type, problem, notes,
                        status, repair_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            "Active Customer", "WO-A", "Scrubber", "No power",
                            "Awaiting parts", "Active", "OK to return",
                        ),
                        (
                            "Completed Customer", "WO-C", "Sweeper", "Noisy motor",
                            "Repaired and tested", "Completed", "Diagnosing",
                        ),
                        (
                            "Other Customer", "WO-X", "Vacuum", "Damaged hose",
                            "", "Archived", "Diagnosing",
                        ),
                    ],
                )

        response = self.client.get("/repairs")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Active Repairs", response.data)
        self.assertIn(b"Completed Repairs", response.data)
        self.assertEqual(response.data.count(b'data-repair-status="Active"'), 1)
        self.assertEqual(response.data.count(b'data-repair-status="Completed"'), 1)
        self.assertNotIn(b"WO-X", response.data)

        searched = self.client.get("/repairs?q=Repaired+and+tested")
        self.assertEqual(searched.status_code, 200)
        self.assertEqual(searched.data.count(b'data-repair-status="Active"'), 0)
        self.assertEqual(searched.data.count(b'data-repair-status="Completed"'), 1)
        self.assertIn(b"WO-C", searched.data)

    def test_repair_filters_sort_both_sections_and_combine_workflow_statuses(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.executemany(
                    """
                    INSERT INTO repair_jobs (
                        customer, received_date, manufacturer, model,
                        status, repair_status
                    ) VALUES (?, ?, 'Arclight', 'ArcClean', ?, ?)
                    """,
                    [
                        ("Bravo Active", "2026-03-02", "Active", "Diagnosing"),
                        ("Zulu Active", "2026-01-01", "Active", "Parts on way"),
                        ("Alpha Completed", "2026-04-01", "Completed", "OK to return"),
                        ("Charlie Completed", "2026-02-01", "Completed", "Parts ready for order"),
                    ],
                )

        customer_asc = self.client.get("/repairs?sort=customer_asc").data
        active = customer_asc.split(b'id="active-repairs"', 1)[1].split(
            b'id="completed-repairs"', 1
        )[0]
        completed = customer_asc.split(b'id="completed-repairs"', 1)[1]
        self.assertLess(active.index(b"Bravo Active"), active.index(b"Zulu Active"))
        self.assertLess(
            completed.index(b"Alpha Completed"),
            completed.index(b"Charlie Completed"),
        )

        customer_desc = self.client.get("/repairs?sort=customer_desc").data
        active = customer_desc.split(b'id="active-repairs"', 1)[1].split(
            b'id="completed-repairs"', 1
        )[0]
        completed = customer_desc.split(b'id="completed-repairs"', 1)[1]
        self.assertLess(active.index(b"Zulu Active"), active.index(b"Bravo Active"))
        self.assertLess(
            completed.index(b"Charlie Completed"),
            completed.index(b"Alpha Completed"),
        )

        date_asc = self.client.get("/repairs?sort=date_asc").data
        active = date_asc.split(b'id="active-repairs"', 1)[1].split(
            b'id="completed-repairs"', 1
        )[0]
        completed = date_asc.split(b'id="completed-repairs"', 1)[1]
        self.assertLess(active.index(b"Zulu Active"), active.index(b"Bravo Active"))
        self.assertLess(
            completed.index(b"Charlie Completed"),
            completed.index(b"Alpha Completed"),
        )

        date_desc = self.client.get("/repairs?sort=date_desc").data
        active = date_desc.split(b'id="active-repairs"', 1)[1].split(
            b'id="completed-repairs"', 1
        )[0]
        completed = date_desc.split(b'id="completed-repairs"', 1)[1]
        self.assertLess(active.index(b"Bravo Active"), active.index(b"Zulu Active"))
        self.assertLess(
            completed.index(b"Alpha Completed"),
            completed.index(b"Charlie Completed"),
        )

        filtered = self.client.get("/repairs", query_string=[
            ("status", "Parts on way"),
            ("status", "OK to return"),
            ("sort", "customer_desc"),
        ])
        self.assertEqual(filtered.status_code, 200)
        self.assertIn(b"Zulu Active", filtered.data)
        self.assertIn(b"Alpha Completed", filtered.data)
        self.assertNotIn(b"Bravo Active", filtered.data)
        self.assertNotIn(b"Charlie Completed", filtered.data)
        self.assertEqual(filtered.data.count(b" checked"), 2)

    def test_customer_drilldown_shows_all_saved_repair_fields_and_parts(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    """
                    INSERT INTO repair_jobs (
                        customer, slip_number, received_date, machine_type,
                        manufacturer, model, serial_number, problem,
                        problem_details, diagnosis, tests, findings,
                        repairs_performed, parts_used, recommendations,
                        final_test, status, repair_status
                    ) VALUES (
                        'Acme Service', 'WO-19', '2026-10-10', 'Scrubber',
                        'Arclight', 'ArcClean', 'S-123', 'Does not start',
                        'Intermittent power issue', 'Loose battery cable',
                        'Checked voltage', 'Voltage drops under load',
                        'Cleaned and secured connection', 'Cable terminal',
                        'Recheck next service', 'Passed load test',
                        'Completed', 'OK to return'
                    )
                    """
                )
                db.execute(
                    "INSERT INTO customers (customer_name, customer_key) VALUES (?, ?)",
                    ("Acme Service", "acme service"),
                )
                db.execute(
                    """
                    INSERT INTO repair_job_parts
                        (repair_job_id, part_number, part_name, quantity, our_cost, list_price)
                    VALUES (1, 'CB-10', 'Battery cable', 1, 12.5, 24.0)
                    """
                )
        directory = self.client.get("/customers")
        self.assertEqual(directory.status_code, 200)
        self.assertIn(b"View history", directory.data)
        with closing(sqlite3.connect(self.db_path)) as db:
            customer_id = db.execute(
                "SELECT id FROM customers WHERE customer_key='acme service'"
            ).fetchone()[0]
        history = self.client.get(f"/customers/{customer_id}")
        self.assertEqual(history.status_code, 200)
        self.assertIn(b"Full breakdown", history.data)
        self.assertIn(b'class="clickable-row"', history.data)
        self.assertIn(
            f'data-row-link="/repairs/1?from_customer={customer_id}"'.encode(),
            history.data,
        )
        breakdown = self.client.get("/repairs/1?from_customer=" + str(customer_id))
        self.assertEqual(breakdown.status_code, 200)
        for text in (
            b"Intermittent power issue", b"Loose battery cable",
            b"Checked voltage", b"Cleaned and secured connection",
            b"Recheck next service", b"Battery cable", b"24.00",
        ):
            self.assertIn(text, breakdown.data)
        self.assertIn(f"/customers/{customer_id}".encode(), breakdown.data)

    def test_repair_form_omits_redundant_fields_and_preserves_existing_values(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            cursor = db.execute(
                """
                INSERT INTO repair_jobs (
                    customer, manufacturer, model, status, repair_status,
                    parts_included, accessories_included, special_requests,
                    tests, findings, parts_used
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "Legacy Customer", "Arclight", "ArcClean", "Active", "Diagnosing",
                    "Old loose parts", "Old accessories", "Old request",
                    "Old readings", "Old findings", "Old parts used",
                ),
            )
            repair_id = cursor.lastrowid
            db.commit()

        removed_fields = (
            "parts_included", "accessories_included", "special_requests", "tests", "findings",
            "parts_used",
        )
        new_page = self.client.get("/repairs/new")
        edit_page = self.client.get(f"/repairs/{repair_id}/edit")
        for page in (new_page, edit_page):
            self.assertEqual(page.status_code, 200)
            for field in removed_fields:
                self.assertNotIn(f'name="{field}"'.encode(), page.data)
            self.assertLess(page.data.index(b"Recommendations"), page.data.index(b"Repairs performed"))

        response = self.client.post(
            f"/repairs/{repair_id}/edit",
            data={
                "csrf_token": form_token(edit_page),
                "customer": "Legacy Customer",
                "manufacturer": "Arclight",
                "model": "ArcClean",
                "status": "Active",
                "repair_status": "On the workbench",
            },
        )
        self.assertEqual(response.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            preserved = db.execute(
                """
                SELECT parts_included, accessories_included, special_requests,
                       tests, findings, parts_used
                FROM repair_jobs WHERE id=?
                """,
                (repair_id,),
            ).fetchone()
        self.assertEqual(
            preserved,
            (
                "Old loose parts", "Old accessories", "Old request", "Old readings",
                "Old findings", "Old parts used",
            ),
        )

    def test_repair_edit_preserves_and_updates_parts(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        page = self.client.get("/repairs/new")
        token = form_token(page)
        response = self.client.post("/repairs/new", data={
            "csrf_token": token,
            "customer": "Parts Customer",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "machine_type": "Scrubber",
            "status": "Active",
            "repair_status": "Diagnosing",
            "part_part_number": ["CB-10"],
            "part_part_name": ["Battery cable"],
            "part_quantity": ["2"],
            "part_our_cost": ["12.505"],
            "part_list_price": ["24"],
        })
        self.assertEqual(response.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            job_id, part = db.execute(
                "SELECT repair_job_id, part_number FROM repair_job_parts"
            ).fetchone()
            self.assertEqual((job_id, part), (1, "CB-10"))
        edit_page = self.client.get(f"/repairs/{job_id}/edit")
        edit_token = form_token(edit_page)
        self.assertIn(b"Battery cable", edit_page.data)
        invalid = self.client.post(f"/repairs/{job_id}/edit", data={
            "csrf_token": edit_token,
            "customer": "Parts Customer",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "status": "Active",
            "repair_status": "Diagnosing",
            "part_part_number": ["CB-10"],
            "part_part_name": ["Battery cable"],
            "part_quantity": ["0"],
            "part_our_cost": ["12.50"],
            "part_list_price": ["24.00"],
        })
        self.assertEqual(invalid.status_code, 200)
        with closing(sqlite3.connect(self.db_path)) as db:
            stored_parts = db.execute(
                "SELECT part_number, quantity FROM repair_job_parts WHERE repair_job_id=?",
                (job_id,),
            ).fetchall()
        self.assertEqual(stored_parts, [("CB-10", 2)])
        oversized = self.client.post(f"/repairs/{job_id}/edit", data={
            "csrf_token": edit_token,
            "customer": "Parts Customer",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "status": "Active",
            "repair_status": "Diagnosing",
            "part_part_number": ["CB-10"],
            "part_part_name": ["Battery cable"],
            "part_quantity": ["9" * 1000],
            "part_our_cost": ["12.50"],
            "part_list_price": ["24.00"],
        })
        self.assertEqual(oversized.status_code, 200)
        self.assertIn(b"Quantity must be a whole number from 1 to 999,999", oversized.data)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT part_number, quantity FROM repair_job_parts WHERE repair_job_id=?",
                    (job_id,),
                ).fetchall(),
                [("CB-10", 2)],
            )
        updated = self.client.post(f"/repairs/{job_id}/edit", data={
            "csrf_token": edit_token,
            "customer": "Parts Customer",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "status": "Active",
            "repair_status": "Diagnosing",
            "part_part_number": ["CB-11"],
            "part_part_name": ["Replacement cable"],
            "part_quantity": ["1"],
            "part_our_cost": ["13.00"],
            "part_list_price": ["25.00"],
        })
        self.assertEqual(updated.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            stored_part = db.execute(
                "SELECT part_number, part_name, quantity FROM repair_job_parts WHERE repair_job_id=?",
                (job_id,),
            ).fetchone()
        self.assertEqual(stored_part, ("CB-11", "Replacement cable", 1))

    def test_machine_validation_preserves_values_and_the_current_page(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        token = form_token(self.client.get("/machines/new"))
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT INTO machines (machine_type, manufacturer) VALUES ('Scrubber', 'Example')")
        for path, heading in (("/machines/new", "Add machine"), ("/machines/1/edit", "Edit machine")):
            with self.subTest(path=path):
                response = self.client.post(path, data={
                    "csrf_token": token, "machine_type": "   ", "manufacturer": "Sample & Co",
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'class="notice error">Machine type and manufacturer are required.', response.data)
                self.assertIn(f"<h1>{heading}</h1>".encode(), response.data)
                self.assertIn(b'value="Sample &amp; Co"', response.data)
                self.assertEqual(b'href="/machines/1/manuals"' in response.data, heading == "Edit machine")

    def test_machine_manuals_upload_edit_download_and_remove(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        page = self.client.get("/machines/new")
        created = self.client.post("/machines/new", data={
            "csrf_token": form_token(page),
            "machine_type": "Scrubber",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "serial_number": "SERIAL-10",
        })
        self.assertEqual(created.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            machine_id = db.execute("SELECT id FROM machines").fetchone()[0]
        manual_page = self.client.get(f"/machines/{machine_id}/manuals")
        self.assertEqual(manual_page.status_code, 200)
        token = form_token(manual_page)
        upload = self.client.post(
            f"/machines/{machine_id}/manuals",
            data={
                "csrf_token": token,
                "title": "ArcClean Service",
                "document_type": "Service Manual",
                "manual": (io.BytesIO(b"%PDF-1.4\\nmanual test"), "../../manual.pdf"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(upload.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            manual_id, stored_path, filename = db.execute(
                "SELECT id, stored_path, original_filename FROM machine_manuals"
            ).fetchone()
        self.assertEqual(filename, "manual.pdf")
        self.assertNotIn("..", stored_path)
        pdf_path = self.db_path.parent / stored_path
        self.assertTrue(pdf_path.is_file())
        listing = self.client.get("/machines")
        self.assertIn(b"<th>Library</th>", listing.data)
        self.assertIn(b"1 file", listing.data)
        manuals_page = self.client.get(f"/machines/{machine_id}/manuals")
        self.assertIn(b"View PDF", manuals_page.data)
        viewer = self.client.get(f"/manuals/{manual_id}/view")
        self.assertEqual(viewer.status_code, 200)
        self.assertIn(
            f'src="/manuals/{manual_id}/content"'.encode(),
            viewer.data,
        )
        pdf = self.client.get(f"/manuals/{manual_id}/content")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertIn("inline", pdf.headers["Content-Disposition"])
        self.assertNotIn("X-Frame-Options", pdf.headers)
        self.assertEqual(
            pdf.headers["Content-Security-Policy"],
            "frame-ancestors 'self'",
        )
        self.assertIn(b"%PDF-1.4", pdf.data)
        pdf.close()
        download = self.client.get(f"/manuals/{manual_id}/download")
        self.assertEqual(download.status_code, 200)
        self.assertIn(b"%PDF-1.4", download.data)
        self.assertIn("attachment", download.headers["Content-Disposition"])
        download.close()
        metadata_page = self.client.get(f"/machines/{machine_id}/manuals")
        edit = self.client.post(f"/manuals/{manual_id}/edit", data={
            "csrf_token": form_token(metadata_page),
            "title": "Updated Service Manual",
            "document_type": "Parts Manual",
        })
        self.assertEqual(edit.status_code, 302)
        listing = self.client.get(f"/machines/{machine_id}/manuals")
        self.assertIn(b"Updated Service Manual", listing.data)
        self.assertIn(b"Parts Manual", listing.data)
        remove = self.client.post(f"/manuals/{manual_id}/delete", data={
            "csrf_token": form_token(listing),
        })
        self.assertEqual(remove.status_code, 302)
        self.assertFalse(pdf_path.exists())

    def test_manual_upload_rejects_non_pdf_and_traversal_paths(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        page = self.client.get("/machines/new")
        self.client.post("/machines/new", data={
            "csrf_token": form_token(page),
            "machine_type": "Scrubber",
            "manufacturer": "Arclight",
            "model": "ArcClean",
        })
        with closing(sqlite3.connect(self.db_path)) as db:
            machine_id = db.execute("SELECT id FROM machines").fetchone()[0]
        manuals = self.client.get(f"/machines/{machine_id}/manuals")
        rejected = self.client.post(
            f"/machines/{machine_id}/manuals",
            data={
                "csrf_token": form_token(manuals),
                "title": "Not PDF",
                "document_type": "Service Manual",
                "manual": (io.BytesIO(b"not a pdf"), "fake.pdf"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(rejected.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM machine_manuals").fetchone()[0], 0
            )
            db.execute(
                """
                INSERT INTO machine_manuals
                    (machine_id, title, original_filename, stored_path)
                VALUES (?, 'Escape', 'escape.pdf', '../../outside.pdf')
                """,
                (machine_id,),
            )
            manual_id = db.execute(
                "SELECT id FROM machine_manuals"
            ).fetchone()[0]
        self.assertEqual(
            self.client.get(f"/manuals/{manual_id}/download").status_code,
            404,
        )

    def test_customer_summary_casefold_matches_repair_history(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    "INSERT INTO customers (customer_name, customer_key) VALUES (?, ?)",
                    ("Acme Service", "acme service"),
                )
                db.execute(
                    """
                    INSERT INTO repair_jobs (customer, manufacturer, model, received_date)
                    VALUES ('ACME SERVICE', 'Arclight', 'ArcClean', '2026-10-10')
                    """
                )
        response = self.client.get("/customers")
        self.assertIn(b"<td>1</td>", response.data)
        self.assertIn(b"2026-10-10", response.data)

    def test_admin_can_rename_customer_and_repair_history_follows(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    "INSERT INTO customers (customer_name, customer_key) VALUES (?, ?)",
                    ("Old Customer", "old customer"),
                )
                db.execute(
                    "INSERT INTO repair_jobs (customer, manufacturer, model) VALUES (?, ?, ?)",
                    ("OLD CUSTOMER", "Arclight", "ArcClean"),
                )
            customer_id = db.execute(
                "SELECT id FROM customers WHERE customer_name='Old Customer'"
            ).fetchone()[0]

        page = self.client.get(f"/customers/{customer_id}/edit")
        response = self.client.post(
            f"/customers/{customer_id}/edit",
            data={
                "csrf_token": form_token(page),
                "action": "rename",
                "customer_name": "Renamed Customer",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"/customers/{customer_id}", response.headers["Location"])
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT customer_name, customer_key FROM customers WHERE id=?",
                    (customer_id,),
                ).fetchone(),
                ("Renamed Customer", "renamed customer"),
            )
            self.assertEqual(
                db.execute("SELECT customer FROM repair_jobs").fetchone()[0],
                "Renamed Customer",
            )

    def test_admin_can_merge_customer_and_preserve_repair_history(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.executemany(
                    "INSERT INTO customers (customer_name, customer_key) VALUES (?, ?)",
                    [("Acme North", "acme north"), ("Acme Main", "acme main")],
                )
                db.executemany(
                    "INSERT INTO repair_jobs (customer, manufacturer, model) VALUES (?, ?, ?)",
                    [
                        ("ACME NORTH", "Arclight", "ArcClean"),
                        ("Acme North", "Tidewell", "TD30"),
                        ("Acme Main", "Stonefin", "Stone Scrub"),
                    ],
                )
            source_id = db.execute(
                "SELECT id FROM customers WHERE customer_name='Acme North'"
            ).fetchone()[0]
            target_id = db.execute(
                "SELECT id FROM customers WHERE customer_name='Acme Main'"
            ).fetchone()[0]

        page = self.client.get(f"/customers/{source_id}/edit")
        response = self.client.post(
            f"/customers/{source_id}/edit",
            data={
                "csrf_token": form_token(page),
                "action": "merge",
                "target_customer_id": str(target_id),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"/customers/{target_id}", response.headers["Location"])
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM customers").fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute(
                    "SELECT customer, COUNT(*) FROM repair_jobs GROUP BY customer"
                ).fetchone(),
                ("Acme Main", 3),
            )
        target_history = self.client.get(f"/customers/{target_id}")
        self.assertEqual(target_history.data.count(b'class="clickable-row"'), 3)

    def test_members_cannot_edit_or_merge_customers(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        self.create_account("technician", "DifferentMemberPass2026!")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    "INSERT INTO customers (customer_name, customer_key) VALUES (?, ?)",
                    ("Customer", "customer"),
                )
            customer_id = db.execute("SELECT id FROM customers").fetchone()[0]
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/"))})
        self.login("technician", "DifferentMemberPass2026!")
        self.assertEqual(self.client.get(f"/customers/{customer_id}/edit").status_code, 403)
        directory = self.client.get("/customers")
        self.assertNotIn(b"Edit / merge", directory.data)

    def test_post_without_csrf_token_is_rejected(self):
        response = self.client.post("/setup", data={
            "bootstrap_token": self.app.config["BOOTSTRAP_TOKEN"],
            "username": "attacker",
            "password": "SecurePassphrase2026!",
        })
        self.assertEqual(response.status_code, 400)

    def test_repeated_bad_passwords_are_throttled(self):
        page = self.client.get("/login")
        token = form_token(page)
        for _ in range(10):
            self.client.post("/login", data={
                "csrf_token": token,
                "username": "unknown-user",
                "password": "NotTheRightPassword2026!",
            })
        response = self.client.post("/login", data={
            "csrf_token": token,
            "username": "unknown-user",
            "password": "NotTheRightPassword2026!",
        })
        self.assertEqual(response.status_code, 429)

    def test_overlong_login_password_is_rejected_without_hashing(self):
        page = self.client.get("/login")
        with patch.object(webapp, "_hash_password") as hash_password:
            response = self.client.post("/login", data={
                "csrf_token": form_token(page),
                "username": "owner",
                "password": "x" * 1025,
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Username or password is incorrect", response.data)
        hash_password.assert_not_called()

    def test_login_request_body_has_a_small_route_specific_limit(self):
        page = self.client.get("/login")
        response = self.client.post("/login", data={
            "csrf_token": form_token(page),
            "username": "owner",
            "password": "x" * webapp.MAX_LOGIN_REQUEST_SIZE,
        })
        self.assertEqual(response.status_code, 413)

    def test_login_attempts_remove_expired_rows_globally(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "INSERT INTO web_login_limits "
                "(attempt_key, failures, window_started, blocked_until) "
                "VALUES ('expired-other-user', 10, ?, ?)",
                (webapp.time.time() - 1800, webapp.time.time() - 900),
            )
            db.commit()
        page = self.client.get("/login")
        response = self.client.post("/login", data={
            "csrf_token": form_token(page),
            "username": "new-user",
            "password": "NotTheRightPassword2026!",
        })
        self.assertEqual(response.status_code, 200)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM web_login_limits "
                    "WHERE attempt_key='expired-other-user'"
                ).fetchone()[0],
                0,
            )

    def test_password_change_revokes_other_signed_in_sessions(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        other_client = self.app.test_client()
        other_page = other_client.get("/login")
        other_client.post("/login", data={
            "csrf_token": form_token(other_page),
            "username": "owner",
            "password": "SecurePassphrase2026!",
        })
        self.assertEqual(other_client.get("/").status_code, 200)

        page = self.client.get("/account")
        changed = self.client.post("/account", data={
            "csrf_token": form_token(page),
            "current_password": "SecurePassphrase2026!",
            "new_password": "UpdatedPassphrase2026!",
            "confirm_password": "UpdatedPassphrase2026!",
        })
        self.assertEqual(changed.status_code, 302)
        self.assertEqual(other_client.get("/").status_code, 302)
        self.assertIn("/login", other_client.get("/").headers["Location"])

    def test_fresh_instance_creator_copies_accounts_once_without_records(self):
        source = Path(self.temp_dir.name) / "source.db"
        target_directory = Path(self.temp_dir.name) / "new_fresh"
        with closing(sqlite3.connect(source)) as db:
            db.execute("""
                CREATE TABLE web_users (
                    id INTEGER PRIMARY KEY,
                    username TEXT, password_hash TEXT, password_salt TEXT,
                    role TEXT, active INTEGER, created_at TEXT
                )
            """)
            db.execute(
                "INSERT INTO web_users VALUES (1, 'owner', 'hash', 'salt', 'admin', 1, 'today')"
            )
            db.execute("CREATE TABLE private_records (id INTEGER)")
            db.execute("INSERT INTO private_records VALUES (1)")
            db.commit()
        completed = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "create_fresh_instance.py"),
                "--source", str(source),
                "--target", str(target_directory),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("Created", completed.stdout)
        with closing(sqlite3.connect(target_directory / "benchslip.db")) as db:
            users = db.execute(
                "SELECT username, password_hash, role FROM web_users"
            ).fetchall()
            self.assertEqual(users, [("owner", "hash", "admin")])
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='private_records'"
            ).fetchone())
        rerun = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "create_fresh_instance.py"),
                "--source", str(source),
                "--target", str(target_directory),
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(rerun.returncode, 0)
        with closing(sqlite3.connect(target_directory / "benchslip.db")) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM repair_jobs").fetchone()[0], 0
            )

    def test_invalid_date_is_not_saved(self):
        self.setup_admin()
        self.login("owner", "SecurePassphrase2026!")
        page = self.client.get("/repairs/new")
        response = self.client.post("/repairs/new", data={
            "csrf_token": form_token(page),
            "customer": "Acme Service",
            "manufacturer": "Arclight",
            "model": "ArcClean",
            "received_date": "2026-99-99",
            "status": "Active",
            "repair_status": "Diagnosing",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"valid dates", response.data)

    def test_existing_repair_data_survives_additive_schema_migration(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    "INSERT INTO repair_jobs (customer, manufacturer, model, status) "
                    "VALUES ('Existing Customer', 'Arclight', 'ArcClean', 'Completed')"
                )
                db.execute("ALTER TABLE repair_jobs DROP COLUMN repair_status")
                db.execute("ALTER TABLE repair_jobs DROP COLUMN follow_up_date")
        create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret-key-that-is-long-enough-for-the-test",
            "DATABASE": str(self.db_path),
            "BOOTSTRAP_TOKEN": "setup-token-with-at-least-32-characters",
            "ENVIRONMENT": "development",
        })
        with closing(sqlite3.connect(self.db_path)) as db:
            customer, machine_model, status, workflow = db.execute(
                "SELECT customer, model, status, repair_status FROM repair_jobs"
            ).fetchone()
        self.assertEqual((customer, machine_model, status), (
            "Existing Customer", "ArcClean", "Completed"
        ))
        self.assertEqual(workflow, "OK to return")


if __name__ == "__main__":
    unittest.main()


class SalesmanViewTests(unittest.TestCase):
    """The Salesman build: a read-only, salesman-scoped cut of the app.

    Borrows WebAppTests' fixtures rather than subclassing it, so the tests
    in that class are not collected and run a second time here.
    """

    setUp = WebAppTests.setUp
    tearDown = WebAppTests.tearDown
    setup_admin = WebAppTests.setup_admin
    login = WebAppTests.login
    create_account = WebAppTests.create_account

    ADMIN_PASSWORD = "SecurePassphrase2026!"
    JACK_PASSWORD = "SalesmanPassphrase2026"

    def arrange_admin(self):
        self.setup_admin(password=self.ADMIN_PASSWORD)
        self.login("owner", self.ADMIN_PASSWORD)

    def make_salesman_account(self, username="salesman-RS", salesman="Riley Stone"):
        page = self.client.get("/users")
        return self.client.post("/users/new", data={
            "csrf_token": form_token(page),
            "username": username,
            "password": self.JACK_PASSWORD,
            "role": "member",
            "app_view": "salesman",
            "salesman": salesman,
        })

    def make_repair(self, customer, salesmen=()):
        page = self.client.get("/repairs/new")
        data = {
            "csrf_token": form_token(page),
            "customer": customer,
            "manufacturer": "Tidewell",
            "model": "TD30",
            "status": "Active",
            "repair_status": "Diagnosing",
            # A list value is how the test client sends a repeated field, which
            # is what the salesman checkboxes produce.
            "salesmen": list(salesmen),
        }
        response = self.client.post("/repairs/new", data=data)
        self.assertEqual(response.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(
                "SELECT id FROM repair_jobs WHERE customer=?", (customer,)
            ).fetchone()[0]

    def test_salesman_account_requires_a_salesman(self):
        self.arrange_admin()
        self.make_salesman_account(salesman="")
        with closing(sqlite3.connect(self.db_path)) as db:
            created = db.execute(
                "SELECT 1 FROM web_users WHERE username='salesman-RS'"
            ).fetchone()
        self.assertIsNone(created, "a salesman account with no salesman was created")

    def test_salesman_sees_only_their_own_repairs(self):
        self.arrange_admin()
        self.make_salesman_account()
        self.make_repair("Rileys Customer", salesmen=["Riley Stone"])
        self.make_repair("Morgans Customer", salesmen=["Morgan Hale"])
        self.make_repair("Nobodys Customer")
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})

        self.login("salesman-RS", self.JACK_PASSWORD)
        listing = self.client.get("/repairs")
        self.assertEqual(listing.status_code, 200)
        self.assertIn(b"Rileys Customer", listing.data)
        self.assertNotIn(b"Morgans Customer", listing.data)
        self.assertNotIn(b"Nobodys Customer", listing.data)

    def test_salesman_search_only_shows_assigned_repairs_and_allowed_pages(self):
        self.arrange_admin()
        self.make_salesman_account()
        shared = self.make_repair("Shared Customer", ["Riley Stone", "Morgan Hale"])
        other = self.make_repair("Other Customer", ["Morgan Hale"])
        self.make_repair("Unassigned Customer")
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})
        self.login("salesman-RS", self.JACK_PASSWORD)

        def links(query):
            results = self.client.get("/api/search", query_string={"q": query}).get_json()["results"]
            return [item["url"] for item in results]

        self.assertEqual(set(links("")), {"/repairs", "/account", "/messages", "/directory"})
        self.assertEqual(links("customer"), [f"/repairs/{shared}"])
        self.assertEqual(links("TD30"), [f"/repairs/{shared}"])
        self.assertEqual(links(f"#{other}"), [])
        self.assertEqual(links("new repair"), [])
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("UPDATE web_users SET salesman='' WHERE username='salesman-RS'")
            db.commit()
        self.assertEqual(links("customer"), [])

    def test_salesman_login_and_brand_land_on_repairs(self):
        self.arrange_admin()
        self.make_salesman_account()
        self.client.post(
            "/logout", data={"csrf_token": form_token(self.client.get("/repairs"))}
        )

        start = self.client.get("/")
        self.assertEqual(start.status_code, 302)
        login_page = self.client.get(start.headers["Location"])
        login = self.client.post(start.headers["Location"], data={
            "csrf_token": form_token(login_page),
            "username": "salesman-RS",
            "password": self.JACK_PASSWORD,
        })
        self.assertEqual(login.status_code, 302)
        self.assertTrue(login.headers["Location"].endswith("/repairs"))
        repairs = self.client.get(login.headers["Location"])
        self.assertEqual(repairs.status_code, 200)
        self.assertIn(b'class="brand" href="/repairs"', repairs.data)
        self.assertTrue(
            self.client.get("/login").headers["Location"].endswith("/repairs")
        )

    def test_a_repair_can_carry_two_salesmen(self):
        self.arrange_admin()
        self.make_salesman_account()
        self.make_repair("Shared Customer", salesmen=["Riley Stone", "Casey Brooks"])
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})
        self.login("salesman-RS", self.JACK_PASSWORD)
        self.assertIn(b"Shared Customer", self.client.get("/repairs").data)

    def test_salesman_cannot_open_or_export_another_salesmans_repair(self):
        self.arrange_admin()
        self.make_salesman_account()
        mine = self.make_repair("Rileys Customer", salesmen=["Riley Stone"])
        theirs = self.make_repair("Morgans Customer", salesmen=["Morgan Hale"])
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})

        self.login("salesman-RS", self.JACK_PASSWORD)
        self.assertEqual(self.client.get(f"/repairs/{mine}").status_code, 200)
        self.assertEqual(self.client.get(f"/repairs/{mine}/spreadsheet").status_code, 200)
        self.assertEqual(self.client.get(f"/repairs/{theirs}").status_code, 404)
        self.assertEqual(self.client.get(f"/repairs/{theirs}/spreadsheet").status_code, 404)

    def test_salesman_is_denied_every_endpoint_outside_the_allowlist(self):
        self.arrange_admin()
        self.make_salesman_account()
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})
        self.login("salesman-RS", self.JACK_PASSWORD)
        for path in ("/", "/machines", "/machines/new", "/parts-inventory/price-lists",
                     "/parts-inventory", "/customers", "/users", "/repairs/new"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 403)

    def test_salesman_cannot_create_or_edit_a_repair(self):
        self.arrange_admin()
        self.make_salesman_account()
        repair_id = self.make_repair("Rileys Customer", salesmen=["Riley Stone"])
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})

        self.login("salesman-RS", self.JACK_PASSWORD)
        detail = self.client.get(f"/repairs/{repair_id}")
        self.assertNotIn(b"/edit", detail.data)
        for path in ("/repairs/new", f"/repairs/{repair_id}/edit",
                     f"/repairs/{repair_id}/delete"):
            with self.subTest(path=path):
                posted = self.client.post(path, data={"customer": "Hijacked"})
                self.assertEqual(posted.status_code, 403)
        with closing(sqlite3.connect(self.db_path)) as db:
            hijacked = db.execute(
                "SELECT 1 FROM repair_jobs WHERE customer='Hijacked'"
            ).fetchone()
        self.assertIsNone(hijacked)

    def test_salesman_keeps_repairs_people_messages_and_account(self):
        self.arrange_admin()
        self.make_salesman_account()
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})
        self.login("salesman-RS", self.JACK_PASSWORD)
        for path in ("/repairs", "/directory", "/messages", "/account"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_admin_can_move_an_account_between_app_versions(self):
        self.arrange_admin()
        self.create_account("helper", "AnotherPassphrase2026")
        with closing(sqlite3.connect(self.db_path)) as db:
            user_id = db.execute(
                "SELECT id FROM web_users WHERE username='helper'"
            ).fetchone()[0]
        page = self.client.get("/users")
        self.client.post(f"/users/{user_id}/app-view", data={
            "csrf_token": form_token(page),
            "app_view": "salesman",
            "salesman": "Casey Brooks",
        })
        with closing(sqlite3.connect(self.db_path)) as db:
            view, salesman = db.execute(
                "SELECT app_view, salesman FROM web_users WHERE id=?", (user_id,)
            ).fetchone()
        self.assertEqual((view, salesman), ("salesman", "Casey Brooks"))

    def test_current_admin_app_view_is_read_only_without_signing_them_out(self):
        self.arrange_admin()
        with closing(sqlite3.connect(self.db_path)) as db:
            owner_id = db.execute(
                "SELECT id FROM web_users WHERE username='owner'"
            ).fetchone()[0]
        page = self.client.get("/users")
        self.assertIn(b"Repair centre", page.data)
        self.assertNotIn(
            f'action="/users/{owner_id}/app-view"'.encode(), page.data
        )

        response = self.client.post(f"/users/{owner_id}/app-view", data={
            "csrf_token": form_token(page),
            "app_view": "repair_center",
            "salesman": "",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/users").status_code, 200)

    def attach_photo(self, repair_id, caption):
        page = self.client.get(f"/repairs/{repair_id}")
        posted = self.client.post(
            f"/repairs/{repair_id}/attachments",
            data={
                "csrf_token": form_token(page),
                "caption": caption,
                "attachments": (
                    io.BytesIO(bytes((0xFF, 0xD8, 0xFF)) + b"photo bytes"),
                    "photo.jpg",
                ),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(posted.status_code, 302)
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(
                "SELECT id FROM web_attachments WHERE caption=?", (caption,)
            ).fetchone()[0]

    def test_salesman_sees_and_downloads_photos_on_their_own_repairs(self):
        self.arrange_admin()
        self.make_salesman_account()
        mine = self.make_repair("Rileys Customer", salesmen=["Riley Stone"])
        my_photo = self.attach_photo(mine, "Cracked housing")
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})

        self.login("salesman-RS", self.JACK_PASSWORD)
        detail = self.client.get(f"/repairs/{mine}")
        self.assertIn(b"Repair photos and files", detail.data)
        self.assertIn(b"Cracked housing", detail.data)
        self.assertEqual(
            self.client.get(f"/attachments/{my_photo}/view").status_code, 200
        )
        self.assertEqual(
            self.client.get(f"/attachments/{my_photo}/download").status_code, 200
        )

    def test_salesman_cannot_reach_photos_on_other_repairs_or_machines(self):
        self.arrange_admin()
        self.make_salesman_account()
        theirs = self.make_repair("Morgans Customer", salesmen=["Morgan Hale"])
        untagged = self.make_repair("Nobodys Customer")
        their_photo = self.attach_photo(theirs, "Not for Jack")
        untagged_photo = self.attach_photo(untagged, "Also not for Jack")
        with closing(sqlite3.connect(self.db_path)) as db:
            with db:
                db.execute(
                    "INSERT INTO machines (machine_type, manufacturer, model) "
                    "VALUES ('Scrubber', 'Arclight', 'ArcClean')"
                )
            machine_id = db.execute("SELECT id FROM machines").fetchone()[0]
        library = self.client.get(f"/machines/{machine_id}/manuals")
        self.client.post(
            f"/machines/{machine_id}/attachments",
            data={
                "csrf_token": form_token(library),
                "caption": "Machine photo",
                "attachments": (
                    io.BytesIO(
                        bytes((0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A))
                        + b"machine"
                    ),
                    "machine.png",
                ),
            },
            content_type="multipart/form-data",
        )
        with closing(sqlite3.connect(self.db_path)) as db:
            machine_photo = db.execute(
                "SELECT id FROM web_attachments WHERE attachment_type='machine'"
            ).fetchone()[0]
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})

        self.login("salesman-RS", self.JACK_PASSWORD)
        for attachment_id, label in (
            (their_photo, "another salesman's repair"),
            (untagged_photo, "an untagged repair"),
            (machine_photo, "a machine"),
        ):
            with self.subTest(source=label):
                self.assertEqual(
                    self.client.get(f"/attachments/{attachment_id}/view").status_code,
                    404,
                )
                self.assertEqual(
                    self.client.get(f"/attachments/{attachment_id}/download").status_code,
                    404,
                )

    def test_salesman_cannot_upload_or_delete_photos(self):
        self.arrange_admin()
        self.make_salesman_account()
        mine = self.make_repair("Rileys Customer", salesmen=["Riley Stone"])
        my_photo = self.attach_photo(mine, "Cracked housing")
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})

        self.login("salesman-RS", self.JACK_PASSWORD)
        detail = self.client.get(f"/repairs/{mine}")
        self.assertNotIn(b"Attach files", detail.data)
        self.assertNotIn(b"Remove</button>", detail.data)
        self.assertEqual(
            self.client.post(f"/repairs/{mine}/attachments", data={}).status_code, 403
        )
        self.assertEqual(
            self.client.post(f"/attachments/{my_photo}/delete", data={}).status_code, 403
        )
        with closing(sqlite3.connect(self.db_path)) as db:
            still_there = db.execute(
                "SELECT 1 FROM web_attachments WHERE id=?", (my_photo,)
            ).fetchone()
        self.assertIsNotNone(still_there)

    def test_only_admins_can_change_which_version_an_account_sees(self):
        self.arrange_admin()
        self.create_account("helper", "AnotherPassphrase2026")
        with closing(sqlite3.connect(self.db_path)) as db:
            user_id = db.execute(
                "SELECT id FROM web_users WHERE username='helper'"
            ).fetchone()[0]
        self.client.post("/logout", data={"csrf_token": form_token(self.client.get("/repairs"))})

        self.login("helper", "AnotherPassphrase2026")
        page = self.client.get("/account")
        response = self.client.post(f"/users/{user_id}/app-view", data={
            "csrf_token": form_token(page),
            "app_view": "repair_center",
            "salesman": "",
        })
        self.assertEqual(response.status_code, 403)


class TodoListTests(unittest.TestCase):
    """The shop to-do list and board moves, always behind a normal sign-in."""

    setUp = WebAppTests.setUp
    tearDown = WebAppTests.tearDown
    setup_admin = WebAppTests.setup_admin
    login = WebAppTests.login
    create_account = WebAppTests.create_account

    def sign_in_admin(self):
        self.login("owner", self.setup_admin())

    def test_everything_needs_a_sign_in(self):
        self.setup_admin()
        # A leftover switch from older versions must not open the app.
        with patch.dict(os.environ, {"BENCHSLIP_LOCAL_NO_LOGIN": "1"}):
            app = create_app({
                "TESTING": True, "DATABASE": str(self.db_path), "SECRET_KEY": "x" * 40,
            })
        for address in ("/", "/repairs", "/customers", "/directory"):
            response = app.test_client().get(address)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login", response.headers["Location"])

    def test_dashboard_todo_list_shows_ticks_adds_and_saves(self):
        self.sign_in_admin()
        todo_file = self.db_path.parent / "todo.md"
        self.assertEqual(self.app.config["TODO_FILE"], str(todo_file.resolve()))
        todo_file.write_bytes(
            b"# Order parts **ORDERED**\r\n\r\n\\-Brush\r\n- [ ] Call vendor\r\nPlain <b>line</b>\r\n"
        )
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"To-do list", page.data)
        self.assertIn(b"Order parts <strong>ORDERED</strong>", page.data)
        self.assertIn(b'<p class="todo-bullet">Brush</p>', page.data)
        self.assertIn(b"Plain &lt;b&gt;line&lt;/b&gt;", page.data)
        self.assertIn(b'aria-checked="false"', page.data)

        token = form_token(page)
        ticked = self.client.post("/todo/toggle", data={
            "csrf_token": token, "line": "3", "raw": "- [ ] Call vendor",
        })
        self.assertEqual(ticked.status_code, 302)
        self.assertIn(b"- [x] Call vendor\r\n", todo_file.read_bytes())
        stale = self.client.post("/todo/toggle", data={
            "csrf_token": token, "line": "3", "raw": "- [ ] Call vendor",
        })
        self.assertEqual(stale.status_code, 302)
        self.assertIn(b"- [x] Call vendor", todo_file.read_bytes())

        self.client.post("/todo/add", data={"csrf_token": token, "item": "  Order   pads "})
        text = todo_file.read_bytes()
        self.assertTrue(text.endswith(b"Plain <b>line</b>\r\n\r\n- [ ] Order pads\r\n"))

        self.client.post("/todo/save", data={"csrf_token": token, "content": "New list\nLine 2"})
        self.assertEqual(todo_file.read_bytes(), b"New list\r\nLine 2\r\n")
        backups = list((self.db_path.parent / "todo-backups").glob("todo-*.md"))
        self.assertEqual(len(backups), 3)
        self.assertIn(b"- [ ] Order pads", max(backups).read_bytes())
        self.assertEqual(self.client.post("/todo/save", data={"content": "x"}).status_code, 400)

    def test_todo_list_starts_empty_and_is_for_admins_only(self):
        self.sign_in_admin()
        page = self.client.get("/")
        self.assertIn(b"To-do list", page.data)
        self.assertFalse((self.db_path.parent / "todo.md").exists())
        self.create_account("helper", "DifferentMemberPass2026!")
        self.client.post("/logout", data={"csrf_token": form_token(page)})
        self.login("helper", "DifferentMemberPass2026!")
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b"To-do list", page.data)
        titles = [item["title"] for item in self.client.get("/api/search").json["results"]]
        self.assertNotIn("To-do list", titles)
        response = self.client.post("/todo/add", data={
            "csrf_token": form_token(page), "item": "x",
        })
        self.assertEqual(response.status_code, 403)

    def test_board_moves_a_card_without_a_page_reload(self):
        self.sign_in_admin()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "INSERT INTO repair_jobs (customer, received_date, status, repair_status) "
                "VALUES ('Board Customer', '2026-12-01', 'Active', 'Diagnosing')"
            )
            repair_id = db.execute("SELECT id FROM repair_jobs").fetchone()[0]
            db.commit()
        page = self.client.get("/")
        moved = self.client.post(
            f"/repairs/{repair_id}/workflow-status",
            data={"csrf_token": form_token(page), "repair_status": "Parts on way"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(moved.status_code, 204)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("SELECT repair_status FROM repair_jobs WHERE id=?", (repair_id,)).fetchone()[0],
                "Parts on way",
            )
