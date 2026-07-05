#!/usr/bin/env python3
"""wxsat_sync.py — rack side of the Pi-local Meteor pipeline (.84).

One tick (systemd timer, ~5 min): refresh the pass forecast for the gallery,
pull completed capture dirs from the Pi (goes.srvr), decode any not yet in the
decode ledger (decode-only wxsat_capture_rack.sh), index + ntfy via the same
record_outcome the old streaming scheduler used. Idempotent: the ledger gates
everything; reruns are no-ops. The Pi being unreachable just means this tick
does prediction only — the Pi keeps capturing regardless (that is the point).
"""
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/opt/wxsat")
import wxsat_predict as predict     # noqa: E402
import wxsat_scheduler as sched     # noqa: E402  (record_outcome/_best_product/write_status)

log = logging.getLogger("wxsat.sync")

PI_HOST = os.environ.get("WXSAT_PI_HOST", "goes.srvr")
PI_USER = os.environ.get("WXSAT_PI_USER", "rgardner")
PI_CAPTURES = os.environ.get("WXSAT_PI_CAPTURES", "/var/lib/wxsat/captures")
SSH_KEY = os.environ.get("WXSAT_SYNC_KEY", "/var/lib/sdr-streams/wxsat/.ssh/id_wxsat")
SSH_OPTS = ["-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new"]
WXSAT_DIR = predict.WXSAT_DIR
# Ledger of already-processed capture names. It lives OUTSIDE the pass dirs:
# the in-dir decode.done marker dies with a manual `rm -rf <pass>`, and since
# the Pi retains sources for 72 h (wxsat-prune), every hand-deleted failed
# pass used to resurrect on the next tick — re-pull the ~450 MB baseband,
# re-grind SatDump, re-record the failure the user just cleaned up. Names are
# pruned once the Pi's own prune drops the capture, so it stays tiny. To
# deliberately re-decode a pass: remove its line here AND its local dir.
LEDGER_PATH = WXSAT_DIR / "decode.ledger"
CAPTURE_SCRIPT = "/opt/wxsat/wxsat_capture_rack.sh"
# While a decode runs, this marker tells the live relay to report a
# "decoding" status (the Pi's own status went back to "scheduled" at LOS).
DECODING_PATH = Path(os.environ.get("WXSAT_DECODING_PATH",
                                    "/run/sdr-streams/wxsat_decoding.json"))


def _ssh(cmd, timeout=30):
    return subprocess.run(["ssh", *SSH_OPTS, f"{PI_USER}@{PI_HOST}", cmd],
                          capture_output=True, text=True, timeout=timeout)


def list_remote_complete():
    """Names of Pi capture dirs holding a completion marker (None = unreachable)."""
    r = _ssh(f"find {PI_CAPTURES} -mindepth 2 -maxdepth 2 "
             r"\( -name capture.done -o -name capture.failed \) -printf '%h\n'")
    if r.returncode != 0:
        log.info("Pi unreachable (%s) — prediction-only tick", r.stderr.strip()[:120])
        return None
    return sorted({Path(line).name for line in r.stdout.splitlines() if line.strip()})


def read_ledger():
    try:
        return set(LEDGER_PATH.read_text().split())
    except OSError:
        return set()


def write_ledger(names):
    try:
        tmp = LEDGER_PATH.with_suffix(".ledger.tmp")
        tmp.write_text("\n".join(sorted(names)) + "\n")
        os.replace(tmp, LEDGER_PATH)
    except OSError as e:
        log.warning("ledger write failed: %s", e)


def select_todo(names, ledger):
    """Split the Pi's completed capture names into (todo, ledger').

    ledger' is healed from any local decode.done markers (migration from the
    marker-only scheme, and the crash-recovery path) and pruned to names still
    present on the Pi. todo preserves the incoming (chronological) order."""
    ledger = set(ledger)
    ledger |= {n for n in names if (WXSAT_DIR / n / "decode.done").exists()}
    ledger &= set(names)
    return [n for n in names if n not in ledger], ledger


