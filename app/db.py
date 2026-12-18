import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from app.config import DB_PATH

PROCESSING_TIMEOUT_SECONDS = 120


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


@contextmanager
def _tx(immediate=False):
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db():
    conn = get_conn()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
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
            CREATE TABLE IF NOT EXISTS processed_messages (
                message_id TEXT PRIMARY KEY,
                phone TEXT NOT NULL,
                reply TEXT,
                lead_status TEXT,
                status TEXT NOT NULL DEFAULT 'processing',
                created_at TEXT,
                updated_at TEXT
            );
            """
        )
    finally:
        conn.close()


def now():
    return datetime.now(timezone.utc).isoformat()


def _is_stale_processing(row, stale_after_seconds):
    ts_str = row["updated_at"] or row["created_at"]
    if not ts_str:
        return True
    try:
        ts = datetime.fromisoformat(ts_str)
    except ValueError:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - ts >= timedelta(seconds=stale_after_seconds)


def get_processed_message(message_id):
    with _tx() as conn:
        row = conn.execute(
            "SELECT message_id, phone, reply, lead_status, status, created_at, updated_at "
            "FROM processed_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return dict(row) if row else None


def claim_message(message_id, phone, stale_after_seconds=PROCESSING_TIMEOUT_SECONDS):
    """Atomically claim a message_id for processing or return existing state."""
    timestamp = now()
    with _tx(immediate=True) as conn:
        row = conn.execute(
            "SELECT message_id, phone, reply, lead_status, status, created_at, updated_at "
            "FROM processed_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()

        if row is None:
            conn.execute(
                "INSERT INTO processed_messages "
                "(message_id, phone, status, created_at, updated_at) "
                "VALUES (?, ?, 'processing', ?, ?)",
                (message_id, phone, timestamp, timestamp),
            )
            return {"action": "process"}

        if row["status"] == "completed":
            return {
                "action": "duplicate",
                "reply": row["reply"],
                "lead_status": row["lead_status"],
            }

        if row["status"] == "failed" or (
            row["status"] == "processing"
            and _is_stale_processing(row, stale_after_seconds)
        ):
            conn.execute(
                "UPDATE processed_messages "
                "SET phone = ?, reply = NULL, lead_status = NULL, status = 'processing', updated_at = ? "
                "WHERE message_id = ?",
                (phone, timestamp, message_id),
            )
            return {"action": "process"}

        return {"action": "in_progress"}


def complete_message(message_id, reply, lead_status):
    """Save the final reply and lead status once processing succeeds."""
    with _tx(immediate=True) as conn:
        conn.execute(
            "UPDATE processed_messages "
            "SET reply = ?, lead_status = ?, status = 'completed', updated_at = ? "
            "WHERE message_id = ?",
            (reply, lead_status, now(), message_id),
        )


def mark_message_failed(message_id):
    """Mark a failed attempt so it is not stuck in processing and can be retried."""
    with _tx(immediate=True) as conn:
        conn.execute(
            "UPDATE processed_messages "
            "SET status = 'failed', updated_at = ? "
            "WHERE message_id = ? AND status = 'processing'",
            (now(), message_id),
        )


def get_lead_status(phone):
    """Return the current lead status without creating a new lead row."""
    with _tx() as conn:
        row = conn.execute("SELECT status FROM leads WHERE phone = ?", (phone,)).fetchone()
        return row["status"] if row else "new"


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
