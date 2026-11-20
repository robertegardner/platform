"""noaa_stream.py DSP: the decimating filter must give the SAME audio as the
original convolve-everything-then-discard implementation, whatever size blocks
the network hands us (2026-11-20 CPU fix)."""
import importlib
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

OFFSET = 50_000.0
RATES = [("384000", "8"), ("960000", "20")]   # Airspy HF+ default, RTL (NWR001)


def load(rate, decim):
    os.environ["WX_HW_RATE"], os.environ["WX_DECIM1"] = rate, decim
    try:
        import noaa_stream
        return importlib.reload(noaa_stream)
    finally:
        del os.environ["WX_HW_RATE"], os.environ["WX_DECIM1"]


def fm_signal(ns, seconds=0.5, tone=1000.0, dev=3000.0, seed=1):
    """NBFM carrier `OFFSET` above the tuner, 1 kHz tone, plus a little noise."""
    n = int(ns.HW_RATE * seconds)
    t = np.arange(n) / ns.HW_RATE
    phase = 2 * np.pi * OFFSET * t + (dev / tone) * np.sin(2 * np.pi * tone * t)
    rng = np.random.default_rng(seed)
    noise = (rng.standard_normal(n) + 1j * rng.standard_normal(n)) * 0.01
    return (0.3 * np.exp(1j * phase) + noise).astype(np.complex64)


def reference(ns, iq):
    """The pre-fix algorithm, run over the whole signal in one piece."""
    n = len(iq)
    ph = (-2 * np.pi * OFFSET / ns.HW_RATE) * np.arange(1, n + 1)
    x = iq * np.exp(1j * ph).astype(np.complex64)
    h1 = ns.lowpass(ns.CHAN_TAPS, ns.CHAN_CUTOFF, ns.HW_RATE, np.complex64)
    ch = np.convolve(np.concatenate([np.zeros(len(h1) - 1, np.complex64), x]),
                     h1, mode="valid")[:: ns.DECIM1]
    d = np.empty(len(ch), np.complex64)
    d[0] = ch[0]
    d[1:] = ch[1:] * np.conj(ch[:-1])
    disc = np.angle(d).astype(np.float32)
    h2 = ns.lowpass(127, ns.AUDIO_CUTOFF, ns.IF_RATE, np.float32)
    audio = np.convolve(np.concatenate([np.zeros(len(h2) - 1, np.float32), disc]),
                        h2, mode="valid")[:: ns.DECIM2]
    a = np.float32(np.exp(-1.0 / (ns.AUDIO_RATE * ns.DEEMPH_US * 1e-6)))
    z = np.float32(0)
    out = np.empty(len(audio), np.float32)
    for i in range(len(audio)):
        z = audio[i] * (1 - a) + z * a
        out[i] = z
    return np.clip(out * 12000.0, -32767, 32767).astype("<i2")


def run_blocks(ns, iq, sizes):
    demod = ns.NbfmDemod(OFFSET)
    out, pos, i = [], 0, 0
    while pos < len(iq):
        n = sizes[i % len(sizes)]
        out.append(demod.process(iq[pos:pos + n]))
        pos += n
        i += 1
    return np.concatenate(out)


@pytest.mark.parametrize("rate,decim", RATES)
@pytest.mark.parametrize("sizes", [
    [1006],                    # one SoapyRemote datagram per call
    [19200],                   # the gathered ~20 ms block
    [7, 1006, 4096, 333, 20],  # ragged: exercises the decimation-phase carry
], ids=["datagram", "block", "ragged"])
def test_matches_original_algorithm(rate, decim, sizes):
    ns = load(rate, decim)
    iq = fm_signal(ns)
    want = reference(ns, iq)
    got = run_blocks(ns, iq, sizes)
    assert len(got) == len(want)
    # float32 summation order differs slightly: allow a couple of LSBs of s16
    assert np.abs(got.astype(np.int32) - want.astype(np.int32)).max() <= 2


@pytest.mark.parametrize("rate,decim", RATES)
def test_recovers_the_modulating_tone(rate, decim):
    ns = load(rate, decim)
    audio = run_blocks(ns, fm_signal(ns, seconds=1.0), [19200]).astype(np.float64)
    audio = audio[ns.AUDIO_RATE // 4:]                     # skip filter settling
    spec = np.abs(np.fft.rfft(audio * np.hanning(len(audio))))
    freqs = np.fft.rfftfreq(len(audio), 1 / ns.AUDIO_RATE)
    assert abs(freqs[spec[5:].argmax() + 5] - 1000.0) < 5
    assert np.sqrt((audio ** 2).mean()) > 1000             # real audio, not silence


def test_decimation_keeps_one_output_per_decim_inputs():
    ns = load("960000", "20")
    fir = ns.DecimFIR(ns.lowpass(497, 8000.0, 960000, np.complex64), 20, np.complex64)
    total = sum(len(fir(np.ones(n, np.complex64))) for n in (1006, 1006, 1006, 982))
    assert total == 4000 // 20


def test_cs16_conversion_is_exact():
    ns = load("960000", "20")
    rng = np.random.default_rng(3)
    raw = rng.integers(-32768, 32768, 2 * 5000 + 64, dtype=np.int16)
    raw[:4] = (-32768, 32767, 0, -1)
    n = 5000
    old = ((raw[:2 * n:2].astype(np.float32) + 1j * raw[1:2 * n:2].astype(np.float32))
           / 32768.0).astype(np.complex64)
    got = ns.cs16_to_iq(raw, n)
    assert got.dtype == np.complex64 and np.array_equal(got, old)
    assert raw[0] == -32768                      # the read buffer is not modified


@pytest.mark.parametrize("us", [50.0, 75.0])
def test_deemph_fir_matches_the_one_pole_loop(us):
    ns = load("960000", "20")
    a = np.exp(-1.0 / (ns.AUDIO_RATE * us * 1e-6))
    h = ns.deemph_taps(a)
    x = np.random.default_rng(4).standard_normal(4000).astype(np.float32)
    want, z = np.empty(len(x)), 0.0
    for i, v in enumerate(x):
        z = float(v) * (1 - a) + z * a
        want[i] = z
    got = np.convolve(np.concatenate([np.zeros(len(h) - 1, np.float32), x]),
                      h[::-1], mode="valid")
    assert len(h) < 64
    assert np.abs(got - want).max() < 1e-6


def test_filter_shift_equals_a_full_rate_oscillator():
    ns = load("960000", "20")
    taps = ns.lowpass(497, 8000.0, 960000, np.complex64)
    step = -2 * np.pi * OFFSET / 960000
    rng = np.random.default_rng(5)
    x = (rng.standard_normal(30000) + 1j * rng.standard_normal(30000)).astype(np.complex64)
    plain = ns.DecimFIR(taps, 20, np.complex64)
    want = plain(x * np.exp(1j * step * np.arange(1, len(x) + 1)).astype(np.complex64))
    shifted = ns.DecimFIR(taps, 20, np.complex64, shift=step)
    got = np.concatenate([shifted(x[i:i + 1777]) for i in range(0, len(x), 1777)])
    assert len(got) == len(want)
    assert np.abs(got - want).max() < 1e-4
