"""Enumerate candidate training modules from CSOD listing pages.

This only ever produces a *candidate file* for you to review. Nothing is
scraped until you edit that file and flip items to `scrape: true`. Anything
that looks assigned, required or due gets flagged and defaults to false, so a
mandatory training can't be swept up by accident.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

from playwright.sync_api import Page

from .browser import settle

# CSOD learning-object deep links, across the old and new UIs.
LO_PATTERNS = [
    re.compile(r"/ui/lms-learning-details/app/(?P<kind>\w+)/(?P<id>[0-9a-f-]{8,})", re.I),
    re.compile(r"/DeepLink/ProcessRedirect\.aspx\?[^\"']*\blo=(?P<id>[0-9a-f-]{8,})", re.I),
    re.compile(r"/phnx/driver\.aspx\?[^\"']*\bLOID=(?P<id>[0-9a-f-]{8,})", re.I),
    re.compile(r"/ui/lms-learner-playlist/[^\"'?#]+", re.I),
]

MANDATORY_RE = re.compile(
    r"\b(required|mandatory|assigned|due\s|past due|overdue|compliance|"
    r"annual|certification|attestation)\b",
    re.I,
)

JS_HARVEST = """
() => {
  const rows = [];
  for (const a of document.querySelectorAll('a[href]')) {
    const href = a.getAttribute('href') || '';
    if (!href || href.startsWith('javascript:')) continue;
    // Walk up to the card/row that holds this link's status badges, but stop
    // before reaching a container that holds *other* rows. A fixed number of
    // hops is wrong: on a compact list four levels lands on <body>, and then
    // every item inherits the whole page's text and looks "Required".
    let ctx = a;
    for (let i = 0; i < 6; i++) {
      const p = ctx.parentElement;
      if (!p || p === document.body) break;
      // >3 links or a lot of text means we've climbed into the list itself.
      if (p.querySelectorAll('a[href]').length > 3) break;
      if ((p.innerText || '').length > 500) break;
      ctx = p;
    }
    rows.push({
      href,
      linkText: (a.innerText || a.getAttribute('aria-label') || '').trim(),
      rowText: (ctx.innerText || '').trim().slice(0, 600),
    });
  }
  return rows;
}
"""

LOAD_MORE_RE = re.compile(r"^\s*(load more|show more|view more|more results|next)\s*$", re.I)


@dataclass
class Candidate:
    title: str
    url: str
    kind: str = "unknown"
    source: str = ""
    looks_mandatory: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "url": self.url,
            "kind": self.kind,
            "source": self.source,
            "looks_mandatory": self.looks_mandatory,
            # The whole point of the review step: you opt each item in.
            "scrape": False,
            "notes": self.notes,
        }


def _classify(url: str) -> str:
    for pattern in LO_PATTERNS:
        match = pattern.search(url)
        if match and "kind" in (match.groupdict() or {}):
            return (match.group("kind") or "unknown").lower()
    if "playlist" in url.lower():
        return "playlist"
    return "unknown"


def _is_learning_object(url: str) -> bool:
    return any(p.search(url) for p in LO_PATTERNS)


def _auto_load(page: Page, max_clicks: int = 15, pause_ms: int = 800) -> None:
    """Scroll and click 'load more' until the list stops growing."""
    previous_height = -1
    for _ in range(max_clicks):
        page.mouse.wheel(0, 20_000)
        page.wait_for_timeout(pause_ms)

        clicked = False
        for role in ("button", "link"):
            try:
                candidates = page.get_by_role(role)
                count = min(candidates.count(), 40)
            except Exception:
                continue
            for i in range(count):
                try:
                    loc = candidates.nth(i)
                    if not loc.is_visible():
                        continue
                    if LOAD_MORE_RE.match((loc.inner_text() or "").strip()):
                        loc.click(timeout=3_000)
                        page.wait_for_timeout(pause_ms)
                        clicked = True
                        break
                except Exception:
                    continue
            if clicked:
                break

        height = page.evaluate("() => document.body.scrollHeight")
        if not clicked and height == previous_height:
            return
        previous_height = height


def discover(page: Page, listing_urls: list[str], polite_delay_ms: int = 1500) -> list[Candidate]:
    """Visit each listing page and collect every learning-object link found."""
    found: dict[str, Candidate] = {}

    for listing_url in listing_urls:
        try:
            page.goto(listing_url, wait_until="domcontentloaded")
        except Exception as exc:
            print(f"  ! could not open {listing_url}: {type(exc).__name__}")
            continue
        settle(page)
        _auto_load(page)

        base = page.url
        try:
            rows = page.evaluate(JS_HARVEST) or []
        except Exception:
            rows = []

        for row in rows:
            absolute = urljoin(base, row["href"])
            if not _is_learning_object(absolute):
                continue
            if urlparse(absolute).netloc != urlparse(base).netloc:
                continue

            title = row["linkText"].strip()
            if not title and row["rowText"]:
                title = row["rowText"].splitlines()[0]
            title = (title or "untitled").strip()[:200]
            mandatory = bool(MANDATORY_RE.search(row["rowText"]))

            existing = found.get(absolute)
            if existing:
                existing.looks_mandatory = existing.looks_mandatory or mandatory
                continue

            notes = []
            if mandatory:
                match = MANDATORY_RE.search(row["rowText"])
                notes.append(f"row text matched '{match.group(0)}' — check before scraping")

            found[absolute] = Candidate(
                title=title,
                url=absolute,
                kind=_classify(absolute),
                source=listing_url,
                looks_mandatory=mandatory,
                notes=notes,
            )

        page.wait_for_timeout(polite_delay_ms)

    return sorted(found.values(), key=lambda c: (c.looks_mandatory, c.title.lower()))
