import logging

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import agent, db

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("sunnest.main")
app = FastAPI(title="SunNest WhatsApp agent")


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
    claim = db.claim_message(msg.message_id, msg.from_)
    if claim["action"] == "duplicate":
        return {"reply": claim["reply"], "lead_status": claim["lead_status"]}

    if claim["action"] == "in_progress":
        lead_status = db.get_lead_status(msg.from_)
        return JSONResponse(
            status_code=503,
            content={
                "reply": "Message is already being processed. Please try again shortly.",
                "lead_status": lead_status,
            },
        )

    try:
        reply = agent.respond(msg.from_, msg.text)
        lead = db.get_lead(msg.from_)
        db.complete_message(msg.message_id, reply, lead["status"])
    except Exception:
        logger.exception("Failed to process message_id=%s", msg.message_id)
        db.mark_message_failed(msg.message_id)
        lead_status = db.get_lead_status(msg.from_)
        return JSONResponse(
            status_code=500,
            content={
                "reply": "Sorry, something went wrong, please try again.",
                "lead_status": lead_status,
            },
        )

    return {"reply": reply, "lead_status": lead["status"]}


@app.get("/leads")
def leads():
    return db.all_leads()


@app.get("/leads/{phone}")
def lead_detail(phone: str):
    return {"lead": db.get_lead(phone), "messages": db.get_history(phone)}
