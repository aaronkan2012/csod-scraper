"""Command line entry point.

Four steps, deliberately separate so nothing hits your work server until you've
looked at what the previous step produced:

    login     log into CSOD by hand, once; the profile is reused after that
    discover  crawl listing pages into targets.yaml for you to review
    probe     report what each selected module actually contains
    scrape    pull the text out and write Markdown
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import media
from .browser import Session, settle
from .discover import discover
from .extract import frame_texts, launch_player, strip_boilerplate, walk_module
from .output import update_manifest, write_module

DEFAULT_PROFILE = Path("./browser-profile")
DEFAULT_TARGETS = Path("./targets.yaml")
DEFAULT_OUT = Path("./output")

PLAY_NAME_RE = re.compile(r"^\s*(play|play video|start|watch)\s*$", re.I)


def _target_id(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


def _goto(page, url: str, attempts: int = 2) -> bool:
    """Navigate, leaving the tab in a clean state whether or not it worked.

    A failed goto parks the tab on chrome-error://, and Playwright then fails
    the *next* goto with "interrupted by another navigation". Without the
    about:blank reset, one dead link cascades and kills every module behind it.
    """
    last = ""
    for attempt in range(attempts):
        try:
            page.goto(url, wait_until="domcontentloaded")
            return True
        except Exception as exc:
            # Playwright's exception class is just "Error"; the message is what
            # tells you whether it was a timeout, DNS, or an expired session.
            text = str(exc).strip()
            last = text.splitlines()[0] if text else type(exc).__name__
            try:
                page.goto("about:blank")
            except Exception:
                pass
            if attempt + 1 < attempts:
                page.wait_for_timeout(500)
    page._last_goto_error = last
    return False


def _stub(target: dict) -> dict:
    """Minimal record for a module we couldn't extract.

    Failures must stay visible. Silently dropping a module is the worst outcome
    for this job -- you end up building a wiki with a hole in it and no way to
    know which module is missing.
    """
    return {
        "id": _target_id(target["url"]),
        "title": target.get("title") or "untitled",
        "url": target["url"],
        "kind": target.get("kind", "unknown"),
    }


def _load_targets(path: Path) -> list[dict]:
    if not path.exists():
        sys.exit(f"No targets file at {path}. Run `discover` first, or write one by hand.")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    targets = data.get("targets", [])
    selected = [t for t in targets if t.get("scrape")]
    if not selected:
        sys.exit(
            f"{path} has {len(targets)} candidates but none marked `scrape: true`.\n"
            "Open it, review the list, and flip the ones you want."
        )
    mandatory = [t for t in selected if t.get("looks_mandatory")]
    if mandatory:
        print(f"!! {len(mandatory)} selected item(s) are flagged as possibly mandatory:")
        for t in mandatory:
            print(f"   - {t['title']}")
        if input("   Continue anyway? [y/N] ").strip().lower() != "y":
            sys.exit("Stopped.")
    return selected


def _try_play(page) -> None:
    """Nudge a video player into loading its manifest and caption tracks."""
    for frame in page.frames:
        for role in ("button", "link"):
            try:
                candidates = frame.get_by_role(role)
                count = min(candidates.count(), 30)
            except Exception:
                continue
            for i in range(count):
                try:
                    loc = candidates.nth(i)
                    if not loc.is_visible():
                        continue
                    name = (loc.get_attribute("aria-label") or loc.inner_text() or "").strip()
                    if PLAY_NAME_RE.match(name):
                        loc.click(timeout=3_000)
                        return
                except Exception:
                    continue
    # No labelled control: try the raw media element.
    for frame in page.frames:
        try:
            frame.evaluate("() => { const v = document.querySelector('video'); if (v) v.play(); }")
        except Exception:
            continue


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_login(args: argparse.Namespace) -> None:
    print("Opening a browser. Log into CSOD yourself — the script never sees your")
    print("password or MFA code. It only reuses the session cookie afterwards.\n")
    with Session(Path(args.profile), headless=False) as session:
        page = session.new_page()
        if args.url:
            page.goto(args.url, wait_until="domcontentloaded")
        input("Press Enter here once you're logged in and on your training home page... ")
        print(f"\nSession saved to {Path(args.profile).resolve()}")
        print("Re-run `login` whenever it expires.")


def cmd_discover(args: argparse.Namespace) -> None:
    listings = list(args.listing or [])
    if args.listing_file:
        text = Path(args.listing_file).read_text(encoding="utf-8")
        listings += [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]
    if not listings:
        sys.exit("Give me at least one listing page with --listing or --listing-file.")

    out_path = Path(args.out)
    with Session(Path(args.profile), headless=args.headless) as session:
        page = session.new_page()
        print(f"Crawling {len(listings)} listing page(s)...")
        candidates = discover(page, listings, polite_delay_ms=args.delay)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "note": "Review this list. Set `scrape: true` on the modules you want.",
        "targets": [c.to_dict() for c in candidates],
    }
    out_path.write_text(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True), "utf-8")

    flagged = sum(1 for c in candidates if c.looks_mandatory)
    print(f"\nFound {len(candidates)} candidate module(s) -> {out_path}")
    if flagged:
        print(f"{flagged} flagged as possibly required/assigned; they're sorted to the bottom.")
    print("Nothing is scraped yet. Edit the file and set `scrape: true` on what you want.")


def cmd_probe(args: argparse.Namespace) -> None:
    targets = _load_targets(Path(args.targets))[: args.limit]
    scratch = Path(args.work_dir)
    scratch.mkdir(parents=True, exist_ok=True)

    print(f"Probing {len(targets)} module(s). Downloading only the first "
          f"{args.sample_seconds}s of any video.\n")

    needs_whisper = needs_ocr = 0
    with Session(Path(args.profile), headless=False) as session:
        cookiefile = session.export_cookies(scratch / "cookies.txt")
        page = session.new_page()

        for target in targets:
            print(f"- {target['title']}")
            session.capture.reset()
            try:
                page.goto(target["url"], wait_until="domcontentloaded")
            except Exception as exc:
                print(f"    ! failed to open: {type(exc).__name__}")
                continue
            settle(page)
            player = launch_player(page)
            _try_play(player)
            player.wait_for_timeout(args.media_wait)

            captions = session.capture.by_kind("caption")
            media_assets = session.capture.by_kind("media")
            text_len = sum(len(t) for _, t in frame_texts(player))

            print(f"    page text: ~{text_len} chars")
            if captions:
                print(f"    captions:  {len(captions)} track(s) -> best case, free transcript")
            elif media_assets:
                sample = media.download(
                    media_assets[0].url,
                    scratch / f"sample-{_target_id(target['url'])[:8]}.mp4",
                    cookiefile,
                    max_seconds=args.sample_seconds,
                    referer=player.url,
                )
                if sample:
                    info = media.probe(sample)
                    print(f"    media:     audio={info.has_audio} video={info.has_video}")
                    if info.has_audio:
                        needs_whisper += 1
                    elif info.has_video:
                        needs_ocr += 1
                    sample.unlink(missing_ok=True)
                else:
                    print("    media:     found a URL but could not sample it")
            else:
                print("    media:     none detected (probably a click-through module)")

            if player is not page:
                player.close()
            page.wait_for_timeout(args.delay)

    print("\n--- what you need to install ---")
    if needs_whisper:
        print(f"{needs_whisper} video(s) have narration -> pip install faster-whisper")
    if needs_ocr:
        print(f"{needs_ocr} video(s) are silent slides -> brew install tesseract && pip install pytesseract pillow")
    if not needs_whisper and not needs_ocr:
        print("Nothing extra: captions and/or page text cover everything probed.")


def cmd_scrape(args: argparse.Namespace) -> None:
    targets = _load_targets(Path(args.targets))[: args.limit]
    out_dir = Path(args.out)
    scratch = Path(args.work_dir)
    scratch.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    failures: list[dict] = []

    print(f"Scraping {len(targets)} module(s) -> {out_dir}\n")
    with Session(Path(args.profile), headless=args.headless) as session:
        cookiefile = session.export_cookies(scratch / "cookies.txt")
        page = session.new_page()

        for n, target in enumerate(targets, 1):
            print(f"[{n}/{len(targets)}] {target['title']}")
            record = _scrape_one(session, page, target, args, cookiefile, scratch)
            if record is None or record.get("error"):
                failures.append({
                    "title": target.get("title", "untitled"),
                    "url": target["url"],
                    "error": (record or {}).get("error", "unknown failure"),
                })
                continue
            path = write_module(out_dir, record)
            entries.append({
                "title": record["title"],
                "url": record["url"],
                "file": path.name,
                "text_source": record["text_source"],
                "confidence": record["confidence"],
            })
            print(f"    -> {path.name} ({record['text_source']}, {record['confidence']} confidence)")
            time.sleep(args.delay / 1000)

    if entries or failures:
        manifest = update_manifest(out_dir, entries, failures)
        print(f"\nDone. {len(entries)} module(s) written. Manifest: {manifest}")
    else:
        print("\nNothing was written.")

    if failures:
        print(f"\n{len(failures)} module(s) produced no text -- listed under "
              f"`failures` in the manifest so they don't go missing quietly:")
        for failure in failures:
            print(f"  - {failure['title']}: {failure['error']}")
        print("  Re-run these visibly (drop --headless) to see where they stall.")


def _scrape_one(session, page, target, args, cookiefile, scratch) -> dict | None:
    session.capture.reset()
    if not _goto(page, target["url"]):
        detail = getattr(page, "_last_goto_error", "unknown error")
        print(f"    ! failed to open: {detail}")
        return {"error": f"failed to open: {detail}", **_stub(target)}
    settle(page)

    player = launch_player(page)
    warnings: list[str] = []
    transcript = ""      # what was said: caption track or Whisper
    slide_text = ""      # what was printed on screen: OCR
    text_source = "page-text"
    confidence = "high"

    # 1. Click-through content.
    module = walk_module(player, max_slides=args.max_slides, settle_ms=args.settle)
    slides = strip_boilerplate(module.slides)
    slide_texts = [s.text for s in slides]
    if module.stopped_because and "no next" not in module.stopped_because:
        warnings.append(f"paging stopped: {module.stopped_because}")

    # 2. Video content, if the player pulled any media down.
    _try_play(player)
    player.wait_for_timeout(args.media_wait)
    captions = session.capture.by_kind("caption")
    media_assets = session.capture.by_kind("media")

    if captions and args.video_text in ("auto", "captions"):
        for asset in captions:
            raw = media.fetch_caption(session.context, asset.url)
            if raw:
                transcript = media.captions_to_text(raw)
                text_source = "captions"
                break
        if not transcript:
            warnings.append("caption tracks were advertised but could not be fetched")

    # A narrated deck carries two *different* bodies of text: what the speaker
    # says, and what's printed on the slide. Presenters say "as you can see
    # here" while the slide holds the API names and config keys, so taking
    # whichever route fires first would quietly lose half the content. We take
    # both and keep them in separate sections.
    need_media = args.video_text not in ("none",)
    if need_media and media_assets and (not transcript or args.video_text in ("whisper", "ocr")):
        video_path = media.download(
            media_assets[0].url,
            scratch / f"{_target_id(target['url'])[:12]}.mp4",
            cookiefile,
            referer=player.url,
        )
        if not video_path:
            warnings.append("found a video URL but the download failed (yt-dlp installed?)")
        else:
            info = media.probe(video_path)
            want = args.video_text

            # Narration, only if captions didn't already give us better text.
            if not transcript and info.has_audio and want in ("auto", "whisper"):
                if getattr(args, "_whisper_broken", False):
                    warnings.append("narration skipped: Whisper failed earlier in this run")
                elif media.whisper_available():
                    print("    transcribing narration (this takes a while)...")
                    try:
                        transcript = media.transcribe(video_path, args.whisper_model)
                        text_source = "whisper"
                        confidence = "medium"
                    except Exception as exc:
                        # The first run downloads model weights from Hugging
                        # Face. Plenty of corporate networks block that, and an
                        # unhandled raise here would abort the whole run and
                        # lose every module still queued behind it.
                        #
                        # Latch the failure: the HF lookup hangs ~60s before
                        # giving up, so retrying per video would waste an hour
                        # across a large batch to learn the same thing 50 times.
                        args._whisper_broken = True
                        warnings.append(f"narration transcription failed: {exc.__class__.__name__}")
                        print(f"    ! transcription failed ({exc.__class__.__name__});"
                              " skipping narration for the rest of this run")
                else:
                    warnings.append("video has narration but faster-whisper isn't installed")

            # On-slide text, in addition to whatever narration we got.
            if info.has_video and want in ("auto", "ocr"):
                if media.ocr_available():
                    print("    OCR'ing slide frames...")
                    try:
                        frames_dir = scratch / f"frames-{_target_id(target['url'])[:12]}"
                        frames = media.extract_keyframes(video_path, frames_dir)
                        slide_text = media.ocr_frames(frames)
                        if slide_text:
                            warnings.append(
                                "the slide-text section came from OCR — verify names, "
                                "numbers and acronyms against the source"
                            )
                    except Exception as exc:
                        warnings.append(f"slide OCR failed: {exc.__class__.__name__}")
                        print(f"    ! OCR failed ({exc.__class__.__name__}), continuing")
                elif not transcript:
                    warnings.append("silent slide video but tesseract/pytesseract isn't installed")

            if not args.keep_video:
                video_path.unlink(missing_ok=True)

    if not slide_texts and not transcript and not slide_text:
        # Be permissive here: at this point anything beats nothing.
        fallback = frame_texts(player, min_chars=10)
        if fallback:
            slide_texts = [t for _, t in fallback]
            warnings.append("only captured a single static screen; module may not have loaded")
            confidence = "low"
        else:
            reason = "no text extracted"
            if media_assets:
                reason += " (video was found but produced no transcript)"
            print(f"    ! {reason}")
            if player is not page:
                player.close()
            return {"error": reason, "warnings": warnings, **_stub(target)}

    if slide_text:
        text_source = f"{text_source}+ocr" if transcript else "ocr"

    if player is not page:
        player.close()

    return {
        "id": _target_id(target["url"]),
        "title": target.get("title") or module.title or "untitled",
        "url": target["url"],
        "kind": target.get("kind", "unknown"),
        "slides": slide_texts,
        "transcript": transcript,
        "slide_text": slide_text,
        "text_source": text_source,
        "confidence": confidence,
        "warnings": warnings,
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="csod-scrape", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default=str(DEFAULT_PROFILE),
                        help="browser profile directory holding your session")
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="log into CSOD by hand and save the session")
    p_login.add_argument("--url", help="your CSOD home page, e.g. https://tenant.csod.com")
    p_login.set_defaults(func=cmd_login)

    p_disc = sub.add_parser("discover", help="crawl listing pages into a reviewable targets file")
    p_disc.add_argument("--listing", action="append", help="listing URL (repeatable)")
    p_disc.add_argument("--listing-file", help="file with one listing URL per line")
    p_disc.add_argument("--out", default=str(DEFAULT_TARGETS))
    p_disc.add_argument("--headless", action="store_true")
    p_disc.add_argument("--delay", type=int, default=1500, help="ms between listing pages")
    p_disc.set_defaults(func=cmd_discover)

    p_probe = sub.add_parser("probe", help="report what each selected module contains")
    p_probe.add_argument("--targets", default=str(DEFAULT_TARGETS))
    p_probe.add_argument("--limit", type=int, default=10**6)
    p_probe.add_argument("--sample-seconds", type=int, default=60)
    p_probe.add_argument("--work-dir", default="./.work")
    p_probe.add_argument("--media-wait", type=int, default=6000, help="ms to wait for media URLs")
    p_probe.add_argument("--delay", type=int, default=1500)
    p_probe.set_defaults(func=cmd_probe)

    p_scr = sub.add_parser("scrape", help="extract text and write Markdown")
    p_scr.add_argument("--targets", default=str(DEFAULT_TARGETS))
    p_scr.add_argument("--out", default=str(DEFAULT_OUT))
    p_scr.add_argument("--limit", type=int, default=10**6)
    p_scr.add_argument("--headless", action="store_true")
    p_scr.add_argument("--video-text", choices=["auto", "captions", "whisper", "ocr", "none"],
                       default="auto", help="how to get text out of videos")
    p_scr.add_argument("--whisper-model", default="small", metavar="NAME_OR_PATH",
                       help="tiny|base|small|medium|large-v3, or a path to an "
                            "already-downloaded model directory (useful if your "
                            "network blocks huggingface.co)")
    p_scr.add_argument("--max-slides", type=int, default=200)
    p_scr.add_argument("--settle", type=int, default=900, help="ms to wait after each click")
    p_scr.add_argument("--media-wait", type=int, default=6000)
    p_scr.add_argument("--delay", type=int, default=2000, help="ms between modules")
    p_scr.add_argument("--work-dir", default="./.work")
    p_scr.add_argument("--keep-video", action="store_true", help="don't delete downloaded video")
    p_scr.set_defaults(func=cmd_scrape)

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
