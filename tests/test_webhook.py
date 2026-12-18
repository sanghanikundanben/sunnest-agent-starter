import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import agent, config, db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_sunnest.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(db, "DB_PATH", str(db_file))
    db.init_db()
    with TestClient(app) as test_client:
        yield test_client


def _payload(message_id="wamid.001", phone="+919800000001", text="Hi, I want solar"):
    return {
        "message_id": message_id,
        "from": phone,
        "text": text,
        "timestamp": "2026-12-18T10:00:00Z",
    }


def test_first_message_processed_and_saved(client, monkeypatch):
    def fake_respond(phone, text):
        lead = db.get_lead(phone)
        db.update_lead(phone, name="Rahul", status="qualified")
        return f"Hi Rahul! Your lead is ready ({lead['phone']})."

    monkeypatch.setattr(agent, "respond", fake_respond)

    res = client.post("/webhook/message", json=_payload("wamid.first"))
    assert res.status_code == 200
    data = res.json()
    assert data == {
        "reply": "Hi Rahul! Your lead is ready (+919800000001).",
        "lead_status": "qualified",
    }

    saved = db.get_processed_message("wamid.first")
    assert saved is not None
    assert saved["status"] == "completed"
    assert saved["reply"] == data["reply"]
    assert saved["lead_status"] == "qualified"


def test_duplicate_message_returns_original_reply_and_status(client, monkeypatch):
    def fake_respond(phone, text):
        db.get_lead(phone)
        db.update_lead(phone, status="qualified")
        return "Hi Rahul! Qualified for solar."

    monkeypatch.setattr(agent, "respond", fake_respond)

    first = client.post("/webhook/message", json=_payload("wamid.dup1"))
    assert first.status_code == 200

    # Even if lead status changes later, duplicate message_id returns original reply & status.
    db.update_lead("+919800000001", status="booked")

    second = client.post("/webhook/message", json=_payload("wamid.dup1"))
    assert second.status_code == 200
    assert second.json() == {
        "reply": "Hi Rahul! Qualified for solar.",
        "lead_status": "qualified",
    }
    assert "duplicate" not in second.json()


def test_duplicate_request_does_not_call_agent_again(client, monkeypatch):
    calls = []

    def fake_respond(phone, text):
        calls.append((phone, text))
        return "Hello from Sunny"

    monkeypatch.setattr(agent, "respond", fake_respond)

    r1 = client.post("/webhook/message", json=_payload("wamid.once"))
    r2 = client.post("/webhook/message", json=_payload("wamid.once"))
    r3 = client.post("/webhook/message", json=_payload("wamid.once"))

    assert r1.status_code == r2.status_code == r3.status_code == 200
    assert len(calls) == 1
    assert r1.json() == r2.json() == r3.json()


def test_duplicate_tracking_survives_restart_and_db_reinit(tmp_path, monkeypatch):
    db_file = tmp_path / "restart_test.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(db, "DB_PATH", str(db_file))

    calls = []

    def fake_respond(phone, text):
        calls.append(text)
        db.get_lead(phone)
        db.update_lead(phone, status="qualifying")
        return "Saved across restarts"

    monkeypatch.setattr(agent, "respond", fake_respond)

    with TestClient(app) as client1:
        r1 = client1.post("/webhook/message", json=_payload("wamid.restart"))
        assert r1.status_code == 200
        assert r1.json() == {
            "reply": "Saved across restarts",
            "lead_status": "qualifying",
        }

    # Simulate application restart and DB reinitialization.
    db.init_db()
    with TestClient(app) as client2:
        r2 = client2.post("/webhook/message", json=_payload("wamid.restart"))
        assert r2.status_code == 200
        assert r2.json() == {
            "reply": "Saved across restarts",
            "lead_status": "qualifying",
        }

    assert len(calls) == 1


