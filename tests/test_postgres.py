import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

import app.config as config
import app.db as db

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "").strip()


class _FakeCursor:
    def __init__(self, row=None, rows=None, rowcount=0):
        self._row = row
        self._rows = list(rows or ([] if row is None else [row]))
        self.rowcount = rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)


class _FakePgState:
    def __init__(self):
        self.schema_exists = False
        self.leads = {}
        self.slots = {}
        self.processed_messages = {}
        self.messages = []
        self.executed = []
        self.tx_outcomes = []
        self.savepoints = []
        self.on_select_processed_missing = None


class _FakePgConnection:
    def __init__(self, state: _FakePgState):
        self.state = state
        self._snapshot = None
        self._savepoint_snapshot = None
        self._tx_depth = 0
        self.closed = False

    def _take_snapshot(self):
        return (
            self.state.schema_exists,
            {k: dict(v) for k, v in self.state.leads.items()},
            {k: dict(v) for k, v in self.state.slots.items()},
            {k: dict(v) for k, v in self.state.processed_messages.items()},
            list(self.state.messages),
        )

    def _restore_snapshot(self, snap):
        (
            self.state.schema_exists,
            self.state.leads,
            self.state.slots,
            self.state.processed_messages,
            self.state.messages,
        ) = snap

    @contextmanager
    def transaction(self):
        is_outer = self._tx_depth == 0
        snap = self._take_snapshot()
        self._tx_depth += 1
        try:
            yield self
        except Exception:
            self._restore_snapshot(snap)
            self.state.tx_outcomes.append("rollback" if is_outer else "savepoint_rollback")
            raise
        else:
            self.state.tx_outcomes.append("commit" if is_outer else "savepoint_commit")
        finally:
            self._tx_depth -= 1

    def commit(self):
        self.state.tx_outcomes.append("commit")

    def rollback(self):
        self.state.tx_outcomes.append("rollback")

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def execute(self, sql, params=()):
        norm = " ".join(sql.split())
        self.state.executed.append((norm, params))

        if "FROM information_schema.tables" in norm:
            if self.state.schema_exists:
                return _FakeCursor(row={"ok": 1}, rowcount=1)
            return _FakeCursor(row=None, rowcount=0)

        if norm.startswith("CREATE TABLE IF NOT EXISTS slots"):
            self.state.schema_exists = True
            return _FakeCursor(rowcount=0)

        if norm.startswith(("CREATE TABLE", "CREATE UNIQUE INDEX", "ALTER TABLE")):
            return _FakeCursor(rowcount=0)

        if norm.startswith("INSERT INTO slots"):
            slot_id, dt_str, booked = params
            if slot_id in self.state.slots:
                return _FakeCursor(rowcount=0)
            self.state.slots[slot_id] = {
                "slot_id": slot_id,
                "datetime": dt_str,
                "booked": booked,
                "booked_by": None,
                "booked_at": None,
            }
            return _FakeCursor(rowcount=1)

        if norm.startswith("SELECT slot_id, datetime, booked, booked_by, booked_at FROM slots ORDER BY datetime, slot_id"):
            rows = sorted(
                (dict(s) for s in self.state.slots.values()),
                key=lambda s: (s["datetime"], s["slot_id"]),
            )
            return _FakeCursor(rows=rows, rowcount=len(rows))

        if norm.startswith("SELECT slot_id, datetime, booked, booked_by FROM slots WHERE slot_id = %s"):
            row = self.state.slots.get(params[0])
            return _FakeCursor(row=dict(row) if row else None, rowcount=1 if row else 0)

        if norm.startswith("UPDATE slots SET booked = 1, booked_by = %s, booked_at = %s WHERE slot_id = %s AND booked = 0"):
            phone, ts, slot_id = params
            slot = self.state.slots.get(slot_id)
            if any(s["booked_by"] == phone for s in self.state.slots.values()):
                raise psycopg.IntegrityError("duplicate key value violates unique constraint idx_slots_booked_by")
            if slot is None or slot["booked"] != 0:
                return _FakeCursor(rowcount=0)
            slot["booked"] = 1
            slot["booked_by"] = phone
            slot["booked_at"] = ts
            return _FakeCursor(rowcount=1)

        if norm.startswith("SELECT * FROM leads WHERE phone = %s"):
            row = self.state.leads.get(params[0])
            return _FakeCursor(row=dict(row) if row else None, rowcount=1 if row else 0)

        if norm.startswith("INSERT INTO leads (phone, status, updated_at)"):
            phone, ts = params
            if phone in self.state.leads:
                return _FakeCursor(rowcount=0)
            self.state.leads[phone] = {
                "phone": phone,
                "name": None,
                "city": None,
                "roof_ownership": None,
                "monthly_bill": None,
                "timeline": None,
                "system_kw": None,
                "status": "new",
                "visit_slot": None,
                "updated_at": ts,
            }
            return _FakeCursor(rowcount=1)

        if norm.startswith("UPDATE leads SET visit_slot = %s, status = 'booked', updated_at = %s WHERE phone = %s"):
            slot_id, ts, phone = params
            lead = self.state.leads.get(phone)
            if not lead:
                return _FakeCursor(rowcount=0)
            lead["visit_slot"] = slot_id
            lead["status"] = "booked"
            lead["updated_at"] = ts
            return _FakeCursor(rowcount=1)

        if norm.startswith("UPDATE leads SET "):
            set_part, phone = norm[len("UPDATE leads SET ") :].split(" WHERE phone = %s")
            cols = [c.split(" = ")[0].strip() for c in set_part.split(",")]
            lead = self.state.leads.get(params[-1])
            if not lead:
                return _FakeCursor(rowcount=0)
            for col, val in zip(cols, params[:-1]):
                lead[col] = val
            return _FakeCursor(rowcount=1)

        if norm.startswith("SELECT message_id, phone, reply, lead_status, status, processing_token, lease_expires_at, created_at, updated_at FROM processed_messages WHERE message_id = %s"):
            msg_id = params[0]
            row = self.state.processed_messages.get(msg_id)
            if row is None and self.state.on_select_processed_missing is not None:
                self.state.on_select_processed_missing(msg_id)
            return _FakeCursor(row=dict(row) if row else None, rowcount=1 if row else 0)

        if norm.startswith("INSERT INTO processed_messages"):
            msg_id, phone, token, lease_exp, created_at, updated_at = params
            if msg_id in self.state.processed_messages:
                return _FakeCursor(rowcount=0)
            self.state.processed_messages[msg_id] = {
                "message_id": msg_id,
                "phone": phone,
                "reply": None,
                "lead_status": None,
                "status": "processing",
                "processing_token": token,
                "lease_expires_at": lease_exp,
                "created_at": created_at,
                "updated_at": updated_at,
            }
            return _FakeCursor(rowcount=1)

        if norm.startswith("UPDATE processed_messages SET lease_expires_at = %s, updated_at = %s WHERE message_id = %s AND status = 'processing' AND processing_token = %s"):
            lease_exp, ts, msg_id, token = params
            row = self.state.processed_messages.get(msg_id)
            if row and row["status"] == "processing" and row["processing_token"] == token:
                row["lease_expires_at"] = lease_exp
                row["updated_at"] = ts
                return _FakeCursor(rowcount=1)
            return _FakeCursor(rowcount=0)

        if norm.startswith("UPDATE processed_messages SET reply = %s, lead_status = %s, status = 'completed'"):
            reply, lead_status, ts, msg_id, token = params
            row = self.state.processed_messages.get(msg_id)
            if row and row["status"] == "processing" and row["processing_token"] == token:
                row["reply"] = reply
                row["lead_status"] = lead_status
                row["status"] = "completed"
                row["processing_token"] = None
                row["lease_expires_at"] = None
                row["updated_at"] = ts
                return _FakeCursor(rowcount=1)
            return _FakeCursor(rowcount=0)

        if norm.startswith("UPDATE processed_messages SET status = 'failed'"):
            ts, msg_id, token = params
            row = self.state.processed_messages.get(msg_id)
            if row and row["status"] == "processing" and row["processing_token"] == token:
                row["status"] = "failed"
                row["processing_token"] = None
                row["lease_expires_at"] = None
                row["updated_at"] = ts
                return _FakeCursor(rowcount=1)
            return _FakeCursor(rowcount=0)

        if norm.startswith("UPDATE processed_messages SET phone = %s, reply = NULL"):
            phone, token, lease_exp, ts, msg_id = params
            row = self.state.processed_messages.get(msg_id)
            if not row:
                return _FakeCursor(rowcount=0)
            row.update(
                {
                    "phone": phone,
                    "reply": None,
                    "lead_status": None,
                    "status": "processing",
                    "processing_token": token,
                    "lease_expires_at": lease_exp,
                    "updated_at": ts,
                }
            )
            return _FakeCursor(rowcount=1)

        if norm.startswith("SELECT status, processing_token FROM processed_messages WHERE message_id = %s"):
            row = self.state.processed_messages.get(params[0])
            return _FakeCursor(
                row={"status": row["status"], "processing_token": row["processing_token"]}
                if row
                else None,
                rowcount=1 if row else 0,
            )

        raise AssertionError(f"Unexpected SQL in fake PG double: {norm}")


