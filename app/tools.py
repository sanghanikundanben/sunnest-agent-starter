import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from app import db
from app.config import MIN_BILL, SERVICE_AREA

IST = ZoneInfo("Asia/Kolkata")


def parse_bill(text):
    """Turn customer bill text into a positive integer rupee amount, or None if invalid/ambiguous."""
    if text is None or isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        if math.isnan(text) or math.isinf(text) or text <= 0:
            return None
        return int(round(text))

    s = str(text).strip()
    if not s:
        return None

    # Reject negative numbers (e.g., "-1500", "₹-500").
    if s.startswith("-") or re.search(r"(?:^|[\s₹:/(,])-\s*(?:₹|rs\.?|inr)?\s*\d", s, re.I):
        return None

    # Reject non-rupee energy/unit expressions like "3.5 kw" or "300 units".
    if re.search(r"\b(?:kw|kwh|mw|watt|watts|units?)\b", s, re.I):
        return None

    cleaned = re.sub(r"(?i)(?:₹|\b(?:rs\.?|inr|rupees?)\b)", " ", s)
    if re.search(r"[A-Za-z]\d", cleaned):
        return None

    # Collapse optional whitespace before a standalone 'k' multiplier (e.g., "2.5 k" -> "2.5k").
    cleaned = re.sub(r"(?<=\d)\s+([kK])(?![A-Za-z0-9.])", r"\1", cleaned)
    tokens = re.findall(r"\d[\d.,]*[A-Za-z]*", cleaned)
    if len(tokens) != 1:
        return None

    match = re.fullmatch(r"(\d[\d.,]*?)([A-Za-z]*)", tokens[0])
    if not match:
        return None

    num_part, suffix = match.group(1), match.group(2).lower()
    if suffix not in ("", "k"):
        return None

    if "," in num_part:
        if suffix == "k":
            return None
        valid_western = re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", num_part)
        valid_indian = re.fullmatch(r"\d{1,2}(?:,\d{2})*,\d{3}(?:\.\d+)?", num_part)
        if not (valid_western or valid_indian):
            return None
        value = float(num_part.replace(",", ""))
    else:
        if not re.fullmatch(r"\d+(?:\.\d+)?", num_part):
            return None
        value = float(num_part)

    if suffix == "k":
        value *= 1000.0

    if value <= 0 or math.isnan(value) or math.isinf(value):
        return None
    return int(round(value))


def check_service_area(city):
    ok = city.strip().lower() in SERVICE_AREA
    return {"city": city, "in_service_area": ok}


def calculate_system_kw(bill):
    """Calculate system size in kW = monthly bill / 900, rounded to 1 decimal, clamped [1.0, 10.0]."""
    return round(max(1.0, min(10.0, bill / 900)), 1)


def estimate_system(monthly_bill):
    bill = parse_bill(monthly_bill)
    if bill is None:
        return {"error": "could not read the bill amount"}
    kw = calculate_system_kw(bill)
    return {
        "monthly_bill": bill,
        "system_kw": kw,
        "price_min": int(round(kw * 55000)),
        "price_max": int(round(kw * 65000)),
    }


def _now_ist():
    return datetime.now(IST)


def _parse_slot_datetime(dt_str):
    # Slot datetimes in data/slots.json are already in Asia/Kolkata (IST).
    return datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=IST)


def format_slot(slot):
    local = _parse_slot_datetime(slot["datetime"])
    return local.strftime("%A %d %B, %I:%M %p")


def get_available_slots():
    now_ist = _now_ist()
    out = []
    for s in db.list_slots():
        dt = _parse_slot_datetime(s["datetime"])
        if not s["booked"] and dt > now_ist:
            out.append({"slot_id": s["slot_id"], "when": format_slot(s)})
    return {"slots": out}


def book_site_visit(phone, slot_id):
    result = db.book_slot(phone, slot_id)
    if not result["ok"]:
        return result
    return {
        "ok": True,
        "slot_id": slot_id,
        "when": format_slot(result["slot"]),
    }


