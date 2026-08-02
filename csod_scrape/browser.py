"""Persistent-profile browser session plus passive network capture.

The scraper never sees your password. We launch Chrome against a directory on
disk that keeps its cookies between runs; you log in through SSO by hand once
and every later run reuses that profile.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, Response, sync_playwright

MEDIA_SUFFIXES = (".mp4", ".m3u8", ".webm", ".mp3", ".m4a", ".mpd", ".f4m")
CAPTION_SUFFIXES = (".vtt", ".srt", ".ttml", ".dfxp")


@dataclass
class CapturedAsset:
    """A media or caption file the page pulled down while we watched."""

    url: str
    kind: str  # "media" | "caption"
    content_type: str
    frame_url: str


class NetworkCapture:
    """Records media/caption URLs requested by the page and every iframe.

    CSOD wraps course content in nested iframes served from content CDNs, and
    the player URL is rarely in the page HTML. Watching the network is far more
    robust than trying to reverse-engineer whichever player the tenant uses.
    """

    def __init__(self) -> None:
        self.assets: list[CapturedAsset] = []
        self._seen: set[str] = set()

    def attach(self, context: BrowserContext) -> None:
        context.on("response", self._on_response)

    def reset(self) -> None:
        self.assets.clear()
        self._seen.clear()

    def _on_response(self, response: Response) -> None:
        try:
            raw_url = response.url
            headers = response.headers or {}
        except Exception:
            return  # response object can go stale when a frame detaches

        if raw_url in self._seen or raw_url.startswith(("data:", "blob:")):
            return

        path = raw_url.split("?")[0].lower()
        ctype = headers.get("content-type", "").lower()

        if path.endswith(CAPTION_SUFFIXES) or "vtt" in ctype or "ttml" in ctype:
            kind = "caption"
        elif (
            path.endswith(MEDIA_SUFFIXES)
            or ctype.startswith(("video/", "audio/"))
            or "mpegurl" in ctype
            or "dash+xml" in ctype
        ):
            kind = "media"
        else:
            return

        self._seen.add(raw_url)
        frame_url = ""
        try:
            if response.frame:
                frame_url = response.frame.url
        except Exception:
            pass
        self.assets.append(CapturedAsset(raw_url, kind, ctype, frame_url))

    def by_kind(self, kind: str) -> list[CapturedAsset]:
        return [a for a in self.assets if a.kind == kind]


class Session:
    """A logged-in browser you can hand to the discover/scrape steps.

    Use as a context manager:

        with Session(Path("./profile")) as s:
            page = s.new_page()
    """

    def __init__(
        self,
        profile_dir: Path,
        headless: bool = False,
        slow_mo_ms: int = 0,
    ) -> None:
        self.profile_dir = Path(profile_dir).expanduser().resolve()
        self.headless = headless
        self.slow_mo_ms = slow_mo_ms
        self._pw = None
        self.context: BrowserContext | None = None
        self.capture = NetworkCapture()

    def __enter__(self) -> "Session":
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        launch_kwargs = dict(
            user_data_dir=str(self.profile_dir),
            headless=self.headless,
            slow_mo=self.slow_mo_ms,
            viewport={"width": 1440, "height": 900},
            accept_downloads=True,
        )
        # Real Chrome keeps corporate SSO (Okta / Entra) happy far more often
        # than the bundled Chromium does. Fall back if Chrome isn't installed.
        try:
            self.context = self._pw.chromium.launch_persistent_context(
                channel="chrome", **launch_kwargs
            )
        except Exception:
            self.context = self._pw.chromium.launch_persistent_context(**launch_kwargs)

        self.context.set_default_timeout(30_000)
        self.capture.attach(self.context)
        return self

    def __exit__(self, *exc) -> None:
        try:
            if self.context:
                self.context.close()
        finally:
            if self._pw:
                self._pw.stop()

    def new_page(self) -> Page:
        assert self.context is not None, "Session not started"
        pages = self.context.pages
        return pages[0] if pages else self.context.new_page()

    def export_cookies(self, path: Path) -> Path:
        """Write cookies in Netscape format so yt-dlp can fetch signed media.

        The file is a live credential for your LMS session. It is written with
        owner-only permissions and lives beside the profile, which .gitignore
        already excludes. Delete it when you're done.
        """
        assert self.context is not None
        lines = [
            "# Netscape HTTP Cookie File",
            "# Written by csod-scraper. Treat as a secret; delete when finished.",
        ]
        for c in self.context.cookies():
            domain = c.get("domain", "")
            include_sub = "TRUE" if domain.startswith(".") else "FALSE"
            secure = "TRUE" if c.get("secure") else "FALSE"
            expires = int(c.get("expires") or 0)
            if expires <= 0:
                expires = int(time.time()) + 86_400  # session cookie
            lines.append(
                "\t".join(
                    [
                        domain,
                        include_sub,
                        c.get("path", "/"),
                        secure,
                        str(expires),
                        c.get("name", ""),
                        c.get("value", ""),
                    ]
                )
            )
        path = Path(path)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.chmod(0o600)
        return path


def settle(page: Page, quiet_ms: int = 1200, timeout_ms: int = 15_000) -> None:
    """Wait for the page to stop changing.

    `networkidle` alone is unreliable on SCORM players that poll the LMS, so we
    also give the DOM a moment to stop mutating.
    """
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except Exception:
        pass
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass
    page.wait_for_timeout(quiet_ms)
