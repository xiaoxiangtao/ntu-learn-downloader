"""Tidy a course's videos/_generated tree once subtitle translation is confirmed complete.

Keeps subtitles/ down to the two final deliverables per video (.bilingual.srt, .en.srt);
everything else the pipeline produced along the way moves into an .archive/ sibling instead
of being deleted, so intermediate/audit files stay recoverable but out of the way.

Preconditions (the caller's job, not this script's): every video's
subtitles/<basename>.translation-report.json should show unresolved_units == [] and no
subtitles/<basename>.needs-platform-translation.json should remain -- this script does not
check translation completeness, it only reorganizes what is already on disk.

Idempotent: safe to re-run on an already-organized tree (already-archived/copied files are
left alone, nothing is ever overwritten).
"""
from __future__ import annotations

import argparse
import logging
import shutil
from pathlib import Path

WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
LOGGER = logging.getLogger("organize_video_generated_outputs")

SUBTITLES_ARCHIVE_SUFFIXES = (".zh.srt", ".units.json", ".translation-report.json", ".needs-platform-translation.json")
TOP_LEVEL_ARCHIVE_DIRS = ("notes", ".pipeline", ".work")


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LOGGER.setLevel(logging.INFO)
    LOGGER.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_DIR / "organize_video_generated_outputs.log", encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        LOGGER.addHandler(handler)


def video_basename(subtitles_file: Path) -> str:
    name = subtitles_file.name
    for suffix in (".bilingual.srt", ".en.srt", *SUBTITLES_ARCHIVE_SUFFIXES):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    raise ValueError(f"unrecognized subtitles filename: {subtitles_file}")


def revision_destination(archive_dir: Path, source: Path) -> Path:
    """Return a non-destructive archive destination for a new revision.

    A subtitle may be re-rendered after an earlier version has already been
    archived. Keep both audit artifacts rather than leaving the newer process
    file in subtitles/ or overwriting the old archive copy.
    """
    direct = archive_dir / source.name
    if not direct.exists():
        return direct
    revisions_dir = archive_dir / "revisions"
    candidate = revisions_dir / source.name
    revision = 2
    while candidate.exists():
        candidate = revisions_dir / f"{source.stem}.v{revision}{source.suffix}"
        revision += 1
    return candidate


def organize_subtitles(generated_dir: Path, dry_run: bool) -> dict[str, int]:
    subtitles_dir = generated_dir / "subtitles"
    transcripts_dir = generated_dir / "transcripts"
    archive_dir = subtitles_dir / ".archive"
    counts = {"archived": 0, "en_srt_recovered": 0}
    if not subtitles_dir.is_dir():
        LOGGER.info("No subtitles/ dir under %s, nothing to organize there", generated_dir)
        return counts

    basenames = sorted({video_basename(f) for f in subtitles_dir.glob("*.bilingual.srt")})
    for basename in basenames:
        for suffix in SUBTITLES_ARCHIVE_SUFFIXES:
            source = subtitles_dir / f"{basename}{suffix}"
            if not source.exists():
                continue
            destination = revision_destination(archive_dir, source)
            if destination.parent != archive_dir:
                LOGGER.info("Archive revised %s -> %s", source.relative_to(generated_dir), destination.relative_to(generated_dir))
            else:
                LOGGER.info("Archive %s -> %s", source.relative_to(generated_dir), destination.relative_to(generated_dir))
            if not dry_run:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(destination))
            counts["archived"] += 1

        en_srt = subtitles_dir / f"{basename}.en.srt"
        legacy_srt = transcripts_dir / f"{basename}.srt"
        if not en_srt.exists() and legacy_srt.exists():
            LOGGER.info("Recovering missing .en.srt for %s from transcripts/ (legacy pipeline video)", basename)
            if not dry_run:
                shutil.copy2(str(legacy_srt), str(en_srt))
            counts["en_srt_recovered"] += 1
        elif not en_srt.exists():
            LOGGER.warning("%s has no .en.srt in subtitles/ and no fallback in transcripts/ -- left as-is", basename)
    return counts


def organize_top_level(generated_dir: Path, dry_run: bool) -> int:
    archive_dir = generated_dir / ".archive"
    moved = 0
    for name in TOP_LEVEL_ARCHIVE_DIRS:
        source = generated_dir / name
        if not source.is_dir():
            continue
        destination = archive_dir / name
        if destination.exists():
            LOGGER.info("Already archived, skipping: %s/", name)
            continue
        LOGGER.info("Archive %s/ -> %s", name, destination.relative_to(generated_dir))
        if not dry_run:
            archive_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(destination))
        moved += 1
    return moved


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generated-dir", required=True, type=Path, help="Path to a course's .../_generated directory")
    parser.add_argument("--dry-run", action="store_true", help="Log what would move without touching the filesystem")
    args = parser.parse_args()

    setup_logging()
    generated_dir = args.generated_dir.resolve()
    if not generated_dir.is_dir():
        raise FileNotFoundError(generated_dir)
    LOGGER.info("Organizing %s%s", generated_dir, " (dry run)" if args.dry_run else "")

    subtitle_counts = organize_subtitles(generated_dir, args.dry_run)
    top_level_moved = organize_top_level(generated_dir, args.dry_run)

    LOGGER.info(
        "Done: archived %s subtitle byproduct file(s), recovered %s missing .en.srt, archived %s top-level dir(s)",
        subtitle_counts["archived"], subtitle_counts["en_srt_recovered"], top_level_moved,
    )


if __name__ == "__main__":
    main()
