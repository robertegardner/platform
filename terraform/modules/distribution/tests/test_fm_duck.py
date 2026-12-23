"""Unit tests for fm_duck.py 48 kHz stereo preservation and classifier."""

import importlib.util
from pathlib import Path

import numpy as np

MOD_PATH = Path(__file__).resolve().parent.parent / "fm_duck.py"
_spec = importlib.util.spec_from_file_location("fm_duck_test", MOD_PATH)
assert _spec and _spec.loader
fm_duck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fm_duck)


def test_stereo_48k_constants() -> None:
    assert fm_duck.SR == 48000
    assert fm_duck.CHANNELS == 2


def test_apply_gain_preserves_stereo_separation() -> None:
    n = fm_duck.HOP
    stereo = np.empty((n, 2), dtype=np.float32)
    stereo[:, 0] = 0.8
    stereo[:, 1] = -0.4

    # Steady duck gain preserves exact L/R ratio.
    out, g = fm_duck.apply_gain(stereo, fm_duck.DUCK_VOL, fm_duck.DUCK_VOL, fm_duck.DUCK_RAMP_S)
    assert out.shape == (n, 2)
    assert g == fm_duck.DUCK_VOL
    assert np.allclose(out[:, 0], 0.8 * fm_duck.DUCK_VOL)
    assert np.allclose(out[:, 1], -0.4 * fm_duck.DUCK_VOL)

    # Ramp down keeps L and R independent and strictly decreases gain.
    ramped, g_end = fm_duck.apply_gain(stereo, 1.0, fm_duck.DUCK_VOL, fm_duck.DUCK_RAMP_S)
    assert ramped.shape == (n, 2)
    assert g_end < 1.0
    assert np.allclose(ramped[:, 0] / ramped[:, 1], -2.0)


def test_classifier_runs_at_48k_with_mono_sum() -> None:
    cls = fm_duck.Classifier()
    win = np.hanning(fm_duck.HOP).astype(np.float32)
    t = np.arange(fm_duck.HOP, dtype=np.float32) / fm_duck.SR
    tone = np.column_stack([np.sin(2 * np.pi * 1000 * t), np.sin(2 * np.pi * 1000 * t)])
    mono = 0.5 * (tone[:, 0] + tone[:, 1])
    mags = np.abs(np.fft.rfft(mono * win))
    for _ in range(fm_duck.MIN_FRAMES + fm_duck.EVAL_EVERY):
        cls.add(mags)
    assert cls.state in ("music", "talk")


def test_classifier_windows_keep_their_calibrated_durations() -> None:
    """The windows were tuned as frame counts at 44.1 kHz; at any other rate they must
    span the same time (within one frame), or the talk/music decision drifts."""
    period = fm_duck.HOP / fm_duck.SR
    cal = 2048 / 44100
    for now, was in ((fm_duck.FRAMES, 160), (fm_duck.SHORT_FRAMES, 60),
                     (fm_duck.MIN_FRAMES, 80), (fm_duck.EVAL_EVERY, 8),
                     (fm_duck.BEAT_LAG_MIN, 5), (fm_duck.BEAT_LAG_END - 1, 17)):
        assert abs(now * period - was * cal) <= period / 2 + 1e-9, (now, was)
