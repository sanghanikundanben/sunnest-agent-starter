from datetime import datetime

from app import config, db, tools


def test_service_area():
    assert tools.check_service_area("Ahmedabad")["in_service_area"] is True
    assert tools.check_service_area("Pune")["in_service_area"] is False


def test_parse_bill():
    assert tools.parse_bill("4500") == 4500


def test_estimate_caps_at_10kw():
    assert tools.estimate_system("12000")["system_kw"] == 10


def test_slots_exist(tmp_path, monkeypatch):
    db_file = tmp_path / "tools_test.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(db, "DB_PATH", str(db_file))
    monkeypatch.setattr(
        tools, "_now_ist", lambda: datetime(2026, 12, 18, 12, 0, tzinfo=tools.IST)
    )
    db.init_db()
    assert len(tools.get_available_slots()["slots"]) > 0
