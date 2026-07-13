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


def _hourly_entry(hour):
    return {
        "datetime": "2026-07-13T%02d:00:00+00:00" % hour,
        "condition": "sunny",
        "temperature": 70.0 + hour,
        "precipitation_probability": 10,
    }


def test_map_forecasts():
    hourly_resp = {
        "service_response": {
            "weather.pirateweather": {
                "forecast": [_hourly_entry(h) for h in range(14)],  # 14 -> truncate to 12
            }
        }
    }
    daily_resp = {
        "service_response": {
            "weather.kmocapeg36": {
                "forecast": [
                    {
                        "datetime": "2026-07-13T00:00:00+00:00",
                        "condition": "partlycloudy",
                        "temperature": 88.0,
                        "templow": 68.0,
                        "precipitation_probability": 20,
                    },
                    {
                        "datetime": "2026-07-14T00:00:00+00:00",
                        "condition": "rainy",
                        "temperature": 79.0,
                        # no templow -> lo is None
                        "precipitation_probability": 80,
                    },
                    {
                        # missing condition/precip keys entirely -> None
                        "datetime": "2026-07-15T00:00:00+00:00",
                        "temperature": 81.0,
                        "templow": 60.0,
                    },
                ]
            }
        }
    }

    result = wx.map_forecasts(hourly_resp, daily_resp)

    assert len(result["hourly"]) == 12
    assert result["hourly"][0] == {
        "t": 1783900800,
        "temp": 70.0,
        "cond": "sunny",
        "precip_pct": 10,
    }
    assert result["daily"] == [
        {"t": 1783900800, "hi": 88.0, "lo": 68.0, "cond": "partlycloudy", "precip_pct": 20},
        {"t": 1783987200, "hi": 79.0, "lo": None, "cond": "rainy", "precip_pct": 80},
        {"t": 1784073600, "hi": 81.0, "lo": 60.0, "cond": None, "precip_pct": None},
    ]


def test_map_statistics():
    result = {
        "sensor.davis_temperature": [
            {"start": 1760000000000, "mean": 78.1, "max": 79.0, "min": 77.0},
            {"start": 1760000300000, "mean": None, "max": None, "min": None},  # gap: no reading
        ],
        "sensor.davis_rain_total": [
            {"start": 1760000000000, "mean": 0.2, "max": 0.5, "min": 0.0},
        ],
        # sensor.davis_dewpoint, wind, gust, pressure, solar, uv all absent
        # entirely -> empty series, no KeyError.
    }

    out = wx.map_statistics(result, "24h")

    assert out["span"] == "24h"
    series = out["series"]
    assert series["temp"] == [[1760000000, 78.1], [1760000300, None]]
    assert series["rain"] == [[1760000000, 0.5]]  # rain uses "max", not "mean"
    assert series["dew"] == []
    assert set(series.keys()) == set(wx.HISTORY_STATS.keys())


def test_map_alert_active_passthrough():
    body = {"active": {"event": "Severe Thunderstorm Warning", "expires": 2000, "text": "..."}}
    assert wx.map_alert(body, now=1000) == {
        "event": "Severe Thunderstorm Warning",
        "expires": 2000,
        "text": "...",
    }


def test_map_alert_missing_optional_keys_become_none():
    body = {"active": {}}
    assert wx.map_alert(body, now=1000) == {"event": None, "expires": None, "text": None}


def test_map_alert_expired_is_none():
    body = {"active": {"event": "Flood Watch", "expires": 500}}
    assert wx.map_alert(body, now=1000) is None


def test_map_alert_absent_is_none():
    assert wx.map_alert({"active": None}, now=1000) is None
    assert wx.map_alert({}, now=1000) is None


def test_map_alert_expires_equal_to_now_is_still_active():
    # spec is strict `expires < now`: an alert expiring exactly now is kept
    body = {"active": {"event": "Heat Advisory", "expires": 1000}}
    assert wx.map_alert(body, now=1000) == {
        "event": "Heat Advisory",
        "expires": 1000,
        "text": None,
    }


def test_map_alert_non_dict_active_is_none():
    assert wx.map_alert({"active": "oops"}, now=1000) is None
    assert wx.map_alert({"active": [1, 2]}, now=1000) is None


def test_map_alert_non_numeric_expires_keeps_alert():
    # malformed expires (e.g. ISO string) is treated as non-expiring, not a crash
    body = {"active": {"event": "Flood Watch", "expires": "2026-07-13T00:00:00Z"}}
    assert wx.map_alert(body, now=1000) == {
        "event": "Flood Watch",
        "expires": "2026-07-13T00:00:00Z",
        "text": None,
    }


def test_map_goes_meta_url_key_variants():
    assert wx.map_goes_meta({"age_sec": 45, "url": "http://x/latest.jpg"}) == {
        "age_sec": 45,
        "url": "http://x/latest.jpg",
    }
    assert wx.map_goes_meta({"age_sec": 12, "path": "/goes/latest.jpg"}) == {
        "age_sec": 12,
        "url": "/goes/latest.jpg",
    }
    assert wx.map_goes_meta({"age_sec": 3, "latest": "latest.jpg"}) == {
        "age_sec": 3,
        "url": "latest.jpg",
    }
    # first present key wins when more than one is set
    assert wx.map_goes_meta({"age_sec": 1, "url": "a.jpg", "path": "b.jpg"})["url"] == "a.jpg"


def test_map_goes_meta_non_string_url_falls_through():
    # a present-but-non-string value at a higher-priority key falls through
    assert wx.map_goes_meta({"url": None, "path": "b.jpg"})["url"] == "b.jpg"


def test_map_goes_meta_missing_fields_are_none():
    assert wx.map_goes_meta({}) == {"age_sec": None, "url": None}
    assert wx.map_goes_meta({"age_sec": "not-a-number", "url": "a.jpg"}) == {
        "age_sec": None,
        "url": "a.jpg",
    }
