"""User-configurable UI settings.

Persisted at /etc/sdr-streams/ui.json (writable by the radio user) so they
can be edited from the admin page without restarting Flask. The schema is
intentionally tiny — just things end users may want to change.
"""
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlparse

SETTINGS_PATH = Path("/etc/sdr-streams/ui.json")

_ALLOWED_STREAM_NETS = (
    ipaddress.ip_network("192.168.6.0/24"),
    ipaddress.ip_network("100.64.0.0/10"),
)


def validate_stream_url(url: str) -> str:
    """Allow empty, single-slash relative paths, or http(s) URLs to local/rg2.io hosts."""
    s = (url or "").strip()
    if not s:
        return ""
    if any(ch in s for ch in ("\r", "\n", "\x00")):
        raise ValueError("invalid control character in stream_url")
    if s.startswith("/"):
        if s.startswith("//") or any(ch.isspace() for ch in s):
            raise ValueError(f"invalid relative stream_url: {s!r}")
        return s
    parsed = urlparse(s)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"stream_url must be relative or http(s): {s!r}")
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1") or host.endswith((".rg2.io", ".srvr")):
        return s
    try:
        addr = ipaddress.ip_address(host)
        if any(addr in net for net in _ALLOWED_STREAM_NETS):
            return s
    except ValueError:
        pass
    raise ValueError(f"disallowed stream_url host: {host!r}")

# Sensible defaults if the file doesn't exist yet
DEFAULTS = {
    "stream_url":     "",      # empty = build from request host
    "stream_label":   "Local Icecast",
    "site_title":     "Pi Radio",
    "bitrate":        "128k",  # MP3 encode bitrate; validated against the
                               # allowlist in app.py before it reaches the stream
    "stereo":         True,    # FM stereo on/off; False = mono (skips the L-R
                               # subcarrier — far less hiss on weak/talk stations)
    "antenna":        "Antenna A",  # FM antenna: A (Shakespeare), B (dipole+LNA),
                                    # or C (long-wire) — cycled from the radio UI
}


def load():
    """Return current settings merged with defaults."""
    out = dict(DEFAULTS)
    try:
        data = json.loads(SETTINGS_PATH.read_text())
        if isinstance(data, dict):
            out.update({k: v for k, v in data.items() if k in DEFAULTS})
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return out


def save(updates: dict):
    """Update one or more settings; preserves anything not provided."""
    cur = load()
    for k, v in updates.items():
        if k in DEFAULTS:
            val = (v or "").strip() if isinstance(v, str) else v
            if k == "stream_url":
                val = validate_stream_url(str(val or ""))
            cur[k] = val
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, indent=2))
    tmp.replace(SETTINGS_PATH)
    return cur


def stream_url_for(host_header: str) -> str:
    """Resolve the configured URL, falling back to a host-relative default."""
    s = load()
    if s["stream_url"]:
        return s["stream_url"]
    # Fall back to <host>:8000/fm.mp3 (strip any port from host)
    bare_host = host_header.split(":")[0] if host_header else "localhost"
    return f"http://{bare_host}:8000/fm.mp3"