def test_concurrent_same_message_id_processed_once(client, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    call_count = 0
    count_lock = threading.Lock()

    def slow_respond(phone, text):
        nonlocal call_count
        with count_lock:
            call_count += 1
        started.set()
        release.wait(timeout=5)
        db.get_lead(phone)
        db.update_lead(phone, status="qualified")
        return "Concurrent reply"

    monkeypatch.setattr(agent, "respond", slow_respond)

    def send_first():
        return client.post("/webhook/message", json=_payload("wamid.concurrent"))

    def send_second():
        started.wait(timeout=5)
        return client.post("/webhook/message", json=_payload("wamid.concurrent"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(send_first)
        f2 = pool.submit(send_second)
        res2 = f2.result(timeout=5)
        release.set()
        res1 = f1.result(timeout=5)

    assert call_count == 1
    assert res1.status_code == 200
    assert res1.json() == {"reply": "Concurrent reply", "lead_status": "qualified"}

    assert res2.status_code == 503
    assert set(res2.json().keys()) == {"reply", "lead_status"}

    # Retrying after the first request finishes returns the saved reply without calling agent again.
    res3 = client.post("/webhook/message", json=_payload("wamid.concurrent"))
    assert res3.status_code == 200
    assert res3.json() == {"reply": "Concurrent reply", "lead_status": "qualified"}
    assert call_count == 1


def test_different_message_ids_processed_independently(client, monkeypatch):
    calls = []

    def fake_respond(phone, text):
        calls.append(text)
        return f"Reply to: {text}"

    monkeypatch.setattr(agent, "respond", fake_respond)

    r1 = client.post("/webhook/message", json=_payload("wamid.a", text="First"))
    r2 = client.post("/webhook/message", json=_payload("wamid.b", text="Second"))

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json()["reply"] == "Reply to: First"
    assert r2.json()["reply"] == "Reply to: Second"
    assert calls == ["First", "Second"]


def test_failed_processing_is_not_marked_completed_and_can_retry(client, monkeypatch):
    attempts = 0

    def flaky_respond(phone, text):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("Transient LLM outage")
        return "Recovered reply"

    monkeypatch.setattr(agent, "respond", flaky_respond)

    r1 = client.post("/webhook/message", json=_payload("wamid.retry"))
    assert r1.status_code == 500
    assert set(r1.json().keys()) == {"reply", "lead_status"}

    saved_after_fail = db.get_processed_message("wamid.retry")
    assert saved_after_fail is not None
    assert saved_after_fail["status"] == "failed"

    r2 = client.post("/webhook/message", json=_payload("wamid.retry"))
    assert r2.status_code == 200
    assert r2.json() == {"reply": "Recovered reply", "lead_status": "new"}
    assert attempts == 2


def test_existing_endpoints_and_response_contract(client, monkeypatch):
    monkeypatch.setattr(agent, "respond", lambda phone, text: "Contract OK")

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"ok": True}

    webhook = client.post("/webhook/message", json=_payload("wamid.contract"))
    assert webhook.status_code == 200
    body = webhook.json()
    assert set(body.keys()) == {"reply", "lead_status"}
    assert isinstance(body["reply"], str)
    assert isinstance(body["lead_status"], str)

    leads = client.get("/leads")
    assert leads.status_code == 200
    assert any(lead["phone"] == "+919800000001" for lead in leads.json())

    detail = client.get("/leads/+919800000001")
    assert detail.status_code == 200
    assert "lead" in detail.json()
    assert "messages" in detail.json()


def test_expired_lease_processing_message_is_reclaimed(client, monkeypatch):
    past_created = (
        datetime.now(timezone.utc) - timedelta(seconds=db.PROCESSING_LEASE_SECONDS + 60)
    ).isoformat()
    expired_lease = (
        datetime.now(timezone.utc) - timedelta(seconds=30)
    ).isoformat()
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO processed_messages "
            "(message_id, phone, status, processing_token, lease_expires_at, created_at, updated_at) "
            "VALUES (?, ?, 'processing', ?, ?, ?, ?)",
            (
                "wamid.stale",
                "+919800000001",
                "abandoned-token",
                expired_lease,
                past_created,
                past_created,
            ),
        )
    conn.close()

    monkeypatch.setattr(agent, "respond", lambda phone, text: "Recovered stale message")

    res = client.post("/webhook/message", json=_payload("wamid.stale"))
    assert res.status_code == 200
    assert res.json() == {"reply": "Recovered stale message", "lead_status": "new"}

    saved = db.get_processed_message("wamid.stale")
    assert saved["status"] == "completed"
    assert saved["reply"] == "Recovered stale message"


def test_active_processing_after_120s_not_reclaimed(client, monkeypatch):
    """A message started >120s ago with an active lease must not be processed twice."""
    started_at = datetime.now(timezone.utc) - timedelta(seconds=135)
    claim = db.claim_message("wamid.long135", "+919800000001")
    assert claim["action"] == "process"
    token = claim["processing_token"]

    # Backdate created_at beyond 120s, then renew lease to simulate active long-running work.
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE processed_messages SET created_at = ? WHERE message_id = ?",
            (started_at.isoformat(), "wamid.long135"),
        )
    conn.close()
    assert db.renew_message_lease("wamid.long135", token) is True

    calls = []
    monkeypatch.setattr(agent, "respond", lambda phone, text: calls.append(text) or "Should not run")

    res = client.post("/webhook/message", json=_payload("wamid.long135"))
    assert res.status_code == 503
    assert set(res.json().keys()) == {"reply", "lead_status"}
    assert calls == []


