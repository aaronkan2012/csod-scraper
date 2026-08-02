"""Text extraction from click-through modules.

Everything here works off the DOM and the accessibility tree, never screen
coordinates. That is deliberate: SCORM players (Storyline, Rise, Captivate,
Lectora) reflow their controls depending on window size and slide layout, so
clicking at an (x, y) is exactly the thing that breaks. Asking the page for
"the element whose accessible name is Next" does not drift.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from playwright.sync_api import Frame, Page

from .browser import settle

# Player-specific "next" controls, most specific first.
NEXT_SELECTORS = [
    '[data-ref="next"]',                      # Articulate Storyline
    'button[data-testid="next-button"]',      # Articulate Rise
    ".slide-nav-next, .nav-next, .next-slide",
    "#next, #btnNext, #playerNext",
    '[class*="cpNext"], [id*="cpNext"]',      # Adobe Captivate
    'a[title="Next" i], button[title="Next" i]',
    '[aria-label="Next" i], [aria-label="Next slide" i], [aria-label="Continue" i]',
]

# Accessible-name match, used after the selectors above miss.
NEXT_NAME_RE = re.compile(
    r"^\s*(next|next slide|next page|continue|proceed|forward|start|begin|"
    r"get started|→|›|»|>>)\s*$",
    re.I,
)

# Never click these, even if something above matches them.
FORBIDDEN_NAME_RE = re.compile(
    r"(submit|finish|complete|mark complete|exit|close|sign out|log ?out|"
    r"delete|remove|withdraw|unregister|drop|request|purchase|buy|enroll|"
    r"register|assign|share|email|print|rate|评价)",
    re.I,
)

JS_FRAME_TEXT = """
() => {
  const bad = new Set(['SCRIPT','STYLE','NOSCRIPT','svg']);
  const parts = [];
  const body = document.body;
  if (!body) return { text: '', title: document.title || '' };
  parts.push(body.innerText || '');
  // Slide decks often carry meaning in alt text and aria labels only.
  for (const img of document.querySelectorAll('img[alt]')) {
    const a = (img.getAttribute('alt') || '').trim();
    if (a.length > 3) parts.push('[image] ' + a);
  }
  // Storyline/Rise keep speaker notes in an off-screen panel.
  for (const n of document.querySelectorAll(
      '[class*="notes" i], [class*="transcript" i], [data-ref="notes"]')) {
    const t = (n.innerText || '').trim();
    if (t.length > 20) parts.push('[notes] ' + t);
  }
  return { text: parts.join('\\n'), title: document.title || '' };
}
"""


LAUNCH_NAME_RE = re.compile(
    r"^\s*(launch|open( curriculum| training| content)?|view training|"
    r"start( course| training)?|resume|play)\s*$",
    re.I,
)


@dataclass
class Slide:
    index: int
    frame_url: str
    text: str


@dataclass
class ModuleText:
    title: str
    slides: list[Slide] = field(default_factory=list)
    clicked: int = 0
    stopped_because: str = ""


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _fingerprint(text: str) -> str:
    return hashlib.sha1(_norm(text).lower().encode("utf-8")).hexdigest()


def frame_texts(page: Page, min_chars: int = 40) -> list[tuple[str, str]]:
    """(frame_url, text) for every frame carrying a meaningful amount of text."""
    out: list[tuple[str, str]] = []
    for frame in page.frames:
        try:
            result = frame.evaluate(JS_FRAME_TEXT)
        except Exception:
            continue  # frame detached or cross-origin without access
        text = (result or {}).get("text", "")
        if len(_norm(text)) >= min_chars:
            out.append((frame.url, text))
    return out


def _find_next(page: Page):
    """Return a clickable 'next' handle, or None when the module is over."""
    for frame in page.frames:
        for selector in NEXT_SELECTORS:
            try:
                loc = frame.locator(selector).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                if loc.is_disabled():
                    continue
                name = _norm(loc.get_attribute("aria-label") or loc.inner_text() or "")
                if FORBIDDEN_NAME_RE.search(name):
                    continue
                return loc
            except Exception:
                continue

    # Fall back to the accessibility tree.
    for frame in page.frames:
        for role in ("button", "link"):
            try:
                candidates = frame.get_by_role(role)
                count = min(candidates.count(), 60)
            except Exception:
                continue
            for i in range(count):
                try:
                    loc = candidates.nth(i)
                    if not loc.is_visible() or loc.is_disabled():
                        continue
                    name = _norm(loc.get_attribute("aria-label") or loc.inner_text() or "")
                    if not name or FORBIDDEN_NAME_RE.search(name):
                        continue
                    if NEXT_NAME_RE.match(name):
                        return loc
                except Exception:
                    continue
    return None


def launch_player(page: Page, timeout_ms: int = 20_000) -> Page:
    """Click the details page's Launch/Open button and return the player page.

    CSOD usually opens content in a popup window. If one appears we return it;
    otherwise the player took over the current tab and we return that.

    Note this is the step that tells the LMS you opened the module — see the
    README's note about progress tracking.
    """
    assert page.context is not None
    for role in ("button", "link"):
        try:
            candidates = page.get_by_role(role)
            count = min(candidates.count(), 40)
        except Exception:
            continue
        for i in range(count):
            try:
                loc = candidates.nth(i)
                if not loc.is_visible() or loc.is_disabled():
                    continue
                name = _norm(loc.get_attribute("aria-label") or loc.inner_text() or "")
                if not name or FORBIDDEN_NAME_RE.search(name):
                    continue
                if not LAUNCH_NAME_RE.match(name):
                    continue
                try:
                    with page.context.expect_page(timeout=timeout_ms) as popup:
                        loc.click(timeout=5_000)
                    player = popup.value
                    settle(player)
                    return player
                except Exception:
                    # No popup: content most likely loaded in place.
                    settle(page)
                    return page
            except Exception:
                continue
    return page


def walk_module(
    page: Page,
    max_slides: int = 200,
    settle_ms: int = 900,
    stall_limit: int = 3,
) -> ModuleText:
    """Page through a click-through module, collecting the text of each screen.

    Stops on: no next control, repeated identical screens, or max_slides.
    """
    settle(page)
    module = ModuleText(title=_norm(page.title()))
    seen: set[str] = set()
    stalls = 0

    for step in range(max_slides):
        captured_any = False
        for frame_url, text in frame_texts(page):
            fp = _fingerprint(text)
            if fp in seen:
                continue
            seen.add(fp)
            module.slides.append(Slide(len(module.slides), frame_url, text))
            captured_any = True

        stalls = 0 if captured_any else stalls + 1
        if stalls >= stall_limit:
            module.stopped_because = "screen stopped changing"
            break

        nxt = _find_next(page)
        if nxt is None:
            module.stopped_because = "no next control found"
            break

        try:
            nxt.click(timeout=5_000)
            module.clicked += 1
        except Exception as exc:
            module.stopped_because = f"click failed: {type(exc).__name__}"
            break

        page.wait_for_timeout(settle_ms)
    else:
        module.stopped_because = f"hit max_slides ({max_slides})"

    return module


def _boilerplate_key(line: str) -> str:
    """Normalise a line so near-identical chrome collapses to one key.

    Digits become '#' because footers almost always carry a counter --
    "Slide 3 of 12 | Acme Confidential" is the same chrome on every screen but
    a different string each time, so plain equality never catches it.
    """
    return re.sub(r"\d+", "#", _norm(line).lower())


def strip_boilerplate(slides: list[Slide], threshold: float = 0.6) -> list[Slide]:
    """Drop lines that show up on most screens (nav chrome, footers, progress).

    Cheaper and more reliable than maintaining per-player selector blocklists.
    """
    if len(slides) < 4:
        return slides

    counts: dict[str, int] = {}
    for s in slides:
        for key in {_boilerplate_key(l) for l in s.text.splitlines() if _norm(l)}:
            counts[key] = counts.get(key, 0) + 1

    cutoff = max(2, int(len(slides) * threshold))
    # The length cap keeps a genuinely repeated paragraph of content from being
    # mistaken for chrome; real boilerplate is short.
    common = {key for key, n in counts.items() if n >= cutoff and len(key) < 120}

    cleaned: list[Slide] = []
    for s in slides:
        kept = [
            l for l in s.text.splitlines()
            if _norm(l) and _boilerplate_key(l) not in common
        ]
        if kept:
            cleaned.append(Slide(s.index, s.frame_url, "\n".join(kept)))
    return cleaned