def pull(name):
    dest = WXSAT_DIR / name
    # --append-verify (implies --inplace): a degraded UDB link can move a
    # ~450 MB baseband slower than any sane timeout, and the timeout kill is a
    # SIGKILL rsync can't clean up from — writing in place means every attempt
    # keeps its bytes and the next tick verifies + appends instead of starting
    # over. Safe because capture dirs are immutable once marker-complete. No
    # -z: CU8 IQ is noise (incompressible), compression just burns Pi CPU next
    # to the GOES decode.
    try:
        r = subprocess.run(
            ["rsync", "-a", "--append-verify", "--timeout=120",
             "-e", "ssh " + " ".join(SSH_OPTS),
             f"{PI_USER}@{PI_HOST}:{PI_CAPTURES}/{name}/", f"{dest}/"],
            capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        log.warning("rsync %s timed out (slow link?) — progress kept in place, "
                    "retrying next tick", name)
        return None
    if r.returncode != 0:
        log.warning("rsync %s failed: %s", name, r.stderr.strip()[:200])
        return None
    return dest


def load_meta(d):
    try:
        return json.loads((d / "passmeta.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        # Old/foreign dir — synthesize enough for record_outcome.
        ts = int(time.time())
        return {"satellite": "METEOR-M2 ?", "norad": 0, "aos_unix": ts,
                "los_unix": ts, "max_elev": None, "duration_min": None,
                "aos_iso": "?", "samplerate": 250000,
                "lrpt_pipeline": "meteor_m2-x_lrpt"}


def decode_env(meta):
    return dict(os.environ,
                WXSAT_DECODE_ONLY="1",
                WXSAT_DURATION=str(meta.get("duration_s", 900)),
                WXSAT_SAMPLERATE=str(meta.get("samplerate", 250000)),
                LRPT_PIPELINE=meta.get("lrpt_pipeline") or "meteor_m2-x_lrpt",
                # Pass context for the decode-phase live sidecar (so the UI can
                # say WHICH pass is grinding, not just "decoding").
                WXSAT_AOS=str(int(meta.get("aos_unix") or 0)),
                WXSAT_LOS=str(int(meta.get("los_unix") or 0)),
                WXSAT_SAT=str(meta.get("satellite") or ""),
                WXSAT_NORAD=str(meta.get("norad") or ""),
                WXSAT_MAXEL="" if meta.get("max_elev") is None
                            else str(meta["max_elev"]))


def decode(d, meta):
    env = dict(decode_env(meta), WXSAT_OUT_DIR=str(d))
    # start_new_session + killpg backstop: same orphan-proofing as the old
    # scheduler (SatDump grinds forever on a no-lock baseband, db4b2e1).
    proc = subprocess.Popen([CAPTURE_SCRIPT], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=2100)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                break
            time.sleep(5)
        proc.wait()
        return 124, "", "decode backstop timeout"


def _mark_decoding(meta, outdir):
    try:
        tmp = DECODING_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"updated": int(time.time()), "pass": meta,
                                   "outdir": outdir}))
        os.replace(tmp, DECODING_PATH)
    except OSError:
        pass


def _clear_decoding():
    try:
        DECODING_PATH.unlink()
    except OSError:
        pass


def _sun_elev_deg(ts, cfg):
    """Sun elevation (deg) over the QTH at unix ts; None if pyorbital lacks it."""
    try:
        from datetime import datetime, timezone
        from pyorbital import astronomy
        zen = astronomy.sun_zenith_angle(
            datetime.fromtimestamp(ts, timezone.utc), cfg["lon"], cfg["lat"])
        return 90.0 - float(zen)
    except Exception as e:
        log.warning("sun elevation failed: %s", e)
        return None


