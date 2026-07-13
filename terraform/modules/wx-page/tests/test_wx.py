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


def test_map_ha_states_sun_sun_attributes():
    states = [
        {
            "entity_id": "sun.sun",
            "state": "above_horizon",
            "attributes": {
                "next_rising": "2026-07-14T11:05:00+00:00",
                "next_setting": "2026-07-14T01:30:00+00:00",
            },
        },
    ]
    m = wx.map_ha_states(states)
    assert m == {"sun_rise": 1784027100, "sun_set": 1783992600}
    assert "sun_rise" in wx.KNOWN_FIELDS and "sun_set" in wx.KNOWN_FIELDS


def test_map_ha_states_sun_sun_missing_or_bad_attributes_drop():
    # no attributes dict at all -> neither field, no crash
    assert wx.map_ha_states([{"entity_id": "sun.sun", "state": "above_horizon"}]) == {}
    # one attribute malformed, the other missing -> both drop, no crash
    states = [
        {
            "entity_id": "sun.sun",
            "state": "above_horizon",
            "attributes": {"next_rising": "not-a-datetime"},
        },
    ]
    assert wx.map_ha_states(states) == {}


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
            # total_increasing: LTS rows carry mean/max None, only sum + state.
            {"start": 1760000000000, "mean": None, "max": None, "sum": None},  # gap before first reading
            {"start": 1760000300000, "mean": None, "max": None, "sum": 12.5},  # first non-null sum -> baseline
            {"start": 1760000600000, "mean": None, "max": None, "sum": 13.0},
        ],
        # sensor.davis_dewpoint, wind, gust, pressure, solar, uv all absent
        # entirely -> empty series, no KeyError.
    }

    out = wx.map_statistics(result, "24h")

    assert out["span"] == "24h"
    series = out["series"]
    assert series["temp"] == [[1760000000, 78.1], [1760000300, None]]
    # rain uses "sum" (not "mean"/"max"), rebased so the first non-null point
    # reads 0 and later points are in-window accumulation; the leading null
    # stays null.
    assert series["rain"] == [
        [1760000000, None],
        [1760000300, 0.0],
        [1760000600, 0.5],
    ]
    assert series["dew"] == []
    assert set(series.keys()) == set(wx.HISTORY_STATS.keys())


def test_map_statistics_rain_all_null_sum_stays_all_null():
    # No non-null sum anywhere in the window (no data yet) -> nothing to
    # rebase against; the series stays a run of nulls, no crash.
    result = {
        "sensor.davis_rain_total": [
            {"start": 1760000000000, "mean": None, "max": None, "sum": None},
            {"start": 1760000300000, "mean": None, "max": None, "sum": None},
        ],
    }
    out = wx.map_statistics(result, "24h")
    assert out["series"]["rain"] == [[1760000000, None], [1760000300, None]]


def test_map_statistics_rain_missing_sum_key_is_a_gap():
    result = {
        "sensor.davis_rain_total": [
            {"start": 1760000000000, "mean": None, "max": None, "sum": 5.0},
            {"start": 1760000300000, "mean": None, "max": None},  # no "sum" key at all
        ],
    }
    out = wx.map_statistics(result, "24h")
    assert out["series"]["rain"] == [[1760000000, 0.0], [1760000300, None]]


def test_downsample_states_means_per_bucket():
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [
        {"state": "29.90", "last_changed": "2025-10-09T12:00:00+00:00"},
        {"state": "29.92", "last_changed": "2025-10-09T12:01:00+00:00"},  # same 300s bucket as above
        {"state": "29.80", "last_changed": "2025-10-09T12:05:30+00:00"},  # next bucket
    ]
    out = wx.downsample_states(states, start, start + 600, 300)
    assert out[0][0] == start
    assert abs(out[0][1] - 29.91) < 1e-9
    assert out[1][0] == start + 300
    assert out[1][1] == 29.80


