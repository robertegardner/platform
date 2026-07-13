#!/usr/bin/env python3
"""wx.py — wx-page backend: aggregates the Davis SDR feed, HA helpers, forecasts,
NWS alerts, and GOES/radar metadata into one live weather page for wx.rg2.io.

Design: docs/superpowers/specs/2026-07-13-wx-page-design.md

This module is being built incrementally (see that spec's task plan). This
revision provides only the state cache and the MQTT `sdr/davis/#` field
mapping: a thread-safe `StateStore` that timestamps every field on update and
reports `{"v": ..., "age": ...}` per field on snapshot (values older than
`STALE_S` read back as `None` with the age preserved), and `map_mqtt`, which
turns one MQTT (topic, payload) pair into a `{field: value}` dict, dropping
anything unknown or malformed. HA polling, forecasts, alerts, GOES/radar
relaying, the HTTP API/SSE server, and the e-ink renderer arrive in later
tasks — this file has no network code yet.

Env (used by later tasks, listed here for the full picture): WX_PORT (8096),
MQTT_HOST/MQTT_PORT/MQTT_USER/MQTT_PASSWORD (sdr/davis/# publisher, 192.168.6.39),
HA_URL/HA_TOKEN (helpers + forecasts), WX_ALERT_URL (192.168.6.84:8090),
WX_GOES_URL (192.168.6.85:8095).
"""
import json
import threading

# Staleness threshold (seconds) for live MQTT fields, mirroring the HA
# discovery `expire_after` convention used elsewhere in this stack.
STALE_S = 300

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

# Every field StateStore.snapshot() reports, regardless of whether it has
# been updated yet. Flat tuple so later tasks (HA helpers, forecast, alert,
# goes) can extend it in place.
KNOWN_FIELDS = tuple(_MQTT_FIELDS) + _HEALTH_FIELDS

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
