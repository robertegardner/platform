#!/usr/bin/env python3
"""Shared live talkgroup filter (spec 2026-10-07): ONE server-side play/mute
filter, read by p25-archive (/api/archive/filter + /live — the ems.rg2.io
call-by-call player) and p25-recorder (the /ems-filtered.mp3 delay line).
platform-managed — terraform re-apply rewrites it.

File (P25FILT_PATH, default /var/lib/p25-archive/live_filter.json):
  {"default": "play"|"mute", "tg": {"<tgid>": "play"|"mute"}, "updated": ts}
`default` covers unlisted AND untagged talkgroups. A missing or corrupt file
means play-all — never an error to a listener.
"""
import json
import os
import re
import tempfile
import time
from pathlib import Path

MAX_ENTRIES = 2000
STATES = ("play", "mute")
_TGID = re.compile(r"^[1-9][0-9]{0,4}$", re.ASCII)


class FilterError(ValueError):
    pass


def _tgid(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


class Filter:
    __slots__ = ("default", "tg", "updated")

    def __init__(self, default="play", tg=None, updated=None):
        self.default, self.tg, self.updated = default, dict(tg or {}), updated

    def allows(self, tgid):
        t = _tgid(tgid)
        state = self.tg.get(t) if t is not None else None
        return (state or self.default) == "play"

    def to_dict(self):
        return {"default": self.default,
                "tg": {str(k): v for k, v in sorted(self.tg.items())},
                "updated": self.updated}


def validate(d):
    """JSON object -> Filter, or raise FilterError."""
    if not isinstance(d, dict):
        raise FilterError("filter must be a JSON object")
    default = d.get("default", "play")
    if default not in STATES:
        raise FilterError("default must be play or mute")
    raw = d.get("tg")
    if raw is None:
        raw = {}
    elif not isinstance(raw, dict):
        raise FilterError("tg must be an object")
    if len(raw) > MAX_ENTRIES:
        raise FilterError(f"at most {MAX_ENTRIES} talkgroups")
    tg = {}
    for k, v in raw.items():
        k = str(k).strip()
        if not _TGID.match(k) or int(k) > 65535:
            raise FilterError(f"bad talkgroup id {k[:12]!r}")
        if v not in STATES:
            raise FilterError(f"talkgroup {k}: state must be play or mute")
        tg[int(k)] = v
    upd = d.get("updated")
    return Filter(default, tg, float(upd) if isinstance(upd, (int, float)) else None)


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return validate(json.load(f))
    except FileNotFoundError:
        return Filter()
    except (OSError, ValueError) as e:          # JSONDecodeError + FilterError are ValueErrors
        print(f"live_filter: {path}: {e} - treating as play-all", flush=True)
        return Filter()


def save(path, filt, now=None):
    """Atomic temp+rename in the same dir; stamps `updated`. -> filt."""
    filt.updated = time.time() if now is None else now
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".live_filter.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(filt.to_dict(), f, indent=1)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return filt


class Watcher:
    """Hot-loop reader: stat at most every `period` s; reload on any
    mtime/size/inode change (save() renames, so the inode always changes)."""

    def __init__(self, path, period=1.0, clock=time.monotonic):
        self.path, self.period, self.clock = Path(path), period, clock
        self._next, self._key, self._f = float("-inf"), None, Filter()

    def current(self):
        now = self.clock()
        if now >= self._next:
            self._next = now + self.period
            try:
                st = self.path.stat()
                key = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                key = None
            if key != self._key:
                self._key = key
                self._f = load(self.path) if key else Filter()
        return self._f
