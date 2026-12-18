import logging
import threading

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import agent, db

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("sunnest.main")
app = FastAPI(title="SunNest WhatsApp agent")


class _LeaseRenewer:
    """Renew an active processing lease periodically until processing finishes."""

    def __init__(self, message_id: str, processing_token: str):
        self.message_id = message_id
        self.processing_token = processing_token
        self._stop = threading.Event()
        self._thread = None

    def _run(self):
        lease_seconds = db.PROCESSING_LEASE_SECONDS
        interval = min(
            db.LEASE_RENEWAL_INTERVAL_SECONDS,
            max(0.01, lease_seconds / 3.0),
        )
        while not self._stop.wait(interval):
            try:
                still_owned = db.renew_message_lease(
                    self.message_id, self.processing_token, lease_seconds
                )
            except Exception:
                logger.warning(
                    "Failed to renew processing lease for message_id=%s",
                    self.message_id,
                    exc_info=True,
                )
                continue
            if not still_owned:
                break

    def __enter__(self):
        self._thread = threading.Thread(
            target=self._run,
            name=f"lease-renew-{self.message_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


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


def _safe_lead_status(phone: str) -> str:
    try:
        return db.get_lead_status(phone)
    except Exception:
        logger.exception(
            "Secondary database error while reading lead_status for phone=%s",
            phone,
        )
        return "new"


@app.post("/webhook/message")
def webhook(msg: IncomingMessage):
    claim = db.claim_message(msg.message_id, msg.from_)
    if claim["action"] == "duplicate":
        return {"reply": claim["reply"], "lead_status": claim["lead_status"]}

    if claim["action"] == "in_progress":
        return JSONResponse(
            status_code=503,
            content={
                "reply": "Message is already being processed. Please try again shortly.",
                "lead_status": _safe_lead_status(msg.from_),
            },
        )

    processing_token = claim["processing_token"]
    try:
        with _LeaseRenewer(msg.message_id, processing_token):
            reply = agent.respond(msg.from_, msg.text)
        lead = db.get_lead(msg.from_)
        completed = db.complete_message(
            msg.message_id, reply, lead["status"], processing_token
        )
        if not completed:
            logger.warning(
                "Lost processing ownership before completing message_id=%s",
                msg.message_id,
            )
            saved = db.get_processed_message(msg.message_id)
            if saved and saved["status"] == "completed":
                return {"reply": saved["reply"], "lead_status": saved["lead_status"]}
            return JSONResponse(
                status_code=409,
                content={
                    "reply": "Message processing was superseded. Please retry shortly.",
                    "lead_status": lead["status"],
                },
            )
    except Exception:
        logger.exception("Failed to process message_id=%s", msg.message_id)
        try:
            db.mark_message_failed(msg.message_id, processing_token)
        except Exception:
            logger.exception(
                "Secondary database error while marking message_id=%s failed",
                msg.message_id,
            )
        return JSONResponse(
            status_code=500,
            content={
                "reply": "Sorry, something went wrong, please try again.",
                "lead_status": _safe_lead_status(msg.from_),
            },
        )

    return {"reply": reply, "lead_status": lead["status"]}


@app.get("/leads")
def leads():
    return db.all_leads()


@app.get("/leads/{phone}")
def lead_detail(phone: str):
    return {"lead": db.get_lead(phone), "messages": db.get_history(phone)}
