"""Manage a resumable queue for transcript translation and learning assets."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
QUEUE_VERSION = 1


def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("manage_learning_asset_queue")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_DIR / "manage_learning_asset_queue.log", encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    except Exception:
        Path(temporary).unlink(missing_ok=True)
        raise


def queue_path(source_dir: Path) -> Path:
    return source_dir / "_generated" / ".pipeline" / "learning_asset_queue.json"


def progress_path(source_dir: Path) -> Path:
    return source_dir / "_generated" / "processing-progress.md"


@contextlib.contextmanager
def queue_lock(source_dir: Path):
    """Serialize queue read-modify-write cycles across local runtimes."""
    lock_path = source_dir / "_generated" / ".pipeline" / "learning_asset_queue.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def generated_dirs(source_dir: Path) -> dict[str, Path]:
    root = source_dir / "_generated"
    return {
        "root": root,
        "transcripts": root / "transcripts",
        "subtitles": root / "subtitles",
        "notes": root / "notes",
        "work": root / ".work",
    }


def load_queue(path: Path, source_dir: Path, course_label: str, batch_size: int) -> dict[str, Any]:
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != QUEUE_VERSION:
            raise ValueError(f"unsupported queue version: {data.get('version')}")
        return data
    return {
        "version": QUEUE_VERSION,
        "course_label": course_label,
        "source_dir": str(source_dir),
        "batch_size": batch_size,
        "updated_at": now_iso(),
        "videos": {},
    }


def load_nonempty_segments(transcript: Path) -> list[dict[str, Any]]:
    data = json.loads(transcript.read_text(encoding="utf-8"))
    segments = [item for item in data.get("segments", []) if item.get("text", "").strip()]
    if not segments:
        raise ValueError(f"transcript has no non-empty segments: {transcript}")
    return segments


def prepare_editor_input(transcript: Path, output: Path) -> int:
    segments = load_nonempty_segments(transcript)
    indexed = [
        {"index": index, "start": item["start"], "end": item["end"], "text": item["text"].strip()}
        for index, item in enumerate(segments)
    ]
    atomic_write_json(output, {"segments": indexed})
    return len(indexed)


def valid_translation_batch(path: Path, start: int | None = None, end: int | None = None) -> tuple[bool, int, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        actual_start, actual_end, values = data["start_index"], data["end_index"], data["translations"]
        valid = (
            isinstance(actual_start, int)
            and isinstance(actual_end, int)
            and actual_end >= actual_start
            and isinstance(values, list)
            and len(values) == actual_end - actual_start + 1
            and all(isinstance(item, str) and item.strip() for item in values)
            and (start is None or actual_start == start)
            and (end is None or actual_end == end)
        )
        return valid, actual_start, actual_end
    except (OSError, ValueError, KeyError, TypeError):
        return False, -1, -1


def migrate_work_files(stem: str, transcript_dir: Path, work_dir: Path, logger: logging.Logger) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    candidates = [
        transcript_dir / f"{stem}.editor-input.json",
        transcript_dir / f"{stem}.chapters.json",
        *transcript_dir.glob(f"{stem}.translation-*.json"),
    ]
    for source in candidates:
        if not source.exists():
            continue
        if source.name.endswith(".editor-input.json"):
            destination = work_dir / "editor-input.json"
        elif source.name.endswith(".chapters.json"):
            destination = work_dir / "chapters.json"
        else:
            suffix = source.name[len(stem) + 1 :]
            destination = work_dir / suffix
        if destination.exists():
            continue
        source.replace(destination)
        logger.info("Migrated work file source=%s destination=%s", source, destination)


def discover_existing_batches(work_dir: Path, segment_count: int) -> list[dict[str, Any]]:
    batches = []
    for path in work_dir.glob("translation-*.json"):
        valid, start, end = valid_translation_batch(path)
        if valid and 0 <= start <= end < segment_count:
            batches.append({"start_index": start, "end_index": end, "path": str(path)})
    return sorted(batches, key=lambda item: (item["start_index"], item["end_index"]))


def build_batch_plan(existing: list[dict[str, Any]], segment_count: int, batch_size: int) -> list[dict[str, Any]]:
    by_start = {item["start_index"]: item for item in existing}
    plan, cursor = [], 0
    while cursor < segment_count:
        if cursor in by_start:
            item = by_start[cursor]
            plan.append(item)
            cursor = item["end_index"] + 1
            continue
        next_existing = min((start for start in by_start if start > cursor), default=segment_count)
        end = min(cursor + batch_size - 1, next_existing - 1, segment_count - 1)
        plan.append({"start_index": cursor, "end_index": end})
        cursor = end + 1
    return plan


def lease_state(previous: dict[str, Any] | None, completed: bool, max_attempts: int, retry_failed: bool) -> dict[str, Any]:
    if completed:
        return {"status": "completed", "attempts": (previous or {}).get("attempts", 0)}
    previous = previous or {}
    if retry_failed and (previous.get("status") == "failed" or previous.get("attempts", 0) >= max_attempts):
        previous = {}
    expires = parse_time(previous.get("lease_expires_at"))
    if previous.get("status") == "claimed" and expires and expires > datetime.now(timezone.utc):
        return {
            "status": "claimed",
            "attempts": previous.get("attempts", 0),
            "claimed_at": previous.get("claimed_at"),
            "lease_expires_at": previous.get("lease_expires_at"),
        }
    if previous.get("attempts", 0) >= max_attempts:
        return {"status": "failed", "attempts": previous.get("attempts", 0), "last_error": previous.get("last_error", "worker lease expired without a valid output")}
    return {"status": "pending", "attempts": previous.get("attempts", 0)}


def final_assets(directories: dict[str, Path], stem: str) -> dict[str, Path]:
    return {
        "learning_json": directories["transcripts"] / f"{stem}.learning.json",
        "subtitle_zh_srt": directories["subtitles"] / f"{stem}.zh.srt",
        "subtitle_bilingual_srt": directories["subtitles"] / f"{stem}.bilingual.srt",
        "notes_markdown": directories["notes"] / f"{stem}.notes.md",
    }


def sync_video(
    video: Path,
    previous: dict[str, Any],
    directories: dict[str, Path],
    batch_size: int,
    max_attempts: int,
    prepare: bool,
    migrate: bool,
    retry_failed: bool,
    logger: logging.Logger,
) -> dict[str, Any]:
    stem = video.stem
    transcript = directories["transcripts"] / f"{stem}.json"
    work_dir = directories["work"] / stem
    if migrate:
        migrate_work_files(stem, directories["transcripts"], work_dir, logger)
    assets = final_assets(directories, stem)
    entry: dict[str, Any] = {
        "video_path": str(video),
        "transcript_path": str(transcript),
        "work_dir": str(work_dir),
        "updated_at": now_iso(),
        "last_error": previous.get("last_error"),
        "render_attempts": 0 if retry_failed else previous.get("render_attempts", 0),
    }
    if not transcript.exists() or transcript.stat().st_size == 0:
        entry.update({"state": "missing_transcript", "segment_count": 0, "translation_batches": [], "chapters": {"status": "blocked"}})
        return entry
    segments = load_nonempty_segments(transcript)
    segment_count = len(segments)
    editor_input = work_dir / "editor-input.json"
    if prepare and not editor_input.exists():
        work_dir.mkdir(parents=True, exist_ok=True)
        prepare_editor_input(transcript, editor_input)
        logger.info("Prepared editor input video=%s segments=%s", video.name, segment_count)
    entry["segment_count"] = segment_count
    entry["editor_input_path"] = str(editor_input)

    previous_batches = {
        (item.get("start_index"), item.get("end_index")): item
        for item in previous.get("translation_batches", [])
    }
    existing = discover_existing_batches(work_dir, segment_count)
    plan = build_batch_plan(existing, segment_count, batch_size)
    batches = []
    for item in plan:
        start, end = item["start_index"], item["end_index"]
        path = Path(item.get("path", work_dir / f"translation-{start:04d}-{end:04d}.json"))
        completed, _, _ = valid_translation_batch(path, start, end) if path.exists() else (False, start, end)
        state = lease_state(previous_batches.get((start, end)), completed, max_attempts, retry_failed)
        batches.append({"start_index": start, "end_index": end, "path": str(path), **state})
    entry["translation_batches"] = batches

    chapters_path = work_dir / "chapters.json"
    chapters_completed = chapters_path.exists() and chapters_path.stat().st_size > 0
    chapters_state = lease_state(previous.get("chapters"), chapters_completed, max_attempts, retry_failed)
    entry["chapters"] = {"path": str(chapters_path), **chapters_state}

    all_final = all(path.exists() and path.stat().st_size > 0 for path in assets.values())
    translations_complete = bool(batches) and all(item["status"] == "completed" for item in batches)
    jobs_failed = any(item["status"] == "failed" for item in batches) or chapters_state["status"] == "failed"
    render_failed = entry["render_attempts"] >= max_attempts and bool(entry.get("last_error"))
    if all_final:
        state = "completed"
    elif jobs_failed or render_failed:
        state = "failed"
    elif translations_complete and chapters_completed:
        state = "ready_to_render"
    elif any(item["status"] == "claimed" for item in batches):
        state = "translating"
    elif chapters_state["status"] == "claimed":
        state = "outlining"
    elif not translations_complete:
        state = "translation_pending"
    else:
        state = "outline_pending"
    entry["state"] = state
    entry["artifacts"] = {key: str(path) for key, path in assets.items()}
    return entry


def write_progress(queue: dict[str, Any], path: Path) -> None:
    videos = queue.get("videos", {})
    counts: dict[str, int] = {}
    for entry in videos.values():
        counts[entry["state"]] = counts.get(entry["state"], 0) + 1
    lines = [
        f"# {queue['course_label']} 学习资产处理进度",
        "",
        f"- 更新时间：{queue['updated_at']}",
        f"- 总视频：{len(videos)}",
        f"- 已完成：{counts.get('completed', 0)}",
        "",
        "| 视频 | 状态 | 翻译批次（完成/领取/总数） | 章节 |",
        "|---|---|---:|---|",
    ]
    for stem, entry in sorted(videos.items()):
        batches = entry.get("translation_batches", [])
        done = sum(item.get("status") == "completed" for item in batches)
        claimed = sum(item.get("status") == "claimed" for item in batches)
        batch_display = "—" if entry["state"] == "completed" else f"{done}/{claimed}/{len(batches)}"
        chapter_display = "—" if entry["state"] == "completed" else entry.get("chapters", {}).get("status", "n/a")
        lines.append(f"| {stem} | {entry['state']} | {batch_display} | {chapter_display} |")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sync_queue_unlocked(args: argparse.Namespace, logger: logging.Logger) -> dict[str, Any]:
    source_dir = args.source_dir.resolve()
    path = queue_path(source_dir)
    queue = load_queue(path, source_dir, args.course_label, args.batch_size)
    queue["batch_size"] = args.batch_size
    previous_videos = queue.get("videos", {})
    videos = sorted(path for path in source_dir.glob("*.mp4") if not path.name.endswith(".bilingual-subtitled.mp4"))
    queue["videos"] = {
        video.stem: sync_video(
            video,
            previous_videos.get(video.stem, {}),
            generated_dirs(source_dir),
            args.batch_size,
            args.max_attempts,
            args.prepare,
            args.migrate_existing,
            args.retry_failed,
            logger,
        )
        for video in videos
    }
    queue["updated_at"] = now_iso()
    atomic_write_json(path, queue)
    write_progress(queue, progress_path(source_dir))
    logger.info("Synced queue=%s videos=%s", path, len(videos))
    return queue


def sync_queue(args: argparse.Namespace, logger: logging.Logger) -> dict[str, Any]:
    with queue_lock(args.source_dir.resolve()):
        return _sync_queue_unlocked(args, logger)


def _claim_jobs_unlocked(args: argparse.Namespace, logger: logging.Logger) -> list[dict[str, Any]]:
    source_dir = args.source_dir.resolve()
    path = queue_path(source_dir)
    queue = load_queue(path, source_dir, args.course_label, args.batch_size)
    claimed: list[dict[str, Any]] = []
    lease_until = (datetime.now(timezone.utc) + timedelta(minutes=args.lease_minutes)).isoformat(timespec="seconds")
    for stem, entry in queue.get("videos", {}).items():
        if len(claimed) >= args.limit:
            break
        if entry.get("state") in {"completed", "ready_to_render", "missing_transcript", "failed"}:
            continue
        if args.kind == "translation":
            candidates = entry.get("translation_batches", [])
        else:
            candidates = [entry.get("chapters", {})]
        for job in candidates:
            expires = parse_time(job.get("lease_expires_at"))
            available = job.get("status") == "pending" or (job.get("status") == "claimed" and (not expires or expires <= datetime.now(timezone.utc)))
            if not available or len(claimed) >= args.limit:
                continue
            if job.get("attempts", 0) >= args.max_attempts:
                job.update({"status": "failed", "last_error": "maximum worker attempts reached without a valid output"})
                entry["state"] = "failed"
                continue
            job.update({"status": "claimed", "attempts": job.get("attempts", 0) + 1, "claimed_at": now_iso(), "lease_expires_at": lease_until})
            payload = {
                "kind": args.kind,
                "video": stem,
                "course_label": queue.get("course_label"),
                "editor_input_path": entry.get("editor_input_path"),
                "transcript_path": entry.get("transcript_path"),
                "segment_count": entry.get("segment_count"),
                "output_path": job.get("path"),
                "attempt": job["attempts"],
            }
            if args.kind == "translation":
                payload.update({"start_index": job["start_index"], "end_index": job["end_index"]})
            claimed.append(payload)
    queue["updated_at"] = now_iso()
    atomic_write_json(path, queue)
    write_progress(queue, progress_path(source_dir))
    logger.info("Claimed kind=%s jobs=%s", args.kind, len(claimed))
    return claimed


def claim_jobs(args: argparse.Namespace, logger: logging.Logger) -> list[dict[str, Any]]:
    with queue_lock(args.source_dir.resolve()):
        return _claim_jobs_unlocked(args, logger)


def report_job_failure(source_dir: Path, course_label: str, batch_size: int, output_path: Path, error: str, max_attempts: int = 3) -> None:
    """Release one failed worker claim without waiting for its lease to expire."""
    source_dir, output_path = source_dir.resolve(), output_path.resolve()
    path = queue_path(source_dir)
    with queue_lock(source_dir):
        queue = load_queue(path, source_dir, course_label, batch_size)
        for entry in queue.get("videos", {}).values():
            translation_jobs = entry.get("translation_batches", [])
            jobs = [*translation_jobs, entry.get("chapters", {})]
            for job in jobs:
                if Path(job.get("path", "")).resolve() != output_path:
                    continue
                attempts = job.get("attempts", 0)
                job.update({"status": "failed" if attempts >= max_attempts else "pending", "last_error": error})
                job.pop("claimed_at", None)
                job.pop("lease_expires_at", None)
                entry["last_error"] = error
                entry["state"] = "failed" if attempts >= max_attempts else ("translation_pending" if job in translation_jobs else "outline_pending")
                queue["updated_at"] = now_iso()
                atomic_write_json(path, queue)
                write_progress(queue, progress_path(source_dir))
                return
        raise KeyError(f"claimed job not found for output path: {output_path}")


def assemble_learning(entry: dict[str, Any]) -> Path:
    from assemble_translation_batches import assemble_translations, load_nonempty_segments, validate_chapters

    transcript = Path(entry["transcript_path"])
    segment_count = len(load_nonempty_segments(transcript))
    batch_paths = [Path(item["path"]) for item in sorted(entry["translation_batches"], key=lambda item: item["start_index"])]
    translations = assemble_translations(batch_paths, segment_count)
    chapters_data = json.loads(Path(entry["chapters"]["path"]).read_text(encoding="utf-8"))
    chapters = validate_chapters(chapters_data.get("chapters"), segment_count)
    output = Path(entry["artifacts"]["learning_json"])
    atomic_write_json(output, {"translations": translations, "chapters": chapters})
    return output


def advance_queue(args: argparse.Namespace, logger: logging.Logger) -> dict[str, Any]:
    queue = sync_queue(args, logger)
    source_dir = args.source_dir.resolve()
    manifest = args.manifest.resolve()
    builder = Path(__file__).with_name("build_video_learning_assets.py")
    for stem, entry in queue["videos"].items():
        if entry["state"] != "ready_to_render":
            continue
        try:
            # Always rebuild from the queue's current reviewed batches and
            # chapters. A stale learning.json must never bypass queue state.
            learning = assemble_learning(entry)
            result = subprocess.run(
                [
                    sys.executable,
                    str(builder),
                    "--video",
                    entry["video_path"],
                    "--transcript-json",
                    entry["transcript_path"],
                    "--learning-data",
                    str(learning),
                    "--course-label",
                    args.course_label,
                    "--manifest",
                    str(manifest),
                ],
                text=True,
                capture_output=True,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr[-1200:] or result.stdout[-1200:])
            logger.info("Rendered video=%s", stem)
        except Exception as exc:
            entry["last_error"] = str(exc)
            entry["render_attempts"] = entry.get("render_attempts", 0) + 1
            entry["state"] = "failed" if entry["render_attempts"] >= args.max_attempts else "ready_to_render"
            logger.exception("Failed to advance video=%s", stem)
    return sync_queue(args, logger)


def print_status(queue: dict[str, Any]) -> None:
    counts: dict[str, int] = {}
    for entry in queue.get("videos", {}).values():
        counts[entry["state"]] = counts.get(entry["state"], 0) + 1
    print(json.dumps({"updated_at": queue.get("updated_at"), "total": len(queue.get("videos", {})), "states": counts}, ensure_ascii=False, indent=2))
    for stem, entry in sorted(queue.get("videos", {}).items()):
        batches = entry.get("translation_batches", [])
        completed = sum(item.get("status") == "completed" for item in batches)
        claimed = sum(item.get("status") == "claimed" for item in batches)
        print(f"{entry['state']:20s} {completed:3d}/{claimed:3d}/{len(batches):3d} {stem}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manage a resumable transcript-editor queue.")
    parser.add_argument("command", choices=("sync", "status", "claim", "advance"))
    parser.add_argument("--source-dir", required=True, type=Path, help="Course videos or media_gallery directory")
    parser.add_argument("--course-label", required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--batch-size", type=int, default=75)
    parser.add_argument("--prepare", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--migrate-existing", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--kind", choices=("translation", "outline"), default="translation")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--lease-minutes", type=int, default=45)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--retry-failed", action="store_true", help="Reset failed jobs and render attempts during sync")
    args = parser.parse_args()
    if args.batch_size < 20 or args.batch_size > 150:
        parser.error("--batch-size must be between 20 and 150")
    if args.command == "advance" and not args.manifest:
        parser.error("advance requires --manifest")
    return args


def main() -> None:
    args = parse_args()
    logger = setup_logging()
    source_dir = args.source_dir.resolve()
    path = queue_path(source_dir)
    if args.command == "sync":
        queue = sync_queue(args, logger)
        print_status(queue)
    elif args.command == "status":
        queue = load_queue(path, source_dir, args.course_label, args.batch_size)
        print_status(queue)
    elif args.command == "claim":
        print(json.dumps(claim_jobs(args, logger), ensure_ascii=False, indent=2))
    else:
        queue = advance_queue(args, logger)
        print_status(queue)


if __name__ == "__main__":
    main()