@pytest.fixture
def fake_pg(monkeypatch):
    state = _FakePgState()

    def fake_connect(url, row_factory=None, connect_timeout=10):
        assert url == "postgresql://user:pass@localhost:5432/sunnest"
        return _FakePgConnection(state)

    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://user:pass@localhost:5432/sunnest")
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://user:pass@localhost:5432/sunnest")
    monkeypatch.setattr(db.psycopg, "connect", fake_connect)
    return state


def test_translate_qmark_to_percent_preserves_literals_and_comments():
    sql = (
        "SELECT '?' AS q, \"col?\" FROM tbl -- comment ?\n"
        "WHERE note = 'it''s fine?' /* block ? */ AND a = ? AND b = ?"
    )
    translated = db._translate_qmark_to_percent(sql)
    assert "'?'" in translated
    assert '"col?"' in translated
    assert "-- comment ?" in translated
    assert "/* block ? */" in translated
    assert "'it''s fine?'" in translated
    assert translated.endswith("AND a = %s AND b = %s")


def test_postgres_init_db_schema_and_slot_seeding_preserves_bookings(fake_pg, tmp_path):
    slots_file = tmp_path / "slots.json"
    slots_file.write_text(
        json.dumps(
            [
                {"slot_id": "slot_pg_1", "datetime": "2027-06-01T10:00:00+05:30", "booked": False},
                {"slot_id": "slot_pg_2", "datetime": "2027-06-01T15:00:00+05:30", "booked": False},
            ]
        )
    )

    db.init_db(slots_file=slots_file)

    executed_sql = "\n".join(stmt for stmt, _ in fake_pg.executed)
    assert "id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY" in executed_sql
    assert "ALTER TABLE processed_messages ADD COLUMN IF NOT EXISTS processing_token TEXT" in executed_sql
    assert "ALTER TABLE processed_messages ADD COLUMN IF NOT EXISTS lease_expires_at TEXT" in executed_sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_slots_booked_by ON slots(booked_by) WHERE booked_by IS NOT NULL" in executed_sql
    assert "INSERT INTO slots (slot_id, datetime, booked) VALUES (%s, %s, %s) ON CONFLICT (slot_id) DO NOTHING" in executed_sql

    # Simulate an existing booking on slot_pg_1, then re-run init_db/seed_slots.
    fake_pg.slots["slot_pg_1"]["booked"] = 1
    fake_pg.slots["slot_pg_1"]["booked_by"] = "+919900112233"
    fake_pg.slots["slot_pg_1"]["booked_at"] = "2027-05-30T10:00:00+05:30"

    db.init_db(slots_file=slots_file)

    assert fake_pg.slots["slot_pg_1"]["booked"] == 1
    assert fake_pg.slots["slot_pg_1"]["booked_by"] == "+919900112233"
    assert fake_pg.slots["slot_pg_2"]["booked"] == 0


