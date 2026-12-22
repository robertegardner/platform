"""fm_multi.py: slice planning, radiod config, RTP parsing, the FM demod / signal
meter and the RDS state mapping (2026-11-21 multi-station FM)."""
import json
import os
import struct
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fm_multi as fm  # noqa: E402


@pytest.mark.parametrize("raw,want", [
    ("100.7", 100.7), (96.5, 96.5), ("87.9", 87.9), (107.9, 107.9),
    ("100.8", None),        # even tenth: not a US channel
    (87.7, None), (108.1, None), ("x", None), (None, None),
])
def test_norm_freq(raw, want):
    assert fm.norm_freq(raw) == want


def test_mounts_primary_keeps_the_classic_url():
    assert fm.mount_for(100.7, 100.7) == "fm.mp3"
    assert fm.mount_for(96.5, 100.7) == "fm-96_5.mp3"
    assert fm.mount_for(100.9, 100.7) == "fm-100_9.mp3"


def test_now_playing_paths_match_the_tuner_app():
    assert fm.now_playing_path("fm.mp3").endswith("/now_playing.json")
    assert fm.now_playing_path("fm-96_5.mp3").endswith("/now_playing-fm-96_5.json")


def test_slice_holds_the_six_stations_and_avoids_a_channel_centre():
    centre, inside, outside = fm.plan_slice([96.3, 96.5, 96.7, 99.3, 100.7, 100.9], 6_000_000)
    assert outside == [] and len(inside) == 6
    assert round(centre * 10) % 2 == 0                  # DC spike between channels
    assert abs(centre - 98.6) < 0.11


def test_slice_reports_what_does_not_fit():
    _, inside, outside = fm.plan_slice([90.9, 96.5, 100.7, 106.1], 6_000_000)
    assert outside and set(inside) | set(outside) == {90.9, 96.5, 100.7, 106.1}
    # the eight-station set needs more than 6 Msps
    assert fm.plan_slice([96.3, 96.5, 96.7, 99.3, 100.7, 100.9, 102.9, 103.1], 6_000_000)[2]


def test_default_slice_is_8_msps_and_everything_follows_the_rate():
    assert fm.SAMPRATE == 8_000_000                     # the repo default (no env override in tests)
    eight = [96.3, 96.5, 96.7, 99.3, 100.7, 100.9, 102.9, 103.1]
    centre, inside, outside = fm.plan_slice(eight)      # default rate: the set 6 Msps cannot hold
    assert outside == [] and inside == eight and round(centre * 10) % 2 == 0
    # the usable half-width scales with the rate: 0.47 * 8 - 0.1 = 3.66 MHz
    assert fm.plan_slice([96.1, 103.1], 8_000_000)[2] == []       # 7.0 MHz apart fits
    assert fm.plan_slice([95.9, 103.5], 8_000_000)[2]             # 7.6 MHz apart does not
    assert "samprate = 8000000" in fm.radiod_conf(inside, centre)


def test_radiod_conf_has_audio_and_iq_per_station():
    conf = fm.radiod_conf([96.5, 100.7], 98.6)
    assert 'freq = "96m500 100m700"' in conf
    assert conf.count('freq = "96m500 100m700"') == 2   # raw channel always: it is the signal meter
    assert "frequency = 98m600" in conf and f"samprate = {fm.SAMPRATE}" in conf
    assert "stereo = yes" in conf and fm.AUDIO_GROUP in conf and fm.IQ_GROUP in conf
    assert "ttl = 0" in conf                             # never leaves loopback
    assert fm.ICECAST_PASS == "" or fm.ICECAST_PASS not in conf


