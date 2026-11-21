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


def test_radiod_conf_has_audio_and_iq_per_station():
    conf = fm.radiod_conf([96.5, 100.7], 98.6)
    assert 'freq = "96m500 100m700"' in conf
    assert conf.count('freq = "96m500 100m700"') == (2 if fm.RDS != "off" else 1)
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
