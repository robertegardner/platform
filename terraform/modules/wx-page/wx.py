#!/usr/bin/env python3
"""wx.py — wx-page backend: aggregates the Davis SDR feed, HA helpers, forecasts,
NWS alerts, and GOES/radar metadata into one live weather page for wx.rg2.io.

Design: docs/superpowers/specs/2026-07-13-wx-page-design.md

This module is being built incrementally (see that spec's task plan). This
revision provides the state cache, the MQTT `sdr/davis/#` field mapping, the
HA REST states poller, and forecast mapping: a thread-safe `StateStore` that
timestamps every field on update and reports `{"v": ..., "age": ...}` per
field on snapshot (values older than `STALE_S` read back as `None` with the
age preserved); `map_mqtt`, which turns one MQTT (topic, payload) pair into a
`{field: value}` dict, dropping anything unknown or malformed; `map_ha_states`,
which does the same for a `/api/states` response against the `HA_ENTITIES`
table; and `map_forecasts`, which turns the pair of
`weather.get_forecasts?return_response` JSON bodies (hourly + daily) into
`{"hourly": [...12], "daily": [...7]}`. `poll_ha_states`/`poll_forecasts` +
the generic `loop(name, interval, fn)` runner (log + sleep + continue, never
die — the comics.py scraper_loop pattern) are the poller scaffolding later
tasks' pollers (alerts, GOES) reuse; none of it is unit-tested, only the pure
mapping functions are. Alerts, GOES/radar relaying, the HTTP API/SSE server,
and the e-ink renderer arrive in later tasks.

Env: WX_PORT (8096), MQTT_HOST/MQTT_PORT/MQTT_USER/MQTT_PASSWORD (sdr/davis/#
publisher, 192.168.6.39), HA_URL/HA_TOKEN (helpers + forecasts, polled every
15 s / 15 min respectively), WX_ALERT_URL (192.168.6.84:8090),
WX_GOES_URL (192.168.6.85:8095).
"""
import json
import logging
import os
import threading
import time
import urllib.request
from datetime import datetime

log = logging.getLogger("wx")

# Staleness threshold (seconds) for live MQTT fields, mirroring the HA
# discovery `expire_after` convention used elsewhere in this stack.
STALE_S = 300

# HA REST endpoint + long-lived token (see module docstring). Poller-only —
# map_ha_states itself takes no network dependency, so it stays unit-testable.
HA_URL = os.environ.get("HA_URL", "http://homeassistant.iot:8123")
HA_TOKEN = os.environ.get("HA_TOKEN", "")

def _int(payload):
    """int() by way of float(): rtl_433/MQTT bridges often send whole
    counters as "1.0"-style strings, which plain int() rejects."""
    return int(float(payload))


# MQTT topic suffix (sdr/davis/<suffix>) -> caster for that field's payload.
# The field name in state always matches the topic suffix here.
_MQTT_FIELDS = {
    "temperature_f": float,
    "humidity": float,
    "wind_speed_mph": float,
    "wind_gust_mph": float,
    "wind_dir_deg": _int,
    "rain_rate_in_hr": float,
    "rain_tips": _int,
    "uv_index": float,
    "solar_wm2": float,
    "battery_ok": _int,
    "last_packet_epoch": _int,
}

# sdr/davis/health payload is a JSON object; only these keys are pulled out.
_HEALTH_FIELDS = ("packets_per_min", "missed_ratio", "fhss_locked")

# HA REST entity_id -> the field name it maps to in state. Polled from
# /api/states every 15 s by poll_ha_states (Step 5 below); map_ha_states does
# the pure entity -> field translation and stays fully unit-testable.
HA_ENTITIES = {
    "sensor.davis_dewpoint": "dewpoint",
    "sensor.davis_feels_like": "feels_like",
    "sensor.davis_wind_cardinal": "wind_cardinal",
    "sensor.davis_rain_today": "rain_today",
    "sensor.davis_rain_total": "rain_total",
    "sensor.weewx_barometric_pressure": "pressure",
    "sensor.davis_pressure_derivative": "pressure_deriv",
    "sensor.davis_pressure_trend": "pressure_trend",
    "binary_sensor.davis_battery": "battery_low",
}

