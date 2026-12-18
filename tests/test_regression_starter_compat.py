"""Regression tests written strictly against starter (e1d70fe) APIs.

Every test here uses only functions and schemas already present in commit e1d70fe,
allowing direct pre-fix failure verification on an isolated e1d70fe worktree as well
as passing verification on the fixed codebase.
"""
import importlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import agent, config, db, main as app_main, tools
from app.prompts import SYSTEM_PROMPT


@pytest.fixture()
def starter_db(tmp_path, monkeypatch):
    db_file = tmp_path / "starter_compat.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(db, "DB_PATH", str(db_file))
    db.init_db()
    return db_file


def _payload(message_id, phone="+919800000501", text="Hello"):
    return {
        "message_id": message_id,
        "from": phone,
        "text": text,
        "timestamp": "2026-12-18T10:00:00Z",
    }


def _make_tool_call(call_id, name, arguments):
    fn = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=fn,
        model_dump=lambda: {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        },
    )


def _make_response(content="", tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def test_starter_compat_duplicate_webhook_returns_saved_reply_and_status(
    starter_db, monkeypatch
):
    def fake_respond(phone, text):
        db.get_lead(phone)
        db.update_lead(phone, status="qualified")
        return "Hi Rahul! Qualified for solar."

    monkeypatch.setattr(agent, "respond", fake_respond)

    with TestClient(app_main.app) as client:
        r1 = client.post("/webhook/message", json=_payload("wamid.compat.dup"))
        assert r1.status_code == 200
        assert r1.json() == {
            "reply": "Hi Rahul! Qualified for solar.",
            "lead_status": "qualified",
        }

        r2 = client.post("/webhook/message", json=_payload("wamid.compat.dup"))
        assert r2.status_code == 200
        assert r2.json() == {
            "reply": "Hi Rahul! Qualified for solar.",
            "lead_status": "qualified",
        }


def test_starter_compat_duplicate_webhook_survives_module_reload(
    starter_db, monkeypatch
):
    calls = []

    def fake_respond(phone, text):
        calls.append(text)
        db.get_lead(phone)
        db.update_lead(phone, status="qualifying")
        return "Persistent reply"

    monkeypatch.setattr(agent, "respond", fake_respond)

    with TestClient(app_main.app) as client1:
        r1 = client1.post("/webhook/message", json=_payload("wamid.compat.reload"))
        assert r1.status_code == 200
        assert r1.json() == {"reply": "Persistent reply", "lead_status": "qualifying"}

    # Reload app.main within the same Python process (not a full OS process restart)
    # so any in-memory deduplication set is wiped.
    reloaded_main = importlib.reload(app_main)
    with TestClient(reloaded_main.app) as client2:
        r2 = client2.post("/webhook/message", json=_payload("wamid.compat.reload"))
        assert r2.status_code == 200
        assert r2.json() == {"reply": "Persistent reply", "lead_status": "qualifying"}

    assert len(calls) == 1


def test_starter_compat_concurrent_duplicate_webhook_processed_once(
    starter_db, monkeypatch
):
    db.get_lead("+919800000501")
    first_started = threading.Event()
    second_entered = threading.Event()
    release = threading.Event()
    calls = 0
    lock = threading.Lock()

    def slow_respond(phone, text):
        nonlocal calls
        with lock:
            calls += 1
            call_index = calls
        if call_index == 1:
            first_started.set()
            # Keep request 1 blocked until request 2 finishes its claim check.
            release.wait(timeout=5)
        else:
            # Only reachable if concurrency guard failed; signal and exit without deadlock.
            second_entered.set()
        return "Concurrent OK"

    monkeypatch.setattr(agent, "respond", slow_respond)

    with TestClient(app_main.app) as client:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                lambda: client.post("/webhook/message", json=_payload("wamid.compat.conc"))
            )
            try:
                assert first_started.wait(timeout=2)
                f2 = pool.submit(
                    lambda: client.post(
                        "/webhook/message", json=_payload("wamid.compat.conc")
                    )
                )
                res2 = f2.result(timeout=5)
            finally:
                release.set()
            res1 = f1.result(timeout=5)

    assert calls == 1
    assert not second_entered.is_set()
    assert res1.status_code == 200
    assert res1.json() == {"reply": "Concurrent OK", "lead_status": "new"}
    assert res2.status_code == 503
    assert set(res2.json().keys()) == {"reply", "lead_status"}


def test_starter_compat_booking_persists_across_module_reload(starter_db):
    phone_a = "+919800000511"
    phone_b = "+919800000512"
    for p, name in ((phone_a, "Asha"), (phone_b, "Ravi")):
        db.get_lead(p)
        db.update_lead(
            p,
            name=name,
            city="Ahmedabad",
            roof_ownership="own",
            monthly_bill=3000,
            timeline="1 month",
            status="qualified",
        )

    booked = tools.book_site_visit(phone_a, "S5")
    assert booked["ok"] is True
    assert booked["slot_id"] == "S5"
    assert db.get_lead(phone_a)["status"] == "booked"
    assert db.get_lead(phone_a)["visit_slot"] == "S5"

    # Reload app.tools within the same Python process (not a full OS process restart)
    # so any in-memory SLOTS state would be reset from data/slots.json.
    reloaded_tools = importlib.reload(tools)
    available_ids = [s["slot_id"] for s in reloaded_tools.get_available_slots()["slots"]]
    assert "S5" not in available_ids

    second = reloaded_tools.book_site_visit(phone_b, "S5")
    assert second == {"ok": False, "reason": "slot already booked"}


