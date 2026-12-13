"""
database.py - everything that touches the SQLite database lives in this file.

The other files (server.py, dashboard.py, camera.py) never write SQL.
They just call the functions below.

Nothing about students, tags or venues is hardcoded here. All of that
comes from the database (loaded from a CSV with import_students_csv).
"""

import csv
import os
import sqlite3
import time
from contextlib import contextmanager

DB_PATH = os.environ.get("EXAM_DB", "exam_monitor.db")

# Values used the first time the database is created.
# After that, they live in the 'settings' table and can be changed
# from the dashboard (for example, current_venue or monitoring_on).
DEFAULT_SETTINGS = {
    "current_venue": "VENUE1",     # which exam venue this setup is running in
    "monitoring_on": "0",          # "1" = ESP32 is monitoring, "0" = off
    "monitored_uid": "",           # the one tag the ESP32 is watching right now
    "missing_after_seconds": "3",  # no reading for this long = tag moved away
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS venues (
    venue_id TEXT PRIMARY KEY,
    name     TEXT
);

CREATE TABLE IF NOT EXISTS students (
    roll_no    TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    department TEXT,
    venue_id   TEXT NOT NULL REFERENCES venues(venue_id)
);

CREATE TABLE IF NOT EXISTS tags (
    uid     TEXT PRIMARY KEY,
    roll_no TEXT NOT NULL REFERENCES students(roll_no)
);

CREATE TABLE IF NOT EXISTS scans (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    uid     TEXT NOT NULL,
    seen_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scans_uid_time ON scans(uid, seen_at);

CREATE TABLE IF NOT EXISTS alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    source     TEXT NOT NULL,   -- 'rfid' or 'camera'
    uid        TEXT,
    message    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# ----------------------------------------------------------------------
# Basics
# ----------------------------------------------------------------------

@contextmanager
def get_conn():
    """Open a short-lived connection, commit on success, always close."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # lets several programs share the file
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    """Create the tables and default settings. Safe to call many times."""
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )


def normalize_uid(uid):
    """'a1:b2 c3-d4' -> 'A1B2C3D4' so tags always compare the same way."""
    return "".join(ch for ch in str(uid).upper() if ch.isalnum())


def get_setting(key):
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key, value):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


# ----------------------------------------------------------------------
# Loading students and tags (no hardcoding: it all comes from a CSV)
# ----------------------------------------------------------------------

def import_students_csv(path):
    """
    Load students and their tags from a CSV file with these columns:
        roll_no, name, department, venue_id, tag_uid
    Running it again updates existing rows. Returns the number of rows read.
    """
    count = 0
    with open(path, newline="", encoding="utf-8") as f, get_conn() as conn:
        for row in csv.DictReader(f):
            venue = row["venue_id"].strip()
            roll_no = row["roll_no"].strip()
            conn.execute("INSERT OR IGNORE INTO venues (venue_id, name) VALUES (?, ?)",
                         (venue, venue))
            conn.execute(
                "INSERT INTO students (roll_no, name, department, venue_id) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(roll_no) DO UPDATE SET "
                "name = excluded.name, department = excluded.department, "
                "venue_id = excluded.venue_id",
                (roll_no, row["name"].strip(), row["department"].strip(), venue),
            )
            uid = normalize_uid(row["tag_uid"])
            if uid:
                conn.execute(
                    "INSERT INTO tags (uid, roll_no) VALUES (?, ?) "
                    "ON CONFLICT(uid) DO UPDATE SET roll_no = excluded.roll_no",
                    (uid, roll_no),
                )
            count += 1
    return count


# ----------------------------------------------------------------------
# Monitoring controls (used by the dashboard)
# ----------------------------------------------------------------------

def set_monitoring(on):
    """Turn monitoring on or off."""
    set_setting("monitoring_on", "1" if on else "0")


def set_monitored_tag(uid):
    """
    Point the ESP32 at one tag. There is only one monitored tag at a time,
    so the previously monitored student is automatically switched off.
    """
    set_setting("monitored_uid", normalize_uid(uid))


# ----------------------------------------------------------------------
# Data coming in (used by server.py and camera.py)
# ----------------------------------------------------------------------

def record_scan(uid, now=None):
    """Called each time the ESP32 reports it can see a tag."""
    now = time.time() if now is None else now
    with get_conn() as conn:
        conn.execute("INSERT INTO scans (uid, seen_at) VALUES (?, ?)",
                     (normalize_uid(uid), now))


def add_alert(source, message, uid=None, now=None):
    """Store a warning, e.g. source='camera', message='Head turned away'."""
    now = time.time() if now is None else now
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO alerts (created_at, source, uid, message) VALUES (?, ?, ?, ?)",
            (now, source, normalize_uid(uid) if uid else None, message),
        )


# ----------------------------------------------------------------------
# Data going out (used by dashboard.py)
# ----------------------------------------------------------------------

def verify_tag(uid):
    """
    Is this tag valid for the venue we are running in?
    Invalid if it is unknown, or if its student belongs to another venue.
    """
    uid = normalize_uid(uid)
    current_venue = get_setting("current_venue")
    with get_conn() as conn:
        row = conn.execute(
            "SELECT s.roll_no, s.name, s.department, s.venue_id "
            "FROM tags t JOIN students s ON s.roll_no = t.roll_no "
            "WHERE t.uid = ?",
            (uid,),
        ).fetchone()

    if row is None:
        return {"uid": uid, "valid": False,
                "reason": "Unknown tag (not registered)", "student": None}
    student = dict(row)
    if student["venue_id"] != current_venue:
        return {"uid": uid, "valid": False,
                "reason": f"Student belongs to another venue ({student['venue_id']})",
                "student": student}
    return {"uid": uid, "valid": True,
            "reason": "Registered for this venue", "student": student}


def _tag_status(monitored_uid, now):
    """Work out OK/SUS for the tag the ESP32 is watching."""
    timeout = float(get_setting("missing_after_seconds"))
    cutoff = now - timeout
    with get_conn() as conn:
        mine = conn.execute(
            "SELECT 1 FROM scans WHERE uid = ? AND seen_at >= ? LIMIT 1",
            (monitored_uid, cutoff),
        ).fetchone()
        if mine:
            return "OK", "Tag detected"
        other = conn.execute(
            "SELECT uid FROM scans WHERE seen_at >= ? ORDER BY seen_at DESC LIMIT 1",
            (cutoff,),
        ).fetchone()
    if other:
        return "SUS", f"A different tag is on the reader ({other['uid']})"
    return "SUS", "Tag moved away from the reader"


def get_status_rows(now=None):
    """
    One row per student in the current venue, for the main dashboard tab:
        roll_no, name, uid, monitored (True/False), status, reason
    status is 'OK' or 'SUS' for the monitored student, and '-' for the rest.
    """
    now = time.time() if now is None else now
    current_venue = get_setting("current_venue")
    monitoring_on = get_setting("monitoring_on") == "1"
    monitored_uid = get_setting("monitored_uid")

    with get_conn() as conn:
        students = conn.execute(
            "SELECT s.roll_no, s.name, t.uid FROM students s "
            "LEFT JOIN tags t ON t.roll_no = s.roll_no "
            "WHERE s.venue_id = ? ORDER BY s.roll_no",
            (current_venue,),
        ).fetchall()

    rows = []
    for s in students:
        monitored = bool(monitoring_on and s["uid"] and s["uid"] == monitored_uid)
        if monitored:
            status, reason = _tag_status(s["uid"], now)
        else:
            status, reason = "-", "Not being monitored"
        rows.append({"roll_no": s["roll_no"], "name": s["name"], "uid": s["uid"],
                     "monitored": monitored, "status": status, "reason": reason})
    return rows


def list_students(venue_id=None):
    """All students (optionally one venue) with their tag, for the verification tab."""
    query = ("SELECT s.roll_no, s.name, s.department, s.venue_id, t.uid "
             "FROM students s LEFT JOIN tags t ON t.roll_no = s.roll_no")
    args = ()
    if venue_id:
        query += " WHERE s.venue_id = ?"
        args = (venue_id,)
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(query + " ORDER BY s.roll_no", args)]


def recent_scans_verified(limit=20):
    """Latest distinct tags seen by the reader, each with its valid/invalid result."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT uid, MAX(seen_at) AS last_seen FROM scans "
            "GROUP BY uid ORDER BY last_seen DESC LIMIT ?",
            (limit,),
        ).fetchall()
    results = []
    for r in rows:
        info = verify_tag(r["uid"])
        info["last_seen"] = r["last_seen"]
        results.append(info)
    return results


def recent_alerts(limit=20):
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT created_at, source, uid, message FROM alerts "
            "ORDER BY created_at DESC LIMIT ?", (limit,))]