def test_downsample_states_skips_non_numeric_and_out_of_range():
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [
        {"state": "unknown", "last_changed": "2025-10-09T12:00:00+00:00"},
        {"state": "unavailable", "last_changed": "2025-10-09T12:00:10+00:00"},
        {"state": "not-a-number", "last_changed": "2025-10-09T12:00:20+00:00"},
        {"state": "10.0", "last_changed": "2025-10-09T11:00:00+00:00"},  # before window
        {"state": "20.0", "last_changed": "2025-10-09T13:00:00+00:00"},  # after window
        {"state": "30.0", "last_changed": "2025-10-09T12:00:30+00:00"},  # the only valid sample
    ]
    out = wx.downsample_states(states, start, start + 300, 300)
    assert out == [[start, 30.0]]


def test_downsample_states_accepts_last_updated_key():
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [{"state": "5.0", "last_updated": "2025-10-09T12:00:00+00:00"}]
    out = wx.downsample_states(states, start, start + 300, 300)
    assert out == [[start, 5.0]]


def test_downsample_states_empty_buckets_are_omitted_not_null():
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [
        {"state": "1.0", "last_changed": "2025-10-09T12:00:00+00:00"},
        {"state": "2.0", "last_changed": "2025-10-09T12:10:00+00:00"},  # skips the middle bucket
    ]
    out = wx.downsample_states(states, start, start + 900, 300)
    assert out == [[start, 1.0], [start + 600, 2.0]]  # no [start+300, None] row


def test_downsample_states_no_samples_returns_empty_list():
    assert wx.downsample_states([], 1760000000, 1760000300, 300) == []
    assert wx.downsample_states(None, 1760000000, 1760000300, 300) == []


def test_downsample_states_end_epoch_is_exclusive():
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [
        {"state": "1.0", "last_changed": "2025-10-09T12:04:59+00:00"},  # last second in window
        {"state": "9.0", "last_changed": "2025-10-09T12:05:00+00:00"},  # ts == end_epoch -> excluded
    ]
    out = wx.downsample_states(states, start, start + 300, 300)
    assert out == [[start, 1.0]]


def test_downsample_states_unavailable_bucket_is_a_null_break_row():
    # An explicit unavailable/unknown state is a break marker: its bucket
    # emits [bucket_start, None] (deduped per bucket) so a real sensor
    # outage renders as a path break — matching LTS-gap semantics — instead
    # of a smooth line bridging the readings on either side.
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [
        {"state": "29.90", "last_changed": "2025-10-09T12:00:00+00:00"},
        {"state": "unavailable", "last_changed": "2025-10-09T12:05:10+00:00"},
        {"state": "unknown", "last_changed": "2025-10-09T12:06:00+00:00"},  # same bucket: deduped
        {"state": "29.80", "last_changed": "2025-10-09T12:10:00+00:00"},
    ]
    out = wx.downsample_states(states, start, start + 900, 300)
    assert out == [[start, 29.90], [start + 300, None], [start + 600, 29.80]]


def test_downsample_states_numeric_sample_wins_over_break_marker_in_same_bucket():
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [
        {"state": "unavailable", "last_changed": "2025-10-09T12:00:10+00:00"},
        {"state": "30.00", "last_changed": "2025-10-09T12:01:00+00:00"},
        {"state": "31.00", "last_changed": "2025-10-09T12:02:00+00:00"},
    ]
    out = wx.downsample_states(states, start, start + 300, 300)
    assert out == [[start, 30.50]]  # mean of the numeric samples; no null row


def test_fallback_series_rain_is_rebased_like_the_lts_path():
    # End-to-end at the transform level: raw cumulative-total rain states ->
    # downsampled -> rebased so the window starts at 0, sharing
    # _normalize_rain_sum with the LTS path (the fallback must never store
    # raw epoch-since totals). An outage bucket stays null through the rebase.
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [
        {"state": "12.5", "last_changed": "2025-10-09T12:00:00+00:00"},
        {"state": "unavailable", "last_changed": "2025-10-09T12:05:10+00:00"},
        {"state": "13.0", "last_changed": "2025-10-09T12:10:00+00:00"},
    ]
    out = wx._fallback_series("rain", states, start, start + 900, 300)
    assert out == [[start, 0.0], [start + 300, None], [start + 600, 0.5]]