def test_slow_ai_response_renews_lease_and_blocks_duplicate(client, monkeypatch):
    """While agent.respond runs past the initial lease window, renewal keeps ownership intact."""
    monkeypatch.setattr(db, "PROCESSING_LEASE_SECONDS", 0.25)
    monkeypatch.setattr(db, "LEASE_RENEWAL_INTERVAL_SECONDS", 0.05)

    calls = []
    started = threading.Event()

    def slow_respond(phone, text):
        calls.append(text)
        started.set()
        time.sleep(0.55)
        return "Slow AI reply"

    monkeypatch.setattr(agent, "respond", slow_respond)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            lambda: client.post("/webhook/message", json=_payload("wamid.slow_renew"))
        )
        started.wait(timeout=2)
        # Wait past the initial 0.25s lease so only lease renewal prevents reclamation.
        time.sleep(0.35)
        res_dup = client.post("/webhook/message", json=_payload("wamid.slow_renew"))
        res_first = f1.result(timeout=5)

    assert len(calls) == 1
    assert res_dup.status_code == 503
    assert set(res_dup.json().keys()) == {"reply", "lead_status"}
    assert res_first.status_code == 200
    assert res_first.json() == {"reply": "Slow AI reply", "lead_status": "new"}


def test_stale_worker_cannot_overwrite_or_fail_newer_attempt(client):
    c1 = db.claim_message("wamid.fenced", "+919800000001", lease_seconds=60)
    assert c1["action"] == "process"
    token1 = c1["processing_token"]

    # Force lease expiration so a second worker legitimately reclaims the message.
    expired = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE processed_messages SET lease_expires_at = ? WHERE message_id = ?",
            (expired, "wamid.fenced"),
        )
    conn.close()

    c2 = db.claim_message("wamid.fenced", "+919800000001", lease_seconds=60)
    assert c2["action"] == "process"
    token2 = c2["processing_token"]
    assert token2 != token1

    # Old worker cannot mark failed or overwrite while worker 2 owns it or after worker 2 completes it.
    assert db.mark_message_failed("wamid.fenced", token1) is False
    assert db.complete_message("wamid.fenced", "Stale worker reply", "new", token1) is False

    assert db.complete_message("wamid.fenced", "Newer worker reply", "qualified", token2) is True
    assert db.complete_message("wamid.fenced", "Stale overwrite", "disqualified", token1) is False
    assert db.mark_message_failed("wamid.fenced", token1) is False

    saved = db.get_processed_message("wamid.fenced")
    assert saved["status"] == "completed"
    assert saved["reply"] == "Newer worker reply"
    assert saved["lead_status"] == "qualified"


