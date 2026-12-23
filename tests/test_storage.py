import json

from wireless_limitless.storage import Storage


def test_roundtrip_and_unknown_key(tmp_path):
    path = tmp_path / "settings.json"
    Storage(path).set("checkUpdatesOnStart", False)
    assert Storage(path).get("checkUpdatesOnStart") is False


def test_corrupt_settings_are_kept_aside(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"checkUpdatesOnStart": fal', encoding="utf-8")
    store = Storage(path)
    assert store.get("checkUpdatesOnStart") is True
    store.set("selectedDevice", "bt-1")
    assert (tmp_path / "settings.bad.json").read_text(encoding="utf-8") == '{"checkUpdatesOnStart": fal'
    assert json.loads(path.read_text(encoding="utf-8"))["selectedDevice"] == "bt-1"


def test_non_object_settings_are_kept_aside(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("[1, 2]", encoding="utf-8")
    Storage(path)
    assert (tmp_path / "settings.bad.json").exists()


def test_settings_from_1_1_0_still_load(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"lastDevice": {"address": "x", "vendorId": 1}, "selectedDevice": "bt-2"}), encoding="utf-8")
    store = Storage(path)
    assert store.get("selectedDevice") == "bt-2"
    assert store.get("lastDevice") == {"address": "x", "vendorId": 1}
    assert store.get("qcyDevices") == {}