def test_postgres_claim_message_atomic_conflict_race(fake_pg):
    # Simulate another worker inserting message 'pg-race-1' right after initial SELECT returns None.
    def inject_concurrent_worker(msg_id):
        if msg_id not in fake_pg.processed_messages:
            fake_pg.processed_messages[msg_id] = {
                "message_id": msg_id,
                "phone": "+919900110011",
                "reply": None,
                "lead_status": None,
                "status": "processing",
                "processing_token": "other-worker-token",
                "lease_expires_at": "2099-01-01T00:00:00+00:00",
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            }

    fake_pg.on_select_processed_missing = inject_concurrent_worker
    result = db.claim_message("pg-race-1", "+919900110011", lease_seconds=300)

    assert result == {"action": "in_progress"}
    assert fake_pg.processed_messages["pg-race-1"]["processing_token"] == "other-worker-token"
    for_update_queries = [
        sql for sql, _ in fake_pg.executed if "FROM processed_messages WHERE message_id = %s FOR UPDATE" in sql
    ]
    assert len(for_update_queries) == 2
    assert any(
        "INSERT INTO processed_messages" in sql and "ON CONFLICT (message_id) DO NOTHING" in sql
        for sql, _ in fake_pg.executed
    )


def test_postgres_lease_renewal_and_fenced_ownership(fake_pg):
    claim1 = db.claim_message("pg-msg-1", "+919900001111", lease_seconds=120)
    assert claim1["action"] == "process"
    token1 = claim1["processing_token"]

    assert db.renew_message_lease("pg-msg-1", token1, lease_seconds=300) is True
    assert db.renew_message_lease("pg-msg-1", "wrong-token", lease_seconds=300) is False

    # Force lease expiration and have worker 2 reclaim cleanly.
    fake_pg.processed_messages["pg-msg-1"]["lease_expires_at"] = "2000-01-01T00:00:00+00:00"
    claim2 = db.claim_message("pg-msg-1", "+919900001111", lease_seconds=120)
    assert claim2["action"] == "process"
    token2 = claim2["processing_token"]
    assert token2 != token1

    # Stale worker 1 cannot fail or overwrite worker 2's active attempt.
    assert db.mark_message_failed("pg-msg-1", token1) is False
    assert db.complete_message("pg-msg-1", "stale reply", "qualified", token1) is False
    assert fake_pg.processed_messages["pg-msg-1"]["status"] == "processing"

    assert db.complete_message("pg-msg-1", "fresh reply", "qualified", token2) is True
    assert fake_pg.processed_messages["pg-msg-1"]["status"] == "completed"
    assert fake_pg.processed_messages["pg-msg-1"]["reply"] == "fresh reply"


