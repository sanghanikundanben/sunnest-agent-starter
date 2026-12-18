from app import tools


def test_service_area():
    assert tools.check_service_area("Ahmedabad")["in_service_area"] is True
    assert tools.check_service_area("Pune")["in_service_area"] is False


def test_parse_bill():
    assert tools.parse_bill("4500") == 4500


def test_estimate_caps_at_10kw():
    assert tools.estimate_system("12000")["system_kw"] == 10


def test_slots_exist():
    assert len(tools.get_available_slots()["slots"]) > 0
