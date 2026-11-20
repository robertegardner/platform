#!/usr/bin/env python3
"""noaa_stream.py — NOAA Weather Radio (NBFM) on a remote SoapySDR source.

Reads IQ via SoapySDR directly, forcing remote:prot=tcp as a STREAM arg (the
wbfm_stream.py pattern — rx_fm mangles SoapyRemote's MTU-sized partial reads).
Demods narrowband FM and emits s16le mono @ 16 kHz on stdout, for
ffmpeg -> rack Icecast /wx.mp3.

The tuner sits OFFSET below the channel so the wanted carrier sits off the
zero-IF DC spike; a phase-continuous digital NCO recenters it. Two-stage
decimate (channel-select -> discriminate -> audio band-limit), with overlap-save
FIR history + carried discriminator/NCO phase across reads for clean audio.
numpy-only (matches wbfm_stream.py / am_stream.py).

CPU (2026-11-20): this used to hold ~95% of a core for one voice channel. The
channel filter ran `np.convolve` over every input sample and THEN kept 1 in
DECIM1 (1 in 20 on the RTL) — 95% of the work was thrown away. DecimFIR now
computes only the outputs it keeps (same numbers, the wbfm_stream.py pattern)
and the read loop gathers SoapyRemote's ~1006-sample datagrams into ~20 ms
blocks before running DSP (the monitor_stream.py pattern), so numpy is called
~50x/s instead of ~950x/s.

The hardware rate is env-tunable because valid rates are device-specific:
the Airspy HF+ does 384k natively (the default), but the RTL2832 has NO legal
rates in 300k-900k — the indoor NWR dongle runs WX_HW_RATE=960000 with
WX_DECIM1=20 (both must divide to the fixed 48k IF).
"""
import os
import signal
import sys
import time

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

# SOAPY_SDR_STREAM_ERROR: the remote stream is dead (Pi source reset). Calling
# readStream again after this can spin forever INSIDE SoapyRemote's C++ client
# (2026-10-02 repro) - exit now and let systemd / r2-watch start fresh.
STREAM_ERROR = -2

HW_RATE = int(os.environ.get("WX_HW_RATE", "384000"))
DECIM1 = int(os.environ.get("WX_DECIM1", "8"))   # -> 48k (channel + discriminator rate)
IF_RATE = HW_RATE // DECIM1      # must land on 48000
DECIM2 = 3                       # 48k -> 16k audio
AUDIO_RATE = IF_RATE // DECIM2   # 16000
if HW_RATE != DECIM1 * 48000:
    sys.stderr.write(
        f"noaa_stream: FATAL WX_HW_RATE={HW_RATE} / WX_DECIM1={DECIM1} "
        f"must give a 48000 IF (got {HW_RATE/DECIM1:.1f})\n")
    sys.exit(1)
# Channel FIR taps scale with the hardware rate so the transition band (in Hz)
# — and therefore adjacent-channel rejection — stays what the 384k design had.
CHAN_TAPS = int(round(199 * HW_RATE / 384000)) | 1
CHAN_CUTOFF = 8000.0             # NBFM channel half-bw (~±5 kHz dev + skirt)
AUDIO_CUTOFF = 3500.0            # voice band-limit
DEEMPH_US = 75.0                 # de-emphasis time constant


def lowpass(taps, cutoff, fs, dtype):
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff / fs * n) * np.hamming(taps)
    h /= h.sum()
    return h.astype(dtype)


class DecimFIR:
    """Decimating FIR with overlap-save history (phase-continuous across reads).

    Computes ONLY the kept outputs: a strided slice of a sliding-window view
    never materialises the full-rate samples that decimation would discard. The
    decimation phase is carried across calls, so the output is the same sample
    grid however the input is cut into blocks. Taps must be symmetric (every
    lowpass() design is) - the window product is a correlation.
    """

    def __init__(self, taps, decim, dtype):
        self.h = taps
        self.n = len(taps)
        self.decim = decim
        self.dtype = dtype
        self.hist = np.zeros(self.n - 1, dtype=dtype)
        self.phase = 0   # index (within the next block) of its first kept output

    def __call__(self, x):
        buf = np.concatenate([self.hist, x])
        nwin = len(buf) - self.n + 1          # == len(x)
        if nwin <= 0:
            return np.empty(0, dtype=self.dtype)
        y = sliding_window_view(buf, self.n)[self.phase:: self.decim] @ self.h
        self.phase = (self.phase - nwin) % self.decim
        self.hist = buf[-(self.n - 1):].copy()
        return y.astype(self.dtype, copy=False)


