import logging

from fastapi import FastAPI
from pydantic import BaseModel, Field

from app import agent, db

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="SunNest WhatsApp agent")

_seen_message_ids = set()


class IncomingMessage(BaseModel):
    message_id: str
    from_: str = Field(alias="from")
    text: str
    timestamp: str


@app.on_event("startup")
def startup():
    db.init_db()


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/webhook/message")
def webhook(msg: IncomingMessage):
    if msg.message_id in _seen_message_ids:
        return {"reply": None, "duplicate": True}

    try:
        reply = agent.respond(msg.from_, msg.text)
    except Exception:
        reply = "Sorry, something went wrong, please try again."

    _seen_message_ids.add(msg.message_id)
    lead = db.get_lead(msg.from_)
    return {"reply": reply, "lead_status": lead["status"]}


@app.get("/leads")
def leads():
    return db.all_leads()


@app.get("/leads/{phone}")
def lead_detail(phone: str):
    return {"lead": db.get_lead(phone), "messages": db.get_history(phone)}
