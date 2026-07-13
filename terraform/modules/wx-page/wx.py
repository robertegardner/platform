#!/usr/bin/env python3
"""wx.py — wx-page backend: aggregates the Davis SDR feed, HA helpers, forecasts,
NWS alerts, and GOES/radar metadata into one live weather page for wx.rg2.io.

Design: docs/superpowers/specs/2026-07-13-wx-page-design.md

This module is being built incrementally (see that spec's task plan). This
revision provides the state cache, the MQTT `sdr/davis/#` field mapping, the
HA REST states poller, forecast mapping, 24h/7d history from HA long-term
statistics, the alert/GOES metadata pollers, and the HTTP API/SSE layer that
turns all of it into a runnable service: a thread-safe `StateStore`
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
converting HA's millisecond `start` to unix seconds and reading `sum` (not
`mean`), rebased to start the window at 0, for the `total_increasing` `rain`
metric; `downsample_states`, the pure per-bucket-mean fallback for a metric
with no long-term statistics at all (bucketing raw `/api/history/period`
states — currently just `sensor.weewx_barometric_pressure`, which has no
`state_class`); `map_alert`, which reduces one
`/api/alert` body to the active alert's `event`/`expires`/`text` (missing
keys -> None) or None when there is no active alert or it has already
expired against an injectable `now`; and `map_goes_meta`, which reduces one
`/api/goes/latest` body to `{"age_sec": int|None, "url": str|None}`, taking
the url from whichever of `url`/`path`/`latest` is present first.
`poll_ha_states`/`poll_forecasts`/`poll_history`/`poll_alert`/`poll_goes` +
the generic `loop(name, interval, fn)` runner (log + sleep + continue, never
die — the comics.py scraper_loop pattern) are the poller scaffolding; none
of it is unit-tested, only the pure mapping functions are.

`build_now(store, history_meta, now)` assembles the `/api/now` payload,
lifting `forecast`/`alert`/`goes` out of the live snapshot to the top level
(value + `<key>_age`) since each is a whole dict from its own poller, not a
scalar reading like the rest of "live". `build_healthz(store, now)` reduces
the snapshot to `{"ok": bool, "sources": {name: age|null}}` (ok = mqtt age
< 300 s and ha age < 120 s). `SSEBus` backs `/api/live`: `publish(fields,
now)` merges into a per-client pending dict, delivering at most one
merged event per second per client and never letting a slow client's queue
back up past one pending item (drop-and-replace). All three are pure/
injectable-`now` and unit-tested; `Handler` (routes: `/api/now`,
`/api/history?span=`, `/healthz`, `/api/live`, `/eink.png`) and `main()`
(poller threads + paho MQTT client + `ThreadingHTTPServer`) are thin wiring
over them and are not unit-tested.

`render_eink(now_payload, history)` composes the 800x480 Spectra-6 e-ink
frame (`SPECTRA6` palette) served at `/eink.png`: temp/condition/feels-like/
hi-lo on the left, wind/rain/pressure+trend/humidity-dew on the right, a 24h
temp sparkline + sunrise/sunset + updated stamp along the bottom, and a
full-width red alert banner when one is active. Every pixel is drawn only in
black/white/red/blue, then the whole frame is hard-quantized against
SPECTRA6 before returning, so nothing off-palette reaches the panel. It
never raises -- a drawing failure falls back to the last successfully
rendered frame, or a blank "wx-page starting" frame before anything has ever
rendered. `_eink_png_bytes` layers a 300 s HTTP-level render cache on top.
Pillow is imported function-locally throughout this section, like
`websockets`/`paho` above, so `import wx` stays Pillow-free.

Env: WX_PORT (8096), MQTT_HOST/MQTT_PORT/MQTT_USER/MQTT_PASSWORD (sdr/davis/#
publisher, 192.168.6.39), HA_URL/HA_TOKEN (helpers + forecasts + history,
polled every 15 s / 15 min / 5 min respectively), ALERT_API
(192.168.6.84:8090, polled every 60 s), GOES_API (192.168.6.85:8095, polled
every 5 min). `main()` exits with a clear message if HA_TOKEN is empty
rather than let every poller quietly fail auth.
"""
import json
import logging
import os
import queue
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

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

# sdr/davis/# MQTT publisher (see module docstring). Poller-only, like
# HA_URL/HA_TOKEN above — main() is the only reader.
MQTT_HOST = os.environ.get("MQTT_HOST", "192.168.6.39")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")

# HTTP API port (main() only).
WX_PORT = int(os.environ.get("WX_PORT", "8096"))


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

