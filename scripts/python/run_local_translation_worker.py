"""Translate queued Whisper segments with one persistent local MLX model."""

from __future__ import annotations

import argparse
import json
import logging
import re
from pathlib import Path
from typing import Any

from manage_learning_asset_queue import atomic_write_json, claim_jobs, report_job_failure, setup_logging as setup_queue_logging, sync_queue
import skill_config as cfg

WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
LOGGER = logging.getLogger("run_local_translation_worker")


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LOGGER.setLevel(logging.INFO)
    LOGGER.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_DIR / "run_local_translation_worker.log", encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        LOGGER.addHandler(handler)


def resolve_cached_model(model: str) -> Path:
    direct = Path(model).expanduser()
    if direct.exists():
        return direct.resolve()
    repo_dir = Path.home() / ".cache" / "huggingface" / "hub" / f"models--{model.replace('/', '--')}"
    revision_file = repo_dir / "refs" / "main"
    if not revision_file.exists():
        raise FileNotFoundError(f"local model cache not found for {model}; pass an existing local model path")
    snapshot = repo_dir / "snapshots" / revision_file.read_text(encoding="utf-8").strip()
    if not (snapshot / "config.json").exists():
        raise FileNotFoundError(f"incomplete local model snapshot: {snapshot}")
    return snapshot.resolve()


def load_batch_segments(editor_input_path: Path, start: int, end: int) -> list[dict[str, Any]]:
    data = json.loads(editor_input_path.read_text(encoding="utf-8"))
    all_segments = data.get("segments", [])
    by_index = {item["index"]: item for item in all_segments}
    expected = list(range(start, end + 1))
    if any(index not in by_index for index in expected):
        raise ValueError(f"editor input does not cover requested range {start}-{end}")
    return [
        {
            "index": index,
            "text": by_index[index]["text"],
            "context_before": by_index.get(index - 1, {}).get("text", ""),
            "context_after": by_index.get(index + 1, {}).get("text", ""),
        }
        for index in expected
    ]


def translation_prompt(course_label: str, segments: list[dict[str, Any]], retry_error: str | None = None) -> str:
    if len(segments) != 1:
        raise ValueError("isolated translation prompt requires exactly one segment")
    start, end = segments[0]["index"], segments[-1]["index"]
    correction = f"\nA previous response was invalid: {retry_error}\nCorrect that failure in this response." if retry_error else ""
    return f"""Translate only this English Whisper fragment into natural Simplified Chinese.
Course: {course_label}
The fragment may be grammatically incomplete; preserve that boundary and do not invent missing context.
Preserve names, technical terms, numbers, formulas, code, and acronyms. Do not explain or summarize.
Return JSON only: {{"index": {start}, "translation": "..."}}.{correction}
/no_think
English fragment: {segments[0]['text']}"""


def parse_single_translation_response(response: str, index: int) -> dict[str, Any]:
    data = parse_json_response(response)
    if data.get("index") != index or not isinstance(data.get("translation"), str):
        raise ValueError(f"single response must contain index={index} and one translation string")
    return {"start_index": index, "end_index": index, "translations": [{"index": index, "translation": data["translation"]}]}


