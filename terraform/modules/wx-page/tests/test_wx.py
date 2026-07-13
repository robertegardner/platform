import sys, os, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wx


def test_map_mqtt_scalar_and_health():
    assert wx.map_mqtt("sdr/davis/temperature_f", "78.9") == {"temperature_f": 78.9}
    h = json.dumps({"packets_per_min": 22.1, "missed_ratio": 0.011, "fhss_locked": True})
    m = wx.map_mqtt("sdr/davis/health", h)
    assert m == {"packets_per_min": 22.1, "missed_ratio": 0.011, "fhss_locked": True}
    assert wx.map_mqtt("sdr/davis/bogus", "1") == {}      # unknown topics drop
    assert wx.map_mqtt("sdr/davis/temperature_f", "junk") == {}  # bad payloads drop


def test_state_store_ages_and_staleness():
    s = wx.StateStore()
    s.update("temperature_f", 78.9, now=1000.0)
    snap = s.snapshot(now=1030.0)
    assert snap["temperature_f"] == {"v": 78.9, "age": 30}
    snap = s.snapshot(now=1000.0 + wx.STALE_S + 1)
    assert snap["temperature_f"]["v"] is None            # stale -> None, age kept
    assert snap["temperature_f"]["age"] == wx.STALE_S + 1
    assert s.snapshot(now=1.0)["humidity"] == {"v": None, "age": None}


def test_map_ha_states():
    states = [
        {"entity_id": "sensor.davis_dewpoint", "state": "67.9"},
        {"entity_id": "sensor.davis_pressure_trend", "state": "steady"},
        {"entity_id": "binary_sensor.davis_battery", "state": "off"},
        {"entity_id": "sensor.davis_rain_today", "state": "unknown"},
        {"entity_id": "sensor.other", "state": "1"},
    ]
    m = wx.map_ha_states(states)
    assert m == {"dewpoint": 67.9, "pressure_trend": "steady", "battery_low": False}
