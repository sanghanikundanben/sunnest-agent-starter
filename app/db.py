import json
import sqlite3
from datetime import datetime, timezone

from app.config import DB_PATH


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS leads (
                phone TEXT PRIMARY KEY,
                name TEXT,
                city TEXT,
                roof_ownership TEXT,
                monthly_bill INTEGER,
                timeline TEXT,
                system_kw REAL,
                status TEXT DEFAULT 'new',
                visit_slot TEXT,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT,
                role TEXT,
                content TEXT,
                created_at TEXT
            );
            """
        )


def now():
    return datetime.now(timezone.utc).isoformat()


def get_lead(phone):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM leads WHERE phone = ?", (phone,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO leads (phone, status, updated_at) VALUES (?, 'new', ?)",
                (phone, now()),
            )
            row = conn.execute("SELECT * FROM leads WHERE phone = ?", (phone,)).fetchone()
        return dict(row)


def update_lead(phone, **fields):
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with get_conn() as conn:
        conn.execute(f"UPDATE leads SET {cols} WHERE phone = ?", (*fields.values(), phone))


def all_leads():
    with get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM leads ORDER BY updated_at DESC")]


def add_message(phone, role, content):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO messages (phone, role, content, created_at) VALUES (?, ?, ?, ?)",
            (phone, role, content if isinstance(content, str) else json.dumps(content), now()),
        )


def get_history(phone):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT role, content FROM messages WHERE phone = ? ORDER BY id", (phone,)
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in rows]