# sun.sun is special-cased in map_ha_states: its useful data lives in
# attributes (offset-aware ISO strings), not the state string. Attribute name
# -> the field it maps to (as unix seconds).
_SUN_ENTITY = "sun.sun"
_SUN_ATTR_FIELDS = {"next_rising": "sun_rise", "next_setting": "sun_set"}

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
    + tuple(_SUN_ATTR_FIELDS.values()) + ("forecast", "alert", "goes")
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

    Only entities listed in HA_ENTITIES — plus the special-cased sun.sun —
    are considered; everything else is ignored. "unknown"/"unavailable"
    states drop the field rather than caching a placeholder. Numeric fields
    cast to float; wind_cardinal and pressure_trend are kept as-is (strings);
    battery_low becomes a bool (state == "on"). sun.sun is read from its
    `attributes` dict, not its state: next_rising/next_setting (offset-aware
    ISO strings) become sun_rise/sun_set as unix seconds; a missing/
    malformed attribute drops just that field. A single bad/uncastable
    reading drops just that field, never the whole batch.
    """
    out = {}
    for entry in states:
        if entry.get("entity_id") == _SUN_ENTITY:
            attrs = entry.get("attributes")
            if not isinstance(attrs, dict):
                continue
            for attr, field in _SUN_ATTR_FIELDS.items():
                ts = _iso_to_unix(attrs.get(attr))
                if ts is not None:
                    out[field] = ts
            continue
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


def _iso_to_unix(dt_str):
    """ISO 8601 string -> unix seconds, or None if missing/unparseable. HA
    always sends offset-aware ISO strings (forecast datetimes, sun.sun's
    next_rising/next_setting), so plain datetime.fromisoformat is
    sufficient."""
    if dt_str is None:
        return None
    try:
        return int(datetime.fromisoformat(dt_str).timestamp())
    except (ValueError, TypeError):
        return None


def _forecast_unix(entry):
    """entry["datetime"] -> unix seconds via _iso_to_unix."""
    return _iso_to_unix(entry.get("datetime"))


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
    statistic_id -> list of {"start": ms, "mean": .., "max": .., "min": ..,
    "sum": ..} rows) to `{"span": span, "series": {metric: [[unix_s,
    value|None], ...]}}` for every metric in HISTORY_STATS. `start` arrives
    in milliseconds; the series reports unix seconds. Every metric but
    "rain" reads each row's "mean". `sensor.davis_rain_total` is
    `total_increasing`: its LTS rows carry `mean: None, max: None` — only
    `sum` (the wrap-aware accumulation since the LTS epoch) and `state` are
    populated — so "rain" reads "sum" instead, then `_normalize_rain_sum`
    rebases it to the window (chart starts at 0). A statistic_id missing
    from `result` entirely maps to an empty series rather than raising; a
    row present but missing its value key maps to None (a gap), never
    interpolated.
    """
    series = {}
    for metric, statistic_id in HISTORY_STATS.items():
        rows = result.get(statistic_id, [])
        if metric == "rain":
            raw = [[row["start"] // 1000, row.get("sum")] for row in rows]
            series[metric] = _normalize_rain_sum(raw)
        else:
            series[metric] = [[row["start"] // 1000, row.get("mean")] for row in rows]
    return {"span": span, "series": series}


def _normalize_rain_sum(raw):
    """Rebase a rain `sum` series to the window: subtract the first non-null
    sum from every non-null point so the chart shows in-window accumulation
    starting at 0, rather than the raw (and much larger) accumulation since
    the LTS epoch. Null sums stay null (a gap, never treated as 0/interpo-
    lated). A series with no non-null sum at all (no data yet) is returned
    unchanged — nothing to rebase against.
    """
    baseline = next((v for _, v in raw if v is not None), None)
    if baseline is None:
        return raw
    return [[t, None if v is None else v - baseline] for t, v in raw]


def downsample_states(states, start_epoch, end_epoch, bucket_s):
    """Downsample a `/api/history/period` state list to per-bucket means:
    `[[bucket_start_unix, mean], ...]`, sorted by bucket. Used as the
    recorder-history fallback for a metric whose long-term-statistics series
    came back empty (an entity with no `state_class`, e.g.
    `sensor.weewx_barometric_pressure`, has no LTS at all).

    `states`: `[{"state": "...", "last_changed"|"last_updated": iso}, ...]`
    — HA's `minimal_response` history omits `entity_id`/`attributes` on all
    but the first entry and stamps the timestamp under whichever of
    `last_changed`/`last_updated` last changed, so both keys are checked
    (`last_changed` preferred when both are present — for the sensor states
    this fallback handles they're equal, since any attribute-only update
    that would split them is excluded by `no_attributes`).

    An explicit `unknown`/`unavailable` state is a break marker — the
    sensor said "I have no reading", not "nothing happened" — so its bucket
    emits a `[bucket_start, None]` row (deduped per bucket), which the
    front end renders as a path break, matching LTS-gap semantics; without
    this, a real weewx outage would be bridged as a smooth line between the
    readings on either side. A numeric sample in the same bucket wins over
    a break marker (the bucket did have a reading). Any other non-numeric
    state (free text) is skipped, as is any entry with no parseable
    timestamp or one outside `[start_epoch, end_epoch)` (end exclusive).
    Buckets are `bucket_s`-wide starting at `start_epoch`; a bucket with no
    samples and no break marker is omitted entirely — never a None
    placeholder row — mirroring how a metric with no LTS rows at all maps
    to an empty series rather than a run of nulls.
    """
    buckets = {}
    breaks = set()
    for entry in states or []:
        ts = _iso_to_unix(entry.get("last_changed") or entry.get("last_updated"))
        if ts is None or ts < start_epoch or ts >= end_epoch:
            continue
        idx = int((ts - start_epoch) // bucket_s)
        state = entry.get("state")
        if state in _HA_UNAVAILABLE_STATES:
            breaks.add(idx)
            continue
        try:
            value = float(state)
        except (TypeError, ValueError):
            continue
        buckets.setdefault(idx, []).append(value)

    out = []
    for idx in sorted(buckets.keys() | breaks):
        vals = buckets.get(idx)
        # A bucket with both a break marker and numeric samples keeps the
        # mean — it did have a reading; the outage bled into a neighboring
        # bucket at worst.
        value = sum(vals) / len(vals) if vals else None
        out.append([start_epoch + idx * bucket_s, value])
    return out


def _fallback_series(metric, states, start_epoch, end_epoch, bucket_s):
    """One metric's complete recorder-history fallback transform: raw
    `/api/history/period` states -> downsampled per-bucket series, with the
    same rain rebase the LTS path applies (`_normalize_rain_sum`) — rain's
    raw states are the sensor's cumulative total, exactly like its LTS
    `sum`, so storing them un-rebased would chart the epoch-since
    accumulation instead of the window's. Pure — the shared code path both
    `_fill_empty_series_from_history` and the tests go through.
    """
    series = downsample_states(states, start_epoch, end_epoch, bucket_s)
    if metric == "rain":
        return _normalize_rain_sum(series)
    return series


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
# whichever the upstream actually sends, first present wins. The gallery's
# `/api/goes/latest` puts the link under `image_url` (an absolute
# `https://goes.rg2.io/...`), so that key is checked first.
_GOES_URL_KEYS = ("image_url", "url", "path", "latest")


def map_goes_meta(body):
    """Map one `{GOES_API}/api/goes/latest` body to
    `{"age_sec": int|None, "url": str|None}`. The url is read from the
    first key in `_GOES_URL_KEYS` (`image_url` first, matching the gallery)
    holding a string value — a key that is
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


# Fields StateStore.snapshot() reports that are lifted out of "live" to the
# top level by build_now — each has its own richer payload (a whole dict, not
# a scalar) and its own age, so the front-end treats them separately from the
# flat live-sensor fields.
_LIFTED_FIELDS = ("forecast", "alert", "goes")


def build_now(store, history_meta, now):
    """Build the `/api/now` payload: `{"generated_at": unix, "history":
    history_meta, "live": {...}, "forecast": ..., "forecast_age": ...,
    "alert": ..., "alert_age": ..., "goes": ..., "goes_age": ...}`.

    `forecast`/`alert`/`goes` are lifted out of `store.snapshot(now)` to the
    top level as their value plus a sibling `<key>_age` (each already a
    whole dict from its own poller, not a scalar reading — unlike the live
    sensor fields, which stay nested under "live" as `{"v": ..., "age":
    ...}`). `history_meta` is opaque here: the HISTORY 24h/7d cache lives at
    module level, not in StateStore, so its freshness has to be computed by
    the caller and passed straight through, not derived from `store`.
    """
    live = store.snapshot(now)
    out = {"generated_at": int(now), "history": history_meta}
    for key in _LIFTED_FIELDS:
        field = live.pop(key)
        out[key] = field["v"]
        out[key + "_age"] = field["age"]
    out["live"] = live
    return out


class SSEBus:
    """Coalescing pub/sub backing `/api/live`.

    Each attached client gets its own `queue.Queue(maxsize=1)`. `publish`
    merges the given fields into every client:

    - If a client already has an unconsumed item sitting in its queue (it
      hasn't been read yet), the new fields are merged into that item in
      place — drop-and-replace, so a slow/backlogged client's queue never
      holds more than one pending event, and that one event is the union of
      everything published since it was last read.
    - If a client's queue is empty (caught up), delivery is throttled to at
      most once per `interval` seconds: fields published sooner than that
      are buffered in a per-client pending dict and merged into the next
      delivery, rather than flooding a fast reader with one event per
      publish call.

    `now` is an explicit argument on every call — like `StateStore.update`/
    `snapshot` — so tests can drive it with simulated time instead of the
    wall clock.
    """

    def __init__(self, interval=1.0):
        self._interval = interval
        self._lock = threading.Lock()
        self._clients = []  # each: {"queue": Queue(1), "pending": {}, "last_sent": float|None}

    def attach(self):
        client = {"queue": queue.Queue(maxsize=1), "pending": {}, "last_sent": None}
        with self._lock:
            self._clients.append(client)
        return client["queue"]

    def detach(self, q):
        """Drop a client (its queue, as returned by attach()) — called when
        an SSE connection closes so publish() stops bothering with it."""
        with self._lock:
            self._clients = [c for c in self._clients if c["queue"] is not q]

    def publish(self, fields, now):
        with self._lock:
            for c in self._clients:
                try:
                    backlog = c["queue"].get_nowait()
                except queue.Empty:
                    backlog = None
                if backlog is not None:
                    c["queue"].put_nowait({**backlog, **fields})
                    continue
                if c["last_sent"] is None or now - c["last_sent"] >= self._interval:
                    c["queue"].put_nowait({**c["pending"], **fields})
                    c["pending"] = {}
                    c["last_sent"] = now
                else:
                    c["pending"].update(fields)


# Fields that feed /healthz's "mqtt"/"ha" source ages: the freshest (min-age)
# reading among each group stands in for "is this feed alive at all".
_MQTT_SOURCE_FIELDS = tuple(_MQTT_FIELDS) + _HEALTH_FIELDS
_HA_SOURCE_FIELDS = tuple(HA_ENTITIES.values())


def _min_age(snapshot, fields):
    ages = [snapshot[f]["age"] for f in fields if snapshot[f]["age"] is not None]
    return min(ages) if ages else None


def build_healthz(store, now):
    """Build the `/healthz` payload: `{"ok": bool, "sources": {name:
    age|null}}`. "sources" reports the freshest age among each feed's
    fields — "mqtt" (the sdr/davis/# fields), "ha" (the /api/states
    helpers) — plus the forecast/alert/goes ages directly. `ok` is true
    only when both mqtt age < 300 s and ha age < 120 s; a feed that has
    never reported (age None) is treated as not ok, never as fresh.
    """
    snap = store.snapshot(now)
    mqtt_age = _min_age(snap, _MQTT_SOURCE_FIELDS)
    ha_age = _min_age(snap, _HA_SOURCE_FIELDS)
    ok = mqtt_age is not None and mqtt_age < 300 and ha_age is not None and ha_age < 120
    return {
        "ok": ok,
        "sources": {
            "mqtt": mqtt_age,
            "ha": ha_age,
            "forecast": snap["forecast"]["age"],
            "alert": snap["alert"]["age"],
            "goes": snap["goes"]["age"],
        },
    }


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
    """One /api/states poll: fetch, map, and push every field into store.

    `now` is captured AFTER the fetch, not before — timestamping fields with
    the moment the data actually arrived, not the moment we started asking
    for it, keeps the reported age from under-counting the fetch's own
    latency (reviewer finding, carried over from Task 3).
    """
    states = _ha_get("/api/states")
    now = time.time()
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
    daily), mapped and pushed into store as a single "forecast" field.

    `now` is captured after both fetches complete, same reasoning as
    poll_ha_states.
    """
    hourly_resp = _ha_post(_FORECASTS_PATH, {"entity_id": FORECAST_HOURLY_ENTITY, "type": "hourly"})
    daily_resp = _ha_post(_FORECASTS_PATH, {"entity_id": FORECAST_DAILY_ENTITY, "type": "daily"})
    now = time.time()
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

    Uses the asyncio `websockets.connect` API for apt websockets 10.x
    compatibility — the newer blocking client module needs websockets >=12.
    """
    import asyncio
    import websockets

    async def _fetch():
        async with websockets.connect(HA_WS_URL, max_size=None) as ws:
            msg = json.loads(await ws.recv())
            if msg.get("type") != "auth_required":
                raise RuntimeError("unexpected HA websocket greeting: %r" % msg)

            await ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
            msg = json.loads(await ws.recv())
            if msg.get("type") != "auth_ok":
                raise RuntimeError("HA websocket auth failed: %r" % msg)

            await ws.send(json.dumps({
                "id": 1,
                "type": "recorder/statistics_during_period",
                "start_time": start_time,
                "period": period,
                "statistic_ids": statistic_ids,
            }))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == 1:
                    if not msg.get("success"):
                        raise RuntimeError(f"HA statistics command failed: {msg.get('error')}")
                    return msg["result"]

    return asyncio.run(_fetch())


#  span -> downsample_states() bucket width: 300s matches the "5minute" LTS
# resolution used for "24h", 3600s matches the "hour" resolution used for
# "7d" — the fallback series lines up with the LTS-backed series it sits
# alongside on the same chart.
_HISTORY_FALLBACK_BUCKET_S = {"24h": 300, "7d": 3600}


def _history_fallback_path(entity_id, start_iso, end_iso):
    """Path (+query) for one entity's `/api/history/period` fallback fetch.
    The timestamp path segment is percent-quoted — an unquoted `+` (as in a
    `+00:00` UTC offset) is read back as a literal space by some servers."""
    return (
        "/api/history/period/%s?end_time=%s&filter_entity_id=%s"
        "&minimal_response&no_attributes"
        % (quote(start_iso, safe=""), quote(end_iso, safe=""), entity_id)
    )


def _fill_empty_series_from_history(mapped, span, start_dt, end_dt):
    """Any metric whose LTS series came back empty (an entity with no
    long-term statistics at all — no `state_class` — never appears in a
    `recorder/statistics_during_period` result) falls back to raw recorder
    history via `/api/history/period`, downsampled to the span's bucket
    (and, for rain, rebased — see `_fallback_series`). Mutates
    `mapped["series"]` in place. Best-effort per metric: a fallback
    failure (network, bad response shape) is logged and leaves that metric's
    series empty rather than raising out of poll_history — the LTS-backed
    metrics already mapped must not be lost because one fallback failed.
    """
    bucket_s = _HISTORY_FALLBACK_BUCKET_S[span]
    start_epoch = int(start_dt.timestamp())
    end_epoch = int(end_dt.timestamp())
    for metric, entity_id in HISTORY_STATS.items():
        if mapped["series"].get(metric):
            continue
        try:
            path = _history_fallback_path(entity_id, start_dt.isoformat(), end_dt.isoformat())
            body = _ha_get(path)
            states = body[0] if body else []
            mapped["series"][metric] = _fallback_series(metric, states, start_epoch, end_epoch, bucket_s)
        except Exception:  # noqa: BLE001 — a fallback failure leaves the empty series, never raises out
            log.exception("wx: history fallback failed for %s (%s span)", entity_id, span)


def poll_history():
    """One refresh of both HISTORY cache entries: "24h" over the last 24
    hours at "5minute" resolution, "7d" over the last 7 days at "hour"
    resolution. Takes no arguments — unlike poll_ha_states/poll_forecasts,
    history isn't a StateStore field, it lives in the module-level HISTORY
    cache, so there's no store to thread through.

    After the LTS fetch, any metric whose series is empty gets a recorder-
    history fallback (see `_fill_empty_series_from_history`) — currently
    only `sensor.weewx_barometric_pressure`, which has no LTS at all.
    """
    statistic_ids = list(HISTORY_STATS.values())
    now = datetime.now(timezone.utc)

    start_24h = now - timedelta(hours=24)
    result_24h = fetch_statistics("5minute", start_24h.isoformat(), statistic_ids)
    mapped_24h = map_statistics(result_24h, "24h")
    _fill_empty_series_from_history(mapped_24h, "24h", start_24h, now)
    HISTORY["24h"] = mapped_24h

    start_7d = now - timedelta(days=7)
    result_7d = fetch_statistics("hour", start_7d.isoformat(), statistic_ids)
    mapped_7d = map_statistics(result_7d, "7d")
    _fill_empty_series_from_history(mapped_7d, "7d", start_7d, now)
    HISTORY["7d"] = mapped_7d


def _get_json(url):
    """Plain GET url with timeout 10, no auth header (unlike _ha_get — the
    alert/GOES services are unauthenticated). Returns parsed JSON."""
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def poll_alert(store):
    """One /api/alert poll: fetch, map, and push the "alert" field (None
    when there is no active/unexpired alert).

    `now` is captured after the fetch (same reasoning as poll_ha_states) and
    reused both as map_alert's expiry-check clock and the store timestamp —
    a single fetch should have one consistent "as of" instant.
    """
    body = _get_json(ALERT_API + "/api/alert")
    now = time.time()
    store.update("alert", map_alert(body, now), now)


def poll_goes(store):
    """One /api/goes/latest poll: fetch, map, and push the "goes" field.

    `now` is captured after the fetch (same reasoning as poll_ha_states).
    """
    body = _get_json(GOES_API + "/api/goes/latest")
    now = time.time()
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


# ---- HTTP -------------------------------------------------------------------
# Handler + main() are not unit-tested (sockets/threads/network) — only the
# pure build_now/build_healthz/SSEBus logic above is. Handler is deliberately
# thin: every route just calls one of those pure functions and serializes the
# result; the routing/socket plumbing itself has nothing worth unit-testing.
# ---- E-ink render (/eink.png) -----------------------------------------------
# Pillow is imported function-locally throughout this section (never at module
# level), mirroring the websockets/paho convention above: `import wx` and the
# test suite must not require Pillow just to load the module, even though in
# practice Pillow is installed everywhere this module runs (dev + the LXC's
# apt python3-pillow).
#
# SPECTRA6 is the physical panel's fixed 6-ink palette (black, white, red,
# green, blue, yellow). render_eink always returns an RGB image whose pixels
# are drawn only in black/white/red/blue (green/yellow are in the palette for
# quantize's benefit but unused by this layout) and then hard-quantizes the
# whole frame against this exact palette before returning, so no anti-aliased
# in-between color from text/line drawing ever reaches the caller.
SPECTRA6 = [(0, 0, 0), (255, 255, 255), (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]

_EINK_W, _EINK_H = 800, 480
_EINK_BLACK, _EINK_WHITE, _EINK_RED, _EINK_BLUE = SPECTRA6[0], SPECTRA6[1], SPECTRA6[2], SPECTRA6[4]

# Re-render throttle for the /eink.png HTTP route (not render_eink itself,
# which always renders fresh) — cached PNG bytes + the time they were last
# (re)stamped, module-level like HISTORY since Handler instances are
# per-request. ThreadingHTTPServer serves each request on its own thread, so
# both caches get a lock (consistency with StateStore/SSEBus). Two separate
# locks, not one: _eink_png_bytes (which holds the http lock's critical
# sections) calls render_eink (which takes the render lock) — one shared
# non-reentrant lock would be a latent deadlock.
_EINK_REFRESH_S = 300
_eink_http_cache = {"png": None, "at": 0.0}
_eink_http_lock = threading.Lock()

# render_eink's own failure fallback: the last successfully rendered frame,
# distinct from the HTTP byte cache above. Kept as a PIL Image, not bytes, so
# render_eink's return type never changes shape between the happy path and
# the fallback path.
_eink_last_good_image = None
_eink_render_lock = threading.Lock()


def _eink_find_font(size):
    """Locate DejaVuSans-Bold.ttf under /usr/share/fonts and load it at
    `size`. Falls back to Pillow's built-in bitmap font (fixed tiny size, but
    always available) when the TTF isn't installed — the renderer must never
    raise just because fonts are missing.
    """
    import glob

    from PIL import ImageFont

    matches = glob.glob("/usr/share/fonts/**/DejaVuSans-Bold.ttf", recursive=True)
    if matches:
        try:
            return ImageFont.truetype(matches[0], size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        # Older Pillow: load_default() takes no arguments.
        return ImageFont.load_default()


def _eink_fmt(value, suffix="", fmt="%.0f"):
    """value -> formatted string with suffix, or "—" (em dash) when value is
    None or fails to format — the renderer's one rule for every missing or
    malformed field, applied everywhere a live/forecast number is drawn."""
    if value is None:
        return "—"
    try:
        return (fmt % value) + suffix
    except (TypeError, ValueError):
        return "—"


def _eink_fmt_str(value):
    """Like _eink_fmt but for fields that are already strings (condition
    word, cardinal direction) — anything not a non-empty string becomes the
    same "—" placeholder."""
    return value if isinstance(value, str) and value else "—"


def _eink_hhmm(unix_s):
    """unix seconds -> local "HH:MM", or "—" when missing/unformattable —
    used for the sunrise/sunset times (live sun_rise/sun_set fields from
    sun.sun) and anywhere else a clock time is drawn."""
    if unix_s is None:
        return "—"
    try:
        return time.strftime("%H:%M", time.localtime(unix_s))
    except (TypeError, ValueError, OSError, OverflowError):
        return "—"


def _eink_draw_trend_arrow(draw, x, y, trend, color):
    """Draw a rising/falling/steady indicator as line segments — not a
    Unicode arrow glyph, which e-ink-safe fonts render inconsistently (or not
    at all). `trend` is matched case-insensitively by substring against the
    free-text HA pressure_trend state (e.g. "Rising Slowly"); an
    unrecognized or missing trend draws nothing.
    """
    trend = (trend or "").lower()
    size = 14
    if "rising" in trend:
        shaft, head = ((x, y + size), (x + size, y - size)), (
            (x + size - 6, y - size), (x + size, y - size), (x + size, y - size + 6),
        )
    elif "falling" in trend:
        shaft, head = ((x, y - size), (x + size, y + size)), (
            (x + size - 6, y + size), (x + size, y + size), (x + size, y + size - 6),
        )
    elif "steady" in trend:
        shaft, head = ((x, y), (x + size * 2, y)), (
            (x + size * 2 - 6, y - 6), (x + size * 2, y), (x + size * 2 - 6, y + 6),
        )
    else:
        return
    draw.line(shaft, fill=color, width=3)
    draw.line(head, fill=color, width=3)


def _eink_draw_sparkline(draw, series, x, y, w, h, color):
    """Draw a black polyline of a history["series"][metric]-shaped
    `[[unix_s, value|None], ...]` list into the (x, y, w, h) box. Gaps
    (None values) are simply skipped rather than interpolated or zeroed;
    fewer than 2 usable points draws nothing (there's no line to draw)."""
    if not series:
        return
    n = len(series)
    points = []
    for i, (_, v) in enumerate(series):
        if v is None:
            continue
        points.append((i, v))
    if len(points) < 2:
        return
    values = [v for _, v in points]
    vmin, vmax = min(values), max(values)
    span = (vmax - vmin) or 1.0
    coords = [
        (x + int(i * w / max(n - 1, 1)), y + h - int((v - vmin) / span * h))
        for i, v in points
    ]
    draw.line(coords, fill=color, width=2)


def _eink_quantize(img):
    """Hard-quantize `img` (already RGB) to SPECTRA6 via an explicit
    palette, then convert back to RGB. Dithering is explicitly disabled
    (Dither.NONE = deterministic nearest-color per pixel) — Pillow's default
    Floyd-Steinberg would scatter error-diffused off-intent pixels, and the
    e-ink panel's own pipeline is the right place for any dithering."""
    from PIL import Image

    pal_img = Image.new("P", (1, 1))
    flat = []
    for r, g, b in SPECTRA6:
        flat.extend((r, g, b))
    flat.extend([0, 0, 0] * (256 - len(SPECTRA6)))
    pal_img.putpalette(flat)
    return img.quantize(palette=pal_img, dither=Image.Dither.NONE).convert("RGB")


def _eink_body(now_payload, history):
    """Compose the actual 800x480 frame (pre-quantize). Split out of
    render_eink so the try/except there wraps exactly this — everything that
    can raise (missing keys aside, which are all guarded here with .get())
    is Pillow's own drawing code, e.g. an unreadable font file.
    """
    from PIL import Image, ImageDraw

    now_payload = now_payload or {}
    live = now_payload.get("live") or {}

    def live_v(field):
        entry = live.get(field) or {}
        return entry.get("v")

    forecast = now_payload.get("forecast") or {}
    daily_list = forecast.get("daily") or []
    daily0 = daily_list[0] if daily_list else {}
    hourly_list = forecast.get("hourly") or []
    hourly0 = hourly_list[0] if hourly_list else {}

    alert = now_payload.get("alert")
    history = history or {}
    temp_series = (history.get("series") or {}).get("temp") or []

    temp = live_v("temperature_f")
    cond = hourly0.get("cond") or daily0.get("cond")

    img = Image.new("RGB", (_EINK_W, _EINK_H), _EINK_WHITE)
    draw = ImageDraw.Draw(img)

    y0 = 0
    if isinstance(alert, dict):
        banner_h = 40
        draw.rectangle([0, 0, _EINK_W, banner_h], fill=_EINK_RED)
        font_alert = _eink_find_font(24)
        draw.text((16, 8), _eink_fmt_str(alert.get("event")), font=font_alert, fill=_EINK_WHITE)
        y0 = banner_h

    font_temp = _eink_find_font(140)
    font_label = _eink_find_font(26)
    font_small = _eink_find_font(20)

    temp_color = _EINK_RED if temp is not None and (temp >= 100 or temp <= 10) else _EINK_BLACK

    # Left half: temp, condition, feels-like, hi/lo.
    draw.text((30, y0 + 5), _eink_fmt(temp, "°"), font=font_temp, fill=temp_color)
    cond_word = _eink_fmt_str(cond).replace("_", " ").title() if isinstance(cond, str) else "—"
    draw.text((32, y0 + 175), cond_word, font=font_label, fill=_EINK_BLACK)
    draw.text(
        (32, y0 + 210),
        "feels like " + _eink_fmt(live_v("feels_like"), "°"),
        font=font_small, fill=_EINK_BLACK,
    )
    draw.text(
        (32, y0 + 240),
        "hi " + _eink_fmt(daily0.get("hi"), "°") + "  lo " + _eink_fmt(daily0.get("lo"), "°"),
        font=font_small, fill=_EINK_BLACK,
    )

    # Right half: wind, rain, pressure+trend, humidity/dew.
    rx = 420
    draw.text((rx, y0 + 15), "Wind", font=font_label, fill=_EINK_BLACK)
    wind_str = _eink_fmt(live_v("wind_speed_mph"), " mph")
    cardinal = live_v("wind_cardinal")
    if isinstance(cardinal, str) and cardinal:
        wind_str += " " + cardinal
    draw.text((rx, y0 + 50), wind_str, font=font_small, fill=_EINK_BLACK)

    draw.text((rx, y0 + 95), "Rain today", font=font_label, fill=_EINK_BLACK)
    rain_str = _eink_fmt(live_v("rain_today"), " in", "%.2f")
    draw.text((rx, y0 + 130), rain_str, font=font_small, fill=_EINK_BLUE)

    draw.text((rx, y0 + 175), "Pressure", font=font_label, fill=_EINK_BLACK)
    pressure_str = _eink_fmt(live_v("pressure"), " inHg", "%.2f")
    draw.text((rx, y0 + 210), pressure_str, font=font_small, fill=_EINK_BLACK)
    _eink_draw_trend_arrow(draw, rx + 230, y0 + 222, live_v("pressure_trend"), _EINK_BLACK)

    draw.text((rx, y0 + 255), "Humidity / Dew", font=font_label, fill=_EINK_BLACK)
    draw.text(
        (rx, y0 + 290),
        _eink_fmt(live_v("humidity"), "%") + " / " + _eink_fmt(live_v("dewpoint"), "°"),
        font=font_small, fill=_EINK_BLACK,
    )

    # Bottom strip: 24h sparkline, sunrise/sunset, updated stamp.
    strip_y = _EINK_H - 70
    draw.line([(0, strip_y), (_EINK_W, strip_y)], fill=_EINK_BLACK, width=2)
    _eink_draw_sparkline(draw, temp_series, 20, strip_y + 10, 380, 50, _EINK_BLACK)

    # sunrise/sunset: live sun_rise/sun_set fields (unix seconds, from
    # sun.sun's next_rising/next_setting attributes via map_ha_states),
    # formatted as local HH:MM — the forecast entries never carried these.
    sun_str = "sun " + _eink_hhmm(live_v("sun_rise")) + " / " + _eink_hhmm(live_v("sun_set"))
    draw.text((415, strip_y + 10), sun_str, font=font_small, fill=_EINK_BLACK)

    stamp_text = "updated " + _eink_hhmm(now_payload.get("generated_at"))
    stamp_w = draw.textlength(stamp_text, font=font_small)
    draw.text((_EINK_W - 20 - stamp_w, strip_y + 10), stamp_text, font=font_small, fill=_EINK_BLACK)

    return img


def render_eink(now_payload, history):
    """Render the 800x480 Spectra-6 e-ink frame (see SPECTRA6) from one
    `/api/now`-shaped payload plus a `history["series"]`-shaped dict (the
    HISTORY["24h"] cache) for the temp sparkline. Always returns an RGB
    image, exactly 800x480, with every pixel quantized to SPECTRA6.

    Never raises: composing the frame is wrapped, and any exception falls
    back to the last successfully rendered frame (module global
    `_eink_last_good_image`, guarded by `_eink_render_lock`) — or, on the
    very first-ever failure, before anything has rendered successfully, a
    blank frame reading "wx-page starting".
    """
    global _eink_last_good_image

    from PIL import Image, ImageDraw

    try:
        img = _eink_quantize(_eink_body(now_payload, history))
        with _eink_render_lock:
            _eink_last_good_image = img
        return img
    except Exception:
        log.exception("render_eink failed; serving last-good frame")
        with _eink_render_lock:
            last_good = _eink_last_good_image
        if last_good is not None:
            return last_good
        img = Image.new("RGB", (_EINK_W, _EINK_H), _EINK_WHITE)
        draw = ImageDraw.Draw(img)
        draw.text((260, 220), "wx-page starting", font=_eink_find_font(32), fill=_EINK_BLACK)
        return _eink_quantize(img)


def _eink_encode_png(img):
    """PIL Image -> PNG bytes."""
    import io

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _eink_png_bytes(store, history_meta_fn, now):
    """PNG bytes for /eink.png, re-rendered at most every _EINK_REFRESH_S
    seconds. Never returns None: if building the payload/encoding fails
    (render_eink itself never raises) the last cached bytes are served —
    or, with nothing cached yet (cold start straight into a failure),
    `render_eink({}, None)`'s guaranteed frame is encoded and cached so
    the route always has real PNG bytes. The throttle timestamp is stamped
    on failure too: a persistently broken upstream serves its cached bytes
    for _EINK_REFRESH_S rather than re-attempting the render per request.
    """
    with _eink_http_lock:
        cached, at = _eink_http_cache["png"], _eink_http_cache["at"]
    if cached is not None and now - at < _EINK_REFRESH_S:
        return cached
    try:
        payload = build_now(store, history_meta_fn(), now)
        png = _eink_encode_png(render_eink(payload, HISTORY.get("24h")))
    except Exception:
        log.exception("eink PNG build failed; serving last-good bytes")
        # render_eink({}, None) never raises (worst case the "wx-page
        # starting" frame), so a cold-start failure still yields bytes.
        png = cached if cached is not None else _eink_encode_png(render_eink({}, None))
    with _eink_http_lock:
        _eink_http_cache["png"] = png
        _eink_http_cache["at"] = now
    return png


def _history_payload(span):
    """`/api/history?span=` body for one span: the cached map_statistics()
    result if poll_history has ever completed for it, else an all-empty
    series (every HISTORY_STATS metric present, so shape stays stable) —
    "not fetched yet" is presented the same way a mid-series gap is: absence,
    never a fabricated value.
    """
    cached = HISTORY.get(span)
    if cached is not None:
        return cached
    return {"span": span, "series": {metric: [] for metric in HISTORY_STATS}}


class Handler(BaseHTTPRequestHandler):
    """Routes: GET /api/now, /api/history?span=24h|7d, /healthz, /api/live
    (SSE). 404 otherwise. `store`/`bus`/`history_meta` are class attributes
    main() sets once before serve_forever — every request reads through
    them, there is no per-request state.
    """

    server_version = "wx-page/1.0"

    store = None
    bus = None
    history_meta = staticmethod(lambda: {})  # main() overrides with the real one

    def log_message(self, *a):  # quiet — matches comics.py
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/api/now":
            return self._json(200, build_now(self.store, self.history_meta(), time.time()))
        if path == "/api/history":
            return self._api_history(parsed)
        if path == "/healthz":
            return self._json(200, build_healthz(self.store, time.time()))
        if path == "/api/live":
            return self._api_live()
        if path == "/eink.png":
            return self._eink_png()
        return self._json(404, {"error": "not found"})

    def _api_history(self, parsed):
        span = parse_qs(parsed.query).get("span", ["24h"])[0]
        if span not in HISTORY:
            return self._json(400, {"error": "span must be one of %s" % ", ".join(HISTORY)})
        return self._json(200, _history_payload(span))

    def _eink_png(self):
        png = _eink_png_bytes(self.store, self.history_meta, time.time())
        return self._send(200, png, "image/png")

    def _api_live(self):
        if self.command == "HEAD":
            # Answer the probe without attaching an SSE client (which would
            # leak a bus subscription) or streaming a body.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        q = self.bus.attach()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            while True:
                fields = q.get()
                self.wfile.write(("data: %s\n\n" % json.dumps(fields)).encode("utf-8"))
                self.wfile.flush()
        except OSError:
            # client went away (BrokenPipeError/ConnectionResetError and any
            # other socket-level failure are all OSError) — just stop,
            # nothing to clean up but the queue
            pass
        finally:
            self.bus.detach(q)


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    # Reviewer finding carried over from Task 3: fail fast and clearly rather
    # than let every poller quietly 401 forever with an empty token.
    if not HA_TOKEN:
        raise SystemExit(
            "HA_TOKEN is empty — set it in the environment (or /etc/wx-page/wx.env) "
            "before starting wx-page"
        )

    store = StateStore()
    bus = SSEBus()

    def _history_meta():
        return {span: HISTORY[span] is not None for span in HISTORY}

    Handler.store = store
    Handler.bus = bus
    Handler.history_meta = staticmethod(_history_meta)

    for name, interval, fn in (
        ("ha_states", 15, lambda: poll_ha_states(store)),
        ("forecasts", 900, lambda: poll_forecasts(store)),
        ("history", 300, poll_history),
        ("alert", 60, lambda: poll_alert(store)),
        ("goes", 300, lambda: poll_goes(store)),
    ):
        threading.Thread(target=loop, args=(name, interval, fn), daemon=True).start()

    # Imported here, not at module level, so `import wx` and the test suite
    # never need paho installed (mirrors fetch_statistics's websockets import).
    import paho.mqtt.client as mqtt

    def _on_connect(client, userdata, flags, rc, properties=None):
        # Signature-agnostic across paho 1.x (client, userdata, flags, rc: int)
        # and 2.x (..., reason_code, properties). The apt-packaged paho on the
        # deployed LXC is 1.x and has no CallbackAPIVersion / reason_code object.
        failed = rc.is_failure if hasattr(rc, "is_failure") else rc != 0
        if failed:
            log.error("MQTT connect to %s:%d failed: %s", MQTT_HOST, MQTT_PORT, rc)
            return
        client.subscribe("sdr/davis/#")

    def _on_message(client, userdata, msg):
        fields = map_mqtt(msg.topic, msg.payload.decode("utf-8", "replace"))
        if not fields:
            return
        now = time.time()
        for field, value in fields.items():
            store.update(field, value, now)
        bus.publish(fields, now)

    try:
        mqtt_client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    except AttributeError:  # apt paho 1.x (Ubuntu LXC) has no CallbackAPIVersion
        mqtt_client = mqtt.Client()
    if MQTT_USER:
        mqtt_client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    mqtt_client.on_connect = _on_connect
    mqtt_client.on_message = _on_message
    # connect_async, not connect: a broker outage at startup must not kill
    # the process before the HTTP server comes up — paho's loop_start()
    # thread performs the connect and keeps retrying on its own.
    mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, 60)
    mqtt_client.loop_start()

    srv = ThreadingHTTPServer(("127.0.0.1", WX_PORT), Handler)
    log.info("wx-page HTTP API on 127.0.0.1:%d", WX_PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
