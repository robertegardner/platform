#!/usr/bin/env python3
"""wx.py — wx-page backend: aggregates the Davis SDR feed, HA helpers, forecasts,
NWS alerts, and GOES/radar metadata into one live weather page for wx.rg2.io.

Design: docs/superpowers/specs/2026-07-13-wx-page-design.md

This module is being built incrementally (see that spec's task plan). This
revision provides the state cache, the MQTT `sdr/davis/#` field mapping, the
HA REST states poller, forecast mapping, 24h/7d history from HA long-term
statistics, and the alert/GOES metadata pollers: a thread-safe `StateStore`
that timestamps every field on update and reports `{"v": ..., "age": ...}`
per field on snapshot (values older than `STALE_S` read back as `None` with
the age preserved); `map_mqtt`, which turns one MQTT (topic, payload) pair
into a `{field: value}` dict, dropping anything unknown or malformed;
`map_ha_states`, which does the same for a `/api/states` response against
the `HA_ENTITIES` table; `map_forecasts`, which turns the pair of
`weather.get_forecasts?return_response` JSON bodies (hourly + daily) into
`{"hourly": [...12], "daily": [...7]}`; `map_statistics`, which turns one
`recorder/statistics_during_period` websocket response into `{"span": ...,
"series": {metric: [[unix_s, value|None], ...]}}` per `HISTORY_STATS`,
converting HA's millisecond `start` to unix seconds and reading `max` (not
`mean`) for the cumulative `rain` metric; `map_alert`, which reduces one
`/api/alert` body to the active alert's `event`/`expires`/`text` (missing
keys -> None) or None when there is no active alert or it has already
expired against an injectable `now`; and `map_goes_meta`, which reduces one
`/api/goes/latest` body to `{"age_sec": int|None, "url": str|None}`, taking
the url from whichever of `url`/`path`/`latest` is present first.
`poll_ha_states`/`poll_forecasts`/`poll_history`/`poll_alert`/`poll_goes` +
the generic `loop(name, interval, fn)` runner (log + sleep + continue, never
die — the comics.py scraper_loop pattern) are the poller scaffolding; none
of it is unit-tested, only the pure mapping functions are. The HTTP API/SSE
server and the e-ink renderer arrive in later tasks.

Env: WX_PORT (8096), MQTT_HOST/MQTT_PORT/MQTT_USER/MQTT_PASSWORD (sdr/davis/#
publisher, 192.168.6.39), HA_URL/HA_TOKEN (helpers + forecasts + history,
polled every 15 s / 15 min / 5 min respectively), ALERT_API
(192.168.6.84:8090, polled every 60 s), GOES_API (192.168.6.85:8095, polled
every 5 min).
"""
import json
import logging
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

log = logging.getLogger("wx")

# Staleness threshold (seconds) for live MQTT fields, mirroring the HA
# discovery `expire_after` convention used elsewhere in this stack.
STALE_S = 300

# HA REST endpoint + long-lived token (see module docstring). Poller-only —
# map_ha_states itself takes no network dependency, so it stays unit-testable.
HA_URL = os.environ.get("HA_URL", "http://homeassistant.iot:8123")
HA_TOKEN = os.environ.get("HA_TOKEN", "")

# Alert/GOES upstream services (see module docstring). Both take plain,
# unauthenticated GETs — no token like HA_TOKEN needed.
ALERT_API = os.environ.get("ALERT_API", "http://192.168.6.84:8090")
GOES_API = os.environ.get("GOES_API", "http://192.168.6.85:8095")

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

# HA long-term statistics (recorder/statistics_during_period over the HA
# websocket API) entity_ids, keyed by the metric name map_statistics reports
# them under. Polled every 5 min by poll_history into the HISTORY cache.
HISTORY_STATS = {
    "temp": "sensor.davis_temperature",
    "dew": "sensor.davis_dewpoint",
    "wind": "sensor.davis_wind_speed",
    "gust": "sensor.davis_wind_gust",
    "rain": "sensor.davis_rain_total",
    "pressure": "sensor.weewx_barometric_pressure",
    "solar": "sensor.davis_solar_radiation",
    "uv": "sensor.davis_uv",
}

# HA websocket endpoint, derived from HA_URL (http(s):// -> ws(s)://). Used
# only by fetch_statistics (function-level import of `websockets` keeps this
# module importable/testable on a machine without that package installed).
HA_WS_URL = HA_URL.replace("http", "ws", 1) + "/api/websocket"

# 24h/7d long-term-statistics cache, refreshed by poll_history every 5 min.
# Each value is either None (not yet fetched) or a map_statistics() result.
HISTORY = {"24h": None, "7d": None}

