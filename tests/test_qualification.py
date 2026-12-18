from datetime import date

import pytest

from app import config, db, tools


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "qualification_test.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(db, "DB_PATH", str(db_file))
    db.init_db()
    return db_file


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("4500", 4500),
        (4500, 4500),
        (2500.0, 2500),
        ("₹4,500", 4500),
        ("₹2,500", 2500),
        ("₹ 2,500", 2500),
        ("Rs. 3,500", 3500),
        ("INR 12,000", 12000),
        ("1,20,000", 120000),
        ("3k", 3000),
        ("3K", 3000),
        ("2.5k", 2500),
        ("2.5 k", 2500),
        ("₹3.5k", 3500),
        ("around ₹3,500 per month", 3500),
    ],
)
def test_parse_bill_valid_formats(raw, expected):
    assert tools.parse_bill(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        True,
        False,
        0,
        "0",
        -1500,
        "-1500",
        "-3k",
        "₹-500",
        "unknown",
        "not sure",
        "3k-4k",
        "2000 to 3000",
        "3.5 kw",
        "3.5kw",
        "300 units",
        "4,50",
        "3.5.2",
        "abc123",
        "3m",
        float("nan"),
        float("inf"),
    ],
)
def test_parse_bill_rejects_invalid_and_ambiguous(raw):
    assert tools.parse_bill(raw) is None


def test_estimate_system_rounding_and_bounds():
    low = tools.estimate_system("500")
    assert low == {
        "monthly_bill": 500,
        "system_kw": 1.0,
        "price_min": 55000,
        "price_max": 65000,
    }

    exact_1500 = tools.estimate_system("₹1,500")
    assert exact_1500["system_kw"] == 1.7
    assert exact_1500["price_min"] == 93500
    assert exact_1500["price_max"] == 110500

    mid = tools.estimate_system("3500")
    assert mid["system_kw"] == 3.9

    k_bill = tools.estimate_system("2.5k")
    assert k_bill["monthly_bill"] == 2500
    assert k_bill["system_kw"] == 2.8

    high = tools.estimate_system("12000")
    assert high["system_kw"] == 10.0

    assert "error" in tools.estimate_system("not sure")


def test_first_message_creates_lead_and_saves_all_details(isolated_db):
    phone = "+919800000101"
    # Brand-new phone: db.get_lead has NOT been called beforehand.
    res = tools.save_lead_details(
        phone,
        name="Kiran",
        city="Ahmedabad",
        roof_ownership="own",
        monthly_bill="3k",
        timeline="2 months",
    )
    assert res["status"] == "qualified"

    lead = db.get_lead(phone)
    assert lead["name"] == "Kiran"
    assert lead["city"] == "Ahmedabad"
    assert lead["roof_ownership"] == "own"
    assert lead["monthly_bill"] == 3000
    assert lead["system_kw"] == 3.3
    assert lead["timeline"] == "2 months"
    assert lead["status"] == "qualified"


def test_invalid_updates_preserve_existing_valid_lead_info(isolated_db):
    phone = "+919800000102"
    tools.save_lead_details(
        phone,
        name="Priya",
        city="Surat",
        roof_ownership="own",
        monthly_bill="₹4,500",
        timeline="3 months",
    )

    # Attempt to overwrite with invalid/empty values.
    res = tools.save_lead_details(
        phone,
        name="   ",
        city="",
        roof_ownership="???",
        monthly_bill="not sure",
        timeline="maybe",
    )
    assert res["status"] == "qualified"
    assert set(res["ignored"]) == {
        "name",
        "city",
        "roof_ownership",
        "monthly_bill",
        "timeline",
    }

    lead = db.get_lead(phone)
    assert lead["name"] == "Priya"
    assert lead["city"] == "Surat"
    assert lead["roof_ownership"] == "own"
    assert lead["monthly_bill"] == 4500
    assert lead["system_kw"] == 5.0
    assert lead["timeline"] == "3 months"
    assert lead["status"] == "qualified"

    # A valid bill update still updates monthly_bill and system_kw.
    tools.save_lead_details(phone, monthly_bill="2.5k")
    updated = db.get_lead(phone)
    assert updated["monthly_bill"] == 2500
    assert updated["system_kw"] == 2.8