class NbfmDemod:
    """IQ at HW_RATE (channel `offset` Hz above the tuner) -> s16 audio at 16 kHz.

    All state (NCO phase, both FIR histories, discriminator, de-emphasis) is
    carried across calls, so the result does not depend on the block size.
    """

    def __init__(self, offset):
        self.chan_fir = DecimFIR(
            lowpass(CHAN_TAPS, CHAN_CUTOFF, HW_RATE, np.complex64), DECIM1, np.complex64)
        self.audio_fir = DecimFIR(
            lowpass(127, AUDIO_CUTOFF, IF_RATE, np.float32), DECIM2, np.float32)
        self.deemph_a = np.float32(np.exp(-1.0 / (AUDIO_RATE * DEEMPH_US * 1e-6)))
        self.deemph_z = np.float32(0)
        self.nco_phase = 0.0
        self.nco_step = -2 * np.pi * offset / HW_RATE
        self.prev = np.complex64(1)

    def process(self, iq):
        n = len(iq)
        # phase-continuous NCO: shift the +offset channel down to DC
        ph = self.nco_phase + self.nco_step * np.arange(1, n + 1)
        iq = iq * np.exp(1j * ph).astype(np.complex64)
        self.nco_phase = float(ph[-1] % (2 * np.pi))
        ch = self.chan_fir(iq)                  # HW_RATE -> 48k, channel-selected
        if len(ch) == 0:
            return np.empty(0, '<i2')
        # quadrature FM discriminator, carrying phase across reads
        d = np.empty(len(ch), np.complex64)
        d[0] = ch[0] * np.conj(self.prev)
        d[1:] = ch[1:] * np.conj(ch[:-1])
        self.prev = ch[-1]
        disc = np.angle(d).astype(np.float32)
        audio = self.audio_fir(disc)            # 48k -> 16k
        # de-emphasis (one-pole) + gain; 16k iterations/s, cheap enough as a loop
        for_out = np.empty(len(audio), np.float32)
        z = self.deemph_z
        a = self.deemph_a
        for i in range(len(audio)):
            z = audio[i] * (1 - a) + z * a
            for_out[i] = z
        self.deemph_z = z
        return np.clip(for_out * 12000.0, -32767, 32767).astype('<i2')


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
    # Imported here so the DSP above is importable (and testable) without SoapySDR.
    import SoapySDR
    from SoapySDR import SOAPY_SDR_CS16, SOAPY_SDR_RX

    src = read_env("/etc/radio-compute/source-hf-plus.env")
    soapy_args = os.environ.get("SOAPY_ARGS", src.get(
        "SOAPY_ARGS", "driver=remote,remote=tcp://radio.srvr:55002,remote:driver=airspyhf"))
    freq = float(os.environ.get("WX_FREQ", "162550000"))
    gain = float(os.environ.get("WX_GAIN", "32"))
    offset = float(os.environ.get("WX_OFFSET", "50000"))
    seconds = float(os.environ.get("WX_TEST_SECONDS", "0"))  # >0 = test mode

    dev = SoapySDR.Device(soapy_args)
    dev.setSampleRate(SOAPY_SDR_RX, 0, HW_RATE)
    try:
        dev.setGain(SOAPY_SDR_RX, 0, gain)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"noaa_stream: setGain failed: {e}\n")
    dev.setFrequency(SOAPY_SDR_RX, 0, freq - offset)
    sys.stderr.write(
        f"noaa_stream: {soapy_args} tune={freq-offset:.0f} chan={freq:.0f} "
        f"rate={dev.getSampleRate(SOAPY_SDR_RX,0):.0f} -> audio {AUDIO_RATE}\n")
    sys.stderr.flush()

    demod = NbfmDemod(offset)

    st = dev.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CS16, [0], {"remote:prot": "tcp"})
    dev.activateStream(st)

    # SoapyRemote hands back ONE ~1006-sample datagram per readStream call. Gather
    # ~20 ms of them before running DSP, or the per-call numpy overhead (~950
    # calls/s at 960k) costs more than the DSP itself.
    proc_min = HW_RATE // 50
    chunk = proc_min + (1 << 15)
    raw = np.empty(2 * chunk, np.int16)
    fill = 0
    out = sys.stdout.buffer
    written = 0

    running = [True]
    def stop(*_):
        running[0] = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    # Stall guard: SoapyRemote returns instant zero-reads by the thousand at
    # startup (normal — retry), but a stream that stops YIELDING data forever
    # (source bounce, USB re-enum on the serving host) also returns 0/timeout
    # forever — upstream of 2026-07-05 this spun at 100% CPU for hours with the
    # unit "active" while Icecast dropped the starved mount. Exit non-zero
    # instead; Restart=always rebuilds the whole chain against a fresh source.
    # Zero-reads are INSTANT (measured: thousands in <100 ms), so the guard
    # counts wall-clock starvation, not reads: 30 s once data has flowed
    # (120 s grace on first connect), with a small sleep so the retry loop
    # can't busy-spin a core.
    last_data = time.monotonic()
    got_data = False
    while running[0]:
        sr = dev.readStream(st, [raw[2 * fill:]], chunk - fill, timeoutUs=1_000_000)
        if sr.ret == STREAM_ERROR:
            sys.stderr.write("noaa_stream: readStream STREAM_ERROR - remote stream dead, exiting\n")
            sys.exit(1)
        if sr.ret <= 0:
            starved = time.monotonic() - last_data
            if starved > (30.0 if got_data else 120.0):
                sys.stderr.write(f"noaa_stream: no samples for {starved:.0f}s "
                                 "— exiting for a clean unit restart\n")
                sys.exit(1)
            if sr.ret == 0:
                time.sleep(0.01)
            continue
        last_data = time.monotonic()
        got_data = True
        fill += sr.ret
        if fill < proc_min:
            continue
        n = fill
        fill = 0
        iq = (raw[:2 * n:2].astype(np.float32) + 1j * raw[1:2 * n:2].astype(np.float32)) / 32768.0
        s16 = demod.process(iq.astype(np.complex64))
        if len(s16) == 0:
            continue
        out.write(s16.tobytes())
        written += len(s16)
        if seconds and written >= seconds * AUDIO_RATE:
            break

    dev.deactivateStream(st)
    dev.closeStream(st)


if __name__ == "__main__":
    main()
