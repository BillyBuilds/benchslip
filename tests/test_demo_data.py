"""Exercise the command in a disposable copy, never against the developer's data."""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]


class DemoDataTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.data = self.root / "data-demo"
        self.data.mkdir()
        self.db = self.data / "benchslip.db"
        self.todo = self.data / "todo.md"
        (self.root / "tools").mkdir()
        shutil.copyfile(PROJECT / "tools/make_demo_data.py", self.root / "tools/make_demo_data.py")
        shutil.copyfile(PROJECT / "webapp.py", self.root / "webapp.py")

    def run_seed(self):
        return subprocess.run(
            [sys.executable, "tools/make_demo_data.py"], cwd=self.root,
            env={**os.environ, "BENCHSLIP_ENV": "development", "BENCHSLIP_DATA_DIR": str(self.root / "other")},
            text=True, capture_output=True, timeout=30,
        )

    def test_leaves_the_real_workspace_alone(self):
        real = self.root / "data"
        real.mkdir()
        (real / "benchslip.db").write_bytes(b"Real records")
        result = self.run_seed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path.name for path in real.iterdir()], ["benchslip.db"])
        self.assertEqual((real / "benchslip.db").read_bytes(), b"Real records")

    def test_refuses_existing_jobs_without_migrating_anything(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE repair_jobs (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO repair_jobs VALUES (22)")
        before = self.db.read_bytes()
        result = self.run_seed()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("repair_jobs already contains records", result.stderr)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse(self.todo.exists())

    def test_refuses_to_replace_an_existing_to_do_list(self):
        self.todo.write_text("Keep this", encoding="utf-8")
        result = self.run_seed()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("to-do list already exists", result.stderr)
        self.assertEqual(self.todo.read_text(encoding="utf-8"), "Keep this")
        self.assertFalse(self.db.exists())

    def test_existing_file_rolls_back_new_records_and_new_files(self):
        folder = self.data / "manuals"
        folder.mkdir()
        existing = folder / "demo-R36.pdf"
        existing.write_bytes(b"Existing PDF")
        result = self.run_seed()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(existing.name, result.stderr)
        self.assertEqual(list(folder.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"Existing PDF")
        self.assertFalse(self.todo.exists())
        with closing(sqlite3.connect(self.db)) as db:
            for table in ("web_users", "customers", "machines", "repair_jobs", "machine_manuals"):
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone())

    def test_populates_an_empty_copy_once(self):
        result = self.run_seed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "other").exists())
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            rows = db.execute("SELECT repair_status, COUNT(*) FROM repair_jobs WHERE status='Active' GROUP BY repair_status")
            self.assertEqual([count for _, count in rows], [5] * 6)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM repair_jobs WHERE status='Completed'").fetchone()[0], 3)
            for table in ("customers", "parts_inventory", "machines", "repair_job_parts", "repair_salesmen"):
                self.assertIsNotNone(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone())
            for table in ("machine_manuals", "web_attachments", "inventory_price_lists"):
                files = db.execute(f"SELECT stored_path FROM {table}").fetchall()
                self.assertTrue(files)
                for path, in files:
                    pdf = (self.data / path).read_bytes()
                    self.assertTrue(pdf.startswith(b"%PDF-"))
                    self.assertIn(b"FICTIONAL", pdf)
        login = (self.data / "demo-login.txt").read_text(encoding="utf-8")
        self.assertIn("Demo.Admin", login)
        self.assertIn("Fictional", self.todo.read_text(encoding="utf-8"))
        repeat = self.run_seed()
        self.assertNotEqual(repeat.returncode, 0)
        self.assertIn("repair_jobs already contains records", repeat.stderr)