def save_lead_details(phone, name=None, city=None, roof_ownership=None, monthly_bill=None, timeline=None):
    existing = db.get_lead(phone)
    fields = {}
    ignored = []

    if name is not None:
        clean_name = str(name).strip()
        if clean_name:
            fields["name"] = clean_name
        else:
            ignored.append("name")

    if city is not None:
        clean_city = str(city).strip()
        if clean_city:
            fields["city"] = clean_city
        else:
            ignored.append("city")

    if roof_ownership is not None:
        clean_roof = str(roof_ownership).strip()
        if clean_roof and (
            db.is_roof_owned(clean_roof) is not None
            or existing.get("roof_ownership") is None
        ):
            fields["roof_ownership"] = clean_roof
        else:
            ignored.append("roof_ownership")

    if monthly_bill is not None:
        parsed_bill = parse_bill(monthly_bill)
        if parsed_bill is not None:
            fields["monthly_bill"] = parsed_bill
            fields["system_kw"] = calculate_system_kw(parsed_bill)
        else:
            ignored.append("monthly_bill")

    if timeline is not None:
        clean_timeline = str(timeline).strip()
        if clean_timeline and (
            db.is_timeline_within_6_months(clean_timeline) is not None
            or existing.get("timeline") is None
        ):
            fields["timeline"] = clean_timeline
        else:
            ignored.append("timeline")

    db.update_lead(phone, **fields)
    lead = db.get_lead(phone)
    status = evaluate_lead(lead)
    db.update_lead(phone, status=status)
    result = {"saved": list(fields), "status": status}
    if ignored:
        result["ignored"] = ignored
    return result


def evaluate_lead(lead):
    if lead.get("status") in ("booked", "handed_off"):
        return lead["status"]

    city = lead.get("city")
    if city and city.strip().lower() not in SERVICE_AREA:
        return "out_of_area"

    roof_ok = db.is_roof_owned(lead.get("roof_ownership"))
    if roof_ok is False:
        return "disqualified"

    bill = lead.get("monthly_bill")
    if bill is not None and bill < MIN_BILL:
        return "disqualified"

    timeline_ok = db.is_timeline_within_6_months(lead.get("timeline"))
    if timeline_ok is False:
        return "disqualified"

    if (
        lead.get("name")
        and city
        and city.strip().lower() in SERVICE_AREA
        and roof_ok is True
        and bill is not None
        and bill >= MIN_BILL
        and timeline_ok is True
    ):
        return "qualified"
    return "qualifying"


def handoff_to_human(phone, reason):
    db.update_lead(phone, status="handed_off")
    return {"ok": True, "message": "A SunNest advisor will call you shortly."}


TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "save_lead_details",
            "description": "Save any lead details the customer has shared. Call this whenever you learn something new.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "city": {"type": "string"},
                    "roof_ownership": {"type": "string", "description": "own or rented"},
                    "monthly_bill": {"type": "string", "description": "monthly electricity bill as the customer said it"},
                    "timeline": {"type": "string", "description": "when they want to install"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_service_area",
            "description": "Check whether SunNest serves a city.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "estimate_system",
            "description": "Estimate system size and price range from the monthly bill.",
            "parameters": {
                "type": "object",
                "properties": {"monthly_bill": {"type": "string"}},
                "required": ["monthly_bill"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_available_slots",
            "description": "List free site visit slots.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_site_visit",
            "description": "Book a site visit slot for a qualified lead.",
            "parameters": {
                "type": "object",
                "properties": {"slot_id": {"type": "string"}},
                "required": ["slot_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "handoff_to_human",
            "description": "Hand the conversation to a human advisor.",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    },
]


def run_tool(phone, name, args):
    if name == "save_lead_details":
        return save_lead_details(phone, **args)
    if name == "check_service_area":
        return check_service_area(**args)
    if name == "estimate_system":
        return estimate_system(**args)
    if name == "get_available_slots":
        return get_available_slots()
    if name == "book_site_visit":
        return book_site_visit(phone, **args)
    if name == "handoff_to_human":
        return handoff_to_human(phone, **args)
    return {"error": f"unknown tool {name}"}