def test_postgres_book_slot_locking_savepoint_and_rollback(fake_pg, tmp_path):
    slots_file = tmp_path / "slots.json"
    slots_file.write_text(
        json.dumps(
            [
                {"slot_id": "slot_pg_a", "datetime": "2027-06-02T10:00:00+05:30", "booked": False},
                {"slot_id": "slot_pg_b", "datetime": "2027-06-02T14:00:00+05:30", "booked": False},
            ]
        )
    )
    db.init_db(slots_file=slots_file)

    phone = "+919811122233"
    db.update_lead(
        phone,
        name="Kavita",
        city="Ahmedabad",
        roof_ownership="yes",
        monthly_bill=3600,
        timeline="within 2 months",
        system_kw=4.0,
        status="qualified",
    )

    first = db.book_slot(phone, "slot_pg_a")
    assert first["ok"] is True

    # Simulate an out-of-sync lead whose visit_slot was cleared while slots still holds idx_slots_booked_by.
    fake_pg.leads[phone]["status"] = "qualified"
    fake_pg.leads[phone]["visit_slot"] = None

    second = db.book_slot(phone, "slot_pg_b")
    assert second == {"ok": False, "reason": "lead already has a booked site visit"}
    assert "savepoint_rollback" in fake_pg.tx_outcomes
    assert fake_pg.slots["slot_pg_b"]["booked"] == 0
    assert any("SELECT * FROM leads WHERE phone = %s FOR UPDATE" in sql for sql, _ in fake_pg.executed)
    assert any(
        "SELECT slot_id, datetime, booked, booked_by FROM slots WHERE slot_id = %s FOR UPDATE" in sql
        for sql, _ in fake_pg.executed
    )

    # Verify outer _tx rolls back mutations if an exception occurs before exit.
    fake_pg.tx_outcomes.clear()
    with pytest.raises(RuntimeError, match="boom"):
        with db._tx(immediate=True) as conn:
            conn.execute(
                "INSERT INTO leads (phone, status, updated_at) VALUES (?, 'new', ?) ON CONFLICT (phone) DO NOTHING",
                ("+919000099999", "2026-01-01T00:00:00+00:00"),
            )
            raise RuntimeError("boom")

    assert "+919000099999" not in fake_pg.leads
    assert fake_pg.tx_outcomes[-1] == "rollback"