# Fields whose HA state string is kept verbatim rather than cast to float.
_HA_STRING_FIELDS = {"wind_cardinal", "pressure_trend"}

# States HA reports for an entity with no current value — never a real
# reading, so map_ha_states drops the field rather than caching junk.
_HA_UNAVAILABLE_STATES = {"unknown", "unavailable"}

# weather.get_forecasts entity_ids (see module docstring table). Hourly
# comes from pirateweather, daily from the NWS-backed kmocapeg36 entity.
FORECAST_HOURLY_ENTITY = "weather.pirateweather"
FORECAST_DAILY_ENTITY = "weather.kmocapeg36"

# Every field StateStore.snapshot() reports, regardless of whether it has
# been updated yet. Flat tuple so later tasks (forecast, alert, goes) can
# extend it in place. "forecast" holds the whole map_forecasts() dict as a
# single field value (Step 5 below), not one scalar per data point.
KNOWN_FIELDS = (
    tuple(_MQTT_FIELDS) + _HEALTH_FIELDS + tuple(HA_ENTITIES.values()) + ("forecast",)
)

_TOPIC_PREFIX = "sdr/davis/"


def map_mqtt(topic, payload):
    """Map one sdr/davis/# (topic, payload) pair to a {field: value} dict.

    Unknown topics and payloads that fail to parse/cast both drop silently
    (return {}) — a malformed reading should never crash the ingest loop.
    """
    if not topic.startswith(_TOPIC_PREFIX):
        return {}
    suffix = topic[len(_TOPIC_PREFIX):]

    if suffix == "health":
        try:
            data = json.loads(payload)
        except (ValueError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: data[k] for k in _HEALTH_FIELDS if k in data}

    caster = _MQTT_FIELDS.get(suffix)
    if caster is None:
        return {}
    try:
        return {suffix: caster(payload)}
    except (ValueError, TypeError):
        return {}


def map_ha_states(states):
    """Map a list of HA `/api/states` entries to a {field: value} dict.

    Only entities listed in HA_ENTITIES are considered; everything else is
    ignored. "unknown"/"unavailable" states drop the field rather than
    caching a placeholder. Numeric fields cast to float; wind_cardinal and
    pressure_trend are kept as-is (strings); battery_low becomes a bool
    (state == "on"). A single bad/uncastable reading drops just that field,
    never the whole batch.
    """
    out = {}
    for entry in states:
        field = HA_ENTITIES.get(entry.get("entity_id"))
        if field is None:
            continue
        state = entry.get("state")
        if state is None or state in _HA_UNAVAILABLE_STATES:
            continue
        if field == "battery_low":
            out[field] = state == "on"
        elif field in _HA_STRING_FIELDS:
            out[field] = state
        else:
            try:
                out[field] = float(state)
            except (ValueError, TypeError):
                continue
    return out


def _forecast_unix(entry):
    """entry["datetime"] (an ISO 8601 string) -> unix seconds, or None if the
    key is missing/unparseable. HA always sends offset-aware ISO strings for
    forecast entries, so plain datetime.fromisoformat is sufficient."""
    dt_str = entry.get("datetime")
    if dt_str is None:
        return None
    try:
        return int(datetime.fromisoformat(dt_str).timestamp())
    except (ValueError, TypeError):
        return None


def _map_hourly_entry(entry):
    return {
        "t": _forecast_unix(entry),
        "temp": entry.get("temperature"),
        "cond": entry.get("condition"),
        "precip_pct": entry.get("precipitation_probability"),
    }


def _map_daily_entry(entry):
    return {
        "t": _forecast_unix(entry),
        "hi": entry.get("temperature"),
        "lo": entry.get("templow"),
        "cond": entry.get("condition"),
        "precip_pct": entry.get("precipitation_probability"),
    }


