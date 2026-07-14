#!/usr/bin/env python3
"""wxsat_orbcomm.py — ORBCOMM STX downtime decoder for the GOES Pi.

Between Meteor passes, when a good OG2 pass is near TCA and the Meteor chain is
free, borrow the localhost rtl_tcp (as a CLIENT — like wxsat_downtime, no unit
stopping), record a window, sweep-decode the ORBCOMM channel plan offline with
`satdump orbcomm_stx` (file mode = clean exit), and publish the best channel's
frame stats to MQTT + orbcomm.json (served by the :8078 static server).

Gated HARD on /run/wxsat/wxsat_status.json + rtltcp_busy(): NEVER collides with
a Meteor capture or the survey (one rtl_tcp client at a time).

Modes:  (default) daemon loop  |  --once one iteration  |
        --decode-file <cu8> <sat> <elev>  decode an existing recording (test).
"""
import collections, json, logging, os, socket, struct, subprocess, sys, tempfile, time
from datetime import datetime
from pathlib import Path
import numpy as np

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("wxsat.orbcomm")

HOST = "127.0.0.1"
PORT = int(os.environ.get("WXSAT_RTLTCP_PORT", "1234"))
CENTER = int(os.environ.get("ORBCOMM_CENTER_HZ", "137500000"))
RATE = int(os.environ.get("ORBCOMM_SAMPLERATE", "1024000"))
RECORD_S = int(os.environ.get("ORBCOMM_RECORD_S", "120"))
DECODE_S = int(os.environ.get("ORBCOMM_DECODE_S", "100"))
MIN_ELEV = float(os.environ.get("ORBCOMM_MIN_ELEV", "40"))
TCA_WINDOW = int(os.environ.get("ORBCOMM_TCA_WINDOW_S", "270"))
COOLDOWN = int(os.environ.get("ORBCOMM_COOLDOWN_S", "1800"))
GUARD_S = int(os.environ.get("ORBCOMM_GUARD_S", "300"))
PPM = int(os.environ.get("WXSAT_PPM", "0"))
DEC = int(os.environ.get("ORBCOMM_DECIM", "16"))
PLAN = [int(1e6 * float(x)) for x in os.environ.get(
    "ORBCOMM_CHANNELS",
    "137.200,137.2625,137.3375,137.540,137.6875,137.7125,137.750").split(",")]
PASSES_JSON = os.environ.get("ORBCOMM_PASSES_PATH", os.path.expanduser("~/orbcomm_passes.json"))
PREDICT = os.environ.get("ORBCOMM_PREDICT", os.path.expanduser("~/orbcomm_predict.py"))
PASSES_TTL = float(os.environ.get("ORBCOMM_PASSES_TTL_H", "6")) * 3600
HTTP_JSON = Path(os.environ.get("ORBCOMM_HTTP_JSON", "/var/lib/wxsat/http/orbcomm.json"))
STATUS_PATH = Path(os.environ.get("WXSAT_STATUS_PATH", "/run/wxsat/wxsat_status.json"))
MQTT_ENV = os.environ.get("MQTT_ENV", "/etc/sdr-fleet/mqtt.env")
MQTT_PREFIX = os.environ.get("ORBCOMM_MQTT_PREFIX", "sdr/wxsat/orbcomm")
SATDUMP = os.environ.get("SATDUMP_BIN", "satdump")

MAGIC = b"RTL0"
SET_FREQ, SET_SAMPLERATE, SET_GAIN_MODE = 0x01, 0x02, 0x03
SET_GAIN, SET_FREQ_CORRECTION, SET_AGC_MODE = 0x04, 0x05, 0x08


# --- gating (mirror wxsat_downtime.py) --------------------------------------
def read_status():
    try:
        return json.loads(STATUS_PATH.read_text())
    except (OSError, ValueError):
        return {}


def rtltcp_busy():
    try:
        out = subprocess.run(["ss", "-tnH", "state", "established",
                              f"( sport = :{PORT} )"],
                             capture_output=True, text=True, timeout=10).stdout
        return bool(out.strip())
    except (OSError, subprocess.SubprocessError):
        return True


def seconds_until_unsafe():
    st = read_status()
    if st.get("state") == "capturing":
        return 0
    aos = (st.get("next_pass") or {}).get("aos_unix")
    if not aos:
        return None
    return (aos - GUARD_S) - time.time()


# --- passes ------------------------------------------------------------------
def refresh_passes():
    try:
        age = time.time() - os.path.getmtime(PASSES_JSON)
    except OSError:
        age = 1e9
    if age > PASSES_TTL:
        log.info("refreshing OG2 passes + TLEs (age %.1fh)", age / 3600)
        try:
            subprocess.run(["python3", PREDICT], timeout=60, capture_output=True)
        except Exception as e:  # noqa: BLE001
            log.warning("predict refresh failed: %s", e)
    try:
        return json.loads(Path(PASSES_JSON).read_text())
    except (OSError, ValueError):
        return {"passes": []}


