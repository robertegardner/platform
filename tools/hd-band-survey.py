#!/usr/bin/env python3
"""FM-band HD Radio (IBOC) survey over the remote dx-R2.

Answers "is ANY station in 88-108 MHz transmitting HD Radio receivable from
here?" without touching the live FM chain's config. Hops the dx-R2 across the
band at 2 Msps (20 hops x 1 MHz, ~3 s dwell), computes an averaged PSD per hop,
and scores every US FM channel (odd 100 kHz grid) that shows a usable carrier.

Detection metric — the IBOC cliff edge, NOT level-above-floor:
  An HD station's OFDM sidebands hold a flat plateau through +/-129.4..198.4 kHz
  from the carrier, then stop dead at 198.4 kHz (a 10-20 dB step down into
  215-285 kHz). An analog-only station's skirt decays SMOOTHLY through both
  bands, so its step is ~0 dB. Level-above-floor false-positives on every
  strong analog station (its own skirt sits 10+ dB over the floor at those
  offsets) — that metric was tried first and rejected; see session_notes
  2026-07-17.

Verdict: HD requires step > 5 dB on BOTH sidebands. "(crowded)" flags a strong
adjacent channel (+/-200 kHz): its analog energy lands in the outside band and
can mask (not fake) a real HD step.

Usage — the dx-R2 is single-client, so borrow it (brief /fm.mp3 outage):
  on .84:  systemctl stop fm-watch.timer sdr-fm@active
           python3 hd-band-survey.py          # ~90 s; writes PSDs to
                                              # /tmp/hd_survey_psds.npz
  on Pi:   sudo systemctl restart sdr-source@dx-r2     # fresh source, ALWAYS
  on .84:  systemctl reset-failed sdr-fm@active
           systemctl start sdr-fm@active fm-watch.timer

Survey 2026-07-17 result: zero HD in the Cape Girardeau market (11 receivable
stations incl. KRCU 90.9 + KGMO 100.7, all steps < 1 dB except neighbor-skirt
asymmetries) — matches the Xperi directory ("no stations found" for 63701).
"""
import time

import numpy as np
import SoapySDR
from SoapySDR import SOAPY_SDR_RX, SOAPY_SDR_CS16

RATE = 2_000_000
GAIN = 30.0               # matches the live FM chain; AGC trims per-hop anyway
DWELL_S = 3.0
FLUSH_S = 0.8             # discard the retune transient
NFFT = 8192
PSD_OUT = "/tmp/hd_survey_psds.npz"

dev = SoapySDR.Device("driver=remote,remote=radio.srvr:55001,remote:driver=sdrplay")
dev.setSampleRate(SOAPY_SDR_RX, 0, RATE)
dev.setAntenna(SOAPY_SDR_RX, 0, "Antenna A")
dev.setGain(SOAPY_SDR_RX, 0, GAIN)
st = dev.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CS16, [0], {"remote:prot": "tcp"})
dev.activateStream(st)
chunk = 1 << 16
buff = np.empty(2 * chunk, np.int16)


def grab(nsamp):
    out = np.empty(2 * nsamp, np.int16)
    got = 0
    while got < nsamp:
        sr = dev.readStream(st, [buff], chunk, timeoutUs=2_000_000)
        if sr.ret > 0:
            n = min(sr.ret, nsamp - got)
            out[2*got:2*(got+n)] = buff[:2*n]
            got += n
    return out.astype(np.float32).view(np.complex64)


w = np.hanning(NFFT)
freqs = np.fft.fftshift(np.fft.fftfreq(NFFT, 1/RATE))
centers = [88.5e6 + i*1.0e6 for i in range(20)]   # 88.5 .. 107.5
psds = []
for c in centers:
    dev.setFrequency(SOAPY_SDR_RX, 0, c)
    t0 = time.monotonic()
    while time.monotonic() - t0 < FLUSH_S:
        dev.readStream(st, [buff], chunk, timeoutUs=2_000_000)
    iq = grab(int(DWELL_S * RATE))
    iq -= iq.mean()
    nseg = iq.size // NFFT
    acc = np.zeros(NFFT)
    for i in range(nseg):
        seg = iq[i*NFFT:(i+1)*NFFT] * w
        acc += np.abs(np.fft.fft(seg))**2
    psds.append(10*np.log10(np.fft.fftshift(acc)/nseg + 1e-12))
    print(f"hop {c/1e6:6.1f} done", flush=True)
dev.deactivateStream(st)
dev.closeStream(st)
np.savez(PSD_OUT, psds=np.array(psds), centers=np.array(centers), freqs=freqs)


def band(psd, lo, hi):
    m = (freqs >= lo) & (freqs <= hi)
    return float(psd[m].mean())


rows = {}
for c, psd in zip(centers, psds):
    # floor from the flat part of the passband only — the anti-alias rolloff
    # beyond ~0.7 MHz drags a whole-hop percentile low and inflates everything
    inb = np.abs(freqs) < 0.65e6
    floor = float(np.percentile(psd[inb], 10))
    ch0 = np.ceil((c - 0.5e6) / 1e5) * 1e5
    for ch in np.arange(ch0, c + 0.5e6 + 1, 1e5):
        chm = round(ch / 1e6, 1)
        if (round(ch/1e5) % 2) == 0 or chm < 88.1 or chm > 107.9:
            continue
        off = ch - c
        r = dict(
            off=off, center=c/1e6,
            carrier=band(psd, off-60e3, off+60e3) - floor,
            hd_lo=band(psd, off-198.4e3, off-129.4e3),
            hd_hi=band(psd, off+129.4e3, off+198.4e3),
            out_lo=band(psd, off-285e3, off-215e3),
            out_hi=band(psd, off+215e3, off+285e3))
        # keep the measurement from the hop where this channel sat most central
        if chm not in rows or abs(off) < abs(rows[chm]["off"]):
            rows[chm] = r

print("\nchan   carrier  stepL  stepR  verdict   (step = IBOC band minus just-outside band, dB)")
for chm in sorted(rows):
    r = rows[chm]
    if r["carrier"] < 15:
        continue
    stepL = r["hd_lo"] - r["out_lo"]
    stepR = r["hd_hi"] - r["out_hi"]
    hd = stepL > 5 and stepR > 5
    n_lo, n_hi = rows.get(round(chm-0.2, 1)), rows.get(round(chm+0.2, 1))
    crowd = ((n_lo and n_lo["carrier"] > 15) or (n_hi and n_hi["carrier"] > 15))
    v = "HD" if hd else "analog"
    if crowd:
        v += " (crowded)"
    print(f"{chm:5.1f}  {r['carrier']:7.1f}  {stepL:5.1f}  {stepR:5.1f}  {v}")