# ----------------------------------------------------------------------
# Quick self-test: run `python database.py` to see it working.
# Uses its own throwaway database file, not your real one.
# ----------------------------------------------------------------------

if __name__ == "__main__":
    DB_PATH = "demo_exam_monitor.db"
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)

    init_db()
    csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "students_sample.csv")
    print("Rows imported:", import_students_csv(csv_path))

    set_monitored_tag("A1B2C3D4")
    set_monitoring(True)

    t = 1000.0
    record_scan("A1B2C3D4", now=t)
    print("\n1s after scanning the right tag:")
    print(" ", [r for r in get_status_rows(now=t + 1) if r["monitored"]])

    print("\n10s later with no reading (tag moved away):")
    print(" ", [r for r in get_status_rows(now=t + 10) if r["monitored"]])

    record_scan("E5F6A7B8", now=t + 20)
    print("\nA different student's tag placed on the reader:")
    print(" ", [r for r in get_status_rows(now=t + 21) if r["monitored"]])

    print("\nVerification:")
    for uid in ("A1B2C3D4", "9A8B7C6D", "00000000"):
        print(" ", verify_tag(uid))

    set_monitored_tag("E5F6A7B8")
    print("\nAfter switching to the other student, monitored rows:")
    print(" ", [r["name"] for r in get_status_rows(now=t + 21) if r["monitored"]])

    os.remove(DB_PATH)