def test_postgres_ensure_slots_initialized_checks_information_schema(fake_pg, tmp_path, monkeypatch):
    slots_file = tmp_path / "slots.json"
    slots_file.write_text(
        json.dumps([{"slot_id": "slot_auto_1", "datetime": "2027-06-05T11:00:00+05:30", "booked": False}])
    )
    monkeypatch.setattr(db, "SLOTS_FILE", slots_file)

    slots = db.list_slots()
    assert [s["slot_id"] for s in slots] == ["slot_auto_1"]
    assert fake_pg.schema_exists is True
    assert any("FROM information_schema.tables" in sql for sql, _ in fake_pg.executed)


# ---------------------------------------------------------------------------
# Live PostgreSQL integration tests (executed when TEST_DATABASE_URL is set)
# ---------------------------------------------------------------------------

requires_live_postgres = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="TEST_DATABASE_URL not configured",
)


@pytest.fixture
def live_pg(monkeypatch):
    schema_name = f"sunnest_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin_conn:
        admin_conn.execute(f'CREATE SCHEMA "{schema_name}"')

    sep = "&" if "?" in TEST_DATABASE_URL else "?"
    scoped_url = f"{TEST_DATABASE_URL}{sep}options=-csearch_path%3D{schema_name}"
    monkeypatch.setattr(config, "DATABASE_URL", scoped_url)
    monkeypatch.setattr(db, "DATABASE_URL", scoped_url)
    try:
        yield schema_name
    finally:
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin_conn:
            admin_conn.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')


def _future_slot_iso(days_ahead=3, hour=11):
    ist = ZoneInfo("Asia/Kolkata")
    dt = (datetime.now(ist) + timedelta(days=days_ahead)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )
    return dt.isoformat()


@requires_live_postgres
def test_pg_live_schema_and_slot_seeding_preserves_bookings(live_pg, tmp_path):
    slots_file = tmp_path / "slots.json"
    slots_file.write_text(
        json.dumps(
            [
                {"slot_id": "live_slot_1", "datetime": _future_slot_iso(2, 10), "booked": False},
                {"slot_id": "live_slot_2", "datetime": _future_slot_iso(2, 15), "booked": False},
            ]
        )
    )
    db.init_db(slots_file=slots_file)

    phone = "+919898980001"
    db.update_lead(
        phone,
        name="Meera",
        city="Surat",
        roof_ownership="yes",
        monthly_bill=2700,
        timeline="within 2 months",
        system_kw=3.0,
        status="qualified",
    )
    assert db.book_slot(phone, "live_slot_1")["ok"] is True

    # Re-initializing must not reset booked slots.
    db.init_db(slots_file=slots_file)
    slot1 = db.get_slot("live_slot_1")
    assert slot1["booked"] == 1
    assert slot1["booked_by"] == phone


