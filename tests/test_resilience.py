"""Regression guards for failure handling and the two-section output.

Each check here corresponds to a bug that actually bit during development:
a dead link poisoning the next module, a module vanishing with no record, and
narration/slide-text overwriting each other.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from csod_scrape.browser import Session
from csod_scrape.cli import _goto
from csod_scrape.output import update_manifest, write_module


def run(base: str) -> list[str]:
    failures: list[str] = []

    def check(name: str, cond: bool, detail="") -> None:
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    print("\n== navigation recovery ==")
    with tempfile.TemporaryDirectory() as tmp:
        with Session(Path(tmp) / "profile", headless=True) as session:
            page = session.new_page()

            ok = _goto(page, "http://127.0.0.1:9/nothing-here.html", attempts=1)
            check("reports a dead link as failure", ok is False)
            check("records the underlying reason",
                  "ERR_" in getattr(page, "_last_goto_error", ""),
                  getattr(page, "_last_goto_error", ""))

            # The bug: a failed goto parks the tab on chrome-error://, and the
            # next goto died with "interrupted by another navigation".
            recovered = _goto(page, f"{base}/index.html")
            check("a dead link does not poison the next module", recovered is True)
            check("the recovered page really loaded",
                  "Kafka Streams 101" in page.content())

    print("\n== two-section output ==")
    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp) / "out"
        record = {
            "id": "deadbeefcafe", "title": "Narrated Deck",
            "url": f"{base}/narrated_video.html", "kind": "video",
            "slides": [],
            "transcript": "Please review the values displayed on each slide.",
            "slide_text": "processing.guarantee = exactly_once_v2",
            "text_source": "whisper+ocr", "confidence": "medium",
            "warnings": [], "scraped_at": "2026-08-01T00:00:00+00:00",
        }
        body = write_module(out_dir, record).read_text()
        check("narration section present", "## Narration" in body, body[:400])
        check("on-slide section present", "## On-slide text" in body)
        check("keeps the spoken words", "review the values" in body)
        # The whole point of the change: these no longer overwrite each other.
        check("keeps the printed words too", "exactly_once_v2" in body)
        check("flags OCR fidelity separately", "verify names/numbers" in body)

        print("\n== manifest records failures ==")
        manifest = update_manifest(
            out_dir,
            [{"title": "Good", "url": "u1", "file": "g.md",
              "text_source": "captions", "confidence": "high"}],
            [{"title": "Bad", "url": "u2", "error": "failed to open: boom"}],
        )
        data = json.loads(manifest.read_text())
        check("successes recorded", data["count"] == 1)
        check("failures recorded, not silently dropped", len(data["failures"]) == 1)
        check("failure carries its reason", "boom" in data["failures"][0]["error"])

    return failures
