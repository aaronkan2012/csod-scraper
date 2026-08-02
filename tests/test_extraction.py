"""Click-through walking, boilerplate stripping, caption flattening, output."""

from __future__ import annotations

import tempfile
from pathlib import Path

from csod_scrape.browser import Session
from csod_scrape.extract import launch_player, strip_boilerplate, walk_module
from csod_scrape.media import captions_to_text
from csod_scrape.output import slugify, write_module

VTT = """WEBVTT

1
00:00:01.000 --> 00:00:04.000
Welcome to <b>Kafka</b> Streams.

2
00:00:04.000 --> 00:00:07.000
Welcome to <b>Kafka</b> Streams.

3
00:00:07.000 --> 00:00:10.000
A KTable is a changelog view.
"""


def run(base: str) -> list[str]:
    failures: list[str] = []

    def check(name: str, cond: bool, detail="") -> None:
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    print("\n== captions ==")
    text = captions_to_text(VTT)
    check("strips timestamps", "-->" not in text and "00:00" not in text)
    check("strips markup", "<b>" not in text)
    check("collapses duplicate rolling cues", text.lower().count("welcome to kafka streams") == 1, text)
    check("keeps content", "KTable" in text)

    print("\n== slugify ==")
    check("handles punctuation",
          slugify("Intro to Kafka: Streams & More!") == "intro-to-kafka-streams-more")

    print("\n== click-through module ==")
    with tempfile.TemporaryDirectory() as tmp:
        tmpp = Path(tmp)
        with Session(tmpp / "profile", headless=True) as session:
            page = session.new_page()
            page.goto(f"{base}/index.html", wait_until="domcontentloaded")

            player = launch_player(page)
            check("launch mounted the content iframe",
                  any("player.html" in f.url for f in player.frames))

            module = walk_module(player, max_slides=30, settle_ms=200)
            joined = "\n".join(s.text for s in module.slides)
            check("captured every slide",
                  all(k in joined for k in ["client library", "unbounded record stream",
                                            "RocksDB", "exactly_once_v2"]),
                  f"clicked={module.clicked} slides={len(module.slides)}")
            check("never clicked Submit",
                  "COMPLETION SUBMITTED" not in player.content())
            check("stopped cleanly rather than hitting the cap",
                  "max_slides" not in module.stopped_because, module.stopped_because)

            cleaned = strip_boilerplate(module.slides, threshold=0.6)
            cleaned_text = "\n".join(s.text for s in cleaned)
            check("stripped repeated header", "Acme Learning Portal" not in cleaned_text)
            # The footer carries a changing counter ("Slide 2 of 4"), so this
            # only passes because boilerplate keys normalise digits.
            check("stripped footer despite its slide counter",
                  "Acme Confidential" not in cleaned_text)
            check("kept real content", "RocksDB" in cleaned_text)

            print("\n== markdown output ==")
            record = {
                "id": "abc123def456", "title": "Kafka Streams 101",
                "url": f"{base}/index.html", "kind": "course",
                "slides": [s.text for s in cleaned], "transcript": text,
                "text_source": "captions", "confidence": "high",
                "warnings": ["test warning"], "scraped_at": "2026-08-01T00:00:00+00:00",
            }
            path = write_module(tmpp / "out", record)
            body = path.read_text()
            check("file written", path.exists())
            check("front matter present", body.startswith('---\ntitle: "Kafka Streams 101"'))
            check("warnings rendered", "test warning" in body)
            check("content present", "RocksDB" in body)

    return failures
