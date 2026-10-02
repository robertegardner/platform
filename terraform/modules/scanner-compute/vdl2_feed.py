#!/usr/bin/env python3
"""vdl2_feed.py — remote Airspy R2 (2.5 Msps) -> 2.1 Msps CS16 for dumpvdl2.

dumpvdl2 requires its sampling rate to be an integer multiple of 105 kHz
(SPS x VDL2 symbol rate; --oversample 20 = 2.1 Msps), but the Airspy R2 only
does 2.5/10 Msps — no legal overlap. This feeder reads the remote R2 over
SoapyRemote (CS16, forced remote:prot=tcp — the platform's wbfm_stream
lesson) and polyphase-resamples x21/25 to 2.1 Msps, emitting interleaved
S16LE I/Q on stdout for `dumpvdl2 --iq-file - --oversample 20`.

Streaming-correct resampling: input is processed in multiples of M=25 samples
with H=2500 samples of carried history, so every upfirdn window's output
phase is identical and chunk boundaries are seamless (H*L/M and PROC*L/M are
exact integers; the FIR reaches back only (ntaps-1)/L ~ 16 samples << H).

Env: SOAPY_ARGS (from source-airspy-r2.env), VDL2_CENTER (Hz),
VDL2_GAINS (LNA:x,MIX:y,VGA:z — the iq_bridge pattern).
Retries SoapyRemote's instant zero-reads (thousands before the first
datagram lands — the acarsdec lesson); real stream errors exit non-zero and
systemd restarts the unit.
"""
import os
import signal
import sys

import numpy as np
import SoapySDR
from scipy.signal import firwin, upfirdn
from SoapySDR import SOAPY_SDR_CS16, SOAPY_SDR_RX

# SOAPY_SDR_STREAM_ERROR: the remote stream is dead (Pi source reset). Calling
# readStream again after this can spin forever INSIDE SoapyRemote's C++ client
# (2026-10-02 repro) - exit now and let systemd / r2-watch start fresh.
STREAM_ERROR = -2

L, M = 21, 25                       # 2.5M * 21/25 = 2.1M
IN_RATE = 2_500_000
H = 2_500                           # carried history (multiple of M)
PROC = 250_000                      # per-window input samples (multiple of M)
SKIP = H * L // M                   # window outputs that belong to history
NTAPS = 337                         # ~16 input-samples reach-back; 90 dB kaiser


def read_env(path):
    env = {}
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return env


def main():
    src = read_env("/etc/scanner-compute/source-airspy-r2.env")
    soapy_args = os.environ.get("SOAPY_ARGS", src.get(
        "SOAPY_ARGS",
        "driver=remote,remote=tcp://radio.srvr:55003,remote:driver=airspy"))
    center = float(os.environ.get("VDL2_CENTER", "136812500"))
    gains = os.environ.get("VDL2_GAINS", "LNA:14,MIX:13,VGA:13")

    dev = SoapySDR.Device(soapy_args)
    dev.setSampleRate(SOAPY_SDR_RX, 0, IN_RATE)
    for pair in gains.split(","):
        if ":" in pair:
            name, val = pair.split(":")
            try:
                dev.setGain(SOAPY_SDR_RX, 0, name.strip(), float(val))
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(f"vdl2_feed: setGain {name}={val} failed: {e}\n")
    dev.setFrequency(SOAPY_SDR_RX, 0, center)
    sys.stderr.write(f"vdl2_feed: {soapy_args} center={center:.0f} "
                     f"{IN_RATE}->{IN_RATE * L // M} gains={gains}\n")
    sys.stderr.flush()

    # Anti-alias/anti-image lowpass at the upsampled rate (L*IN): pass the
    # output Nyquist (1.05 MHz of 26.25 MHz Nyquist = 1/M), kaiser ~90 dB.
    taps = (firwin(NTAPS, 1.0 / M, window=("kaiser", 8.6)) * L).astype(np.float32)

    st = dev.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CS16, [0], {"remote:prot": "tcp"})
    dev.activateStream(st)

    chunk = 1 << 16
    raw = np.empty(2 * chunk, np.int16)
    pending = np.empty(0, np.complex64)
    hist = np.zeros(H, np.complex64)
    out = sys.stdout.buffer

    running = [True]

    def stop(*_):
        running[0] = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    while running[0]:
        sr = dev.readStream(st, [raw], chunk, timeoutUs=1_000_000)
        if sr.ret == STREAM_ERROR:
            sys.stderr.write("vdl2_feed: readStream STREAM_ERROR - remote stream dead, exiting\n")
            sys.exit(1)
        if sr.ret <= 0:
            continue                # instant 0-reads before first datagram etc.
        n = sr.ret
        iq = raw[:2 * n:2].astype(np.float32) + 1j * raw[1:2 * n:2].astype(np.float32)
        pending = np.concatenate([pending, iq.astype(np.complex64)])
        while len(pending) >= PROC:
            x, pending = pending[:PROC], pending[PROC:]
            y = upfirdn(taps, np.concatenate([hist, x]), L, M)
            y = y[SKIP: SKIP + PROC * L // M]
            hist = x[-H:]
            s16 = np.empty(2 * len(y), np.int16)
            s16[0::2] = np.clip(y.real, -32767, 32767).astype(np.int16)
            s16[1::2] = np.clip(y.imag, -32767, 32767).astype(np.int16)
            try:
                out.write(s16.tobytes())
            except BrokenPipeError:
                running[0] = False
                break

    dev.deactivateStream(st)
    dev.closeStream(st)


if __name__ == "__main__":
    main()