def parse_json_response(response: str) -> dict[str, Any]:
    cleaned = re.sub(r"<think>.*?</think>", "", response, flags=re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError("model response contains no JSON object")
    return json.loads(cleaned[start : end + 1])


def validate_translation_result(data: dict[str, Any], segments: list[dict[str, Any]]) -> dict[str, Any]:
    start, end = segments[0]["index"], segments[-1]["index"]
    translations = data.get("translations")
    if data.get("start_index") != start or data.get("end_index") != end:
        raise ValueError("response indexes do not match the claimed batch")
    if not isinstance(translations, list) or len(translations) != len(segments):
        raise ValueError(f"expected {len(segments)} translations, received {len(translations) if isinstance(translations, list) else 'non-list'}")
    if translations and all(isinstance(item, dict) for item in translations):
        expected_indexes = [item["index"] for item in segments]
        actual_indexes = [item.get("index") for item in translations]
        if actual_indexes != expected_indexes:
            raise ValueError(f"translation indexes do not match claimed range; received {actual_indexes}")
        translations = [item.get("translation") for item in translations]
    if not all(isinstance(item, str) and item.strip() for item in translations):
        raise ValueError("every translation must be a non-empty string")
    translations = [item.strip() for item in translations]
    if any(item.startswith(("本段内容", "中文译文")) for item in translations):
        raise ValueError("translation contains a forbidden template prefix")
    chinese_count = sum(any("一" <= char <= "鿿" for char in item) for item in translations)
    if chinese_count < max(1, int(len(translations) * 0.65)):
        raise ValueError("insufficient Simplified Chinese coverage")
    for source, translated in zip(segments, translations):
        source_text = source["text"].strip()
        if len(re.findall(r"[A-Za-z]", source_text)) >= 12 and source_text.casefold() == translated.casefold():
            raise ValueError(f"source text copied without translation at index {source['index']}")
        source_numbers = re.findall(r"\d+(?:\.\d+)?%?", source_text)
        translated_numbers = re.findall(r"\d+(?:\.\d+)?%?", translated)
        if source_numbers != translated_numbers:
            raise ValueError(f"numbers changed or crossed a segment boundary at index {source['index']}: {source_numbers} != {translated_numbers}")
        for acronym in re.findall(r"\b[A-Z]{2,}\b", source_text):
            if acronym.casefold() not in translated.casefold():
                raise ValueError(f"technical acronym {acronym} was not preserved at index {source['index']}")
    return {"start_index": start, "end_index": end, "translations": translations}


def save_failed_response(output_path: Path, start: int, end: int, attempt: int, response: str) -> Path:
    path = output_path.with_name(f"{output_path.stem}.micro-{start:04d}-{end:04d}.attempt-{attempt}.raw.txt")
    path.write_text(response, encoding="utf-8")
    return path


def queue_args(args: argparse.Namespace, command: str) -> argparse.Namespace:
    return argparse.Namespace(
        command=command,
        source_dir=args.source_dir,
        course_label=args.course_label,
        manifest=None,
        batch_size=args.batch_size,
        prepare=True,
        migrate_existing=True,
        kind="translation",
        limit=1,
        lease_minutes=args.lease_minutes,
        max_attempts=args.max_attempts,
        retry_failed=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a persistent local Qwen MLX worker for queued translation batches.")
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--course-label", required=True)
    parser.add_argument("--model", default=cfg.model("worker_model"))
    parser.add_argument("--max-jobs", type=int, default=1, help="0 processes all currently available translation jobs")
    parser.add_argument("--batch-size", type=int, default=75)
    parser.add_argument("--micro-batch-size", type=int, default=8)
    parser.add_argument("--max-tokens", type=int, default=256)
    parser.add_argument("--local-attempts", type=int, default=2)
    parser.add_argument("--lease-minutes", type=int, default=45)
    parser.add_argument("--max-attempts", type=int, default=3)
    args = parser.parse_args()
    if args.max_jobs < 0 or args.local_attempts < 1 or args.max_tokens < 128 or args.micro_batch_size < 1:
        parser.error("max-jobs must be non-negative; attempts, tokens, and micro-batch-size must be positive")

    setup_logging()
    queue_logger = setup_queue_logging()
    model_path = resolve_cached_model(args.model)
    LOGGER.info("Loading model=%s path=%s", args.model, model_path)
    from mlx_lm import load
    from mlx_lm.generate import batch_generate
    from mlx_lm.sample_utils import make_sampler

    model, tokenizer = load(str(model_path))
    sampler = make_sampler(temp=0.0)
    LOGGER.info("Model loaded; starting translation worker max_jobs=%s", args.max_jobs)
    processed = completed = 0
    while args.max_jobs == 0 or processed < args.max_jobs:
        jobs = claim_jobs(queue_args(args, "claim"), queue_logger)
        if not jobs:
            LOGGER.info("No available translation jobs; stopping processed=%s completed=%s", processed, completed)
            break
        job = jobs[0]
        processed += 1
        output_path = Path(job["output_path"])
        segments = load_batch_segments(Path(job["editor_input_path"]), job["start_index"], job["end_index"])
        all_translations, last_error = [], None
        for offset in range(0, len(segments), args.micro_batch_size):
            micro = segments[offset : offset + args.micro_batch_size]
            translated_by_index: dict[int, str] = {}
            pending = list(micro)
            errors: dict[int, str] = {}
            for local_attempt in range(1, args.local_attempts + 1):
                prompts = [
                    tokenizer.apply_chat_template(
                        [{"role": "user", "content": translation_prompt(args.course_label, [item], errors.get(item["index"]))}],
                        tokenize=True,
                        add_generation_prompt=True,
                        enable_thinking=False,
                    )
                    for item in pending
                ]
                LOGGER.info(
                    "Generating isolated batch video=%s indexes=%s local_attempt=%s prompt_tokens=%s",
                    job["video"],
                    [item["index"] for item in pending],
                    local_attempt,
                    sum(len(prompt) for prompt in prompts),
                )
                try:
                    responses = batch_generate(
                        model,
                        tokenizer,
                        prompts,
                        max_tokens=args.max_tokens,
                        sampler=sampler,
                        completion_batch_size=len(prompts),
                        prefill_batch_size=len(prompts),
                    ).texts
                except Exception as exc:
                    last_error = f"generation error: {exc}"
                    errors.update({item["index"]: last_error for item in pending})
                    LOGGER.exception("Generation failed video=%s indexes=%s", job["video"], [item["index"] for item in pending])
                    continue
                failed = []
                for item, response in zip(pending, responses):
                    try:
                        valid_item = validate_translation_result(parse_single_translation_response(response, item["index"]), [item])
                        translated_by_index[item["index"]] = valid_item["translations"][0]
                    except (ValueError, json.JSONDecodeError) as exc:
                        last_error = str(exc)
                        errors[item["index"]] = last_error
                        failed.append(item)
                        raw_path = save_failed_response(output_path, item["index"], item["index"], local_attempt, response)
                        LOGGER.warning("Invalid response video=%s index=%s error=%s raw=%s", job["video"], item["index"], exc, raw_path)
                pending = failed
                if not pending:
                    break
            if pending:
                last_error = "; ".join(f"{item['index']}: {errors.get(item['index'], 'unknown error')}" for item in pending)
                break
            all_translations.extend(translated_by_index[item["index"]] for item in micro)
            last_error = None
        if len(all_translations) != len(segments):
            error = f"local Qwen translation failed validation: {last_error}"
            report_job_failure(args.source_dir, args.course_label, args.batch_size, output_path, error, args.max_attempts)
            LOGGER.error("Released failed job video=%s range=%s-%s", job["video"], job["start_index"], job["end_index"])
            continue
        valid = validate_translation_result(
            {"start_index": job["start_index"], "end_index": job["end_index"], "translations": all_translations},
            segments,
        )
        atomic_write_json(output_path, valid)
        sync_queue(queue_args(args, "sync"), queue_logger)
        completed += 1
        LOGGER.info("Completed video=%s range=%s-%s output=%s", job["video"], job["start_index"], job["end_index"], output_path)
    LOGGER.info("Worker finished processed=%s completed=%s", processed, completed)


if __name__ == "__main__":
    main()