@requires_live_postgres
def test_pg_live_concurrent_message_claim(live_pg):
    db.init_db()
    msg_id = f"live-concurrent-{uuid.uuid4().hex[:8]}"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: db.claim_message(msg_id, "+919898980002", lease_seconds=300), range(4))
        )

    actions = [r["action"] for r in results]
    assert actions.count("process") == 1
    assert actions.count("in_progress") == 3


@requires_live_postgres
def test_pg_live_lease_renewal_and_fenced_ownership(live_pg):
    db.init_db()
    msg_id = f"live-lease-{uuid.uuid4().hex[:8]}"
    first = db.claim_message(msg_id, "+919898980003", lease_seconds=10)
    assert first["action"] == "process"
    assert db.renew_message_lease(msg_id, first["processing_token"], lease_seconds=120) is True

    with db._tx() as conn:
        conn.execute(
            "UPDATE processed_messages SET lease_expires_at = ? WHERE message_id = ?",
            ("2000-01-01T00:00:00+00:00", msg_id),
        )

    second = db.claim_message(msg_id, "+919898980003", lease_seconds=120)
    assert second["action"] == "process"
    assert second["processing_token"] != first["processing_token"]
    assert db.complete_message(msg_id, "stale", "qualified", first["processing_token"]) is False
    assert db.complete_message(msg_id, "fresh", "qualified", second["processing_token"]) is True


@requires_live_postgres
def test_pg_live_concurrent_booking_same_slot(live_pg, tmp_path):
    slots_file = tmp_path / "slots.json"
    slots_file.write_text(
        json.dumps([{"slot_id": "live_race_slot", "datetime": _future_slot_iso(3, 11), "booked": False}])
    )
    db.init_db(slots_file=slots_file)

    phones = ["+919898980011", "+919898980012"]
    for idx, phone in enumerate(phones):
        db.update_lead(
            phone,
            name=f"User{idx}",
            city="Vadodara",
            roof_ownership="yes",
            monthly_bill=3000,
            timeline="within 3 months",
            system_kw=3.3,
            status="qualified",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda p: db.book_slot(p, "live_race_slot"), phones))

    successes = [r for r in results if r["ok"]]
    failures = [r for r in results if not r["ok"]]
    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0]["reason"] == "slot already booked"


@requires_live_postgres
def test_pg_live_one_customer_cannot_book_multiple_slots(live_pg, tmp_path):
    slots_file = tmp_path / "slots.json"
    slots_file.write_text(
        json.dumps(
            [
                {"slot_id": "live_multi_1", "datetime": _future_slot_iso(4, 10), "booked": False},
                {"slot_id": "live_multi_2", "datetime": _future_slot_iso(4, 15), "booked": False},
            ]
        )
    )
    db.init_db(slots_file=slots_file)

    phone = "+919898980020"
    db.update_lead(
        phone,
        name="Rohan",
        city="Rajkot",
        roof_ownership="yes",
        monthly_bill=4500,
        timeline="within 1 month",
        system_kw=5.0,
        status="qualified",
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda sid: db.book_slot(phone, sid), ["live_multi_1", "live_multi_2"]))

    assert sum(1 for r in results if r["ok"]) == 1
    assert sum(1 for r in results if not r["ok"] and r["reason"] == "lead already has a booked site visit") == 1


@requires_live_postgres
def test_pg_live_transaction_rollback(live_pg):
    db.init_db()
    phone = "+919898980099"
    with pytest.raises(RuntimeError, match="rollback_check"):
        with db._tx() as conn:
            conn.execute(
                "INSERT INTO leads (phone, status, updated_at) VALUES (?, 'new', ?)",
                (phone, db.now()),
            )
            raise RuntimeError("rollback_check")

    assert db.get_existing_lead(phone) is None