def current_pass(doc):
    """Qualifying pass whose TCA is within TCA_WINDOW of now (nearest wins)."""
    now = time.time()
    best = None
    for p in doc.get("passes", []):
        if p["max_elev"] < MIN_ELEV:
            continue
        try:
            tca = datetime.fromisoformat(p["tca_iso"]).timestamp()
        except Exception:  # noqa: BLE001
            tca = p["aos_unix"] + p.get("duration_min", 14) * 30
        d = abs(tca - now)
        if d <= TCA_WINDOW and (best is None or d < best[1]):
            best = (p, d)
    return best[0] if best else None


# --- capture (rtl_tcp client) -----------------------------------------------
def record_cu8(secs, path):
    s = socket.create_connection((HOST, PORT), timeout=10)
    s.settimeout(15)
    try:
        hdr = b""
        while len(hdr) < 12:
            c = s.recv(12 - len(hdr))
            if not c:
                raise OSError("rtl_tcp closed before header")
            hdr += c
        if hdr[:4] != MAGIC:
            raise OSError("bad rtl_tcp magic")

        def cmd(k, v):
            s.sendall(struct.pack(">BI", k, v & 0xFFFFFFFF))
        cmd(SET_SAMPLERATE, RATE)
        cmd(SET_FREQ, CENTER)
        cmd(SET_FREQ_CORRECTION, PPM)
        cmd(SET_GAIN_MODE, 0)   # E4000 XTR: AGC is the proven config
        cmd(SET_AGC_MODE, 1)
        need = RATE * 2 * secs
        got = 0
        with open(path, "wb") as f:
            deadline = time.time() + secs + 30
            while got < need and time.time() < deadline:
                c = s.recv(1 << 16)
                if not c:
                    raise OSError("rtl_tcp closed mid-stream")
                f.write(c)
                got += len(c)
        return got
    finally:
        try:
            s.close()
        except OSError:
            pass


# --- decode ------------------------------------------------------------------
def load_iq(path, secs):
    raw = np.fromfile(path, dtype=np.uint8, count=RATE * 2 * secs)
    return ((raw[0::2].astype(np.float32) - 127.5)
            + 1j * (raw[1::2].astype(np.float32) - 127.5)).astype(np.complex64)


