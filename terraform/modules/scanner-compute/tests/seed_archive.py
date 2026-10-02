#!/usr/bin/env python3
"""Dev fixture: build a fake archive (real tiny MP3 clips + one continuous hour)
and serve it with p25_archive on 127.0.0.1:8099 for browser checks.
Run: python3 tests/seed_archive.py /tmp/p25fixture   (Ctrl-C to stop)"""
import random
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402

TGS = [(4237, "Sheriff / Law Disp (Police)"), (4229, "Jackson PD (Police)"),
       (4242, "Fire Paging (Fire)"), (4250, "EMS Ops (EMS)"), (None, None)]
WORDS = "10-4 en route structure fire Kingshighway William medic on scene copy that".split()


def tone(path, secs):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={secs}", "-ac", "1", "-ar", "8000",
                    "-b:a", "16k", str(path)], check=True)


def main(root):
    base = Path(root)
    for sub in ("clips/x", "continuous", "incidents"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    sample = base / "clips" / "x" / "sample.mp3"
    tone(sample, 3)
    conn = p25_db.connect(str(base / "archive.db"))
    now = time.time()
    rnd = random.Random(1)
    for i in range(300):
        tgid, name = rnd.choice(TGS)
        start = now - rnd.uniform(0, 6 * 3600)
        cid = p25_db.insert_call(conn, start, start + 3, 3.0, tgid, name, "88039", str(sample))
        if i % 4:
            p25_db.set_transcript(conn, cid, " ".join(rnd.sample(WORDS, 5)))
    hour = now - 1800
    name = datetime.fromtimestamp(hour, timezone.utc).strftime("%Y-%m-%d_%H%M%S.mp3")
    tone(base / "continuous" / name, 1800)
    hist = base / "hist.jsonl"
    hist.write_text(f'{{"ts": {now - 7200}, "mode": "atc"}}\n{{"ts": {now - 5400}, "mode": "p25"}}\n')
    tags = base / "tags.tsv"
    tags.write_text("".join(f"{t}\t{n}\n" for t, n in TGS if t))
    html = Path(__file__).resolve().parent.parent / "p25_archive.html"
    cfg = pa.Cfg(base, str(base / "archive.db"), hist, tags, html)
    srv = pa.make_server(cfg, "127.0.0.1", 8099)
    print("serving http://127.0.0.1:8099/archive")
    srv.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/p25fixture")