@pytest.mark.parametrize("city", ["Ahmedabad", "Gandhinagar", "Vadodara", "Surat", "Rajkot", " surat "])
def test_qualification_valid_service_area_cities(isolated_db, city):
    phone = f"+91980000{abs(hash(city)) % 10000:04d}"
    res = tools.save_lead_details(
        phone,
        name="Test",
        city=city,
        roof_ownership="own",
        monthly_bill="3000",
        timeline="1 month",
    )
    assert res["status"] == "qualified"


def test_qualification_rejects_outside_service_area(isolated_db):
    res = tools.save_lead_details(
        "+919800000103",
        name="Neha",
        city="Pune",
        roof_ownership="own",
        monthly_bill="4500",
        timeline="1 month",
    )
    assert res["status"] == "out_of_area"


@pytest.mark.parametrize("roof", ["rented", "rent", "tenant", "no", "don't own", "leased"])
def test_qualification_rejects_non_owned_roof(isolated_db, roof):
    res = tools.save_lead_details(
        f"+91980001{abs(hash(roof)) % 1000:03d}",
        name="Amit",
        city="Ahmedabad",
        roof_ownership=roof,
        monthly_bill="4500",
        timeline="1 month",
    )
    assert res["status"] == "disqualified"


def test_qualification_bill_boundary_1500(isolated_db):
    below = tools.save_lead_details(
        "+919800000104",
        name="Below",
        city="Rajkot",
        roof_ownership="own",
        monthly_bill="1499",
        timeline="1 month",
    )
    assert below["status"] == "disqualified"

    exact = tools.save_lead_details(
        "+919800000105",
        name="Exact",
        city="Rajkot",
        roof_ownership="own",
        monthly_bill="₹1,500",
        timeline="1 month",
    )
    assert exact["status"] == "qualified"


@pytest.mark.parametrize(
    ("timeline", "expected_status"),
    [
        ("immediately", "qualified"),
        ("asap", "qualified"),
        ("this month", "qualified"),
        ("next month", "qualified"),
        ("2 weeks", "qualified"),
        ("90 days", "qualified"),
        ("3 months", "qualified"),
        ("6 months", "qualified"),
        ("six months", "qualified"),
        ("within 6 months", "qualified"),
        ("7 months", "disqualified"),
        ("12 months", "disqualified"),
        ("1 year", "disqualified"),
        ("next year", "disqualified"),
        ("2 years", "disqualified"),
        ("after 6 months", "disqualified"),
        ("more than 6 months", "disqualified"),
        ("6+ months", "disqualified"),
        ("just exploring", "disqualified"),
        ("maybe", "qualifying"),
    ],
)
def test_qualification_timeline_rules_and_6_month_boundary(
    isolated_db, timeline, expected_status
):
    phone = f"+91980002{abs(hash(timeline)) % 10000:04d}"
    res = tools.save_lead_details(
        phone,
        name="Sonal",
        city="Vadodara",
        roof_ownership="own",
        monthly_bill="3000",
        timeline=timeline,
    )
    assert res["status"] == expected_status


def test_ai_cannot_mark_unqualified_lead_as_qualified_or_book(isolated_db):
    save_schema = next(
        s["function"] for s in tools.TOOL_SCHEMAS if s["function"]["name"] == "save_lead_details"
    )
    assert "status" not in save_schema["parameters"]["properties"]

    phone = "+919800000106"
    tools.save_lead_details(
        phone,
        name="Rohan",
        city="Gandhinagar",
        roof_ownership="own",
        monthly_bill="3000",
        timeline="next year",
    )
    assert db.get_lead(phone)["status"] == "disqualified"
    assert tools.book_site_visit(phone, "S1")["ok"] is False

    # Even if status were forced to 'qualified' in DB, Python booking check still rejects it.
    db.update_lead(phone, status="qualified")
    res = tools.book_site_visit(phone, "S1")
    assert res == {"ok": False, "reason": "lead installation timeline is not within 6 months"}