# Every field StateStore.snapshot() reports, regardless of whether it has
# been updated yet. Flat tuple so later tasks (forecast, alert, goes) can
# extend it in place. "forecast" holds the whole map_forecasts() dict as a
# single field value (Step 5 below), not one scalar per data point.
KNOWN_FIELDS = (
    tuple(_MQTT_FIELDS) + _HEALTH_FIELDS + tuple(HA_ENTITIES.values())
    + ("forecast", "alert", "goes")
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


def map_statistics(result, span):
    """Map one `recorder/statistics_during_period` response (`result`: HA
    statistic_id -> list of {"start": ms, "mean": .., "max": .., "min": ..}
    rows) to `{"span": span, "series": {metric: [[unix_s, value|None], ...]}}`
    for every metric in HISTORY_STATS. `start` arrives in milliseconds; the
    series reports unix seconds. Every metric but "rain" reads each row's
    "mean"; "rain" reads "max" instead (a cumulative-total sensor's max in
    the bucket is its end-of-bucket reading). A statistic_id missing from
    `result` entirely maps to an empty series rather than raising; a row
    present but missing its value key maps to None (a gap), never
    interpolated.
    """
    series = {}
    for metric, statistic_id in HISTORY_STATS.items():
        value_key = "max" if metric == "rain" else "mean"
        rows = result.get(statistic_id, [])
        series[metric] = [[row["start"] // 1000, row.get(value_key)] for row in rows]
    return {"span": span, "series": series}


def map_alert(body, now):
    """Map one `{ALERT_API}/api/alert` body to the active alert's
    `{"event": ..., "expires": ..., "text": ...}` (each key missing from the
    upstream alert object maps to None), or None when there is no active
    alert (`body["active"]` missing/null/not a dict) or it has already
    expired (`expires < now`, strict, checked only when `expires` is
    numeric — a malformed expires is treated as non-expiring, keeping the
    alert). `now` is an explicit param — like StateStore — so the expiry
    check stays injectable for tests rather than reading the wall clock.
    """
    active = body.get("active")
    if not isinstance(active, dict):
        return None
    expires = active.get("expires")
    if isinstance(expires, (int, float)) and expires < now:
        return None
    return {
        "event": active.get("event"),
        "expires": expires,
        "text": active.get("text"),
    }


# /api/goes/latest image-url key candidates, in priority order — accept
# whichever the upstream actually sends, first present wins.
_GOES_URL_KEYS = ("url", "path", "latest")


def map_goes_meta(body):
    """Map one `{GOES_API}/api/goes/latest` body to
    `{"age_sec": int|None, "url": str|None}`. The url is read from the
    first key in `_GOES_URL_KEYS` holding a string value — a key that is
    present but non-string (e.g. null) falls through to the next candidate;
    `age_sec` casts to int, or None if missing/uncastable. The front-end
    loads the
    actual image itself via the nginx `/goes/` proxy — this is metadata
    only.
    """
    url = None
    for key in _GOES_URL_KEYS:
        value = body.get(key)
        if isinstance(value, str):
            url = value
            break

    age_sec = body.get("age_sec")
    try:
        age_sec = None if age_sec is None else int(age_sec)
    except (TypeError, ValueError):
        age_sec = None

    return {"age_sec": age_sec, "url": url}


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


def fetch_statistics(period, start_time, statistic_ids):
    """One `recorder/statistics_during_period` call over the HA websocket
    API. `period` is "5minute" or "hour"; `start_time` is an ISO 8601 UTC
    string; `statistic_ids` is the list of HA statistic_ids to request.
    Returns the raw `result` dict (statistic_id -> list of rows), ready for
    map_statistics. `websockets` is imported here, not at module level, so
    the pure map_statistics/map_* functions and the test suite never require
    the package to be installed (mirrors the davis bridges' optional-import
    convention).
    """
    import websockets.sync.client

    with websockets.sync.client.connect(HA_WS_URL) as ws:
        msg = json.loads(ws.recv())
        if msg.get("type") != "auth_required":
            raise RuntimeError("unexpected HA websocket greeting: %r" % msg)

        ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
        msg = json.loads(ws.recv())
        if msg.get("type") != "auth_ok":
            raise RuntimeError("HA websocket auth failed: %r" % msg)

        ws.send(json.dumps({
            "id": 1,
            "type": "recorder/statistics_during_period",
            "start_time": start_time,
            "period": period,
            "statistic_ids": statistic_ids,
        }))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                if not msg.get("success"):
                    raise RuntimeError(f"HA statistics command failed: {msg.get('error')}")
                return msg["result"]


def poll_history():
    """One refresh of both HISTORY cache entries: "24h" over the last 24
    hours at "5minute" resolution, "7d" over the last 7 days at "hour"
    resolution. Takes no arguments — unlike poll_ha_states/poll_forecasts,
    history isn't a StateStore field, it lives in the module-level HISTORY
    cache, so there's no store to thread through.
    """
    statistic_ids = list(HISTORY_STATS.values())
    now = datetime.now(timezone.utc)

    start_24h = (now - timedelta(hours=24)).isoformat()
    result_24h = fetch_statistics("5minute", start_24h, statistic_ids)
    HISTORY["24h"] = map_statistics(result_24h, "24h")

    start_7d = (now - timedelta(days=7)).isoformat()
    result_7d = fetch_statistics("hour", start_7d, statistic_ids)
    HISTORY["7d"] = map_statistics(result_7d, "7d")


def _get_json(url):
    """Plain GET url with timeout 10, no auth header (unlike _ha_get — the
    alert/GOES services are unauthenticated). Returns parsed JSON."""
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def poll_alert(store):
    """One /api/alert poll: fetch, map, and push the "alert" field (None
    when there is no active/unexpired alert)."""
    now = time.time()
    body = _get_json(ALERT_API + "/api/alert")
    store.update("alert", map_alert(body, now), now)


def poll_goes(store):
    """One /api/goes/latest poll: fetch, map, and push the "goes" field."""
    now = time.time()
    body = _get_json(GOES_API + "/api/goes/latest")
    store.update("goes", map_goes_meta(body), now)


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
