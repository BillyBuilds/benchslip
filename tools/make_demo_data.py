"""Fill data-demo/ with a made-up repair shop. `python run.py --demo` runs this for you."""

import os
import secrets
import sqlite3
import sys
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

CUSTOMERS = (
    "Harbor Labs", "Pinegate", "Kestrel Foods", "Ember Hall", "Beacon Mill",
    "Cloudline Ice", "Dunewick", "Cedar Forge", "Quarry North", "Bowline Gym",
    "Copper Park", "Marlowe Hall", "Saltbox Works", "Bluecap", "Haven Market",
    "Echo Arena", "Flint Hotel", "Orchard West", "Alder Ridge", "Skyline East",
)

# Brand, model, type, reported issue, diagnosis, part, cost and list price.
MACHINES = (
    ("Arclight", "AX 24", "Scrubber", "Leaves a wet trail on turns.",
     "Split in the pickup hose.", "Recovery hose", 23.50, 46.00),
    ("Tidewell", "R36", "Rider scrubber", "Streaks across the loading dock.",
     "Rear blade worn through at both ends.", "Rear squeegee blade", 54.00, 82.00),
    ("Ironbay", "S80", "Sweeper", "Side broom stalls under load.",
     "Drive belt slipping.", "Broom drive belt", 17.75, 32.50),
    ("Lumenox", "B20", "Burnisher", "Pad wobbles at full speed.",
     "Pad driver out of round.", "Pad driver", 88.20, 124.50),
    ("Westarc", "C14", "Extractor", "Uneven spray at the wand.",
     "Spray jet cracked at the tip.", "Brass spray jet", 9.75, 16.95),
    ("Tidewell", "M18", "Scrubber", "Brush cuts out on rough floors.",
     "Intermittent contact at the switch.", "Brush switch", 18.00, 29.90),
    ("Stonefin", "V12", "Vacuum", "Low suction with a fresh bag.",
     "Air leak at the lid.", "Lid gasket", 8.60, 18.25),
    ("Arclight", "AX 32", "Rider scrubber", "Solution keeps flowing at rest.",
     "Valve stuck open.", "Solution valve", 42.80, 66.40),
    ("Westarc", "P17", "Polisher", "Shakes when moving left.",
     "Wheel hub badly worn.", "Transport wheel", 28.35, 49.50),
    ("Ironbay", "S48", "Sweeper", "Blows dust into the aisle.",
     "Filter torn along the seam.", "Panel filter", 38.00, 79.00),
    ("Stonefin", "V8", "Vacuum", "High whistle at the wand.",
     "Loose fit at the cuff.", "Hose cuff", 6.90, 12.50),
)

TODO = """- [ ] Call **Pinegate** for quote approval
- [ ] Order the S80 drive belt
- [ ] Check delivery date for Ember Hall
- [x] Test the M18 before pickup
Fictional demo list
"""


def check_empty(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for name in ("repair_jobs", "customers", "machines", "machine_manuals", "parts_inventory",
                 "repair_job_parts", "repair_inventory_usage", "inventory_price_lists",
                 "web_conversations", "web_attachments", "demo_data_records"):
        if name in tables and db.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone():
            raise ValueError(f"{name} already contains records. Use an empty demo database.")


def sample_pdf(title, *lines):
    """One page of fictional reference material using the PDF built-in font."""
    stream = f"BT /F 11 Tf 52 730 Td (FICTIONAL   /   DEMO) Tj 0 -42 Td /F 22 Tf ({title}) Tj /F 13 Tf"
    for line in lines:
        stream += f" 0 -32 Td ({line}) Tj"
    stream += " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        "/Resources << /Font << /F 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
    ]
    pdf = "%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{number} 0 obj\n{obj}\nendobj\n"
    start = len(pdf)
    pdf += "xref\n0 6\n0000000000 65535 f \n"
    pdf += "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    pdf += f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n"
    return pdf.encode("ascii")


