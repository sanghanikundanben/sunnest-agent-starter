import json
import logging

from openai import OpenAI

from app import db, tools
from app.config import LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, MAX_HISTORY
from app.prompts import SYSTEM_PROMPT

log = logging.getLogger("sunnest.agent")
client = OpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY or "missing", timeout=30)


def build_messages(phone):
    history = db.get_history(phone)
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history
    # Keep the context small so we don't pay for long chats.
    return messages[-MAX_HISTORY:]


def respond(phone, user_text):
    db.add_message(phone, "user", user_text)
    messages = build_messages(phone)

    for _ in range(5):
        resp = client.chat.completions.create(
            model=LLM_MODEL,
            messages=messages,
            tools=tools.TOOL_SCHEMAS,
            temperature=0.3,
        )
        msg = resp.choices[0].message

        if msg.tool_calls:
            call = msg.tool_calls[0]
            args = json.loads(call.function.arguments or "{}")
            result = tools.run_tool(phone, call.function.name, args)
            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content,
                    "tool_calls": [tc.model_dump() for tc in msg.tool_calls],
                }
            )
            messages.append(
                {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)}
            )
            continue

        reply = msg.content or ""
        db.add_message(phone, "assistant", reply)
        return reply

    reply = "Let me connect you with our team."
    db.add_message(phone, "assistant", reply)
    return reply
