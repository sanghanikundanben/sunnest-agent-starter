import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import agent, config, db, tools
from app.main import app

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "booking_test.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(db, "DB_PATH", str(db_file))
    # Pin IST time before all slots in data/slots.json (2026-12-21..23).
    monkeypatch.setattr(
        tools, "_now_ist", lambda: datetime(2026, 12, 18, 12, 0, tzinfo=IST)
    )
    db.init_db()
    return db_file


def _create_qualified_lead(phone, name="Asha", city="Ahmedabad", bill=3000):
    db.get_lead(phone)
    db.update_lead(
        phone,
        name=name,
        city=city,
        roof_ownership="own",
        monthly_bill=bill,
        timeline="1 month",
        status="qualified",
    )


def test_book_slot_successfully(isolated_db):
    _create_qualified_lead("+919800000010")

    res = tools.book_site_visit("+919800000010", "S1")
    assert res == {
        "ok": True,
        "slot_id": "S1",
        "when": "Monday 21 December, 10:00 AM",
    }

    slot = db.get_slot("S1")
    assert slot["booked"] == 1
    assert slot["booked_by"] == "+919800000010"

    lead = db.get_lead("+919800000010")
    assert lead["status"] == "booked"
    assert lead["visit_slot"] == "S1"


def test_booking_persists_across_restart_and_db_reinit(isolated_db):
    _create_qualified_lead("+919800000011")
    res = tools.book_site_visit("+919800000011", "S5")
    assert res["ok"] is True

    # Simulate server restart and database reinitialization.
    db.init_db()

    available_ids = [s["slot_id"] for s in tools.get_available_slots()["slots"]]
    assert "S5" not in available_ids

    _create_qualified_lead("+919800000012", name="Ravi")
    second_attempt = tools.book_site_visit("+919800000012", "S5")
    assert second_attempt == {"ok": False, "reason": "slot already booked"}


def test_existing_bookings_not_overwritten_during_init_db(isolated_db):
    _create_qualified_lead("+919800000013")
    assert tools.book_site_visit("+919800000013", "S1")["ok"] is True

    # Re-run init_db and seed_slots using data/slots.json where S1 is booked=false.
    db.init_db()
    db.seed_slots()

    s1 = db.get_slot("S1")
    assert s1["booked"] == 1
    assert s1["booked_by"] == "+919800000013"

    # Pre-booked slots in data/slots.json remain booked as well.
    assert db.get_slot("S2")["booked"] == 1
    assert db.get_slot("S4")["booked"] == 1


def test_concurrent_double_booking_allows_only_one_customer(isolated_db):
    phone_a = "+919800000021"
    phone_b = "+919800000022"
    _create_qualified_lead(phone_a, name="Customer A")
    _create_qualified_lead(phone_b, name="Customer B")

    barrier = threading.Barrier(2)

    def attempt_book(phone):
        barrier.wait(timeout=5)
        return tools.book_site_visit(phone, "S3")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(attempt_book, phone_a)
        f_b = pool.submit(attempt_book, phone_b)
        res_a = f_a.result(timeout=5)
        res_b = f_b.result(timeout=5)

    results = [res_a, res_b]
    successes = [r for r in results if r["ok"] is True]
    failures = [r for r in results if r["ok"] is False]

    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0] == {"ok": False, "reason": "slot already booked"}

    slot = db.get_slot("S3")
    assert slot["booked"] == 1
    winner = slot["booked_by"]
    loser = phone_b if winner == phone_a else phone_a

    assert db.get_lead(winner)["status"] == "booked"
    assert db.get_lead(winner)["visit_slot"] == "S3"
    assert db.get_lead(loser)["status"] == "qualified"
    assert db.get_lead(loser)["visit_slot"] is None


def test_booked_slot_is_not_returned_as_available(isolated_db):
    before_ids = [s["slot_id"] for s in tools.get_available_slots()["slots"]]
    assert "S6" in before_ids
    # S2 and S4 are pre-booked in data/slots.json
    assert "S2" not in before_ids
    assert "S4" not in before_ids

    _create_qualified_lead("+919800000030")
    assert tools.book_site_visit("+919800000030", "S6")["ok"] is True

    after_ids = [s["slot_id"] for s in tools.get_available_slots()["slots"]]
    assert "S6" not in after_ids


