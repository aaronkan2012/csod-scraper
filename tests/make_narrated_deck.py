"""Build a narrated slide deck fixture: spoken words and on-slide words differ.

That disjointness is the point. It's what a real narrated PowerPoint looks like
-- the presenter says "notice the settings on this slide" while the slide holds
the actual config keys -- and it's what proves the scraper has to capture both
routes rather than whichever one fires first.

Needs macOS `say` for the narration. Skipped automatically elsewhere.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

# Deliberately share no vocabulary with NARRATION below.
SLIDES = [
    "Kafka Streams Configuration\n\nprocessing.guarantee = exactly_once_v2",
    "State Stores\n\nRocksDB backs every stateful operation",
    "Threading\n\nnum.stream.threads = 4",
]

NARRATION = (
    "Welcome to this module. "
    "Please review the values displayed on each slide carefully. "
    "These details matter a great deal in production. "
    "Thank you for your time today."
)

FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
]


def build(out_path: Path) -> Path | None:
    """Render the fixture, or return None if this platform can't build it."""
    if out_path.exists():
        return out_path
    if not shutil.which("say"):
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None

    work = out_path.parent / "_narrated_build"
    work.mkdir(parents=True, exist_ok=True)

    font_path = next((f for f in FONT_CANDIDATES if Path(f).exists()), None)
    for i, body in enumerate(SLIDES):
        img = Image.new("RGB", (1280, 720), "white")
        draw = ImageDraw.Draw(img)
        # Big, high-contrast text: OCR of a downscaled screen recording is
        # exactly where tesseract struggles, so don't handicap it artificially.
        font = ImageFont.truetype(font_path, 54) if font_path else ImageFont.load_default()
        draw.multiline_text((80, 200), body, fill="black", font=font, spacing=30)
        img.save(work / f"slide{i}.png")

    narration_aiff = work / "narration.aiff"
    subprocess.run(["say", "-o", str(narration_aiff), NARRATION], check=True)

    # 3 seconds per slide, then mux the narration over the top.
    concat = work / "concat.txt"
    concat.write_text(
        "".join(f"file '{work / f'slide{i}.png'}'\nduration 3\n" for i in range(len(SLIDES)))
        + f"file '{work / f'slide{len(SLIDES) - 1}.png'}'\n"
    )
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat),
         "-i", str(narration_aiff), "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-r", "10", "-shortest", str(out_path)],
        check=True,
    )
    shutil.rmtree(work, ignore_errors=True)
    return out_path


if __name__ == "__main__":
    target = Path(__file__).resolve().parent / "fixture" / "narrated_deck.mp4"
    print(build(target) or "could not build (needs macOS `say` + Pillow)")
