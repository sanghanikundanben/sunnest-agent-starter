import calendar
import json
import logging
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover - optional only if psycopg is unavailable
    psycopg = None
    dict_row = None

import app.config as config
from app.config import MIN_BILL, SERVICE_AREA

logger = logging.getLogger("sunnest.db")

DB_PATH = config.DB_PATH
_INITIAL_DATABASE_URL = config.DATABASE_URL
DATABASE_URL = _INITIAL_DATABASE_URL

SLOTS_FILE = Path(__file__).resolve().parent.parent / "data" / "slots.json"
PROCESSING_LEASE_SECONDS = float(os.getenv("PROCESSING_LEASE_SECONDS", "300"))
LEASE_RENEWAL_INTERVAL_SECONDS = float(
    os.getenv("LEASE_RENEWAL_INTERVAL_SECONDS", "30")
)

_INTEGRITY_ERRORS = (
    (sqlite3.IntegrityError, psycopg.IntegrityError)
    if psycopg is not None
    else (sqlite3.IntegrityError,)
)


def _get_database_url():
    if DATABASE_URL != _INITIAL_DATABASE_URL:
        return (DATABASE_URL or "").strip()
    return (config.DATABASE_URL or "").strip()


def _is_postgres():
    return bool(_get_database_url())


def _translate_qmark_to_percent(sql):
    """Translate '?' placeholders to '%s' outside SQL string literals, quoted identifiers, and comments."""
    out = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                out.append(c)
                if c == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        out.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                out.append(c)
                if c == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        out.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            if end == -1:
                out.append(sql[i:])
                break
            out.append(sql[i : end + 1])
            i = end + 1
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                out.append(sql[i:])
                break
            out.append(sql[i : end + 2])
            i = end + 2
        elif ch == "?":
            out.append("%s")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class _PgConnAdapter:
    """Thin psycopg 3 connection adapter preserving execute() with '?' placeholders."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=None):
        pg_sql = _translate_qmark_to_percent(sql)
        if params is None:
            return self._conn.execute(pg_sql)
        return self._conn.execute(pg_sql, params)

    def transaction(self):
        return self._conn.transaction()

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._conn.__exit__(exc_type, exc_val, exc_tb)


def _savepoint(conn):
    if _is_postgres():
        return conn.transaction()
    return nullcontext()


def get_conn():
    if _is_postgres():
        if psycopg is None:
            raise RuntimeError("psycopg is required when DATABASE_URL is configured")
        conn = psycopg.connect(_get_database_url(), row_factory=dict_row, connect_timeout=10)
        return _PgConnAdapter(conn)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


@contextmanager
def _tx(immediate=False):
    if _is_postgres():
        if psycopg is None:
            raise RuntimeError("psycopg is required when DATABASE_URL is configured")
        raw_conn = psycopg.connect(
            _get_database_url(), row_factory=dict_row, connect_timeout=10
        )
        conn = _PgConnAdapter(raw_conn)
        try:
            with raw_conn.transaction():
                yield conn
        finally:
            conn.close()
        return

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


def init_db(slots_file=None):
    if _is_postgres():
        with _tx(immediate=True) as conn:
            for stmt in (
                """
                CREATE TABLE IF NOT EXISTS leads (
                    phone TEXT PRIMARY KEY,
                    name TEXT,
                    city TEXT,
                    roof_ownership TEXT,
                    monthly_bill INTEGER,
                    timeline TEXT,
                    system_kw DOUBLE PRECISION,
                    status TEXT DEFAULT 'new',
                    visit_slot TEXT,
                    updated_at TEXT
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    phone TEXT,
                    role TEXT,
                    content TEXT,
                    created_at TEXT
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY,
                    phone TEXT NOT NULL,
                    reply TEXT,
                    lead_status TEXT,
                    status TEXT NOT NULL DEFAULT 'processing',
                    processing_token TEXT,
                    lease_expires_at TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """,
                "ALTER TABLE processed_messages ADD COLUMN IF NOT EXISTS processing_token TEXT",
                "ALTER TABLE processed_messages ADD COLUMN IF NOT EXISTS lease_expires_at TEXT",
                """
                CREATE TABLE IF NOT EXISTS slots (
                    slot_id TEXT PRIMARY KEY,
                    datetime TEXT NOT NULL,
                    booked INTEGER NOT NULL DEFAULT 0 CHECK (booked IN (0, 1)),
                    booked_by TEXT,
                    booked_at TEXT
                )
                """,
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_slots_booked_by
                    ON slots(booked_by) WHERE booked_by IS NOT NULL
                """,
            ):
                conn.execute(stmt)
        seed_slots(slots_file=slots_file)
        return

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
                processing_token TEXT,
                lease_expires_at TEXT,
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS slots (
                slot_id TEXT PRIMARY KEY,
                datetime TEXT NOT NULL,
                booked INTEGER NOT NULL DEFAULT 0 CHECK (booked IN (0, 1)),
                booked_by TEXT,
                booked_at TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_slots_booked_by
                ON slots(booked_by) WHERE booked_by IS NOT NULL;
            """
        )
        # Migrate pre-existing processed_messages tables lacking lease columns.
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(processed_messages)").fetchall()
        }
        if "processing_token" not in cols:
            conn.execute("ALTER TABLE processed_messages ADD COLUMN processing_token TEXT")
        if "lease_expires_at" not in cols:
            conn.execute("ALTER TABLE processed_messages ADD COLUMN lease_expires_at TEXT")
    finally:
        conn.close()

    seed_slots(slots_file=slots_file)


def seed_slots(slots_file=None):
    """Seed slots from JSON without overwriting existing slot rows or bookings."""
    path = Path(slots_file) if slots_file is not None else SLOTS_FILE
    if not path.exists():
        return
    slots_data = json.loads(path.read_text())
    insert_sql = (
        "INSERT INTO slots (slot_id, datetime, booked) VALUES (?, ?, ?) "
        "ON CONFLICT (slot_id) DO NOTHING"
        if _is_postgres()
        else "INSERT OR IGNORE INTO slots (slot_id, datetime, booked) VALUES (?, ?, ?)"
    )
    with _tx(immediate=True) as conn:
        for slot in slots_data:
            conn.execute(
                insert_sql,
                (slot["slot_id"], slot["datetime"], 1 if slot.get("booked") else 0),
            )


def _ensure_slots_initialized():
    if _is_postgres():
        with _tx() as conn:
            row = conn.execute(
                "SELECT 1 AS ok FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = 'slots'"
            ).fetchone()
    else:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='slots'"
            ).fetchone()
        finally:
            conn.close()
    if row is None:
        init_db()


def _utc_now():
    return datetime.now(timezone.utc)


def now():
    return _utc_now().isoformat()


def _parse_utc(ts_str):
    if not ts_str:
        return None
    try:
        ts = datetime.fromisoformat(ts_str)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _is_lease_expired(row, current_time, lease_seconds):
    expires_at = _parse_utc(row["lease_expires_at"])
    if expires_at is not None:
        return current_time >= expires_at
    fallback_ts = _parse_utc(row["updated_at"] or row["created_at"])
    if fallback_ts is None:
        return True
    return current_time - fallback_ts >= timedelta(seconds=lease_seconds)


def get_processed_message(message_id):
    with _tx() as conn:
        row = conn.execute(
            "SELECT message_id, phone, reply, lead_status, status, "
            "processing_token, lease_expires_at, created_at, updated_at "
            "FROM processed_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return dict(row) if row else None


def _select_processed_message_for_update(conn, message_id):
    lock_clause = " FOR UPDATE" if _is_postgres() else ""
    return conn.execute(
        "SELECT message_id, phone, reply, lead_status, status, "
        "processing_token, lease_expires_at, created_at, updated_at "
        f"FROM processed_messages WHERE message_id = ?{lock_clause}",
        (message_id,),
    ).fetchone()


def claim_message(message_id, phone, lease_seconds=None):
    """Atomically claim a message_id with a fenced processing lease."""
    lease_secs = PROCESSING_LEASE_SECONDS if lease_seconds is None else lease_seconds
    current_time = _utc_now()
    timestamp = current_time.isoformat()
    lease_expires_at = (current_time + timedelta(seconds=lease_secs)).isoformat()
    use_pg = _is_postgres()

    with _tx(immediate=True) as conn:
        row = _select_processed_message_for_update(conn, message_id)

        if row is None:
            token = uuid.uuid4().hex
            if use_pg:
                cur = conn.execute(
                    "INSERT INTO processed_messages "
                    "(message_id, phone, status, processing_token, lease_expires_at, created_at, updated_at) "
                    "VALUES (?, ?, 'processing', ?, ?, ?, ?) "
                    "ON CONFLICT (message_id) DO NOTHING",
                    (message_id, phone, token, lease_expires_at, timestamp, timestamp),
                )
                if cur.rowcount == 1:
                    return {"action": "process", "processing_token": token}
                row = _select_processed_message_for_update(conn, message_id)
                if row is None:
                    return {"action": "in_progress"}
            else:
                conn.execute(
                    "INSERT INTO processed_messages "
                    "(message_id, phone, status, processing_token, lease_expires_at, created_at, updated_at) "
                    "VALUES (?, ?, 'processing', ?, ?, ?, ?)",
                    (message_id, phone, token, lease_expires_at, timestamp, timestamp),
                )
                return {"action": "process", "processing_token": token}

        if row["status"] == "completed":
            return {
                "action": "duplicate",
                "reply": row["reply"],
                "lead_status": row["lead_status"],
            }

        if row["status"] == "failed" or (
            row["status"] == "processing"
            and _is_lease_expired(row, current_time, lease_secs)
        ):
            token = uuid.uuid4().hex
            conn.execute(
                "UPDATE processed_messages "
                "SET phone = ?, reply = NULL, lead_status = NULL, status = 'processing', "
                "processing_token = ?, lease_expires_at = ?, updated_at = ? "
                "WHERE message_id = ?",
                (phone, token, lease_expires_at, timestamp, message_id),
            )
            return {"action": "process", "processing_token": token}

        return {"action": "in_progress"}


def renew_message_lease(message_id, processing_token, lease_seconds=None):
    """Extend the lease for an active processing attempt owned by processing_token."""
    if not processing_token:
        return False
    lease_secs = PROCESSING_LEASE_SECONDS if lease_seconds is None else lease_seconds
    current_time = _utc_now()
    timestamp = current_time.isoformat()
    lease_expires_at = (current_time + timedelta(seconds=lease_secs)).isoformat()

    with _tx(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE processed_messages "
            "SET lease_expires_at = ?, updated_at = ? "
            "WHERE message_id = ? AND status = 'processing' AND processing_token = ?",
            (lease_expires_at, timestamp, message_id, processing_token),
        )
        return cur.rowcount == 1


def complete_message(message_id, reply, lead_status, processing_token):
    """Save the final reply and lead status only if owned by processing_token."""
    if not processing_token:
        raise ValueError("processing_token is required to complete a message")
    with _tx(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE processed_messages "
            "SET reply = ?, lead_status = ?, status = 'completed', "
            "processing_token = NULL, lease_expires_at = NULL, updated_at = ? "
            "WHERE message_id = ? AND status = 'processing' AND processing_token = ?",
            (reply, lead_status, now(), message_id, processing_token),
        )
        if cur.rowcount == 1:
            return True
        row = conn.execute(
            "SELECT status, processing_token FROM processed_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        logger.warning(
            "complete_message rejected for message_id=%s (current_state=%s)",
            message_id,
            dict(row) if row else None,
        )
        return False


def mark_message_failed(message_id, processing_token):
    """Mark a failed attempt only if still owned by processing_token."""
    if not processing_token:
        raise ValueError("processing_token is required to mark a message failed")
    with _tx(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE processed_messages "
            "SET status = 'failed', processing_token = NULL, lease_expires_at = NULL, updated_at = ? "
            "WHERE message_id = ? AND status = 'processing' AND processing_token = ?",
            (now(), message_id, processing_token),
        )
        if cur.rowcount == 1:
            return True
        row = conn.execute(
            "SELECT status, processing_token FROM processed_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        logger.warning(
            "mark_message_failed skipped for message_id=%s (current_state=%s)",
            message_id,
            dict(row) if row else None,
        )
        return False


def get_lead_status(phone):
    """Return the current lead status without creating a new lead row."""
    with _tx() as conn:
        row = conn.execute("SELECT status FROM leads WHERE phone = ?", (phone,)).fetchone()
        return row["status"] if row else "new"


def get_existing_lead(phone):
    """Return existing lead dict without creating a new row."""
    with _tx() as conn:
        row = conn.execute("SELECT * FROM leads WHERE phone = ?", (phone,)).fetchone()
        return dict(row) if row else None


def _insert_ignore_lead(conn, phone, timestamp):
    if _is_postgres():
        conn.execute(
            "INSERT INTO leads (phone, status, updated_at) VALUES (?, 'new', ?) "
            "ON CONFLICT (phone) DO NOTHING",
            (phone, timestamp),
        )
    else:
        conn.execute(
            "INSERT OR IGNORE INTO leads (phone, status, updated_at) VALUES (?, 'new', ?)",
            (phone, timestamp),
        )


def get_lead(phone):
    use_pg = _is_postgres()
    lock_clause = " FOR UPDATE" if use_pg else ""
    with _tx(immediate=True) as conn:
        row = conn.execute(
            f"SELECT * FROM leads WHERE phone = ?{lock_clause}", (phone,)
        ).fetchone()
        if row is None:
            _insert_ignore_lead(conn, phone, now())
            row = conn.execute(
                f"SELECT * FROM leads WHERE phone = ?{lock_clause}", (phone,)
            ).fetchone()
        return dict(row)


_LEAD_COLUMNS = {
    "name",
    "city",
    "roof_ownership",
    "monthly_bill",
    "timeline",
    "system_kw",
    "status",
    "visit_slot",
    "updated_at",
}


def update_lead(phone, **fields):
    clean = {k: v for k, v in fields.items() if k in _LEAD_COLUMNS}
    if not clean:
        return
    timestamp = now()
    clean["updated_at"] = timestamp
    cols = ", ".join(f"{k} = ?" for k in clean)
    with _tx(immediate=True) as conn:
        _insert_ignore_lead(conn, phone, timestamp)
        conn.execute(f"UPDATE leads SET {cols} WHERE phone = ?", (*clean.values(), phone))


def all_leads():
    with _tx() as conn:
        rows = conn.execute("SELECT * FROM leads ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]


def add_message(phone, role, content):
    text = content if isinstance(content, str) else json.dumps(content)
    with _tx(immediate=True) as conn:
        conn.execute(
            "INSERT INTO messages (phone, role, content, created_at) VALUES (?, ?, ?, ?)",
            (phone, role, text, now()),
        )


def add_conversation_turn(phone, user_text, assistant_reply):
    """Persist a user+assistant turn atomically in strict chronological order."""
    timestamp = now()
    user_content = user_text if isinstance(user_text, str) else json.dumps(user_text)
    assistant_content = (
        assistant_reply
        if isinstance(assistant_reply, str)
        else json.dumps(assistant_reply)
    )
    with _tx(immediate=True) as conn:
        conn.execute(
            "INSERT INTO messages (phone, role, content, created_at) VALUES (?, 'user', ?, ?)",
            (phone, user_content, timestamp),
        )
        conn.execute(
            "INSERT INTO messages (phone, role, content, created_at) VALUES (?, 'assistant', ?, ?)",
            (phone, assistant_content, timestamp),
        )


def get_history(phone):
    with _tx() as conn:
        rows = conn.execute(
            "SELECT role, content FROM messages WHERE phone = ? ORDER BY id", (phone,)
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in rows]


def list_slots():
    _ensure_slots_initialized()
    with _tx() as conn:
        rows = conn.execute(
            "SELECT slot_id, datetime, booked, booked_by, booked_at "
            "FROM slots ORDER BY datetime, slot_id"
        ).fetchall()
        return [dict(r) for r in rows]


def get_slot(slot_id):
    _ensure_slots_initialized()
    with _tx() as conn:
        row = conn.execute(
            "SELECT slot_id, datetime, booked, booked_by, booked_at "
            "FROM slots WHERE slot_id = ?",
            (slot_id,),
        ).fetchone()
        return dict(row) if row else None


_WORD_NUMBERS = {
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
}


def is_roof_owned(value):
    """Return True if customer owns roof, False if rented/not owned, None if unclear."""
    if value is None:
        return None
    norm = re.sub(r"[^a-z0-9\s']", " ", str(value).lower()).strip()
    if not norm:
        return None
    if re.search(
        r"\b(rent|rented|renting|tenant|lease|leased|landlord|pg|"
        r"not\s+own|not\s+owned|don'?t\s+own|do\s+not\s+own|no)\b",
        norm,
    ):
        return False
    if re.search(r"\b(own|owned|owner|self|yes|yeah|yep|haan|ha|true)\b", norm):
        return True
    return None


_IST = ZoneInfo("Asia/Kolkata")

_MONTH_NAMES = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_MONTH_PATTERN = "|".join(sorted(_MONTH_NAMES, key=len, reverse=True))


def _today_ist():
    return datetime.now(_IST).date()


def _add_calendar_months(start_date, months):
    total_months = (start_date.year * 12 + (start_date.month - 1)) + months
    year = total_months // 12
    month = (total_months % 12) + 1
    day = min(start_date.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


_NO_DATE_MATCH = object()


def _evaluate_target_dates(norm, today, cutoff):
    """Evaluate explicit calendar target dates against today..cutoff; return bool, None, or _NO_DATE_MATCH."""
    # 1. Explicit YYYY-MM-DD dates.
    iso_matches = re.findall(r"\b(\d{4})-(\d{2})-(\d{2})\b", norm)
    if iso_matches:
        parsed = []
        for y, m, d in iso_matches:
            try:
                dt = date(int(y), int(m), int(d))
            except ValueError:
                return None
            if dt < today:
                return False
            parsed.append(dt)
        return max(parsed) <= cutoff

    # 2. Explicit day + month + year (e.g., "18 June 2027", "June 18, 2027").
    day_first = re.findall(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_PATTERN})\s*,?\s*(\d{{4}})\b",
        norm,
    )
    month_first = re.findall(
        rf"\b({_MONTH_PATTERN})\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*,?\s*(\d{{4}})\b",
        norm,
    )
    if day_first or month_first:
        parsed = []
        for d, m_str, y in day_first:
            try:
                dt = date(int(y), _MONTH_NAMES[m_str], int(d))
            except ValueError:
                return None
            if dt < today:
                return False
            parsed.append(dt)
        for m_str, d, y in month_first:
            try:
                dt = date(int(y), _MONTH_NAMES[m_str], int(d))
            except ValueError:
                return None
            if dt < today:
                return False
            parsed.append(dt)
        return max(parsed) <= cutoff

    # 3. Month + year (e.g., "by May 2027", "July 2027").
    month_years = re.findall(rf"\b({_MONTH_PATTERN})\s*,?\s*(\d{{4}})\b", norm)
    if month_years:
        ranges = []
        for m_str, y_str in month_years:
            y = int(y_str)
            m = _MONTH_NAMES[m_str]
            start = date(y, m, 1)
            end = date(y, m, calendar.monthrange(y, m)[1])
            if end < today:
                return False
            ranges.append((start, end))
        if any(start > cutoff for start, _ in ranges):
            return False
        if all(end <= cutoff for _, end in ranges):
            return True
        # Target month straddles the exact cutoff date -> ambiguous.
        return None

    return _NO_DATE_MATCH


def is_timeline_within_6_months(value, reference_date=None):
    """Return True if timeline is within 6 calendar months, False if beyond, None if unclear."""
    if value is None:
        return None
    norm = str(value).strip().lower()
    if not norm:
        return None
    for word, digit in _WORD_NUMBERS.items():
        norm = re.sub(rf"\b{word}\b", digit, norm)

    if re.search(
        r"\b(not\s+within|next\s+year|after\s+a\s+year|in\s+a\s+year|"
        r"later|someday|exploring|just\s+exploring|no\s+rush|"
        r"not\s+decided|undecided)\b",
        norm,
    ):
        return False
    if re.search(r"\b(?:more\s+than|over|above|after|beyond)\s+6\s*(?:months?|mos?)\b", norm):
        return False
    if re.search(r"(?:^|\b)6\s*\+\s*(?:months?|mos?)\b", norm):
        return False

    today = reference_date if reference_date is not None else _today_ist()
    cutoff = _add_calendar_months(today, 6)

    years = re.findall(r"(\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b", norm)
    if years:
        return max(float(y) for y in years) <= 0.5

    months = re.findall(r"(\d+(?:\.\d+)?)\s*(?:months?|mos?)\b", norm)
    if months:
        max_m = max(float(m) for m in months)
        if max_m <= 0:
            return None
        return max_m <= 6.0

    weeks = re.findall(r"(\d+(?:\.\d+)?)\s*(?:weeks?|wks?)\b", norm)
    if weeks:
        max_w = max(float(w) for w in weeks)
        if max_w < 0:
            return None
        return (today + timedelta(weeks=max_w)) <= cutoff

    days = re.findall(r"(\d+(?:\.\d+)?)\s*(?:days?)\b", norm)
    if days:
        max_d = max(float(d) for d in days)
        if max_d < 0:
            return None
        return (today + timedelta(days=max_d)) <= cutoff

    date_eval = _evaluate_target_dates(norm, today, cutoff)
    if date_eval is not _NO_DATE_MATCH:
        return date_eval

    if re.search(r"\bhalf\s+(?:a\s+)?year\b", norm):
        return True
    if re.search(
        r"\b(immediate|immediately|asap|right\s+now|now|today|"
        r"this\s+week|next\s+week|this\s+month|next\s+month|soon|urgent)\b",
        norm,
    ):
        return True
    return None


def _check_booking_eligibility(lead):
    if lead.get("status") == "booked" or lead.get("visit_slot"):
        return "lead already has a booked site visit"
    if lead.get("status") != "qualified":
        return "lead is not qualified"
    city = lead.get("city")
    if city and city.strip().lower() not in SERVICE_AREA:
        return "lead city is outside service area"
    roof = lead.get("roof_ownership")
    if roof is not None and is_roof_owned(roof) is not True:
        return "lead does not own the roof"
    bill = lead.get("monthly_bill")
    if bill is not None and bill < MIN_BILL:
        return "lead monthly bill is below minimum"
    timeline = lead.get("timeline")
    if timeline is not None and is_timeline_within_6_months(timeline) is not True:
        return "lead installation timeline is not within 6 months"
    return None


def book_slot(phone, slot_id):
    """Atomically validate eligibility and book a slot inside a single transaction."""
    _ensure_slots_initialized()
    timestamp = now()
    lock_clause = " FOR UPDATE" if _is_postgres() else ""
    with _tx(immediate=True) as conn:
        lead_row = conn.execute(
            f"SELECT * FROM leads WHERE phone = ?{lock_clause}", (phone,)
        ).fetchone()
        if lead_row is None:
            return {"ok": False, "reason": "lead not found"}

        ineligible_reason = _check_booking_eligibility(dict(lead_row))
        if ineligible_reason is not None:
            return {"ok": False, "reason": ineligible_reason}

        slot_row = conn.execute(
            "SELECT slot_id, datetime, booked, booked_by "
            f"FROM slots WHERE slot_id = ?{lock_clause}",
            (slot_id,),
        ).fetchone()
        if slot_row is None:
            return {"ok": False, "reason": "unknown slot"}
        if slot_row["booked"]:
            return {"ok": False, "reason": "slot already booked"}

        try:
            with _savepoint(conn):
                cur = conn.execute(
                    "UPDATE slots SET booked = 1, booked_by = ?, booked_at = ? "
                    "WHERE slot_id = ? AND booked = 0",
                    (phone, timestamp, slot_id),
                )
        except _INTEGRITY_ERRORS:
            return {"ok": False, "reason": "lead already has a booked site visit"}

        if cur.rowcount != 1:
            return {"ok": False, "reason": "slot already booked"}

        conn.execute(
            "UPDATE leads SET visit_slot = ?, status = 'booked', updated_at = ? "
            "WHERE phone = ?",
            (slot_id, timestamp, phone),
        )
        return {
            "ok": True,
            "slot": {
                "slot_id": slot_row["slot_id"],
                "datetime": slot_row["datetime"],
                "booked": 1,
                "booked_by": phone,
                "booked_at": timestamp,
            },
        }
