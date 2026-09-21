"""Incrementally create Whisper source assets for every MP4 in one course folder."""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from pathlib import Path

WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
LOGGER = logging.getLogger("transcribe_course_videos")


def setup_logging(course_label: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LOGGER.setLevel(logging.INFO)
    LOGGER.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_DIR / f"transcribe_course_videos_{course_label}.log", encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        LOGGER.addHandler(handler)


def transcript_dir(video: Path) -> Path:
    """Keep each source directory's generated assets in its _generated child."""
    return video.parent / "_generated" / "transcripts"


def main() -> None:
    parser = argparse.ArgumentParser(description="Incrementally transcribe every MP4 in a course folder with MLX Whisper.")
    parser.add_argument("--course-dir", required=True, type=Path)
    parser.add_argument("--course-label", required=True)
    args = parser.parse_args()

    course_dir = args.course_dir.resolve()
    setup_logging(args.course_label)
    videos = sorted(path for path in course_dir.rglob("*.mp4") if not path.name.endswith(".bilingual-subtitled.mp4"))
    LOGGER.info("Start course=%s videos=%s", args.course_label, len(videos))
    completed = failed = skipped = 0
    script = Path(__file__).with_name("transcribe_video_audio.py")
    for index, video in enumerate(videos, start=1):
        output_dir = transcript_dir(video)
        transcript = output_dir / f"{video.stem}.json"
        if transcript.exists() and transcript.stat().st_size > 0:
            skipped += 1
            LOGGER.info("Cached %s/%s video=%s", index, len(videos), video.name)
            continue
        LOGGER.info("Transcribe %s/%s video=%s", index, len(videos), video.name)
        result = subprocess.run(
            [sys.executable, str(script), str(video), "--course-label", args.course_label, "--output-dir", str(output_dir), "--formats", "json,srt,md"],
            text=True,
            capture_output=True,
        )
        if result.returncode == 0 and transcript.exists() and transcript.stat().st_size > 0:
            completed += 1
            LOGGER.info("Completed video=%s", video.name)
        else:
            failed += 1
            LOGGER.error("Failed video=%s stderr=%s", video.name, result.stderr[-1200:])
    LOGGER.info("Finished videos=%s completed=%s cached=%s failed=%s", len(videos), completed, skipped, failed)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
