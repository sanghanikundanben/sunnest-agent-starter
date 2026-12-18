import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import agent, config, db, tools
from app.main import app
from app.prompts import SYSTEM_PROMPT


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "agent_test.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(db, "DB_PATH", str(db_file))
    db.init_db()
    return db_file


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


def test_build_messages_preserves_system_prompt_when_history_exceeds_max(
    isolated_db, monkeypatch
):
    monkeypatch.setattr(agent, "MAX_HISTORY", 6)
    phone = "+919800000301"

    for i in range(10):
        db.add_message(phone, "user", f"user-{i}")
        db.add_message(phone, "assistant", f"assistant-{i}")

    messages = agent.build_messages(phone)
    assert len(messages) == 7  # 1 system + 6 recent messages
    assert messages[0]["role"] == "system"
    assert messages[0]["content"].startswith(SYSTEM_PROMPT)
    assert "Never offer a discount." in messages[0]["content"]

    assert [m["content"] for m in messages[1:]] == [
        "user-7",
        "assistant-7",
        "user-8",
        "assistant-8",
        "user-9",
        "assistant-9",
    ]


def test_build_messages_empty_history_and_long_chat_name_retention(
    isolated_db, monkeypatch
):
    monkeypatch.setattr(agent, "MAX_HISTORY", 4)
    phone = "+919800000302"

    # Empty history returns just the system prompt.
    empty_msgs = agent.build_messages(phone)
    assert empty_msgs == [{"role": "system", "content": SYSTEM_PROMPT}]

    # Save customer name early, then add many turns so early user message is trimmed.
    tools.save_lead_details(
        phone,
        name="Aarav",
        city="Ahmedabad",
        roof_ownership="own",
        monthly_bill="3000",
        timeline="2 months",
    )
    for i in range(8):
        db.add_message(phone, "user", f"msg-{i}")
        db.add_message(phone, "assistant", f"reply-{i}")

    msgs = agent.build_messages(phone)
    assert len(msgs) == 5
    assert msgs[0]["role"] == "system"
    assert SYSTEM_PROMPT in msgs[0]["content"]
    assert "name=Aarav" in msgs[0]["content"]
    assert "status=qualified" in msgs[0]["content"]