def test_fallback_series_non_rain_is_plain_downsample():
    start = 1760011200  # 2025-10-09T12:00:00+00:00
    states = [{"state": "29.90", "last_changed": "2025-10-09T12:00:00+00:00"}]
    out = wx._fallback_series("pressure", states, start, start + 300, 300)
    assert out == [[start, 29.90]]  # not rebased to 0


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
    # the gallery serves the link under image_url as an absolute https url
    assert wx.map_goes_meta(
        {"age_sec": 30, "image_url": "https://goes.rg2.io/latest.jpg"}
    ) == {
        "age_sec": 30,
        "url": "https://goes.rg2.io/latest.jpg",
    }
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
    # image_url has the highest priority: it wins over every other key
    assert (
        wx.map_goes_meta(
            {"age_sec": 1, "image_url": "https://goes.rg2.io/x.jpg", "url": "a.jpg", "path": "b.jpg"}
        )["url"]
        == "https://goes.rg2.io/x.jpg"
    )
    # first present key wins when more than one is set
    assert wx.map_goes_meta({"age_sec": 1, "url": "a.jpg", "path": "b.jpg"})["url"] == "a.jpg"


def test_map_goes_meta_non_string_url_falls_through():
    # a present-but-non-string value at a higher-priority key falls through
    assert wx.map_goes_meta({"url": None, "path": "b.jpg"})["url"] == "b.jpg"
    # image_url present-but-null falls through to url
    assert wx.map_goes_meta({"image_url": None, "url": "a.jpg"})["url"] == "a.jpg"


def test_map_goes_meta_missing_fields_are_none():
    assert wx.map_goes_meta({}) == {"age_sec": None, "url": None}
    assert wx.map_goes_meta({"age_sec": "not-a-number", "url": "a.jpg"}) == {
        "age_sec": None,
        "url": "a.jpg",
    }


def test_build_now_lifts_forecast_alert_goes_and_keeps_live():
    store = wx.StateStore()
    store.update("temperature_f", 78.9, now=1000.0)
    store.update("forecast", {"hourly": [], "daily": []}, now=1000.0)
    store.update("alert", {"event": "Flood Watch"}, now=1000.0)
    store.update("goes", {"age_sec": 30, "url": "x.jpg"}, now=1000.0)

    result = wx.build_now(store, history_meta={"24h": True, "7d": False}, now=1010.0)

    assert result["generated_at"] == 1010
    assert result["history"] == {"24h": True, "7d": False}

    assert result["forecast"] == {"hourly": [], "daily": []}
    assert result["forecast_age"] == 10
    assert result["alert"] == {"event": "Flood Watch"}
    assert result["alert_age"] == 10
    assert result["goes"] == {"age_sec": 30, "url": "x.jpg"}
    assert result["goes_age"] == 10

    # lifted fields are gone from "live"; everything else is still there.
    assert "forecast" not in result["live"]
    assert "alert" not in result["live"]
    assert "goes" not in result["live"]
    assert result["live"]["temperature_f"] == {"v": 78.9, "age": 10}
    assert result["live"]["humidity"] == {"v": None, "age": None}  # untouched field


def test_build_now_unset_forecast_alert_goes_are_none_with_none_age():
    store = wx.StateStore()
    result = wx.build_now(store, history_meta={}, now=1.0)
    assert result["forecast"] is None and result["forecast_age"] is None
    assert result["alert"] is None and result["alert_age"] is None
    assert result["goes"] is None and result["goes_age"] is None


def test_sse_bus_coalesces_burst_into_one_event():
    # 5 separate publishes over 0.2s of simulated time, with nothing draining
    # the queue in between, must collapse into a single queued event holding
    # the union of all 5 fields -- never a backlog > 1.
    bus = wx.SSEBus()
    q = bus.attach()
    t = 1000.0
    for field in ({"a": 1}, {"b": 2}, {"c": 3}, {"d": 4}, {"e": 5}):
        bus.publish(field, now=t)
        t += 0.05
    assert q.qsize() == 1
    assert q.get_nowait() == {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}


