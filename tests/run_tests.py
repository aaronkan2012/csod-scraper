"""Self-contained test run against a local fake CSOD module.

    ./venv/bin/python tests/run_tests.py

Generates the video fixtures with ffmpeg, serves tests/fixture/ on a free port,
runs every check, then tears down. Nothing here touches your work server.

Worth re-running whenever you adjust NEXT_SELECTORS or LO_PATTERNS for your
tenant -- it catches the case where a tweak stops the walker finding slides.
"""

from __future__ import annotations

import http.server
import functools
import socket
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

FIXTURE = ROOT / "fixture"


def build_media() -> None:
    """Create the test videos: one narrated, one silent, one 3-slide deck."""
    specs = {
        "narrated.mp4": [
            "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-c:v", "libx264", "-c:a", "aac", "-shortest",
        ],
        "silent.mp4": [
            "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=10",
            "-c:v", "libx264",
        ],
        "deck.mp4": [
            "-f", "lavfi", "-i", "color=c=red:s=320x240:d=1:r=10",
            "-f", "lavfi", "-i", "color=c=green:s=320x240:d=1:r=10",
            "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=1:r=10",
            "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0",
            "-c:v", "libx264",
        ],
    }
    for name, args in specs.items():
        target = FIXTURE / name
        if target.exists():
            continue
        subprocess.run(["ffmpeg", "-y", "-v", "error", *args, str(target)], check=True)


def serve() -> tuple[str, http.server.ThreadingHTTPServer]:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FIXTURE))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.log_message = lambda *a, **k: None
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}", httpd


def main() -> int:
    build_media()
    base, httpd = serve()
    try:
        import test_extraction
        import test_resilience
        import test_video_and_discovery

        failures = []
        failures += test_extraction.run(base)
        failures += test_video_and_discovery.run(base)
        failures += test_resilience.run(base)
    finally:
        httpd.shutdown()

    print()
    if failures:
        print(f"{len(failures)} CHECK(S) FAILED: {failures}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