def test_multiple_tool_calls_all_executed_with_matching_ids(isolated_db, monkeypatch):
    phone = "+919800000303"
    seen_payloads = []
    call_num = 0

    def fake_create(**kwargs):
        nonlocal call_num
        # Snapshot messages sent to the LLM at each step.
        seen_payloads.append(list(kwargs["messages"]))
        call_num += 1
        if call_num == 1:
            return _make_response(
                content=None,
                tool_calls=[
                    _make_tool_call(
                        "tc_save",
                        "save_lead_details",
                        json.dumps(
                            {
                                "name": "Dev",
                                "city": "Surat",
                                "roof_ownership": "own",
                                "monthly_bill": "3k",
                                "timeline": "1 month",
                            }
                        ),
                    ),
                    _make_tool_call(
                        "tc_area",
                        "check_service_area",
                        json.dumps({"city": "Surat"}),
                    ),
                    _make_tool_call(
                        "tc_est",
                        "estimate_system",
                        json.dumps({"monthly_bill": "3k"}),
                    ),
                ],
            )
        return _make_response(content="Hi Dev! A 3.3 kW system fits your Rs 3,000 bill.")

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    reply = agent.respond(
        phone,
        "I am Dev from Surat, own my roof, bill is 3k, want solar in 1 month.",
    )
    assert reply == "Hi Dev! A 3.3 kW system fits your Rs 3,000 bill."
    assert call_num == 2

    # Inspect the second LLM call's message sequence.
    second_msgs = seen_payloads[1]
    assistant_idx = next(
        i for i, m in enumerate(second_msgs) if m.get("role") == "assistant" and m.get("tool_calls")
    )
    assistant_msg = second_msgs[assistant_idx]
    assert [tc["id"] for tc in assistant_msg["tool_calls"]] == [
        "tc_save",
        "tc_area",
        "tc_est",
    ]

    tool_msgs = second_msgs[assistant_idx + 1 :]
    assert [m["role"] for m in tool_msgs] == ["tool", "tool", "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["tc_save", "tc_area", "tc_est"]

    save_res = json.loads(tool_msgs[0]["content"])
    area_res = json.loads(tool_msgs[1]["content"])
    est_res = json.loads(tool_msgs[2]["content"])
    assert save_res["status"] == "qualified"
    assert area_res["in_service_area"] is True
    assert est_res["system_kw"] == 3.3

    lead = db.get_lead(phone)
    assert lead["name"] == "Dev"
    assert lead["status"] == "qualified"


def test_unknown_tool_and_tool_exceptions_handled_safely(isolated_db, monkeypatch):
    phone = "+919800000304"
    seen_payloads = []
    call_num = 0

    def exploding_tool(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(tools, "estimate_system", exploding_tool)

    def fake_create(**kwargs):
        nonlocal call_num
        seen_payloads.append(list(kwargs["messages"]))
        call_num += 1
        if call_num == 1:
            return _make_response(
                tool_calls=[
                    _make_tool_call("tc_unknown", "offer_discount", "{}"),
                    _make_tool_call("tc_bad_json", "check_service_area", "{bad json"),
                    _make_tool_call(
                        "tc_boom", "estimate_system", json.dumps({"monthly_bill": "3000"})
                    ),
                    _make_tool_call(
                        "tc_extra_arg",
                        "save_lead_details",
                        json.dumps({"name": "Riya", "unexpected_field": "x"}),
                    ),
                ]
            )
        return _make_response(content="Sorry, I cannot offer discounts. Let me help with solar.")

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    reply = agent.respond(phone, "Give me a discount")
    assert "cannot offer discounts" in reply

    tool_msgs = [m for m in seen_payloads[1] if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == [
        "tc_unknown",
        "tc_bad_json",
        "tc_boom",
        "tc_extra_arg",
    ]
    assert "unknown tool" in json.loads(tool_msgs[0]["content"])["error"]
    assert "invalid JSON arguments" in json.loads(tool_msgs[1]["content"])["error"]
    assert "failed: RuntimeError" in json.loads(tool_msgs[2]["content"])["error"]
    assert "failed: TypeError" in json.loads(tool_msgs[3]["content"])["error"]


def test_max_iterations_limit_stops_loop_and_persists_clean_history(
    isolated_db, monkeypatch
):
    phone = "+919800000305"
    monkeypatch.setattr(agent, "MAX_AGENT_ITERATIONS", 3)
    calls = 0

    def infinite_tool_create(**kwargs):
        nonlocal calls
        calls += 1
        return _make_response(
            tool_calls=[
                _make_tool_call(
                    f"tc_{calls}", "check_service_area", json.dumps({"city": "Ahmedabad"})
                )
            ]
        )

    monkeypatch.setattr(agent.client.chat.completions, "create", infinite_tool_create)

    reply = agent.respond(phone, "Check Ahmedabad")
    assert calls == 3
    assert reply == agent.FALLBACK_REPLY

    history = db.get_history(phone)
    assert history == [
        {"role": "user", "content": "Check Ahmedabad"},
        {"role": "assistant", "content": agent.FALLBACK_REPLY},
    ]


def test_history_ordering_and_orphaned_tool_messages_filtered(isolated_db):
    phone = "+919800000306"
    db.add_message(phone, "user", "Hello")
    # Simulate an orphaned tool message left in legacy DB data.
    db.add_message(phone, "tool", '{"orphaned": true}')
    db.add_message(phone, "assistant", "Hi! How can I help?")

    msgs = agent.build_messages(phone)
    assert [m["role"] for m in msgs] == ["system", "user", "assistant"]
    assert [m["content"] for m in msgs[1:]] == ["Hello", "Hi! How can I help?"]


def test_failed_ai_response_does_not_corrupt_or_duplicate_history(
    isolated_db, monkeypatch
):
    phone = "+919800000307"
    attempt = 0

    def flaky_create(**kwargs):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            # First iteration succeeds with tool_call, second iteration raises!
            return _make_response(
                tool_calls=[
                    _make_tool_call(
                        "tc_area_fail",
                        "check_service_area",
                        json.dumps({"city": "Ahmedabad"}),
                    )
                ]
            )
        if attempt == 2:
            raise RuntimeError("Upstream LLM timeout")
        return _make_response(content="Welcome to SunNest Solar!")

    monkeypatch.setattr(agent.client.chat.completions, "create", flaky_create)

    with TestClient(app) as client:
        r1 = client.post(
            "/webhook/message",
            json={
                "message_id": "wamid.fail_hist",
                "from": phone,
                "text": "Hi Sunny",
                "timestamp": "2026-12-18T12:00:00Z",
            },
        )
        assert r1.status_code == 500
        # Nothing orphaned or duplicated saved after failed LLM turn.
        assert db.get_history(phone) == []

        r2 = client.post(
            "/webhook/message",
            json={
                "message_id": "wamid.fail_hist",
                "from": phone,
                "text": "Hi Sunny",
                "timestamp": "2026-12-18T12:00:00Z",
            },
        )
        assert r2.status_code == 200
        assert r2.json()["reply"] == "Welcome to SunNest Solar!"

    assert db.get_history(phone) == [
        {"role": "user", "content": "Hi Sunny"},
        {"role": "assistant", "content": "Welcome to SunNest Solar!"},
    ]


def test_agent_cannot_bypass_python_booking_and_qualification_rules(
    isolated_db, monkeypatch
):
    phone = "+919800000308"
    call_num = 0
    tool_outputs = []

    def fake_create(**kwargs):
        nonlocal call_num
        call_num += 1
        if call_num == 1:
            return _make_response(
                tool_calls=[
                    _make_tool_call(
                        "tc_save_unqual",
                        "save_lead_details",
                        json.dumps(
                            {
                                "name": "Vikram",
                                "city": "Pune",
                                "roof_ownership": "own",
                                "monthly_bill": "4500",
                                "timeline": "1 month",
                            }
                        ),
                    ),
                    _make_tool_call(
                        "tc_book_unqual",
                        "book_site_visit",
                        json.dumps({"slot_id": "S1"}),
                    ),
                ]
            )
        tool_outputs.extend(m for m in kwargs["messages"] if m.get("role") == "tool")
        return _make_response(content="Sorry, we do not serve Pune yet.")

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    reply = agent.respond(phone, "I am Vikram in Pune, bill 4500, book S1.")
    assert "Pune" in reply

    save_out = json.loads(tool_outputs[0]["content"])
    book_out = json.loads(tool_outputs[1]["content"])
    assert save_out["status"] == "out_of_area"
    assert book_out["ok"] is False
    assert db.get_slot("S1")["booked"] == 0
    assert db.get_lead(phone)["status"] == "out_of_area"


def test_system_prompt_forbids_rescheduling_and_uncollected_address_claims(
    isolated_db, monkeypatch
):
    phone = "+919800000309"
    monkeypatch.setattr(agent, "MAX_HISTORY", 4)

    # Even after a long conversation and booking, system prompt retains strict boundaries.
    tools.save_lead_details(
        phone,
        name="Kavita",
        city="Ahmedabad",
        roof_ownership="own",
        monthly_bill="3600",
        timeline="1 month",
    )
    for i in range(6):
        db.add_conversation_turn(phone, f"turn-{i}", f"reply-{i}")

    messages = agent.build_messages(phone)
    sys_prompt = messages[0]["content"]
    lower_prompt = sys_prompt.lower()

    assert "never promise or offer to reschedule" in lower_prompt
    assert "never claim a technician or team will visit or meet at a specific address" in lower_prompt
    assert "only state facts and make promises explicitly supported by the available tools and the faq" in lower_prompt
    # Only city is stored in customer context, never a street address.
    assert "city=Ahmedabad" in sys_prompt
    assert "address=" not in sys_prompt


def test_booking_turn_passes_unsupported_claim_guardrails_and_preserves_tools(
    isolated_db, monkeypatch
):
    phone = "+919800000310"
    captured_system_prompts = []

    # Verify backend tools still do not expose address collection or rescheduling.
    tool_names = [s["function"]["name"] for s in tools.TOOL_SCHEMAS]
    assert "reschedule" not in " ".join(tool_names).lower()
    save_props = next(
        s["function"]["parameters"]["properties"]
        for s in tools.TOOL_SCHEMAS
        if s["function"]["name"] == "save_lead_details"
    )
    assert "address" not in save_props

    tools.save_lead_details(
        phone,
        name="Meera",
        city="Surat",
        roof_ownership="own",
        monthly_bill="4500",
        timeline="1 month",
    )

    call_num = 0

    def fake_create(**kwargs):
        nonlocal call_num
        captured_system_prompts.append(kwargs["messages"][0]["content"])
        call_num += 1
        if call_num == 1:
            return _make_response(
                tool_calls=[
                    _make_tool_call(
                        "tc_book_s5",
                        "book_site_visit",
                        json.dumps({"slot_id": "S5"}),
                    )
                ]
            )
        return _make_response(
            content="Your free 45-minute site visit in Surat is confirmed for Wednesday 23 December, 10:00 AM."
        )

    monkeypatch.setattr(agent.client.chat.completions, "create", fake_create)

    reply = agent.respond(phone, "Please book Wednesday 10 AM")
    assert "reschedule" not in reply.lower()
    assert "address" not in reply.lower()
    assert len(captured_system_prompts) == 2
    for prompt_text in captured_system_prompts:
        assert "Never promise or offer to reschedule" in prompt_text
        assert "Never claim a technician or team will visit or meet at a specific address" in prompt_text
