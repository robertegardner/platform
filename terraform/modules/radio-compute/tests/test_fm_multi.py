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


def test_writes_are_lan_only():
    assert fm.lan_peer({}, "192.168.6.50")
    assert fm.lan_peer({"X-Real-IP": "192.168.6.1"}, "192.168.40.49")
    assert not fm.lan_peer({"X-Real-IP": "203.0.113.9"}, "192.168.40.49")
    assert not fm.lan_peer({}, "203.0.113.9")


def test_page_has_no_terraform_interpolation():
    html = open(os.path.join(os.path.dirname(__file__), "..", "fm_multi.html")).read()
    assert "${" not in html and "%{" not in html
    assert "/api/stations" in html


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