def rtp(ssrc, payload, cc=0, ext=None):
    b0 = 0x80 | cc | (0x10 if ext is not None else 0)
    pkt = struct.pack("!BBHII", b0, 122, 1, 0, ssrc) + b"\0\0\0\0" * cc
    if ext is not None:
        pkt += struct.pack("!HH", 0xBEDE, len(ext) // 4) + ext
    return pkt + payload


def test_rtp_payload_parsing():
    assert fm.rtp_payload(rtp(100700, b"abcd")) == (100700, b"abcd")
    assert fm.rtp_payload(rtp(96500, b"xy", cc=2)) == (96500, b"xy")
    assert fm.rtp_payload(rtp(96500, b"xy", ext=b"\1\2\3\4")) == (96500, b"xy")
    assert fm.rtp_payload(b"\x00" * 20) is None          # not RTP v2
    assert fm.rtp_payload(b"\x80\x00") is None


def iq_bytes(z):
    out = np.empty(2 * len(z), "<i2")
    out[0::2], out[1::2] = np.round(z.real), np.round(z.imag)
    return out.tobytes()


def test_demod_recovers_a_tone_and_reports_a_strong_signal():
    n = fm.IQ_RATE // 2
    t = np.arange(n) / fm.IQ_RATE
    z = 8000 * np.exp(1j * (75000 / 1000) * np.sin(2 * np.pi * 1000 * t))   # 75 kHz dev, 1 kHz
    d = fm.FmDemod()
    mpx = b"".join(d.process(iq_bytes(z[i:i + 25000])) for i in range(0, n, 25000))
    x = np.frombuffer(mpx, "<i2").astype(float)
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    assert abs(np.fft.rfftfreq(len(x), 1 / fm.IQ_RATE)[spec.argmax()] - 1000) < 5
    assert 0.45 * 32767 < np.abs(x).max() < 0.55 * 32767      # full deviation = half scale
    assert d.snr_db > 25


def test_demod_reports_noise_as_a_weak_signal():
    rng = np.random.default_rng(1)
    z = 3000 * (rng.standard_normal(100000) + 1j * rng.standard_normal(100000))
    d = fm.FmDemod()
    for i in range(0, 100000, 25000):
        d.process(iq_bytes(z[i:i + 25000]))
    assert d.snr_db < 3


def test_rds_fields_only_while_fresh():
    now = 1_000_000
    rec = {"pi": "0x211E", "ps": "KGMO", "rt": "Song on 100.7", "artist": "A", "title": "T",
           "prog_type": "Classic rock", "rds_seen": now - 5}
    got = fm.rds_public(rec, now)
    assert got["rds"] and got["ps"] == "KGMO" and got["radiotext"] == "Song on 100.7"
    stale = fm.rds_public(dict(rec, rds_seen=now - 600), now)
    assert not stale["rds"] and stale["ps"] == "" and stale["title"] == ""
    assert fm.rds_public({}, now) == {"ps": "", "radiotext": "", "artist": "", "title": "",
                                      "pi": "", "prog_type": "", "rds": False}


def test_state_roundtrip_and_bad_entries(tmp_path, monkeypatch):
    path = tmp_path / "fm-multi.json"
    monkeypatch.setattr(fm, "STATE_FILE", str(path))
    st = fm.load_state()                                 # no file: seeded from defaults
    assert st["primary"] == fm.DEFAULT_PRIMARY and len(st["stations"]) == 6
    path.write_text(json.dumps({"primary": 96.5, "stations": [
        {"freq": 96.5, "name": "K-Rock"}, {"freq": "100.7"}, {"freq": 100.8}, {"freq": "junk"}]}))
    st = fm.load_state()
    assert st["primary"] == 96.5
    assert st["stations"] == [{"freq": 96.5, "name": "K-Rock"}, {"freq": 100.7, "name": ""}]
    fm.save_state(st)
    assert fm.load_state() == st


def test_writes_need_the_lan_or_the_admin_group():
    npm = "192.168.40.47"                                # NPM's own address is not trusted LAN
    assert not fm.is_forbidden_write("POST", {}, "192.168.6.50")             # LAN, direct
    assert not fm.is_forbidden_write("POST", {"X-Real-IP": "192.168.6.1"}, npm)   # LAN, hairpinned
    assert not fm.is_forbidden_write("POST", {"X-Real-IP": "100.101.5.5"}, npm)   # tailnet
    assert fm.is_forbidden_write("POST", {"X-Real-IP": "203.0.113.9"}, npm)
    assert fm.is_forbidden_write("POST", {}, "203.0.113.9")
    assert fm.is_forbidden_write("POST", {}, npm)        # no X-Real-IP: judged by the peer
    assert fm.is_forbidden_write("POST", {}, None)       # nothing to go on: fail closed
    assert fm.is_forbidden_write("POST", {"X-Real-IP": "192.168.5.20"}, npm)  # IoT VLAN
    family = {"X-Real-IP": "203.0.113.9", "X-authentik-username": "kid",
              "X-authentik-groups": "family"}
    admin = dict(family, **{"X-authentik-groups": "family|homelab-admin"})
    assert fm.is_forbidden_write("POST", family, npm)
    assert not fm.is_forbidden_write("POST", admin, npm)
    assert not fm.is_forbidden_write("GET", family, npm)  # listening is never guarded here


def test_whoami_reports_the_caller():
    who = fm.auth_context({"X-Real-IP": "203.0.113.9", "X-authentik-username": "bob",
                           "X-authentik-groups": "family|homelab-admin"}, "192.168.40.47")
    assert who == {"real_ip": "203.0.113.9", "user": "bob", "groups": ["family", "homelab-admin"],
                   "trusted": False, "admin": True}
    assert fm.auth_context({}, "192.168.6.50") == {
        "real_ip": "192.168.6.50", "user": "", "groups": [], "trusted": True, "admin": True}


def test_only_a_trusted_proxy_may_assert_identity(monkeypatch):
    forged = {"X-Real-IP": "192.168.6.1", "X-authentik-groups": "homelab-admin"}
    assert fm.is_forbidden_write("POST", forged, "192.168.5.20")     # default rejects non-proxy
    assert fm.is_forbidden_write("POST", forged, None)
    assert not fm.is_forbidden_write("POST", forged, "192.168.40.47")
    assert not fm.is_forbidden_write("POST", {}, "192.168.6.50")     # direct LAN still fine
    # Empty TRUSTED_PROXIES must fail closed (trust NO proxy headers).
    monkeypatch.setattr(fm, "TRUSTED_PROXIES", ())
    assert fm.is_forbidden_write("POST", forged, "192.168.40.47")


def test_trusted_lan_matches_the_registry():
    import ipaddress
    reg = json.load(open(os.path.join(os.path.dirname(__file__), "..", "..", "..",
                                      "registry", "auth.json")))
    want = {ipaddress.ip_network(c) for c in reg["lan_cidrs"]} | {ipaddress.ip_network("127.0.0.0/8")}
    assert set(fm.TRUSTED_NETS) == want


def http_call(method, path, headers=None, body=None):
    """Drive the real Handler over a loopback socket."""
    import http.client
    import threading
    srv = fm.ThreadingHTTPServer(("127.0.0.1", 0), fm.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        return r.status, json.loads(r.read())
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_whoami_and_the_write_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(fm, "STATE_FILE", str(tmp_path / "fm-multi.json"))
    sup = make_sup(monkeypatch, {96.5: 20.0, 100.7: 20.0})
    sup.state = {"primary": 100.7, "stations": [{"freq": 96.5, "name": ""}, {"freq": 100.7, "name": ""}]}
    monkeypatch.setattr(fm, "SUP", sup)
    off_lan = {"X-Real-IP": "203.0.113.9", "X-authentik-groups": "family",
               "Content-Type": "application/json"}
    code, who = http_call("GET", "/api/whoami", off_lan)
    assert code == 200 and who["groups"] == ["family"] and not who["admin"]
    for path, body in (("/api/primary", {"freq": 96.5}), ("/api/name", {"freq": 96.5, "name": "x"}),
                       ("/api/stations", {"freqs": [96.5]})):
        code, got = http_call("POST", path, off_lan, json.dumps(body))
        assert code == 403 and not got["ok"], path
    assert sup.state["primary"] == 100.7 and not sup.restart.is_set()
    assert not (tmp_path / "fm-multi.json").exists()
    admin = dict(off_lan, **{"X-authentik-groups": "family|homelab-admin"})
    code, got = http_call("POST", "/api/name", admin, json.dumps({"freq": 96.5, "name": "K-Rock"}))
    assert code == 200 and got["ok"] and sup.stations[fm.ssrc_for(96.5)].name == "K-Rock"
    code, got = http_call("POST", "/api/primary", {"Content-Type": "application/json"},
                          json.dumps({"freq": 96.5}))        # loopback peer, no proxy: trusted
    assert code == 200 and sup.state["primary"] == 96.5 and sup.restart.is_set()


def test_page_has_no_terraform_interpolation():
    html = open(os.path.join(os.path.dirname(__file__), "..", "fm_multi.html")).read()
    assert "${" not in html and "%{" not in html
    assert "/api/stations" in html


def test_page_plays_same_origin_behind_the_proxy(monkeypatch):
    html = open(os.path.join(os.path.dirname(__file__), "..", "fm_multi.html")).read()
    # http = LAN-direct Icecast; https = this origin first, the public Icecast host as fallback
    assert "location.protocol!=='https:'?S.lan_base:alt?S.public_base:(S.proxied_base||'')" in html
    assert "/api/whoami" in html
    assert "http://192.168." not in html                 # no mixed-content URL baked into the page
    sup = make_sup(monkeypatch, {100.7: 20.0})
    sup.centre = 98.6
    st = sup.status()
    assert st["proxied_base"] == "" and st["public_base"].startswith("https://")
    assert st["lan_base"].startswith("http://")


def test_squelch_can_never_close():
    conf = fm.radiod_conf([100.7], 98.6)
    assert "squelch-open = -999" in conf and "squelch-close = -999" in conf


def test_either_stream_id_maps_to_the_station():
    sup = fm.Supervisor.__new__(fm.Supervisor)
    sup.stations = {fm.ssrc_for(f): f for f in (96.5, 100.7)}
    assert sup.station_for(100700) == 100.7 and sup.station_for(100701) == 100.7
    assert sup.station_for(96501) == 96.5
    assert sup.station_for(100702) is None and sup.station_for(96499) is None


# ---- deaf guard (2026-11-21: radiod came up hearing nothing, /fm.mp3 was hiss) ----
def test_gate_passes_only_after_the_signal_holds():
    g = fm.SignalGate(threshold=8, hold=2, wait=15)
    assert g.update(None, 0) is None                     # no samples yet: clock not started
    assert g.update(20.0, 10) is None
    assert g.update(20.0, 11) is None
    assert g.update(20.0, 12) == "ok"


def test_gate_calls_noise_deaf_after_the_wait():
    g = fm.SignalGate(threshold=8, hold=2, wait=15)
    for t in range(0, 15):
        assert g.update(1.6, 100 + t) is None            # the figure every station showed
    assert g.update(1.6, 115) == "deaf"


def test_gate_a_blip_does_not_count_as_signal():
    g = fm.SignalGate(threshold=8, hold=2, wait=15)
    assert g.update(9.0, 0) is None
    assert g.update(2.0, 1) is None                      # dropped back: hold restarts
    assert g.update(9.0, 2) is None
    assert g.update(9.0, 3) is None
    assert g.update(9.0, 4) == "ok"


def test_gate_can_be_switched_off():
    g = fm.SignalGate(threshold=-99, hold=0, wait=15)
    assert g.update(0.5, 0) == "ok"


def test_deaf_strikes_count_inside_the_window_only(tmp_path):
    p = str(tmp_path / "deaf")
    assert fm.deaf_strike(1000, p, 900) == 1
    assert fm.deaf_strike(1100, p, 900) == 2
    assert fm.deaf_strike(1200, p, 900) == 3
    assert fm.deaf_strike(5000, p, 900) == 1             # the old ones aged out
    open(p, "w").write("not json")
    assert fm.deaf_strike(6000, p, 900) == 1


def make_sup(monkeypatch, snrs):
    monkeypatch.setattr(fm, "load_state", lambda: {"primary": 100.7, "stations": []})
    sup = fm.Supervisor()
    for f, snr in snrs.items():
        st = fm.Station(f, "", f == 100.7)
        st.demod.snr_db = snr
        sup.stations[fm.ssrc_for(f)] = st
    return sup


def test_best_station_decides(monkeypatch):
    sup = make_sup(monkeypatch, {96.5: 1.4, 99.3: None, 100.7: 17.0})
    assert sup.best_snr() == 17.0
    assert make_sup(monkeypatch, {96.5: None}).best_snr() is None
    assert "96.5: 1.4" in sup.signal_report() and "99.3: -" in sup.signal_report()


def test_on_air_deafness_needs_the_full_minute(monkeypatch):
    sup = make_sup(monkeypatch, {96.5: 1.4, 100.7: 1.9})
    assert not sup.gone_deaf(1000)
    assert not sup.gone_deaf(1000 + fm.DEAF_SEC - 1)
    assert sup.gone_deaf(1000 + fm.DEAF_SEC)
    sup.stations[fm.ssrc_for(100.7)].demod.snr_db = 20.0  # one station back = not deaf
    assert not sup.gone_deaf(2000)
    assert sup.deaf_since is None


def test_nothing_is_published_before_the_gate():
    """start() must not open a mount; only publish() spawns encoders."""
    import inspect
    assert "spawn_encoder" not in inspect.getsource(fm.Supervisor.start)
    assert "spawn_encoder" in inspect.getsource(fm.Supervisor.publish)


def test_radiod_output_is_not_discarded():
    import inspect
    assert "DEVNULL" not in inspect.getsource(fm.Supervisor.start).split("redsea")[0]


def test_deaf_exit_code_escalates(monkeypatch, tmp_path):
    monkeypatch.setattr(fm, "DEAF_FILE", str(tmp_path / "deaf"))
    monkeypatch.setattr(fm, "SUP", make_sup(monkeypatch, {100.7: 1.5}))
    codes = [fm.deaf_exit("test") for _ in range(fm.DEAF_TRIES)]
    assert codes == [1] * (fm.DEAF_TRIES - 1) + [fm.EXIT_DEAF]


# ---- dead-source guard (2026-11-25: Pi source wedged, 13,843 restarts, FM dark 32 h) ----
def dead_env(monkeypatch, tmp_path):
    monkeypatch.setattr(fm, "DEAF_FILE", str(tmp_path / "deaf"))
    monkeypatch.setattr(fm, "DEAD_FILE", str(tmp_path / "dead"))
    monkeypatch.setattr(fm, "GIVEUP_FILE", str(tmp_path / "giveup"))


def test_dead_starts_escalate_to_the_fallback(monkeypatch, tmp_path):
    dead_env(monkeypatch, tmp_path)
    codes = [fm.dead_exit("radiod exited or sent no samples") for _ in range(fm.DEAD_TRIES)]
    assert codes == [1] * (fm.DEAD_TRIES - 1) + [fm.EXIT_DEAF]
    assert "source" in open(fm.GIVEUP_FILE).read()       # fm-mode's ntfy says why


def test_a_source_restart_does_not_end_multi_mode():
    # a routine Pi source restart costs a few 8 s retries
    assert fm.DEAD_TRIES > fm.DEAF_TRIES and fm.DEAD_TRIES >= 5


def test_dead_and_deaf_starts_are_counted_apart(monkeypatch, tmp_path):
    dead_env(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "SUP", make_sup(monkeypatch, {100.7: 1.5}))
    for _ in range(fm.DEAD_TRIES - 1):
        assert fm.dead_exit("x") == 1
    assert fm.deaf_exit("test") == 1                     # first deaf start, not the tenth
    assert not os.path.exists(fm.GIVEUP_FILE)


def test_dead_guard_can_be_switched_off(monkeypatch, tmp_path):
    dead_env(monkeypatch, tmp_path)
    monkeypatch.setattr(fm, "DEAD_TRIES", 0)
    assert [fm.dead_exit("x") for _ in range(30)] == [1] * 30


def test_main_counts_every_no_sample_exit():
    import inspect
    src = inspect.getsource(fm.main)
    assert src.count("dead_exit(") == 2 and "code = 1" not in src


def test_tuner_agc_knob_drops_the_fixed_gain(monkeypatch):
    assert fm.TUNER_AGC                                  # the default: fixed gain starts deaf
    monkeypatch.setattr(fm, "TUNER_AGC", False)
    assert f"gain = {fm.GAIN}\nagc = no\n" in fm.radiod_conf([100.7], 100.6)
    monkeypatch.setattr(fm, "TUNER_AGC", True)
    hw = fm.radiod_conf([100.7], 100.6).split("[audio]")[0]
    assert "agc = yes" in hw and "gain =" not in hw      # a gain line would switch AGC off


# ---- silent audio (2026-11-21: radiod sent all-zero audio for 96.3/96.5 from start-up) ----
def test_only_exact_zeros_count_as_silence(monkeypatch):
    sup = make_sup(monkeypatch, {100.7: 20.0})
    st = sup.stations[fm.ssrc_for(100.7)]
    sup.note_audio(st, bytes(320), 100)
    assert st.silent_since == 100
    sup.note_audio(st, bytes(320), 105)
    assert st.silent_since == 100                        # keeps the first moment
    sup.note_audio(st, bytes(318) + b"\x01\x00", 106)    # one LSB of hiss is not silence
    assert st.silent_since is None


def test_silent_primary_trips_after_the_window_but_a_side_station_does_not(monkeypatch):
    sup = make_sup(monkeypatch, {96.5: 30.0, 100.7: 20.0})
    side, primary = sup.stations[fm.ssrc_for(96.5)], sup.stations[fm.ssrc_for(100.7)]
    sup.note_audio(side, bytes(320), 100)
    assert sup.silent_primary(100 + fm.SILENT_SEC + 1) is None
    assert side.silent_logged and side.public(100 + fm.SILENT_SEC + 1)["silent"]
    sup.note_audio(primary, bytes(320), 200)
    assert sup.silent_primary(200 + fm.SILENT_SEC - 1) is None
    assert sup.silent_primary(200 + fm.SILENT_SEC) is primary
    sup.note_audio(primary, b"\x05\x00" * 160, 300)
    assert sup.silent_primary(400) is None and not primary.public(400)["silent"]


# ---- mono stations (2026-11-21: weak 95.7 came out of radiod in mono, played double speed) ----
def test_rtp_fields():
    pkt = struct.pack("!BBHII", 0x80, 80, 7, 4800, 95700) + b"abcd"
    assert fm.rtp_fields(pkt) == (95700, 80, 7, 4800, b"abcd")
    assert fm.rtp_fields(b"short") is None


def test_mono_packets_are_doubled_and_stereo_passes_through():
    sn = fm.ChannelSniffer()
    mono = np.arange(320, dtype="<i2").tobytes()         # 320 frames, 2 bytes each
    stereo = np.arange(640, dtype="<i2").tobytes()       # 320 frames, 4 bytes each
    assert sn.to_stereo(80, 1, 0, mono) is None          # type 80 not known yet
    out = sn.to_stereo(80, 2, 320, mono)
    assert np.array_equal(np.frombuffer(out, "<i2").reshape(-1, 2)[:, 0], np.arange(320))
    assert np.array_equal(np.frombuffer(out, "<i2").reshape(-1, 2)[:, 1], np.arange(320))
    # the pilot appears: radiod switches payload type mid-stream
    assert sn.to_stereo(78, 3, 640, stereo) is None
    assert sn.to_stereo(78, 4, 960, stereo) == stereo
    assert len(sn.to_stereo(80, 5, 1280, mono)) == 1280  # and back: already known, no gap


def test_sniffer_ignores_a_lost_packet_and_sequence_wrap():
    sn = fm.ChannelSniffer()
    mono = bytes(640)
    assert sn.to_stereo(80, 10, 0, mono) is None
    assert sn.to_stereo(80, 12, 640, mono) is None       # seq gap: timestamp delta not trusted
    assert sn.to_stereo(80, 13, 960, mono) is not None
    sn = fm.ChannelSniffer()
    assert sn.to_stereo(78, 0xFFFF, 0xFFFFFF00, bytes(1280)) is None
    assert sn.to_stereo(78, 0, 0x40, bytes(1280)) == bytes(1280)   # both counters wrapped


# ---- now-playing titles on the side mounts ----
def test_title_line_prefers_the_song_then_the_station():
    base = {"freq": 96.5, "name": "", "call": "", "ps": "", "artist": "", "title": ""}
    assert fm.title_line(dict(base, artist="Rush", title="Limelight", name="K-Rock")) == "Rush - Limelight"
    assert fm.title_line(dict(base, title="Limelight")) == "Limelight"
    assert fm.title_line(dict(base, name="K-Rock", call="KGMO", ps="KGMO-FM")) == "K-Rock"
    assert fm.title_line(dict(base, call="KGMO", ps="KGMO-FM")) == "KGMO 96.5"
    assert fm.title_line(dict(base, ps="  K 96.5 ")) == "K 96.5"
    assert fm.title_line(base) == "FM 96.5"
    assert fm.title_line(dict(base, artist="A\x00\nB", title="x" * 300)).startswith("A B - xxx")
    assert len(fm.clean_title("x" * 300)) == 120


class FakeEncoder:
    def __init__(self, pid):
        self.pid = pid


def title_station(monkeypatch, tmp_path, freq, primary=False, pid=100):
    monkeypatch.setattr(fm, "NOW_PLAYING_DIR", str(tmp_path))
    st = fm.Station(freq, "", primary)
    st.encoder = FakeEncoder(pid)
    return st


def set_rds(st, now, **rec):
    with open(st.np_path, "w") as f:
        json.dump(dict(rec, rds_seen=now), f)


def test_titles_go_to_side_mounts_only_and_only_on_change(monkeypatch, tmp_path):
    side = title_station(monkeypatch, tmp_path, 96.5)
    primary = title_station(monkeypatch, tmp_path, 100.7, primary=True)
    calls, said = [], []
    tp = fm.TitlePusher(push=lambda m, s: (calls.append((m, s)), (True, None))[1], say=said.append)
    set_rds(side, 1000, artist="Rush", title="Limelight")
    set_rds(primary, 1000, artist="Aerosmith", title="Dream On")
    tp.tick([side, primary], 1000)
    assert calls == [("fm-96_5.mp3", "Rush - Limelight")]     # /fm.mp3 is icy-pusher's
    tp.tick([side, primary], 1005)
    tp.tick([side, primary], 1010)
    assert len(calls) == 1                                     # unchanged: nothing sent
    set_rds(side, 1015, artist="Rush", title="Tom Sawyer")
    tp.tick([side, primary], 1015)
    assert calls[-1] == ("fm-96_5.mp3", "Rush - Tom Sawyer") and len(calls) == 2
    tp.tick([side, primary], 1015 + 600)                       # RDS went stale: back to the station
    assert calls[-1] == ("fm-96_5.mp3", "FM 96.5") and len(calls) == 3


def test_title_is_sent_again_when_the_mount_reconnects(monkeypatch, tmp_path):
    side = title_station(monkeypatch, tmp_path, 96.5, pid=100)
    calls = []
    tp = fm.TitlePusher(push=lambda m, s: (calls.append(s), (True, None))[1], say=lambda m: None)
    tp.tick([side], 1000)
    tp.tick([side], 1005)
    assert calls == ["FM 96.5"]
    side.encoder = FakeEncoder(101)                            # the encoder was restarted
    tp.tick([side], 1010)
    assert calls == ["FM 96.5", "FM 96.5"]


def test_a_failed_title_push_is_retried_and_logged_once(monkeypatch, tmp_path):
    side = title_station(monkeypatch, tmp_path, 96.5)
    results = [(False, None), (False, "HTTP 401"), (False, "HTTP 401"), (True, None)]
    said = []
    tp = fm.TitlePusher(push=lambda m, s: results.pop(0), say=said.append)
    tp.tick([side], 1000)                                      # mount not connected yet: quiet
    assert said == []
    tp.tick([side], 1005)
    tp.tick([side], 1010)
    assert len(said) == 1 and "HTTP 401" in said[0]
    tp.tick([side], 1015)
    assert results == [] and "FM 96.5" in said[-1] and tp.failing == set()


def test_titles_follow_the_station_set(monkeypatch, tmp_path):
    a = title_station(monkeypatch, tmp_path, 96.5)
    b = title_station(monkeypatch, tmp_path, 99.3)
    waiting = title_station(monkeypatch, tmp_path, 100.9)
    waiting.encoder = None                                     # not published yet
    calls = []
    tp = fm.TitlePusher(push=lambda m, s: (calls.append(m), (True, None))[1], say=lambda m: None)
    tp.tick([a, b, waiting], 1000)
    assert sorted(calls) == ["fm-96_5.mp3", "fm-99_3.mp3"] and set(tp.sent) == set(calls)
    tp.tick([a], 1005)                                         # 99.3 left the set
    assert set(tp.sent) == {"fm-96_5.mp3"}
    promoted = title_station(monkeypatch, tmp_path, 96.5, primary=True)
    tp.tick([promoted], 1010)                                  # 96.5 became the primary
    assert tp.sent == {} and len(calls) == 2


class FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_push_title_request_and_secret_hygiene(monkeypatch):
    import base64
    import urllib.error
    import urllib.parse
    monkeypatch.setattr(fm, "ICECAST_PASS", "s3cret-hunter2")
    monkeypatch.setattr(fm, "ICECAST_HOST", "icecast.test")
    seen = []

    def ok(req, timeout=None):
        seen.append(req)
        return FakeResponse()

    assert fm.push_title("fm-96_5.mp3", "Beyonc\u00e9 - Halo & more", opener=ok) == (True, None)
    req = seen[0]
    url = urllib.parse.urlsplit(req.full_url)
    assert url.netloc == "icecast.test:8000" and url.path == "/admin/metadata"
    assert urllib.parse.parse_qs(url.query) == {
        "mode": ["updinfo"], "mount": ["/fm-96_5.mp3"], "song": ["Beyonc\u00e9 - Halo & more"],
        "charset": ["UTF-8"]}
    assert "s3cret" not in req.full_url                        # header only, never the URL
    assert base64.b64decode(req.get_header("Authorization").split()[1]) == b"source:s3cret-hunter2"

    def http_error(code):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, code, "nope", {}, None)
        return opener

    def refused(req, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))

    assert fm.push_title("fm-96_5.mp3", "x", opener=http_error(400)) == (False, None)
    outcomes = [fm.push_title("fm-96_5.mp3", "x", opener=http_error(401)),
                fm.push_title("fm-96_5.mp3", "x", opener=refused)]
    assert outcomes == [(False, "HTTP 401"), (False, "URLError")]
    said = []
    tp = fm.TitlePusher(push=lambda m, s: fm.push_title(m, s, opener=http_error(401)), say=said.append)
    st = fm.Station(96.5, "", False)
    st.encoder = FakeEncoder(1)
    tp.tick([st], 1000)
    assert said and not any("s3cret" in line or "Basic" in line for line in said)