def test_sse_bus_throttles_a_draining_client_to_one_event_per_second():
    bus = wx.SSEBus(interval=1.0)
    q = bus.attach()

    bus.publish({"a": 1}, now=1000.0)
    assert q.get_nowait() == {"a": 1}  # first-ever publish delivers immediately

    bus.publish({"b": 2}, now=1000.3)  # client drained the queue, but too soon
    assert q.empty()

    bus.publish({"c": 3}, now=1000.9)  # still under the 1 s interval
    assert q.empty()

    bus.publish({"d": 4}, now=1001.2)  # interval elapsed -> flush merged pending
    assert q.get_nowait() == {"b": 2, "c": 3, "d": 4}


def test_build_healthz_ok_thresholds():
    store = wx.StateStore()
    store.update("temperature_f", 78.9, now=1000.0)          # mqtt field
    store.update("dewpoint", 67.9, now=1000.0)                # ha field
    healthz = wx.build_healthz(store, now=1000.0 + 100)
    assert healthz["ok"] is True
    assert healthz["sources"]["mqtt"] == 100
    assert healthz["sources"]["ha"] == 100

    # HA age crosses the 120 s threshold -> not ok, even though mqtt is fine
    stale = wx.build_healthz(store, now=1000.0 + 121)
    assert stale["ok"] is False
    assert stale["sources"]["ha"] == 121

    # nothing ever updated -> all source ages None, not ok
    empty = wx.build_healthz(wx.StateStore(), now=1.0)
    assert empty["ok"] is False
    assert empty["sources"]["mqtt"] is None
    assert empty["sources"]["ha"] is None


def _now_payload(**overrides):
    payload = {
        "generated_at": 1000,
        "live": {
            "temperature_f": {"v": 72.0, "age": 5},
            "feels_like": {"v": 70.0, "age": 5},
            "wind_speed_mph": {"v": 8.0, "age": 5},
            "wind_cardinal": {"v": "NW", "age": 5},
            "rain_today": {"v": 0.1, "age": 5},
            "pressure": {"v": 29.92, "age": 5},
            "pressure_trend": {"v": "rising", "age": 5},
            "humidity": {"v": 55.0, "age": 5},
            "dewpoint": {"v": 54.0, "age": 5},
        },
        "forecast": {
            "hourly": [{"cond": "sunny"}],
            "daily": [{"hi": 80.0, "lo": 60.0, "cond": "sunny"}],
        },
        "alert": None,
    }
    payload.update(overrides)
    return payload


def test_render_eink_exact_size():
    img = wx.render_eink(_now_payload(), None)
    assert img.size == (800, 480)
    assert img.mode == "RGB"


def test_render_eink_empty_payload_never_raises():
    img = wx.render_eink({"live": {}, "forecast": None, "alert": None}, None)
    assert img.size == (800, 480)


def test_render_eink_colors_are_subset_of_spectra6():
    img = wx.render_eink(_now_payload(), None)
    colors = {rgb for _, rgb in img.getcolors(maxcolors=100000)}
    assert colors <= set(wx.SPECTRA6)


def test_render_eink_alert_adds_red_pixels():
    no_alert = wx.render_eink(_now_payload(alert=None), None)
    no_alert_colors = {rgb for _, rgb in no_alert.getcolors(maxcolors=100000)}
    assert (255, 0, 0) not in no_alert_colors

    with_alert = wx.render_eink(
        _now_payload(alert={"event": "Flood Watch", "expires": None, "text": None}), None
    )
    with_alert_colors = {rgb for _, rgb in with_alert.getcolors(maxcolors=100000)}
    assert (255, 0, 0) in with_alert_colors


def test_eink_png_bytes_cold_start_failure_serves_fallback_and_stamps():
    # cold cache + a failing history_meta_fn: the route must still get real
    # PNG bytes (never None), and the 300 s throttle must stamp even on
    # failure so a persistently broken upstream isn't re-rendered per request.
    wx._eink_http_cache["png"] = None
    wx._eink_http_cache["at"] = 0.0

    def boom():
        raise RuntimeError("history_meta unavailable")

    png = wx._eink_png_bytes(wx.StateStore(), boom, now=1000.0)
    assert isinstance(png, bytes)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert wx._eink_http_cache["at"] == 1000.0

    # within the refresh window the cached bytes come straight back, byte
    # identical, even though the upstream would still raise
    assert wx._eink_png_bytes(wx.StateStore(), boom, now=1100.0) == png