def _forecast_list(resp, entity_id):
    return resp.get("service_response", {}).get(entity_id, {}).get("forecast", [])


def map_forecasts(hourly_resp, daily_resp):
    """Map the two `weather.get_forecasts?return_response` JSON bodies
    (hourly for FORECAST_HOURLY_ENTITY, daily for FORECAST_DAILY_ENTITY) to
    `{"hourly": [...], "daily": [...]}`. Hourly is truncated to 12 entries,
    daily to 7. Each entry's `datetime` is converted to unix seconds; any
    other missing key maps to None rather than raising. Daily `lo` comes from
    that same entry's `templow` when present, else None.
    """
    hourly = _forecast_list(hourly_resp, FORECAST_HOURLY_ENTITY)
    daily = _forecast_list(daily_resp, FORECAST_DAILY_ENTITY)
    return {
        "hourly": [_map_hourly_entry(e) for e in hourly[:12]],
        "daily": [_map_daily_entry(e) for e in daily[:7]],
    }


class StateStore:
    """Thread-safe last-value cache: field -> (value, received_at_epoch)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._data = {}

    def update(self, field, value, now):
        with self._lock:
            self._data[field] = (value, now)

    def snapshot(self, now):
        """Return {field: {"v": value|None, "age": secs|None}} for every
        field in KNOWN_FIELDS. A field that has never been updated reports
        {"v": None, "age": None}. A field older than STALE_S reports v=None
        but keeps its true age, so the front-end can still badge how stale.
        """
        with self._lock:
            items = dict(self._data)

        out = {}
        for field in KNOWN_FIELDS:
            if field not in items:
                out[field] = {"v": None, "age": None}
                continue
            value, ts = items[field]
            age = int(now - ts)
            out[field] = {"v": value if age <= STALE_S else None, "age": age}
        return out


# ---- Pollers ----------------------------------------------------------------
# Not unit-tested (network I/O) — only the pure mapping functions above are.
# Every poller follows the comics.py scraper_loop pattern: an exception logs
# and the loop keeps going, it never takes the process down with it.
def _ha_get(path):
    """GET {HA_URL}{path} with the long-lived token. Returns parsed JSON."""
    req = urllib.request.Request(
        HA_URL + path,
        headers={"Authorization": "Bearer %s" % HA_TOKEN},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def poll_ha_states(store):
    """One /api/states poll: fetch, map, and push every field into store."""
    now = time.time()
    states = _ha_get("/api/states")
    mapped = map_ha_states(states)
    for field, value in mapped.items():
        store.update(field, value, now)


def _ha_post(path, body):
    """POST {HA_URL}{path} with a JSON body + the long-lived token. Returns
    parsed JSON. Twin of _ha_get for the weather.get_forecasts service call,
    which HA only exposes via POST (?return_response), not GET."""
    req = urllib.request.Request(
        HA_URL + path,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": "Bearer %s" % HA_TOKEN,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


_FORECASTS_PATH = "/api/services/weather/get_forecasts?return_response"


def poll_forecasts(store):
    """One forecast poll: two weather.get_forecasts service calls (hourly +
    daily), mapped and pushed into store as a single "forecast" field."""
    now = time.time()
    hourly_resp = _ha_post(_FORECASTS_PATH, {"entity_id": FORECAST_HOURLY_ENTITY, "type": "hourly"})
    daily_resp = _ha_post(_FORECASTS_PATH, {"entity_id": FORECAST_DAILY_ENTITY, "type": "daily"})
    store.update("forecast", map_forecasts(hourly_resp, daily_resp), now)


def loop(name, interval, fn):
    """Run fn() every interval seconds, forever. Logs and continues on any
    exception — a poller that starts failing (HA down, network blip, bad
    response shape) degrades to stale data, it never kills the process.
    """
    while True:
        try:
            fn()
        except Exception:  # noqa: BLE001 — never let a poller die
            log.exception("%s poll failed", name)
        time.sleep(interval)
