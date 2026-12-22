"""The /radio page's stall watchdog must not re-open a stream that is still starting.

2026-12-21: with a 64 KB Icecast burst the browser needed ~4.6 s to start playing; the
watchdog's 4 s grace fired first and re-opened the stream, in a loop. These checks pin the
three pieces of the fix in the page's script.
"""
import re
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "app" / "templates" / "radio.html").read_text()


def _const_ms(name):
    m = re.search(rf"const {name} = (\d+);", PAGE)
    assert m, f"{name} missing"
    return int(m.group(1))


def test_a_fresh_connection_gets_a_longer_grace_than_a_mid_stream_stall():
    assert _const_ms("START_GRACE_MS") >= 10000
    assert _const_ms("STALL_GRACE_MS") < _const_ms("START_GRACE_MS")
    assert "}, playedSinceOpen ? STALL_GRACE_MS : START_GRACE_MS);" in PAGE


def test_every_open_starts_unplayed_and_drops_the_old_timer():
    body = PAGE[PAGE.index("function openStream()"):]
    body = body[:body.index("\n}\n")]
    assert "playedSinceOpen = false;" in body
    assert "clearStallWatchdog();" in body
    assert body.index("playedSinceOpen = false;") < body.index("audio.src =")


def test_playing_marks_the_connection_as_played():
    i = PAGE.index("playedSinceOpen = true;")
    assert PAGE[:i].rstrip().endswith("audio.addEventListener('playing', () => {")
    assert "clearStallWatchdog();" in PAGE[i:i + 200]