def test_titles_start_only_with_the_mounts():
    import inspect
    assert "title_loop" not in inspect.getsource(fm.Supervisor.start)
    assert "title_loop" in inspect.getsource(fm.Supervisor.publish)


# ---- the mode that is off must not read as a failed unit ----
def provisioner():
    return open(os.path.join(os.path.dirname(__file__), "..", "provision-radio.sh.tpl")).read()


def test_stopping_the_single_station_unit_is_not_a_failure():
    unit = provisioner().split("cat > /etc/systemd/system/sdr-fm@.service <<'EOF'")[1].split("\nEOF\n")[0]
    assert "\nSuccessExitStatus=255\n" in unit             # ffmpeg's exit code when signalled
    assert "\nRestart=always\n" in unit                    # an unprompted exit still restarts
    assert "\nRestartPreventExitStatus=78\n" in unit       # unsupported MODE still ends failed
    assert "\nKillSignal=SIGINT\n" in unit


def test_fm_mode_clears_the_idle_units_failed_state():
    mode = provisioner().split("put_managed /usr/local/sbin/fm-mode <<'EOF'")[1].split("\nEOF\n")[0]
    multi = mode.split("  multi)")[1].split(";;")[0]
    assert multi.index("restart fm-multi") < multi.index("reset-failed sdr-fm@active")
    single = mode.split("  single)")[1].split(";;")[0]
    assert "reset-failed fm-multi" in single
    fallback = mode.split("  fallback)")[1].split(";;")[0]
    assert "reset-failed" not in fallback                    # fm-multi giving up stays visible


def test_both_npm_nodes_are_trusted_proxies_by_default():
    # NPMplus is an HA pair: backends see .40.47/.40.48 as the peer, never the .49 VIP.
    hdr = {"X-Real-IP": "192.168.6.1"}
    for node in ("192.168.40.47", "192.168.40.48"):
        assert fm.auth_context(hdr, node)["trusted"], node
