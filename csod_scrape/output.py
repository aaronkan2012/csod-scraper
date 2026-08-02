"""Writing results to disk as LLM-ready Markdown."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path


def slugify(text: str, max_len: int = 70) -> str:
    slug = re.sub(r"[^\w\s-]", "", (text or "untitled").lower())
    slug = re.sub(r"[\s_-]+", "-", slug).strip("-")
    return (slug or "untitled")[:max_len]


def write_module(out_dir: Path, record: dict) -> Path:
    """Write one module as Markdown with YAML front matter.

    Front matter keeps the provenance attached to the text, so when you feed
    these into an LLM later you can still tell it which module a claim came
    from — and spot anything OCR mangled.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{slugify(record['title'])}-{record['id'][:8]}.md"

    lines = [
        "---",
        f"title: {json.dumps(record['title'])}",
        f"source_url: {json.dumps(record['url'])}",
        f"kind: {record.get('kind', 'unknown')}",
        f"text_source: {record.get('text_source', 'unknown')}",
        f"scraped_at: {record.get('scraped_at', '')}",
        f"slides_captured: {len(record.get('slides', []))}",
        f"confidence: {record.get('confidence', 'unknown')}",
        "---",
        "",
        f"# {record['title']}",
        "",
    ]

    if record.get("warnings"):
        lines.append("> **Extraction warnings**")
        for warning in record["warnings"]:
            lines.append(f"> - {warning}")
        lines.append("")

    # Narration and on-slide text are kept apart on purpose. They differ in
    # both content and reliability, and a reader (human or LLM) needs to know
    # which one a given claim came from.
    if record.get("transcript"):
        label = {
            "captions": "Narration (from the player's caption track — high fidelity)",
            "whisper": "Narration (speech-to-text — expect occasional misheard terms)",
        }.get(record.get("transcript_source") or record.get("text_source", "").split("+")[0],
              "Narration")
        lines += [f"## {label}", "", record["transcript"].strip(), ""]

    if record.get("slide_text"):
        lines += [
            "## On-slide text (OCR — lower fidelity, verify names/numbers/acronyms)",
            "",
            record["slide_text"].strip(),
            "",
        ]

    slides = record.get("slides", [])
    if slides:
        lines += ["## Screens", ""]
        for i, slide in enumerate(slides, 1):
            lines += [f"### Screen {i}", "", slide.strip(), ""]

    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def update_manifest(out_dir: Path, entries: list[dict], failures: list[dict] | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "manifest.json"
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(entries),
        "modules": entries,
        "failures": failures or [],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path