def test_starter_compat_ist_slot_formatting_is_not_shifted():
    formatted = tools.format_slot(
        {"slot_id": "S1", "datetime": "2026-12-21 10:00", "booked": False}
    )
    assert formatted == "Monday 21 December, 10:00 AM"


def test_starter_compat_bill_parsing_and_qualification(starter_db):
    assert tools.parse_bill("₹4,500") == 4500
    assert tools.parse_bill("3k") == 3000
    assert tools.parse_bill("2.5k") == 2500

    res = tools.save_lead_details(
        "+919800000520",
        name="Nisha",
        city="Surat",
        roof_ownership="own",
        monthly_bill="3k",
        timeline="2 months",
    )
    assert res["status"] == "qualified"


def test_starter_compat_system_kw_calculation_rounding():
    assert tools.estimate_system("3500")["system_kw"] == 3.9
    assert tools.estimate_system("1500")["system_kw"] == 1.7


def test_starter_compat_first_message_persists_lead_details(starter_db):
    phone = "+919800000530"
    res = tools.save_lead_details(
        phone,
        name="Kiran",
        city="Ahmedabad",
        roof_ownership="own",
        monthly_bill="4500",
        timeline="1 month",
    )
    assert res["status"] == "qualified"

    lead = db.get_lead(phone)
    assert lead["name"] == "Kiran"
    assert lead["city"] == "Ahmedabad"
    assert lead["roof_ownership"] == "own"
    assert lead["monthly_bill"] == 4500
    assert lead["timeline"] == "1 month"
    assert lead["status"] == "qualified"


def test_starter_compat_multiple_tool_calls_executed(starter_db, monkeypatch):
    phone = "+919800000540"
    seen_msgs = []
    step = 0

    def fake_create(**kwargs):
        nonlocal step
        seen_msgs.append(list(kwargs["messages"]))
        step += 1
        if step == 1:
            return _make_response(
                content=None,
                tool_calls=[
                    _make_tool_call(
                        "tc_1",
                        "save_lead_details",
                        json.dumps(
                            {
                                "name": "Dev",
                                "city": "Rajkot",
                                "roof_ownership": "own",
                                "monthly_bill": "3600",
                                "timeline": "1 month",
                            }
                        ),
                    ),
                    _make_tool_call(
                        "tc_2", "check_service_area", json.dumps({"city": "Rajkot"})
                    ),
                    _make_tool_call(
                        "tc_3", "estimate_system", json.dumps({"monthly_bill": "3600"})
                    ),
                ],
            )
        return _make_response(content="Thanks Dev!")

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)
    reply = agent.respond(phone, "I am Dev from Rajkot, own roof, bill 3600, 1 month.")
    assert reply == "Thanks Dev!"

    tool_msgs = [m for m in seen_msgs[1] if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["tc_1", "tc_2", "tc_3"]
    assert json.loads(tool_msgs[0]["content"])["status"] == "qualified"
    assert json.loads(tool_msgs[1]["content"])["in_service_area"] is True
    assert json.loads(tool_msgs[2]["content"])["system_kw"] == 4.0
    assert db.get_lead(phone)["status"] == "qualified"


def test_starter_compat_long_chat_preserves_system_prompt_and_name(starter_db):
    phone = "+919800000550"
    db.get_lead(phone)
    tools.save_lead_details(
        phone,
        name="Meera",
        city="Vadodara",
        roof_ownership="own",
        monthly_bill="3000",
        timeline="2 months",
    )
    db.add_message(phone, "user", "Hi, my name is Meera")
    db.add_message(phone, "assistant", "Hello Meera!")
    for i in range(8):
        db.add_message(phone, "user", f"Question {i}")
        db.add_message(phone, "assistant", f"Answer {i}")

    msgs = agent.build_messages(phone)
    assert len(msgs) == 1 + agent.MAX_HISTORY
    assert msgs[0]["role"] == "system"
    assert msgs[0]["content"].startswith(SYSTEM_PROMPT)
    assert "Never offer a discount." in msgs[0]["content"]
    # Early turn mentioning Meera was trimmed, so name must survive in the system context.
    assert "Hi, my name is Meera" not in [m["content"] for m in msgs[1:]]
    assert "Meera" in msgs[0]["content"]


def test_starter_compat_unqualified_timeline_rejected_and_cannot_book(starter_db):
    phone = "+919800000560"
    db.get_lead(phone)
    res = tools.save_lead_details(
        phone,
        name="Rohan",
        city="Gandhinagar",
        roof_ownership="own",
        monthly_bill="3000",
        timeline="next year",
    )
    assert res["status"] == "disqualified"
    booking = tools.book_site_visit(phone, "S1")
    assert booking["ok"] is False
    assert "S1" in [s["slot_id"] for s in tools.get_available_slots()["slots"]]