def test_unqualified_and_already_booked_leads_cannot_book(isolated_db):
    # 1. Unknown lead (never existed in DB)
    assert tools.book_site_visit("+919800000099", "S1") == {
        "ok": False,
        "reason": "lead not found",
    }

    # 2. Qualifying (incomplete) lead
    db.get_lead("+919800000041")
    db.update_lead("+919800000041", name="Test", status="qualifying")
    res_qualifying = tools.book_site_visit("+919800000041", "S1")
    assert res_qualifying["ok"] is False

    # 3. Out-of-area lead
    db.get_lead("+919800000042")
    db.update_lead(
        "+919800000042",
        name="Out",
        city="Pune",
        roof_ownership="own",
        monthly_bill=3000,
        timeline="1 month",
        status="out_of_area",
    )
    assert tools.book_site_visit("+919800000042", "S1")["ok"] is False

    # 4. Disqualified lead (low bill / rented)
    db.get_lead("+919800000043")
    db.update_lead(
        "+919800000043",
        name="Low",
        city="Surat",
        roof_ownership="rented",
        monthly_bill=900,
        timeline="1 month",
        status="disqualified",
    )
    assert tools.book_site_visit("+919800000043", "S1")["ok"] is False

    # 5. Even if status was forced to 'qualified', business rules still block Pune
    db.update_lead("+919800000042", status="qualified")
    assert tools.book_site_visit("+919800000042", "S1")["ok"] is False

    # 6. Already-booked customer cannot book a second slot
    _create_qualified_lead("+919800000044")
    assert tools.book_site_visit("+919800000044", "S1")["ok"] is True
    second = tools.book_site_visit("+919800000044", "S3")
    assert second == {"ok": False, "reason": "lead already has a booked site visit"}
    assert db.get_slot("S3")["booked"] == 0


def test_invalid_slot_id_rejected_safely(isolated_db):
    _create_qualified_lead("+919800000050")
    res = tools.book_site_visit("+919800000050", "S999")
    assert res == {"ok": False, "reason": "unknown slot"}

    lead = db.get_lead("+919800000050")
    assert lead["status"] == "qualified"
    assert lead["visit_slot"] is None


def test_ist_slot_formatting_shows_exact_ist_time(isolated_db):
    slots = {s["slot_id"]: s["when"] for s in tools.get_available_slots()["slots"]}
    # data/slots.json has S1 at "2026-12-21 10:00" IST -> must be 10:00 AM, not 03:30 PM.
    assert slots["S1"] == "Monday 21 December, 10:00 AM"
    assert slots["S3"] == "Tuesday 22 December, 11:00 AM"
    assert slots["S5"] == "Wednesday 23 December, 10:00 AM"
    assert slots["S6"] == "Wednesday 23 December, 05:00 PM"


def test_past_slots_excluded_using_ist_clock(isolated_db, monkeypatch):
    # At 2026-12-21 10:30 IST (05:00 UTC), S1 (10:00 IST) is in the past in IST,
    # even though 10:00 > 05:00 if mistakenly compared against UTC!
    monkeypatch.setattr(
        tools, "_now_ist", lambda: datetime(2026, 12, 21, 10, 30, tzinfo=IST)
    )
    available_ids = [s["slot_id"] for s in tools.get_available_slots()["slots"]]
    assert "S1" not in available_ids
    assert available_ids == ["S3", "S5", "S6"]


def test_webhook_booking_persists_across_restart_without_real_llm(
    isolated_db, monkeypatch
):
    def fake_respond(phone, text):
        db.get_lead(phone)
        tools.save_lead_details(
            phone,
            name="Meera",
            city="Vadodara",
            roof_ownership="own",
            monthly_bill="3600",
            timeline="1 month",
        )
        booked = tools.book_site_visit(phone, "S5")
        assert booked["ok"] is True
        return f"Booked your site visit for {booked['when']}."

    monkeypatch.setattr(agent, "respond", fake_respond)

    with TestClient(app) as client:
        res = client.post(
            "/webhook/message",
            json={
                "message_id": "wamid.book.1",
                "from": "+919800000060",
                "text": "Book S5 please",
                "timestamp": "2026-12-18T12:00:00Z",
            },
        )
        assert res.status_code == 200
        assert res.json() == {
            "reply": "Booked your site visit for Wednesday 23 December, 10:00 AM.",
            "lead_status": "booked",
        }

    # Restart simulation
    db.init_db()
    with TestClient(app) as client2:
        detail = client2.get("/leads/+919800000060")
        assert detail.status_code == 200
        assert detail.json()["lead"]["visit_slot"] == "S5"
        assert detail.json()["lead"]["status"] == "booked"

    assert "S5" not in [s["slot_id"] for s in tools.get_available_slots()["slots"]]
