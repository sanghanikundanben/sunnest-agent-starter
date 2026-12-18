"""Chat with the agent from your terminal: python scripts/chat.py +919800000001"""
import sys
import uuid
from datetime import datetime, timezone

import httpx

BASE = "http://localhost:8000"
phone = sys.argv[1] if len(sys.argv) > 1 else "+919800000001"

while True:
    text = input("you> ").strip()
    if not text:
        continue
    r = httpx.post(
        f"{BASE}/webhook/message",
        json={
            "message_id": f"wamid.{uuid.uuid4().hex[:10]}",
            "from": phone,
            "text": text,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        timeout=60,
    )
    data = r.json()
    print(f"sunny> {data.get('reply')}   [{data.get('lead_status')}]")
