#!/usr/bin/env python3
"""monitor_stream.py — on-demand FM/AM monitor on the remote Airspy R2 (discone).

Generalizes atc_stream.py to the V1 "monitor" tuner: tune any VHF/UHF channel in
NFM or AM (NOAA WX / Marine / EMS = NFM, aviation = AM), preempting P25. Reads the
R2 via SoapySDR (remote:prot=tcp STREAM arg, the wbfm_stream pattern — rx_fm
mangles SoapyRemote partial reads), demods, emits s16le mono @ 12.5 kHz on stdout
for ffmpeg -> rack Icecast. Phase-continuous across reads; carrier squelch with
hysteresis + hang (open at MON_SQUELCH, close at /1.5 after a 250 ms hang, ~8 ms
gate ramp — a hard per-block zero chopped word endings and fluttered on fades).
Per-sample IIR loops run post-decimation (12.5k) to stay cheap. numpy-only.

Env: MON_FREQ (Hz), MON_MODE (am|nfm), MON_GAINS, MON_SQUELCH (carrier-level gate;
0 disables).
"""
import os
import signal
import sys

import numpy as np
import SoapySDR
from SoapySDR import SOAPY_SDR_CS16, SOAPY_SDR_RX

HW_RATE = 2_500_000
D1, D2, D3 = 5, 5, 8                 # 2.5M -> 500k -> 100k -> 12.5k
R1 = HW_RATE // D1
RC = R1 // D2                        # 100k channel/demod rate
AUDIO_RATE = RC // D3                # 12.5k
STAGE1_CUT = 40_000.0
AUDIO_CUT = 3_400.0
OFFSET = 100_000.0                   # tune this far below the channel (off DC)
DEEMPH_US = 75.0
SQ_HYST = 1.5                        # close threshold = MON_SQUELCH / SQ_HYST
SQ_HANG_SEC = 0.25                   # stay open this long after the carrier drops
GATE_TAU_SEC = 0.008                 # gate open/close ramp (vs a hard zero)


def lowpass(taps, cutoff, fs, dtype):
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff / fs * n) * np.hamming(taps)
    return (h / h.sum()).astype(dtype)


class DecimFIR:
    """Streaming polyphase FIR decimator. Computes ONLY the kept outputs
    (sliding_window_view + matmul) and carries the decimation phase across
    blocks — the old np.convolve path computed all D-1 discarded outputs per
    stage and, with the per-sample np.exp NCO, saturated a core at 2.5 Msps
    (SoapyRemote overflows -> audible glitches)."""

    def __init__(self, taps, decim, dtype):
        self.hrev = np.ascontiguousarray(taps[::-1])
        self.decim = decim
        self.hist = np.zeros(len(taps) - 1, dtype=dtype)
        self.phase = 0

    def __call__(self, x):
        if len(x) == 0:
            return x
        buf = np.concatenate([self.hist, x])
        wins = np.lib.stride_tricks.sliding_window_view(buf, len(self.hrev))
        y = wins[self.phase::self.decim] @ self.hrev
        self.hist = buf[len(x):]
        self.phase = (self.phase - len(x)) % self.decim
        return y


