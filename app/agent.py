import json
import logging

from openai import OpenAI

from app import db, tools
from app.config import (
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_MODEL,
    MAX_AGENT_ITERATIONS,
    MAX_HISTORY,
)
from app.prompts import SYSTEM_PROMPT

log = logging.getLogger("sunnest.agent")
client = OpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY or "missing", timeout=30)

FALLBACK_REPLY = "Let me connect you with our team."


def _format_lead_context(lead):
    if not lead:
        return ""
    parts = []
    for key in (
        "name",
        "city",
        "roof_ownership",
        "monthly_bill",
        "timeline",
        "system_kw",
        "visit_slot",
    ):
        val = lead.get(key)
        if val is not None and val != "":
            parts.append(f"{key}={val}")
    status = lead.get("status")
    if status and status != "new":
        parts.append(f"status={status}")
    if not parts:
        return ""
    return "\nKnown customer record (authoritative from database): " + ", ".join(parts)


def build_messages(phone):
    history = db.get_history(phone)
    # Only keep valid conversational user/assistant messages; never pass orphaned tool messages.
    conv_history = [
        {"role": m["role"], "content": str(m["content"])}
        for m in history
        if m.get("role") in ("user", "assistant") and m.get("content") is not None
    ]
    recent = conv_history[-MAX_HISTORY:] if MAX_HISTORY > 0 else []
    lead = db.get_existing_lead(phone)
    system_content = SYSTEM_PROMPT + _format_lead_context(lead)
    return [{"role": "system", "content": system_content}] + recent


def _serialize_tool_call(tc):
    if hasattr(tc, "model_dump"):
        return tc.model_dump()
    return {
        "id": tc.id,
        "type": getattr(tc, "type", "function"),
        "function": {
            "name": tc.function.name,
            "arguments": tc.function.arguments,
        },
    }


def _execute_tool_call(phone, call):
    tool_name = getattr(getattr(call, "function", None), "name", None) or ""
    raw_args = getattr(getattr(call, "function", None), "arguments", None)

    if raw_args is None or raw_args == "":
        args = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        try:
            args = json.loads(raw_args)
        except (json.JSONDecodeError, TypeError):
            log.warning(
                "Invalid JSON arguments for tool=%s call_id=%s",
                tool_name,
                getattr(call, "id", None),
            )
            return {"error": f"invalid JSON arguments for tool '{tool_name}'"}

    if not isinstance(args, dict):
        return {"error": f"tool '{tool_name}' arguments must be a JSON object"}

    try:
        return tools.run_tool(phone, tool_name, args)
    except Exception as exc:
        log.exception(
            "Tool execution failed for tool=%s phone=%s call_id=%s",
            tool_name,
            phone,
            getattr(call, "id", None),
        )
        return {"error": f"tool '{tool_name}' failed: {type(exc).__name__}"}


def respond(phone, user_text):
    messages = build_messages(phone)
    messages.append({"role": "user", "content": user_text})

    max_iters = max(1, int(MAX_AGENT_ITERATIONS))
    for iteration in range(max_iters):
        try:
            resp = client.chat.completions.create(
                model=LLM_MODEL,
                messages=messages,
                tools=tools.TOOL_SCHEMAS,
                temperature=0.3,
            )
        except Exception:
            log.exception(
                "LLM request failed for phone=%s at iteration=%d",
                phone,
                iteration,
            )
            raise

        if not getattr(resp, "choices", None):
            raise RuntimeError("LLM response contained no choices")

        msg = resp.choices[0].message

        if msg.tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content,
                    "tool_calls": [_serialize_tool_call(tc) for tc in msg.tool_calls],
                }
            )
            for call in msg.tool_calls:
                result = _execute_tool_call(phone, call)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": json.dumps(result),
                    }
                )
            continue

        reply = msg.content or ""
        db.add_conversation_turn(phone, user_text, reply)
        return reply

    log.warning(
        "Reached maximum agent iterations (%d) for phone=%s",
        max_iters,
        phone,
    )
    db.add_conversation_turn(phone, user_text, FALLBACK_REPLY)
    return FALLBACK_REPLY