def add_team(db, webapp, files):
    logins = []

    def user(name, role="member", salesman=""):
        # Passwords are random on every computer. None ships with the code.
        password = secrets.token_hex(2) + "-" + secrets.token_hex(6) + "-a1"
        logins.append(f"    {name:<12} {password}")
        hashed, salt = webapp._hash_password(password)
        return db.execute("""
            INSERT INTO web_users (username, role, app_view, salesman, password_hash, password_salt)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (name, role, "salesman" if salesman else "repair_center", salesman, hashed, salt)).lastrowid

    desk = user("Demo.Admin", "admin")
    user("Demo.Sales", salesman=webapp.SALESMEN[0])
    bench = user("Demo.Bench")
    chat = db.execute("INSERT INTO web_conversations (kind, created_by) VALUES ('direct', ?)", (bench,)).lastrowid
    db.executemany("INSERT INTO web_conversation_members (conversation_id, user_id) VALUES (?, ?)",
                   [(chat, desk), (chat, bench)])
    db.execute("INSERT INTO web_messages (conversation_id, sender_id, body) VALUES (?, ?, ?)",
               (chat, bench, "Demo job D-4206 passed its floor test. Can you arrange pickup with Cloudline Ice?"))
    files["demo-login.txt"] = (
        "Demo sign-ins (username, password):\n\n" + "\n".join(logins)
        + "\n\nDemo.Admin sees everything. Demo.Sales sees only its own repairs.\n"
    ).encode("utf-8")
    return desk


def add_catalog(db, desk, files):
    prices = []
    for i, (brand, model, kind, issue, diagnosis, part, cost, price) in enumerate(MACHINES, 1):
        machine = db.execute("""
            INSERT INTO machines (nickname, manufacturer, model, machine_type, notes) VALUES (?, ?, ?, ?, ?)
        """, (f"{model} [Demo]", brand, model, kind, "Fictional demo machine.")).lastrowid
        number = f"D-{100 + i}"
        db.execute("""
            INSERT INTO parts_inventory (part_number, part_name, brand, machine, supplier, notes,
                                         quantity_on_hand, our_cost, list_price)
            VALUES (?, ?, ?, ?, 'Northstar [Demo]', 'Fictional demo part.', ?, ?, ?)
        """, (number, part, brand, model, i + 2, cost, price))
        if brand == "Arclight":
            prices.append(f"{number}   /   {model}   /   {part}   /   ${price:.2f}")
        title = f"{brand} {model} service guide [Demo]"
        filename = f"demo-{model.replace(' ', '-')}.pdf"
        path = f"manuals/{filename}"
        files[path] = sample_pdf(title, f"Symptom: {issue}", f"Example finding: {diagnosis}",
                                 f"Part reference: {number} - {part}", "Sample only. Do not use for service.")
        db.execute("""
            INSERT INTO machine_manuals (machine_id, title, original_filename, stored_path)
            VALUES (?, ?, ?, ?)
        """, (machine, title, filename, path))

    path = "price_lists/demo-arclight.pdf"
    files[path] = sample_pdf("Arclight parts price list [Demo]", *prices)
    db.execute("""
        INSERT INTO inventory_price_lists (brand, title, original_filename, stored_path, size_bytes, uploaded_by)
        VALUES ('Arclight', 'Arclight parts [Demo]', 'demo-arclight.pdf', ?, ?, ?)
    """, (path, len(files[path]), desk))


def add_repairs(db, webapp, desk, files):
    today = date.today()
    customers = [name + " [Demo]" for name in CUSTOMERS]
    db.executemany("INSERT INTO customers (customer_name, customer_key, labor_rate) VALUES (?, ?, ?)",
                   [(name, name.casefold(), "85.00" if i % 4 == 1 else "") for i, name in enumerate(customers)])
    # Five rounds through the board, followed by three completed jobs.
    ages = (9, 36, 14, 27, 17, 20, 7, 22, 9, 14, 12, 11, 5, 10, 8, 9, 8, 7,
            2, 6, 5, 8, 3, 5, 0, 2, 3, 5, 2, 4, 38, 21, 13)
    notes = ("Call before ordering", "Send estimate by email", "Keep original parts",
             "Pickup at dock 3", "Keep wand with unit", "Morning pickup only")
    for i, age in enumerate(ages):
        complete = i >= 30
        stage = 5 if complete else i % 6
        index = i % len(MACHINES)
        brand, model, kind, issue, diagnosis, part, cost, price = MACHINES[index]
        received = today - timedelta(days=age)
        follow_up = ""
        if i in (1, 3, 8):
            follow_up = (today - timedelta(days=2)).isoformat()
        elif stage in (1, 2, 3):
            follow_up = (today + timedelta(days=1)).isoformat()
        repair = db.execute("""
            INSERT INTO repair_jobs (customer, slip_number, received_date, created_at, machine_type,
                manufacturer, model, serial_number, problem, diagnosis, notes, status, repair_status,
                labor_hours, follow_up_date, repairs_performed, final_test, completed_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (customers[i % len(customers)], f"D-{4201+i}", received.isoformat(), f"{received} 08:30:00",
              kind, brand, model, f"DEMO-{7301+i}", issue, diagnosis if stage else "",
              notes[i % 6] if i < 6 else "", "Completed" if complete else "Active",
              webapp.WORKFLOW_STATES[stage], f"{(i % 5 + 2) / 2:.2f}" if stage else "", follow_up,
              f"Replaced {part.lower()}." if stage == 5 else "", "Floor test passed." if stage == 5 else "",
              (received + timedelta(days=6)).isoformat() if complete else "")).lastrowid
        salesman = webapp.SALESMEN[0 if i in (1, 5) else i % len(webapp.SALESMEN)]
        db.execute("INSERT INTO repair_salesmen (repair_id, salesman) VALUES (?, ?)", (repair, salesman))
        if stage:
            number = f"D-{101+index}"
            db.execute("""
                INSERT INTO repair_job_parts (repair_job_id, part_number, part_name, quantity, our_cost, list_price)
                VALUES (?, ?, ?, 1, ?, ?)
            """, (repair, number, part, cost, price))
            webapp._sync_repair_inventory(db, repair, [{"part_number": number, "quantity": 1}], [])
        if i == 1:
            path = "attachments/demo-inspection.pdf"
            files[path] = sample_pdf("D-4202 inspection [Demo]", issue, diagnosis)
            db.execute("""
                INSERT INTO web_attachments (attachment_type, parent_id, uploaded_by, original_filename,
                    stored_path, mime_type, size_bytes, caption)
                VALUES ('repair', ?, ?, 'demo-inspection.pdf', ?, 'application/pdf', ?, 'Demo inspection')
            """, (repair, desk, path, len(files[path])))


def seed(root):
    data = root / "data-demo"
    data.mkdir(exist_ok=True)
    database = data / "benchslip.db"
    if database.resolve() != database:
        raise ValueError("Use this project's own data-demo folder and database.")
    if database.exists():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            check_empty(db)
    if (data / "todo.md").exists():
        raise ValueError("A to-do list already exists. It has been left untouched.")

    # Import only after checking the target. webapp initializes its database on import.
    os.environ["BENCHSLIP_DATA_DIR"] = str(data)
    sys.path.insert(0, str(ROOT))
    import webapp

    if Path(webapp.app.config["DATABASE"]) != database:
        raise ValueError("Run this script on its own.")
    files = {"todo.md": TODO.encode("utf-8")}
    created = []
    try:
        with closing(sqlite3.connect(database)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            check_empty(db)
            desk = add_team(db, webapp, files)
            add_catalog(db, desk, files)
            add_repairs(db, webapp, desk, files)
            for relative_path, content in files.items():
                target = data / relative_path
                if target.resolve() != target:
                    raise ValueError("Use the demo workspace's own file storage.")
                target.parent.mkdir(exist_ok=True)
                with target.open("xb") as output:
                    created.append(target)
                    output.write(content)
    except Exception:
        for target in created:
            target.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    try:
        seed(ROOT)
    except (ValueError, OSError, sqlite3.Error) as error:
        sys.exit(f"Demo data was not added. {error}")
    print("Created 30 active and 3 completed fictional repairs, reference files and a demo to-do list.")
