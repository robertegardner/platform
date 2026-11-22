"""icy_pusher.py: a mount's StreamTitle is re-sent when its source reconnects
(Icecast forgets the title with the source), not only when the title changes."""
import io
import json
import os
import sys
import urllib.parse

import pytest

os.environ.setdefault("ADMIN_PASS", "not-a-real-password")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import icy_pusher as icy  # noqa: E402

FM, DUCK = "/fm.mp3", "/fm-duck.mp3"


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def src(mount, start="Sat, 21 Nov 2026 22:18:06 +0000"):
    return {"listenurl": "http://icecast.rg2.io:8000" + mount, "stream_start": start, "title": "x"}


# ---- the whole loop, against a fake Icecast + now-playing backend ----------
class Done(Exception):
    pass


def run_loop(monkeypatch, tmp_path, polls, talk=False):
    """Run main() for len(polls) polls. Each poll is the list of (mount,
    stream_start) Icecast has sources for; the song never changes. Returns the
    metadata pushes as [(poll index, mount, song)]."""
    pushes, n = [], [0]

    def urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        if url == icy.NOW_PLAYING_URL:
            return Resp(json.dumps({"track": {"artist": "Pink Floyd", "title": "Comfortably Numb"},
                                    "fcc": {"call": "KGMO"}, "freq": "100.7"}).encode())
        if url.endswith("/status-json.xsl"):
            return Resp(json.dumps({"icestats": {"source": [src(m, s) for m, s in polls[n[0]]]}}).encode())
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        assert "/admin/metadata" in url and q["mode"] == ["updinfo"]
        if q["mount"][0] not in dict(polls[n[0]]):
            raise icy.urllib.error.HTTPError(url, 400, "no source", {}, None)
        pushes.append((n[0], q["mount"][0], q["song"][0]))
        return Resp(b"ok")

    def sleep(_):
        n[0] += 1
        if n[0] >= len(polls):
            raise Done

    state = tmp_path / "state"
    state.write_text("talk" if talk else "music")
    monkeypatch.setattr(icy, "DUCK_STATE_FILE", str(state))
    monkeypatch.setattr(icy, "ADMIN_PASS", "not-a-real-password")
    monkeypatch.setattr(icy.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(icy.time, "sleep", sleep)
    with pytest.raises(Done):
        icy.main()
    return pushes


SONG = "Pink Floyd - Comfortably Numb"


def test_loop_retitles_fm_after_its_source_reconnects(monkeypatch, tmp_path, capsys):
    """The 2026-11-21 bug: fm-multi restarted mid-song and /fm.mp3 stayed
    untitled until the next song change."""
    up, back = [(FM, "t1"), (DUCK, "t1")], [(FM, "t2"), (DUCK, "t1")]
    pushes = run_loop(monkeypatch, tmp_path, [up, up, [(DUCK, "t1")], back, back, back])
    assert pushes == [(0, FM, SONG), (0, DUCK, SONG), (3, FM, SONG)]
    assert "not-a-real-password" not in capsys.readouterr().out


def test_loop_gives_the_duck_mount_its_marker_back(monkeypatch, tmp_path):
    up, back = [(FM, "t1"), (DUCK, "t1")], [(FM, "t1"), (DUCK, "t2")]
    pushes = run_loop(monkeypatch, tmp_path, [up, back, back], talk=True)
    assert pushes == [(0, FM, SONG), (0, DUCK, "KGMO 100.7 at commercial"),
                      (1, DUCK, "KGMO 100.7 at commercial")]


# ---- the decision, poll by poll ---------------------------------------------
def pusher(results=None, **kw):
    """A Titles whose pushes are recorded; `results` scripts push outcomes."""
    calls = []

    def push(mount, title):
        calls.append((mount, title))
        return results.pop(0) if results else True
    return icy.Titles(push=push, **kw), calls


def test_title_is_pushed_on_change_only_while_the_source_stays_up():
    t, calls = pusher()
    starts = {FM: "t1", DUCK: "t1"}
    assert t.tick({FM: "A - B", DUCK: "A - B"}, starts, 0) == [(FM, "change"), (DUCK, "change")]
    for now in (3, 6, 9, 600):
        assert t.tick({FM: "A - B", DUCK: "A - B"}, starts, now) == []
    assert len(calls) == 2                               # nothing sent while nothing changed
    assert t.tick({FM: "C - D", DUCK: "C - D"}, starts, 603) == [(FM, "change"), (DUCK, "change")]
    assert calls[-2:] == [(FM, "C - D"), (DUCK, "C - D")]


def test_title_comes_back_when_the_source_reconnects():
    t, calls = pusher()
    desired = {FM: "A - B", DUCK: "A - B"}
    t.tick(desired, {FM: "t1", DUCK: "t1"}, 0)
    assert t.tick(desired, {DUCK: "t1"}, 3) == []        # /fm.mp3 source is away
    assert t.tick(desired, {FM: "t2", DUCK: "t1"}, 6) == [(FM, "reconnect")]
    assert calls == [(FM, "A - B"), (DUCK, "A - B"), (FM, "A - B")]
    assert t.tick(desired, {FM: "t2", DUCK: "t1"}, 9) == []   # once, not every poll


def test_a_reconnect_between_two_polls_is_still_seen():
    """The mount never looked absent: only its stream_start moved."""
    t, calls = pusher()
    desired = {FM: "A - B", DUCK: "A - B"}
    t.tick(desired, {FM: "t1", DUCK: "t1"}, 0)
    assert t.tick(desired, {FM: "t2", DUCK: "t1"}, 3) == [(FM, "reconnect")]
    assert t.tick(desired, {FM: "t2", DUCK: "t2"}, 6) == [(DUCK, "reconnect")]
    assert len(calls) == 4


def test_a_mount_without_a_source_is_not_pushed_to():
    t, calls = pusher()
    assert t.tick({FM: "A - B", DUCK: "A - B"}, {}, 0) == []
    assert t.tick({FM: "C - D", DUCK: "C - D"}, {}, 3) == []
    assert calls == []                                   # no 400s against a dead mount
    assert t.tick({FM: "C - D", DUCK: "C - D"}, {FM: "t1"}, 6) == [(FM, "change")]


def test_a_failed_push_is_retried_on_the_next_poll():
    t, calls = pusher(results=[False, True])
    assert t.tick({FM: "A - B"}, {FM: "t1"}, 0) == []
    assert t.tick({FM: "A - B"}, {FM: "t1"}, 3) == [(FM, "change")]
    assert t.tick({FM: "A - B"}, {FM: "t1"}, 6) == [] and len(calls) == 2


def test_without_the_status_page_it_refreshes_slowly():
    t, calls = pusher(refresh_s=60)
    assert t.tick({FM: "A - B"}, None, 0) == [(FM, "change")]
    for now in (3, 30, 59):
        assert t.tick({FM: "A - B"}, None, now) == []
    assert t.tick({FM: "A - B"}, None, 60) == [(FM, "refresh")]
    assert t.tick({FM: "A - B"}, None, 63) == []
    assert t.tick({FM: "C - D"}, None, 66) == [(FM, "change")]   # a change never waits
    # the status page is back: one push ties the title to the live source
    assert t.tick({FM: "C - D"}, {FM: "t1"}, 69) == [(FM, "reconnect")]
    assert t.tick({FM: "C - D"}, {FM: "t1"}, 72) == [] and len(calls) == 4


def test_forget_resends_everything():
    t, calls = pusher()
    t.tick({FM: "A - B"}, {FM: "t1"}, 0)
    t.forget()
    assert t.tick({FM: "A - B"}, {FM: "t1"}, 3) == [(FM, "change")]
    assert len(calls) == 2


# ---- reading Icecast's status page -------------------------------------------
def status(source):
    stats = {"host": "icecast.rg2.io"}
    if source is not None:
        stats["source"] = source
    return lambda url, timeout: Resp(json.dumps({"icestats": stats}).encode())


def test_mount_starts_reads_the_status_page():
    two = icy.mount_starts(opener=status([src(FM, "a"), src(DUCK, "b")]))
    assert two == {FM: "a", DUCK: "b"}
    assert icy.mount_starts(opener=status(src(FM, "a"))) == {FM: "a"}    # lone mount: a dict
    assert icy.mount_starts(opener=status(None)) == {}                    # no mounts at all


def test_mount_starts_is_none_when_the_page_is_unusable():
    def down(url, timeout):
        raise OSError("refused")
    assert icy.mount_starts(opener=down) is None
    assert icy.mount_starts(opener=lambda u, timeout: Resp(b"<html>not json")) is None
    assert icy.mount_starts(opener=lambda u, timeout: Resp(b'{"nope": 1}')) is None
    assert icy.mount_starts(opener=lambda u, timeout: Resp(b"[1, 2]")) is None
