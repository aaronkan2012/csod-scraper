"""Media sniffing, download/probe, keyframes, OCR dedupe, and link discovery."""

from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path

from csod_scrape import media
from csod_scrape.browser import Session, settle
from csod_scrape.cli import _try_play
from csod_scrape.discover import discover


def run(base: str) -> list[str]:
    failures: list[str] = []

    def check(name: str, cond: bool, detail="") -> None:
        print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        tmpp = Path(tmp)

        with Session(tmpp / "profile", headless=True) as session:
            page = session.new_page()

            print("\n== network sniffing on a video page ==")
            session.capture.reset()
            page.goto(f"{base}/video.html", wait_until="domcontentloaded")
            settle(page, quiet_ms=500)
            _try_play(page)
            page.wait_for_timeout(4000)

            media_assets = session.capture.by_kind("media")
            caption_assets = session.capture.by_kind("caption")
            check("sniffed the video URL", any("narrated.mp4" in a.url for a in media_assets),
                  [a.url for a in media_assets])
            check("sniffed the caption track", any("captions.vtt" in a.url for a in caption_assets),
                  [a.url for a in caption_assets])

            if caption_assets:
                raw = media.fetch_caption(session.context, caption_assets[0].url)
                check("fetched captions through the session", raw is not None and "RocksDB" in raw)

            print("\n== cookie export ==")
            cookiefile = session.export_cookies(tmpp / "cookies.txt")
            check("cookie file written", cookiefile.exists())
            check("cookie file is owner-only",
                  oct(cookiefile.stat().st_mode)[-3:] == "600",
                  oct(cookiefile.stat().st_mode)[-3:])

            print("\n== discovery ==")
            candidates = discover(page, [f"{base}/transcript.html"], polite_delay_ms=0)
            titles = [c.title for c in candidates]
            check("found new-UI course link", "Kafka Streams 101" in titles, titles)
            check("found video link", "Intro to gRPC" in titles)
            check("found DeepLink-style link", "Terraform Basics" in titles)
            check("found legacy phnx LOID link", "Legacy SQL Tuning" in titles)
            check("ignored nav links", "Help" not in titles and "Back to dashboard" not in titles)
            check("ignored cross-domain link", "Other tenant course" not in titles)
            check("flagged the required training",
                  any(c.looks_mandatory for c in candidates if "Security" in c.title))
            # Regression guard: the row-context walk used to climb into <body>,
            # which made every single item look mandatory.
            check("flagged ONLY the required training",
                  sum(c.looks_mandatory for c in candidates) == 1,
                  [c.title for c in candidates if c.looks_mandatory])
            check("mandatory sorted last", candidates[-1].looks_mandatory is True)
            check("nothing opted in by default",
                  all(c.to_dict()["scrape"] is False for c in candidates))

        print("\n== download + audio detection ==")
        narrated = media.download(f"{base}/narrated.mp4", tmpp / "n.mp4", None)
        check("downloaded video", narrated is not None and narrated.exists())
        if narrated:
            info = media.probe(narrated)
            check("detects narration", info.has_audio)
            check("detects video stream", info.has_video)
            check("reports duration", 2.0 < info.duration_s < 4.5, info.duration_s)

        silent = media.download(f"{base}/silent.mp4", tmpp / "s.mp4", None)
        if silent:
            check("detects a silent deck", not media.probe(silent).has_audio)

        sample = media.download(f"{base}/narrated.mp4", tmpp / "sample.mp4", None, max_seconds=1)
        check("partial download works (used by `probe`)", sample is not None and sample.exists())

        print("\n== keyframe extraction ==")
        deck = media.download(f"{base}/deck.mp4", tmpp / "deck.mp4", None)
        if deck:
            frames = media.extract_keyframes(deck, tmpp / "frames", sample_fps=10)
            check("one frame per slide on a 3-slide deck", len(frames) == 3, f"{len(frames)}")
        if narrated:
            capped = media.extract_keyframes(narrated, tmpp / "capped", sample_fps=10, max_frames=5)
            check("caps runaway frame counts", 0 < len(capped) <= 5, f"{len(capped)}")

    print("\n== OCR dedupe (tesseract stubbed) ==")
    texts = iter([
        "Kafka Streams Overview\nState stores use RocksDB",
        "Kafka Streams Overview\nState stores use RocksDB",  # animation build
        "tiny",                                              # below min_chars
        "Exactly once semantics via processing guarantee v2",
    ])
    fake_tesseract = types.ModuleType("pytesseract")
    fake_tesseract.image_to_string = lambda img: next(texts)
    fake_image = types.ModuleType("PIL.Image")
    fake_image.open = lambda p: p
    fake_pil = types.ModuleType("PIL")
    fake_pil.Image = fake_image
    saved = {k: sys.modules.get(k) for k in ("pytesseract", "PIL", "PIL.Image")}
    sys.modules.update({"pytesseract": fake_tesseract, "PIL": fake_pil, "PIL.Image": fake_image})
    try:
        result = media.ocr_frames([Path(f"f{i}") for i in range(4)])
        check("drops the duplicate slide", result.count("RocksDB") == 1, result)
        check("drops the too-short frame", "tiny" not in result)
        check("keeps the distinct slide", "Exactly once" in result)
        check("separates slides", "---" in result)
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    print(f"\n  (optional deps -- whisper: {media.whisper_available()}, ocr: {media.ocr_available()})")
    return failures