def decode_channel(iq, chan_hz):
    df = chan_hz - CENTER
    outs = []
    CH = 1 << 20
    for st in range(0, len(iq), CH):
        blk = iq[st:st + CH]
        nn = np.arange(st, st + len(blk), dtype=np.float64)
        blk = blk * np.exp((-2j * np.pi * df / RATE) * nn).astype(np.complex64)
        m = (len(blk) // DEC) * DEC
        if m:
            outs.append(blk[:m].reshape(-1, DEC).mean(axis=1).astype(np.complex64))
    dec = np.concatenate(outs)
    base = tempfile.mktemp(prefix="orbch_", dir="/tmp")
    f32, outdir = base + ".f32", base + ".out"
    arr = np.empty(dec.size * 2, dtype=np.float32)
    arr[0::2] = dec.real
    arr[1::2] = dec.imag
    arr.tofile(f32)
    os.makedirs(outdir, exist_ok=True)
    try:
        subprocess.run(["nice", "-n", "10", SATDUMP, "orbcomm_stx", "baseband", f32,
                        outdir, "--samplerate", str(RATE // DEC),
                        "--baseband_format", "f32"], timeout=120, capture_output=True)
        try:
            b = open(os.path.join(outdir, "orbcomm_stx.frm"), "rb").read()
        except OSError:
            b = b""
    finally:
        subprocess.run(["rm", "-rf", outdir, f32])
    return b


def parse_packets(b):
    if len(b) < 24:
        return {"packets": 0, "fill_pct": 0.0, "data_packets": 0, "top_types": []}
    d = np.frombuffer(b, dtype=np.uint8)
    P = d[:(len(d) // 12) * 12].reshape(-1, 12)
    c = collections.Counter(int(x) for x in P[:, 0])
    n = len(P)
    fill = c.get(0x1e, 0)
    return {"packets": n, "fill_pct": round(100 * fill / n, 1),
            "data_packets": n - fill,
            "top_types": [["0x%02x" % k, v] for k, v in c.most_common(8)]}


def sweep_decode(iq):
    best = {"frames_bytes": 0}
    per_chan = []
    for ch in PLAN:
        b = decode_channel(iq, ch)
        per_chan.append([round(ch / 1e6, 4), len(b)])
        log.info("  chan %.4f MHz -> %d bytes", ch / 1e6, len(b))
        if len(b) > best["frames_bytes"]:
            st = parse_packets(b)
            st["channel_mhz"] = round(ch / 1e6, 4)
            st["frames_bytes"] = len(b)
            best = st
    best["channels_tried"] = per_chan
    return best


# --- publish -----------------------------------------------------------------
def write_json(doc):
    try:
        HTTP_JSON.parent.mkdir(parents=True, exist_ok=True)
        HTTP_JSON.write_text(json.dumps(doc))
    except OSError as e:
        log.warning("http json write: %s", e)


def publish(doc):
    write_json(doc)
    try:
        import paho.mqtt.client as mqtt
        user = os.environ.get("FLEET_MQTT_USER", "")
        try:                                     # paho 2.x requires an API version
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        except (AttributeError, TypeError):
            c = mqtt.Client()
        if user:
            c.username_pw_set(user, os.environ.get("FLEET_MQTT_PASS", ""))
        c.connect(os.environ.get("FLEET_MQTT_HOST", "emqx.srvr"),
                  int(os.environ.get("FLEET_MQTT_PORT", "1883")), 20)
        c.loop_start()
        c.publish(MQTT_PREFIX + "/latest", json.dumps(doc), retain=True)
        time.sleep(1)
        c.loop_stop()
        c.disconnect()
    except Exception as e:  # noqa: BLE001
        log.warning("mqtt publish: %s", e)


def next_passes(doc):
    return [{"sat": q["sat"], "aos_iso": q["aos_iso"], "max_elev": q["max_elev"]}
            for q in doc.get("passes", []) if q["max_elev"] >= MIN_ELEV][:8]


def result_for(pass_, best):
    r = {"ts": int(time.time()), "sat": pass_["sat"], "norad": pass_.get("norad"),
         "max_elev": pass_["max_elev"], "aos_iso": pass_.get("aos_iso"),
         "record_s": RECORD_S}
    r.update(best)
    return r


# --- capture flow ------------------------------------------------------------
def do_capture(pass_, doc, recent):
    su = seconds_until_unsafe()
    if su is not None and su < RECORD_S + 30:
        log.info("skip: meteor guard (%.0fs to unsafe)", su)
        return False
    if rtltcp_busy():
        log.info("skip: rtl_tcp busy (survey/recorder active)")
        return False
    tmp = tempfile.mktemp(prefix="orbcomm_", suffix=".cu8", dir="/tmp")
    log.info("recording %s (%.0f deg) %ds -> decode", pass_["sat"], pass_["max_elev"], RECORD_S)
    try:
        record_cu8(RECORD_S, tmp)
    except Exception as e:  # noqa: BLE001
        log.warning("record failed: %s", e)
        _rm(tmp)
        return False
    try:
        iq = load_iq(tmp, DECODE_S)
    finally:
        _rm(tmp)
    best = sweep_decode(iq)
    r = result_for(pass_, best)
    recent.insert(0, {"ts": r["ts"], "sat": r["sat"], "channel_mhz": r.get("channel_mhz"),
                      "packets": r.get("packets", 0), "fill_pct": r.get("fill_pct", 0),
                      "frames_bytes": r["frames_bytes"]})
    del recent[20:]
    publish({"ts": r["ts"], "last_pass": r, "recent": recent, "next_passes": next_passes(doc)})
    log.info("PUBLISHED %s ch %s frames %d packets %d fill %.0f%%",
             r["sat"], r.get("channel_mhz"), r["frames_bytes"],
             r.get("packets", 0), r.get("fill_pct", 0))
    return r


def _rm(p):
    try:
        os.remove(p)
    except OSError:
        pass


def main():
    args = sys.argv[1:]
    if args and args[0] == "--decode-file":
        cu8, sat, elev = args[1], args[2], float(args[3])
        iq = load_iq(cu8, DECODE_S)
        best = sweep_decode(iq)
        doc = refresh_passes()
        r = result_for({"sat": sat, "max_elev": elev, "aos_iso": None, "norad": None}, best)
        publish({"ts": r["ts"], "last_pass": r, "recent": [], "next_passes": next_passes(doc)})
        print(json.dumps(r, indent=1))
        return
    once = "--once" in args
    last = 0.0
    recent = []
    last_pass = None
    log.info("wxsat-orbcomm up: min_elev=%.0f record=%ds cooldown=%ds channels=%s",
             MIN_ELEV, RECORD_S, COOLDOWN, [round(c / 1e6, 4) for c in PLAN])
    while True:
        doc = refresh_passes()
        p = current_pass(doc)
        if p and time.time() - last >= COOLDOWN:
            r = do_capture(p, doc, recent)
            if r:
                last = time.time()
                last_pass = r
        elif p:
            log.info("in pass %s but cooling down (%.0fs left)",
                     p["sat"], COOLDOWN - (time.time() - last))
        # keep the panel JSON fresh with upcoming passes even between decodes
        write_json({"ts": int(time.time()), "last_pass": last_pass,
                    "recent": recent, "next_passes": next_passes(doc)})
        if once:
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