def _night_image(d, image):
    """At night the visible-channel false-color stretch renders dark offsets as
    purple static — index the strongest RAW channel instead (honest black)."""
    raws = sorted(d.rglob("MSU-MR-[0-9]*.png"),
                  key=lambda f: f.stat().st_size, reverse=True)
    if raws:
        return raws[0].relative_to(WXSAT_DIR).as_posix()
    return image


def process(d, cfg):
    meta = load_meta(d)
    if (d / "capture.failed").exists():
        reason = (d / "capture.failed").read_text().strip()[:180]
        sched.record_outcome(meta, "failed", reason=f"Pi capture: {reason}", outdir=d.name)
    else:
        # Bounded decode attempts. A no-lock baseband makes SatDump grind to
        # the 2100 s backstop EVERY attempt, and if the sync unit is killed
        # mid-grind (TimeoutStartSec) the finally-cleanup and decode.done are
        # both skipped — so the same hopeless capture re-decodes every tick
        # forever, pinning the relay's "decoding" status and burning 35 min of
        # CPU per cycle (bit us 2026-07-05: a Jul-3 11-degree pass looped for
        # ~2 days). Count the attempt BEFORE decoding so a kill still counts.
        att_file = d / "decode.attempts"
        try:
            attempts = int(att_file.read_text().strip() or "0")
        except (OSError, ValueError):
            attempts = 0
        if attempts >= 2:
            sched.record_outcome(
                meta, "failed",
                reason=f"decode attempts exhausted ({attempts}; no lock? "
                       f"see {d.name}/capture.log)",
                outdir=d.name)
            (d / "decode.done").touch()
            return
        try:
            att_file.write_text(str(attempts + 1))
        except OSError:
            pass
        _mark_decoding(meta, d.name)
        try:
            rc, out, err = decode(d, meta)
        finally:
            _clear_decoding()
        image, thumb = sched._best_product(d)
        if image:
            mid = (int(meta.get("aos_unix") or 0) + int(meta.get("los_unix") or 0)) // 2
            sun = _sun_elev_deg(mid, cfg) if mid else None
            night = bool(sun is not None and sun < -3.0)
            notation = None
            if night:
                image = thumb = _night_image(d, image)
                notation = ("night pass — LRPT carries the visible channels, "
                            "so a good decode still images dark")
            sched.record_outcome(meta, "image", image=image, thumb=thumb or image,
                                 outdir=d.name, notation=notation, night=night)
        else:
            tail = (err or out or "no image").strip().splitlines()[-1:] or ["no image"]
            sched.record_outcome(meta, "failed",
                                 reason=f"{tail[0][:160]} (see {d.name}/capture.log)",
                                 outdir=d.name)
    (d / "decode.done").touch()


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("pyorbital").setLevel(logging.WARNING)
    cfg = predict.load_config()
    # Gallery forecast (the old streaming scheduler used to own this).
    passes = []
    try:
        passes = predict.compute_passes(cfg)
        predict.write_passes(passes, cfg)
    except Exception as e:
        log.warning("prediction failed: %s", e)
    names = list_remote_complete()
    if names is None:
        # Pi unreachable: the live relay can't mirror the Pi's authoritative
        # status, so fall back to our own forecast (never leaves a stale
        # "capturing" on the gallery through an outage).
        try:
            upcoming = [p for p in passes if p["aos_unix"] > time.time()]
            sched.write_status(cfg, "scheduled" if upcoming else "idle",
                               next_pass=min(upcoming, key=lambda p: p["aos_unix"])
                               if upcoming else None)
        except Exception as e:
            log.warning("fallback status failed: %s", e)
        return
    todo, ledger = select_todo(names, read_ledger())
    write_ledger(ledger)                 # persist heal + prune even when idle
    if not todo:
        log.info("in sync (%d remote captures, none new)", len(names))
        return
    for name in todo:
        d = pull(name)
        if d is None:
            continue
        log.info("processing %s", name)
        process(d, cfg)
        if (d / "decode.done").exists():
            ledger.add(name)
            write_ledger(ledger)         # per-pass: a mid-run kill keeps progress


if __name__ == "__main__":
    main()
