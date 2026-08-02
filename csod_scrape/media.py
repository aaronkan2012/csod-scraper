"""Getting text out of videos.

Three routes, tried best-first, because they differ enormously in quality:

  1. Caption track (.vtt/.srt) served by the player  -> perfect text, instant.
  2. Audio transcription (faster-whisper)            -> very good, slow-ish.
  3. OCR of slide frames (ffmpeg + tesseract)        -> last resort, noisy,
                                                        but the only option for
                                                        silent slide videos.

Only route 1 works out of the box. Routes 2 and 3 need optional installs; the
`probe` command tells you which ones you actually need.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

TIMESTAMP_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?[.,]\d{1,3}\s*-->")
CUE_ID_RE = re.compile(r"^\d+$")
TAG_RE = re.compile(r"<[^>]+>")


def have(binary: str) -> bool:
    return shutil.which(binary) is not None


def ytdlp_command() -> list[str] | None:
    """How to invoke yt-dlp, or None if it isn't installed.

    Prefers `python -m yt_dlp` because pip installs the console script into the
    venv's bin/, which is *not* on PATH unless you've activated the venv --
    running `./venv/bin/python -m csod_scrape` would otherwise silently fail to
    find it.
    """
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        pass
    path = shutil.which("yt-dlp")
    return [path] if path else None


# --------------------------------------------------------------------------
# 1. Caption tracks
# --------------------------------------------------------------------------

def captions_to_text(raw: str) -> str:
    """Flatten WebVTT/SRT into prose, dropping timings and repeated cues.

    Rolling captions repeat each line as new words scroll in, so consecutive
    duplicates get collapsed.
    """
    lines: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.upper().startswith(("WEBVTT", "NOTE ", "STYLE", "REGION")):
            continue
        if TIMESTAMP_RE.match(s) or CUE_ID_RE.match(s):
            continue
        s = TAG_RE.sub("", s).strip()
        if not s:
            continue
        if lines and lines[-1] == s:
            continue
        lines.append(s)

    # Re-wrap into sentences; caption files break lines at arbitrary widths.
    text = " ".join(lines)
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"(?<=[.!?]) (?=[A-Z])", "\n", text).strip()


def fetch_caption(context, url: str) -> str | None:
    """Download a caption file using the browser's own session cookies."""
    try:
        resp = context.request.get(url, timeout=30_000)
        if not resp.ok:
            return None
        return resp.text()
    except Exception:
        return None


# --------------------------------------------------------------------------
# Download + probe
# --------------------------------------------------------------------------

@dataclass
class MediaInfo:
    path: Path | None
    duration_s: float = 0.0
    has_audio: bool = False
    has_video: bool = False
    error: str = ""


def download(
    url: str,
    out_path: Path,
    cookiefile: Path | None,
    max_seconds: int | None = None,
    referer: str | None = None,
) -> Path | None:
    """Fetch a video/audio URL with yt-dlp (handles HLS, DASH and plain MP4).

    `max_seconds` grabs only the opening slice, which is what `probe` uses to
    answer "does this thing even have narration?" without pulling gigabytes off
    the work network.
    """
    base = ytdlp_command()
    if base is None:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        *base,
        "--no-playlist",
        "--no-warnings",
        "--retries", "3",
        "--concurrent-fragments", "4",
        "-o", str(out_path),
    ]
    if cookiefile and cookiefile.exists():
        cmd += ["--cookies", str(cookiefile)]
    if referer:
        cmd += ["--referer", referer]
    if max_seconds:
        cmd += ["--download-sections", f"*0-{max_seconds}", "--force-keyframes-at-cuts"]
    cmd.append(url)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if result.returncode != 0:
        return None
    if out_path.exists():
        return out_path
    # yt-dlp may have picked a different container extension.
    matches = sorted(out_path.parent.glob(out_path.stem + ".*"))
    return matches[0] if matches else None


def probe(path: Path) -> MediaInfo:
    """ffprobe a downloaded file: how long is it, does it even have audio?"""
    if not have("ffprobe"):
        return MediaInfo(path, error="ffprobe not installed")
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        return MediaInfo(path, error="ffprobe failed")
    data = json.loads(result.stdout or "{}")
    streams = data.get("streams", [])
    return MediaInfo(
        path=path,
        duration_s=float(data.get("format", {}).get("duration", 0) or 0),
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
        has_video=any(s.get("codec_type") == "video" for s in streams),
    )


# --------------------------------------------------------------------------
# 2. Audio transcription
# --------------------------------------------------------------------------

def whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except ImportError:
        return False


def transcribe(path: Path, model_size: str = "small") -> str:
    """Transcribe narration. First call downloads the model (a few hundred MB)."""
    from faster_whisper import WhisperModel

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _info = model.transcribe(str(path), vad_filter=True)
    chunks = [seg.text.strip() for seg in segments if seg.text.strip()]
    return "\n".join(chunks)


# --------------------------------------------------------------------------
# 3. OCR of slide frames
# --------------------------------------------------------------------------

def ocr_available() -> bool:
    if not have("tesseract"):
        return False
    try:
        import pytesseract  # noqa: F401
        return True
    except ImportError:
        return False


def extract_keyframes(
    video: Path,
    out_dir: Path,
    sample_fps: float = 1.0,
    max_frames: int = 400,
) -> list[Path]:
    """Pull roughly one frame per slide, so OCR isn't run hundreds of times.

    Uses `mpdecimate` (drop near-duplicate frames) rather than ffmpeg's scene
    detection. Scene detection was measured on a 3-slide test deck and caught
    only one of the two hard cuts at every threshold from 0.0 to 0.4, and by
    construction it can never fire on frame 0, so the title slide was always
    lost. mpdecimate returned exactly 3 frames for the same deck.

    `sample_fps` throttles input first: slides sit on screen for many seconds,
    so 1 fps loses nothing on a real deck and keeps a 40-minute video cheap.
    `max_frames` is the backstop for video that isn't really slides (animation
    or live footage), where every frame legitimately differs.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    # frac=0.05 keeps a frame when even ~5% of blocks changed, which is what a
    # bullet appearing on an otherwise identical slide looks like.
    vf = f"fps={sample_fps},mpdecimate=hi=1152:lo=320:frac=0.05"
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(video),
        "-vf", vf, "-vsync", "vfr",
        str(out_dir / "slide_%05d.png"),
    ]
    subprocess.run(cmd, capture_output=True, text=True, timeout=3600)

    frames = sorted(out_dir.glob("slide_*.png"))
    if len(frames) > max_frames:
        # Keep an evenly spaced subset rather than truncating, so we still
        # cover the end of the module.
        step = len(frames) / max_frames
        keep = {frames[int(i * step)] for i in range(max_frames)}
        for frame in frames:
            if frame not in keep:
                frame.unlink(missing_ok=True)
        frames = sorted(keep)
    return frames


def ocr_frames(frames: list[Path], min_chars: int = 25) -> str:
    """OCR each keyframe, dropping frames whose text repeats the previous one."""
    import pytesseract
    from PIL import Image

    blocks: list[str] = []
    previous_words: set[str] = set()
    for frame in frames:
        try:
            text = pytesseract.image_to_string(Image.open(frame))
        except Exception:
            continue
        text = re.sub(r"[ \t]+", " ", text).strip()
        if len(text) < min_chars:
            continue
        words = set(re.findall(r"\w+", text.lower()))
        if words and previous_words:
            overlap = len(words & previous_words) / len(words)
            if overlap > 0.85:  # same slide, builds/animation
                continue
        previous_words = words
        blocks.append(text)
    return "\n\n---\n\n".join(blocks)