def test_six_calendar_month_boundary_and_over_180_days(isolated_db, monkeypatch):
    # From 2026-12-18, 6 calendar months ends on 2027-06-18 (182 days).
    monkeypatch.setattr(db, "_today_ist", lambda: date(2026, 12, 18))

    assert db.is_timeline_within_6_months("6 months") is True
    assert db.is_timeline_within_6_months("182 days") is True
    assert db.is_timeline_within_6_months("183 days") is False
    assert db.is_timeline_within_6_months("26 weeks") is True
    assert db.is_timeline_within_6_months("27 weeks") is False
    assert db.is_timeline_within_6_months("June 18, 2027") is True
    assert db.is_timeline_within_6_months("2027-06-18") is True
    assert db.is_timeline_within_6_months("June 19, 2027") is False
    assert db.is_timeline_within_6_months("2027-06-19") is False

    # End-of-month clamping: 2026-08-31 + 6 calendar months -> 2027-02-28 (181 days).
    monkeypatch.setattr(db, "_today_ist", lambda: date(2026, 8, 31))
    assert db.is_timeline_within_6_months("181 days") is True
    assert db.is_timeline_within_6_months("182 days") is False
    assert db.is_timeline_within_6_months("26 weeks") is False

    # Verify save_lead_details qualifies 182 days on 2026-12-18.
    monkeypatch.setattr(db, "_today_ist", lambda: date(2026, 12, 18))
    res = tools.save_lead_details(
        "+919800000107",
        name="Tarun",
        city="Ahmedabad",
        roof_ownership="own",
        monthly_bill="3000",
        timeline="182 days",
    )
    assert res["status"] == "qualified"


@pytest.mark.parametrize(
    ("timeline", "expected_status"),
    [
        ("by May 2027", "qualified"),
        ("15 May 2027", "qualified"),
        ("2027-05-15", "qualified"),
        ("July 2027", "disqualified"),
        ("in August 2027", "disqualified"),
        ("2027-07-01", "disqualified"),
        ("June 2027", "qualifying"),
        ("May", "qualifying"),
        ("sometime next quarter", "qualifying"),
        ("2027-02-30", "qualifying"),
        ("31 Feb 2027", "qualifying"),
        ("2025-01-01", "disqualified"),
        ("15 May 2025", "disqualified"),
        ("May 15, 2025", "disqualified"),
        ("January 2025", "disqualified"),
        ("November 2026", "disqualified"),
    ],
)
def test_target_date_and_ambiguous_timeline_qualification(
    isolated_db, monkeypatch, timeline, expected_status
):
    monkeypatch.setattr(db, "_today_ist", lambda: date(2026, 12, 18))
    phone = f"+91980003{abs(hash(timeline)) % 10000:04d}"
    res = tools.save_lead_details(
        phone,
        name="Kavya",
        city="Surat",
        roof_ownership="own",
        monthly_bill="3500",
        timeline=timeline,
    )
    assert res["status"] == expected_status


def test_past_timeline_cannot_book_even_if_status_forced_qualified(
    isolated_db, monkeypatch
):
    monkeypatch.setattr(db, "_today_ist", lambda: date(2026, 12, 18))
    for idx, past_timeline in enumerate(("2025-01-01", "15 May 2025", "January 2025")):
        phone = f"+91980004000{idx}"
        res = tools.save_lead_details(
            phone,
            name="Kavya",
            city="Surat",
            roof_ownership="own",
            monthly_bill="3500",
            timeline=past_timeline,
        )
        assert res["status"] == "disqualified"

        db.update_lead(phone, status="qualified")
        booking = tools.book_site_visit(phone, "S1")
        assert booking == {
            "ok": False,
            "reason": "lead installation timeline is not within 6 months",
        }
        assert db.get_slot("S1")["booked"] == 0