def test_slow_stale_webhook_does_not_overwrite_newer_worker(client, monkeypatch):
    worker1_entered = threading.Event()
    release_worker1 = threading.Event()

    def respond_impl(phone, text):
        if text == "first-slow":
            worker1_entered.set()
            release_worker1.wait(timeout=5)
            return "Stale worker reply"
        db.get_lead(phone)
        db.update_lead(phone, status="qualified")
        return "Newer winner reply"

    monkeypatch.setattr(agent, "respond", respond_impl)

    with ThreadPoolExecutor(max_workers=1) as pool:
        f1 = pool.submit(
            lambda: client.post(
                "/webhook/message", json=_payload("wamid.e2e_fence", text="first-slow")
            )
        )
        assert worker1_entered.wait(timeout=2)

        # Simulate worker 1 losing its lease and worker 2 taking over and finishing.
        expired = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE processed_messages SET lease_expires_at = ? WHERE message_id = ?",
                (expired, "wamid.e2e_fence"),
            )
        conn.close()

        res2 = client.post(
            "/webhook/message", json=_payload("wamid.e2e_fence", text="second-takeover")
        )
        assert res2.status_code == 200
        assert res2.json() == {
            "reply": "Newer winner reply",
            "lead_status": "qualified",
        }

        release_worker1.set()
        res1 = f1.result(timeout=5)

    assert res1.status_code == 200
    assert res1.json() == {
        "reply": "Newer winner reply",
        "lead_status": "qualified",
    }
    saved = db.get_processed_message("wamid.e2e_fence")
    assert saved["reply"] == "Newer winner reply"
    assert saved["lead_status"] == "qualified"


def test_db_failure_during_mark_message_failed_logs_both_and_returns_500(
    client, monkeypatch, caplog
):
    def failing_respond(phone, text):
        raise RuntimeError("LLM upstream exploded")

    def failing_mark_failed(message_id, processing_token):
        raise sqlite3.OperationalError("disk I/O error")

    def failing_lead_status(phone):
        raise sqlite3.OperationalError("db unavailable")

    monkeypatch.setattr(agent, "respond", failing_respond)
    monkeypatch.setattr(db, "mark_message_failed", failing_mark_failed)
    monkeypatch.setattr(db, "get_lead_status", failing_lead_status)

    with caplog.at_level(logging.ERROR):
        res = client.post("/webhook/message", json=_payload("wamid.double_fail"))

    assert res.status_code == 500
    assert res.json() == {
        "reply": "Sorry, something went wrong, please try again.",
        "lead_status": "new",
    }
    log_text = caplog.text
    assert "LLM upstream exploded" in log_text
    assert "Secondary database error while marking message_id=wamid.double_fail failed" in log_text
    assert "disk I/O error" in log_text
    assert "Secondary database error while reading lead_status" in log_text


def test_all_leads_closes_sqlite_connection(client, monkeypatch):
    opened_connections = []
    closed_connections = []
    real_connect = sqlite3.connect

    class TrackedConnection(sqlite3.Connection):
        def close(self):
            closed_connections.append(self)
            super().close()

    def tracked_connect(*args, **kwargs):
        conn = real_connect(*args, factory=TrackedConnection, **kwargs)
        opened_connections.append(conn)
        return conn

    db.get_lead("+919800000071")
    db.get_lead("+919800000072")

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    leads = db.all_leads()

    assert [lead["phone"] for lead in leads[:2]] == [
        "+919800000072",
        "+919800000071",
    ]
    assert len(opened_connections) == 1
    assert closed_connections == opened_connections