def main():
    soapy_args = os.environ.get(
        "SOAPY_ARGS", "driver=remote,remote=tcp://radio.srvr:55003,remote:driver=airspy")
    freq = float(os.environ.get("MON_FREQ", "120550000"))
    mode = os.environ.get("MON_MODE", "am").lower()
    gains = os.environ.get("MON_GAINS", "LNA:14,MIX:13,VGA:14")
    squelch = float(os.environ.get("MON_SQUELCH", "0.005"))
    chan_cut = 8000.0 if mode == "nfm" else 5500.0

    dev = SoapySDR.Device(soapy_args)
    dev.setSampleRate(SOAPY_SDR_RX, 0, HW_RATE)
    for pair in gains.split(","):
        if ":" in pair:
            name, val = pair.split(":")
            try:
                dev.setGain(SOAPY_SDR_RX, 0, name.strip(), float(val))
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(f"monitor: setGain {name} failed: {e}\n")
    dev.setFrequency(SOAPY_SDR_RX, 0, freq - OFFSET)
    sys.stderr.write(f"monitor: {mode.upper()} {freq:.0f} sq={squelch} "
                     f"rate={dev.getSampleRate(SOAPY_SDR_RX,0):.0f} -> audio {AUDIO_RATE}\n")
    sys.stderr.flush()

    s1 = DecimFIR(lowpass(63, STAGE1_CUT, HW_RATE, np.complex64), D1, np.complex64)
    s2 = DecimFIR(lowpass(127, chan_cut, R1, np.complex64), D2, np.complex64)
    s3 = DecimFIR(lowpass(127, AUDIO_CUT, RC, np.float32), D3, np.float32)
    deemph_a = np.float32(np.exp(-1.0 / (AUDIO_RATE * DEEMPH_US * 1e-6)))

    st = dev.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CS16, [0], {"remote:prot": "tcp"})
    dev.activateStream(st)
    chunk = 1 << 16
    raw = np.empty(2 * chunk, np.int16)
    nco_phase = 0.0
    nco_step = -2 * np.pi * OFFSET / HW_RATE
    # one precomputed rotation table + a scalar phase per block, NOT a
    # per-sample np.exp at 2.5 Msps (that alone ate most of a core)
    nco_rot = np.exp(1j * nco_step * np.arange(chunk)).astype(np.complex64)
    prev = np.complex64(1)       # NFM discriminator continuity
    dc = np.float32(0)           # AM carrier DC estimate
    agc = np.float32(0.02)       # AM AGC
    deemph_z = np.float32(0)     # NFM de-emphasis
    out = sys.stdout.buffer

    sq_close = squelch / SQ_HYST
    gate_open = squelch <= 0.0   # squelch 0 = gate pinned open
    gate_g = np.float32(1.0 if gate_open else 0.0)
    gate_a = np.float32(np.exp(-1.0 / (AUDIO_RATE * GATE_TAU_SEC)))
    gate_ramp = gate_a ** np.arange(1, 4096, dtype=np.float32)
    hang_left = 0.0

    running = [True]
    def stop(*_):
        running[0] = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    # SoapyRemote hands back ONE ~1006-element datagram per readStream call, so
    # process per-read and the Python/numpy per-call overhead runs ~2500x/s and
    # saturates the core. Accumulate to >=PROC_MIN (13 ms) before running DSP.
    PROC_MIN = 32_768
    fill = 0
    while running[0]:
        sr = dev.readStream(st, [raw[2 * fill:]], chunk - fill, timeoutUs=1_000_000)
        if sr.ret > 0:
            fill += sr.ret
            if fill < PROC_MIN:
                continue
        if fill == 0:
            continue
        n = fill
        fill = 0
        iq = (raw[:2 * n:2].astype(np.float32) + 1j * raw[1:2 * n:2].astype(np.float32)) / 32768.0
        iq = iq.astype(np.complex64)
        iq *= np.complex64(np.exp(1j * nco_phase)) * nco_rot[:n]
        nco_phase = (nco_phase + nco_step * n) % (2 * np.pi)
        ch = s2(s1(iq))                       # 2.5M -> 100k channel
        if len(ch) == 0:
            continue
        carrier = float(np.abs(ch).mean())
        if squelch > 0.0:
            if carrier >= squelch:
                if not gate_open:
                    sys.stderr.write(f"monitor: squelch OPEN carrier={carrier:.4f}\n")
                gate_open = True
                hang_left = SQ_HANG_SEC
            elif gate_open:
                if carrier >= sq_close:
                    hang_left = SQ_HANG_SEC
                else:
                    hang_left -= len(ch) / RC
                    if hang_left <= 0.0:
                        gate_open = False
                        sys.stderr.write(f"monitor: squelch close carrier={carrier:.4f}\n")
        if mode == "nfm":
            d = np.empty(len(ch), np.complex64)
            d[0] = ch[0] * np.conj(prev)
            d[1:] = ch[1:] * np.conj(ch[:-1])
            prev = ch[-1]
            audio = s3(np.angle(d).astype(np.float32))   # 100k -> 12.5k
            z = deemph_z
            for i in range(len(audio)):                   # de-emphasis @ 12.5k
                z = audio[i] * (1 - deemph_a) + z * deemph_a
                audio[i] = z
            deemph_z = z
            voice = audio * 4.0
        else:  # am
            env = s3(np.abs(ch).astype(np.float32))       # 100k env -> 12.5k (carrier+voice)
            # AGC: fast attack, slow decay, FROZEN below the close threshold —
            # tracking the between-calls noise floor made each call's first
            # syllable blast until the loop re-settled.
            if squelch <= 0.0 or carrier >= sq_close:
                c = np.float32(max(carrier, 1e-4))
                agc = np.float32(0.5 * agc + 0.5 * c) if c > agc \
                    else np.float32(0.98 * agc + 0.02 * c)
            d = dc
            voice = np.empty(len(env), np.float32)
            for i in range(len(env)):                     # DC-block @ 12.5k
                d = 0.999 * d + 0.001 * env[i]
                voice[i] = env[i] - d
            dc = d
            voice = voice / agc
        if squelch > 0.0 and len(voice):
            # smoothed gate envelope toward 0/1 (closed-form one-pole ramp)
            target = np.float32(1.0 if gate_open else 0.0)
            genv = target + (gate_g - target) * gate_ramp[:len(voice)]
            gate_g = genv[-1]
            voice = voice * genv
        s16 = np.clip(voice * 9000.0, -32767, 32767).astype('<i2')
        out.write(s16.tobytes())

    dev.deactivateStream(st)
    dev.closeStream(st)


if __name__ == "__main__":
    main()
