#!/usr/bin/env python3
"""Align reviewed semantic-unit translations to original Whisper cues and render pilot SRT files."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

WORKSPACE = Path.cwd()
LOG_PATH = WORKSPACE / "log/align_reviewed_units_to_cues.log"
LOGGER = logging.getLogger("align_reviewed_units_to_cues")
NUMBER = re.compile(r"\d+(?:\.\d+)?%?")
LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")


def setup_logging() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOGGER.setLevel(logging.INFO)
    LOGGER.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        LOGGER.addHandler(handler)


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_json_response(response: str) -> dict[str, Any]:
    cleaned = re.sub(r"<think>.*?</think>", "", response, flags=re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError("alignment response contains no JSON object")
    return json.loads(cleaned[start:end + 1])


def render_chat(tokenizer: Any, content: str) -> str:
    chat = [{"role": "user", "content": content}]
    try:
        return tokenizer.apply_chat_template(chat, tokenize=False, add_generation_prompt=True, enable_thinking=False)
    except TypeError:
        return tokenizer.apply_chat_template(chat, tokenize=False, add_generation_prompt=True)


def alignment_prompt(unit: dict[str, Any]) -> str:
    payload = {
        "unit_id": unit["unit_id"],
        "reviewed_chinese": unit["final_translation"],
        "source_cues": [
            {"index": index, "english": text}
            for index, text in zip(unit["source_indices"], unit["original_texts"])
        ],
    }
    return """Split one reviewed Chinese semantic-unit translation back across its original subtitle cues. Return exactly one non-empty Simplified-Chinese string for every source cue, using the exact source index and order. Each cue must express the meaning spoken in its own English interval. You may minimally rephrase for grammatical cue boundaries, but across all cues preserve every fact, number, name, acronym, product, idiom, and the complete meaning of reviewed_chinese. Do not duplicate content, summarize, add explanations, or move meaning to an unrelated cue. Return JSON only as {\"alignments\":[{\"index\":0,\"translation\":\"...\"}]}.\n/no_think\nINPUT:\n""" + json.dumps(payload, ensure_ascii=False)


def latin_counter(text: str) -> Counter[str]:
    return Counter(token.casefold() for token in LATIN_TOKEN.findall(text))


def valid_alignment_text(source: str, translation: str) -> bool:
    if any("一" <= char <= "鿿" for char in translation):
        return True
    normalize = lambda value: re.sub(r"[^a-z0-9]+", "", value.casefold())
    words = re.findall(r"[A-Za-z]+", source)
    short_name = 0 < len(words) <= 2 and normalize(source) == normalize(translation)
    numeric = not re.search(r"[A-Za-z一-鿿]", source) and source.strip() == translation.strip()
    return short_name or numeric


def validate_alignment(unit: dict[str, Any], value: dict[str, Any]) -> list[str]:
    alignments = value.get("alignments")
    expected = [int(index) for index in unit["source_indices"]]
    if not isinstance(alignments, list) or len(alignments) != len(expected):
        raise ValueError(f"unit {unit['unit_id']} needs exactly {len(expected)} alignments")
    indexes = [item.get("index") for item in alignments if isinstance(item, dict)]
    if indexes != expected:
        raise ValueError(f"unit {unit['unit_id']} alignment indexes must be {expected}")
    translations = [str(item.get("translation", "")).strip() for item in alignments]
    if any(not text or not valid_alignment_text(source, text) for source, text in zip(unit["original_texts"], translations)):
        raise ValueError(f"unit {unit['unit_id']} has empty or non-Chinese alignment")
    combined = "".join(translations)
    reviewed = str(unit["final_translation"])
    if Counter(NUMBER.findall(combined)) != Counter(NUMBER.findall(reviewed)):
        raise ValueError(f"unit {unit['unit_id']} alignment changed or omitted numbers")
    if latin_counter(combined) != latin_counter(reviewed):
        raise ValueError(f"unit {unit['unit_id']} alignment changed or omitted Latin terms")
    return translations


def fallback_alignment(unit: dict[str, Any]) -> list[str]:
    """Losslessly partition reviewed Chinese when model alignment is invalid.

    The partition is intentionally marked for platform review by the caller. It
    never translates, duplicates, or drops content.
    """
    text = str(unit["final_translation"]).strip()
    count = len(unit["source_indices"])
    if count == 1:
        return [text]
    source_sizes = [max(1, len(str(item))) for item in unit["original_texts"]]
    total_source = sum(source_sizes)
    punctuation = set("，；：。！？,.!?;:")
    cuts, previous = [], 0
    cumulative = 0
    for position, size in enumerate(source_sizes[:-1], 1):
        cumulative += size
        target = round(len(text) * cumulative / total_source)
        minimum, maximum = previous + 1, len(text) - (count - position)
        candidates = [index + 1 for index in range(minimum - 1, maximum) if text[index] in punctuation]
        cut = min(candidates, key=lambda value: abs(value - target)) if candidates else min(max(target, minimum), maximum)
        cuts.append(cut)
        previous = cut
    pieces, start = [], 0
    for cut in cuts + [len(text)]:
        pieces.append(text[start:cut].strip())
        start = cut
    value = {"alignments": [{"index": index, "translation": piece} for index, piece in zip(unit["source_indices"], pieces)]}
    return validate_alignment(unit, value)


def validate_units(units: list[dict[str, Any]]) -> None:
    if not units:
        raise ValueError("input contains no semantic units")
    flattened = [int(index) for unit in units for index in unit["source_indices"]]
    if flattened != list(range(flattened[0], flattened[-1] + 1)):
        raise ValueError("semantic units must cover contiguous source indexes exactly once")
    for unit in units:
        count = len(unit["source_indices"])
        if count != len(unit["original_texts"]) or count < 1:
            raise ValueError(f"unit {unit.get('unit_id')} has inconsistent source mapping")
        if float(unit["end"]) <= float(unit["start"]):
            raise ValueError(f"unit {unit.get('unit_id')} has invalid timestamps")


def alignment_payload(input_path: Path, editor_input_path: Path, model_path: Path, fingerprints: dict[str, str], units: list[dict[str, Any]], cues: list[dict[str, Any]], aligned_seconds: float, completed_units: int) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": str(input_path),
        "editor_input": str(editor_input_path),
        "model": str(model_path),
        "fingerprints": fingerprints,
        "summary": {
            "cue_count": len(cues),
            "unit_count": len(units),
            "completed_units": completed_units,
            "qwen_aligned_units": sum(len(unit["source_indices"]) > 1 for unit in units[:completed_units]),
            "direct_units": sum(len(unit["source_indices"]) == 1 for unit in units[:completed_units]),
            "alignment_seconds": round(aligned_seconds, 6),
        },
        "cues": cues,
    }


def load_alignment_checkpoint(output_path: Path, input_path: Path, editor_input_path: Path, model_path: Path, fingerprints: dict[str, str], units: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, float]:
    if not output_path.exists():
        return [], 0, 0.0
    checkpoint = read_json(output_path)
    expected_meta = (str(input_path), str(editor_input_path), str(model_path), fingerprints)
    actual_meta = (checkpoint.get("source"), checkpoint.get("editor_input"), checkpoint.get("model"), checkpoint.get("fingerprints"))
    if actual_meta != expected_meta:
        raise ValueError("existing alignment checkpoint belongs to different inputs or model")
    completed = int(checkpoint.get("summary", {}).get("completed_units", 0))
    if completed < 0 or completed > len(units):
        raise ValueError("existing alignment checkpoint has invalid completed_units")
    expected_indexes = [int(index) for unit in units[:completed] for index in unit["source_indices"]]
    cues = checkpoint.get("cues", [])
    if [int(cue["index"]) for cue in cues] != expected_indexes:
        raise ValueError("existing alignment checkpoint cue coverage is inconsistent")
    if cues:
        validate_cues(cues)
    return cues, completed, float(checkpoint.get("summary", {}).get("alignment_seconds", 0.0))


def align(input_path: Path, editor_input_path: Path, output_path: Path, model_path: Path, max_tokens: int, checkpoint_every: int) -> None:
    from mlx_lm import generate, load
    from mlx_lm.sample_utils import make_sampler
    data = read_json(input_path)
    units = data.get("units", [])
    validate_units(units)
    if checkpoint_every < 1:
        raise ValueError("checkpoint_every must be positive")
    fingerprints = {"source_sha256": file_sha256(input_path), "editor_input_sha256": file_sha256(editor_input_path)}
    source_timestamps = read_source_timestamps(editor_input_path, units)
    cues, completed_units, aligned_seconds = load_alignment_checkpoint(output_path, input_path, editor_input_path, model_path, fingerprints, units)
    if completed_units == len(units):
        LOGGER.info("Alignment already completed units=%s output=%s", len(units), output_path)
        return
    model, tokenizer = load(str(model_path))
    sampler = make_sampler(temp=0.0)
    for position, unit in enumerate(units[completed_units:], completed_units + 1):
        if len(unit["source_indices"]) == 1:
            translations = [str(unit["final_translation"]).strip()]
            method = "direct"
        else:
            method = "qwen"
            started = time.perf_counter()
            last_error = ""
            for attempt in (1, 2):
                prompt = alignment_prompt(unit) + (f"\nPrevious validation error: {last_error}" if last_error else "")
                raw = str(generate(model, tokenizer, prompt=render_chat(tokenizer, prompt), max_tokens=max_tokens, sampler=sampler, verbose=False)).strip()
                try:
                    translations = validate_alignment(unit, parse_json_response(raw))
                    break
                except (ValueError, json.JSONDecodeError) as exc:
                    last_error = str(exc)
                    LOGGER.warning("Invalid alignment unit=%s attempt=%s error=%s", unit["unit_id"], attempt, exc)
            else:
                translations = fallback_alignment(unit)
                method = "fallback"
                LOGGER.error("Alignment unresolved unit=%s fallback=lossless-partition error=%s", unit["unit_id"], last_error)
            aligned_seconds += time.perf_counter() - started
        count = len(unit["source_indices"])
        unit_duration = float(unit["end"]) - float(unit["start"])
        for offset, (index, english, chinese) in enumerate(zip(unit["source_indices"], unit["original_texts"], translations)):
            start, end = source_timestamps[int(index)]
            cue = {"index": int(index), "unit_id": int(unit["unit_id"]), "unit_offset": offset, "unit_size": count, "start": start, "end": end, "english": str(english).strip(), "chinese": chinese, "alignment_method": method}
            if method == "fallback":
                cue["platform_review_required"] = True
                cue["alignment_error"] = last_error
            cues.append(cue)
        LOGGER.info("Aligned %s/%s unit=%s cues=%s method=%s", position, len(units), unit["unit_id"], count, method)
        if position % checkpoint_every == 0:
            validate_cues(cues)
            atomic_write_json(output_path, alignment_payload(input_path, editor_input_path, model_path, fingerprints, units, cues, aligned_seconds, position))
            LOGGER.info("Alignment checkpoint completed=%s total=%s", position, len(units))
    validate_cues(cues)
    atomic_write_json(output_path, alignment_payload(input_path, editor_input_path, model_path, fingerprints, units, cues, aligned_seconds, len(units)))
    LOGGER.info("Alignment completed cues=%s seconds=%.3f output=%s", len(cues), aligned_seconds, output_path)


def read_source_timestamps(editor_input_path: Path, units: list[dict[str, Any]]) -> dict[int, tuple[float, float]]:
    source = read_json(editor_input_path)
    items = {int(item["index"]): item for item in source.get("segments", []) if str(item.get("text", "")).strip()}
    result = {index: (float(item["start"]), float(item["end"])) for index, item in items.items()}
    expected = {int(index) for unit in units for index in unit["source_indices"]}
    if not expected.issubset(result):
        raise ValueError("editor input lacks timestamps for selected semantic units")
    for unit in units:
        for index, text in zip(unit["source_indices"], unit["original_texts"]):
            if str(items[int(index)]["text"]).strip() != str(text).strip():
                raise ValueError(f"editor input text differs at cue {index}")
    return result


def validate_cues(cues: list[dict[str, Any]]) -> dict[str, float]:
    indexes = [int(cue["index"]) for cue in cues]
    if indexes != list(range(indexes[0], indexes[-1] + 1)):
        raise ValueError("aligned cue indexes must be contiguous")
    previous_end = -1.0
    max_cps = 0.0
    for cue in cues:
        start, end = float(cue["start"]), float(cue["end"])
        if end <= start or start < previous_end:
            raise ValueError(f"cue {cue['index']} timestamps overlap or are invalid")
        previous_end = end
        chinese_chars = sum("一" <= char <= "鿿" for char in cue["chinese"])
        max_cps = max(max_cps, chinese_chars / (end - start))
    return {"max_chinese_chars_per_second": round(max_cps, 3)}


def chinese_cps(cue: dict[str, Any]) -> float:
    chinese_chars = sum("一" <= char <= "鿿" for char in cue["chinese"])
    return chinese_chars / (float(cue["end"]) - float(cue["start"]))


def merge_display_cues(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return {
        "index": int(left["index"]),
        "source_indices": left.get("source_indices", [int(left["index"])]) + right.get("source_indices", [int(right["index"])]),
        "start": float(left["start"]),
        "end": float(right["end"]),
        "english": f"{left['english'].strip()} {right['english'].strip()}".strip(),
        "chinese": f"{left['chinese'].strip()}{right['chinese'].strip()}",
    }


def split_text_balanced(text: str, count: int, punctuation: str) -> list[str]:
    pieces, start = [], 0
    for position in range(1, count):
        target = round(len(text) * position / count)
        minimum = start + 1
        maximum = len(text) - (count - position)
        candidates = [index + 1 for index in range(minimum - 1, maximum) if text[index] in punctuation]
        cut = min(candidates, key=lambda value: abs(value - target)) if candidates else min(max(target, minimum), maximum)
        pieces.append(text[start:cut].strip())
        start = cut
    pieces.append(text[start:].strip())
    return pieces


def split_long_display_cues(cues: list[dict[str, Any]], max_english_chars: int = 110, max_chinese_chars: int = 50) -> list[dict[str, Any]]:
    result = []
    for cue in cues:
        chinese_count = sum("一" <= char <= "鿿" for char in cue["chinese"])
        parts = max(1, math.ceil(len(cue["english"]) / max_english_chars), math.ceil(chinese_count / max_chinese_chars))
        if parts == 1:
            result.append({**cue, "source_indices": [int(cue["index"])]})
            continue
        english_parts = split_text_balanced(cue["english"], parts, ".?!;,")
        chinese_parts = split_text_balanced(cue["chinese"], parts, "。！？；，")
        duration = float(cue["end"]) - float(cue["start"])
        for offset, (english, chinese) in enumerate(zip(english_parts, chinese_parts)):
            start = float(cue["start"]) + duration * offset / parts
            end = float(cue["start"]) + duration * (offset + 1) / parts
            result.append({**cue, "start": start, "end": end, "english": english, "chinese": chinese, "source_indices": [int(cue["index"])], "display_part": offset, "display_parts": parts})
    return result


def compact_cues_for_reading(cues: list[dict[str, Any]], max_cps: float, max_english_chars: int = 110, max_chinese_chars: int = 50) -> list[dict[str, Any]]:
    """Merge adjacent timing fragments until every displayed cue is readable."""
    groups = split_long_display_cues(cues, max_english_chars, max_chinese_chars)
    while True:
        bad = next((index for index, cue in enumerate(groups) if chinese_cps(cue) > max_cps), None)
        if bad is None:
            return groups
        candidates: list[tuple[float, int, dict[str, Any]]] = []
        if bad > 0:
            merged = merge_display_cues(groups[bad - 1], groups[bad])
            candidates.append((float(merged["end"]) - float(merged["start"]), bad - 1, merged))
        if bad + 1 < len(groups):
            merged = merge_display_cues(groups[bad], groups[bad + 1])
            candidates.append((float(merged["end"]) - float(merged["start"]), bad, merged))
        if not candidates:
            raise ValueError(f"single subtitle cue cannot meet max reading speed {max_cps}")
        _, replace_at, merged = min(candidates, key=lambda item: item[0])
        groups[replace_at:replace_at + 2] = [merged]


def display_metrics(cues: list[dict[str, Any]]) -> dict[str, float]:
    previous_end, max_cps = -1.0, 0.0
    max_english_chars, max_chinese_chars = 0, 0
    for cue in cues:
        start, end = float(cue["start"]), float(cue["end"])
        if end <= start or start < previous_end:
            raise ValueError("display subtitle timestamps overlap or are invalid")
        previous_end = end
        max_cps = max(max_cps, chinese_cps(cue))
        max_english_chars = max(max_english_chars, len(cue["english"]))
        max_chinese_chars = max(max_chinese_chars, sum("一" <= char <= "鿿" for char in cue["chinese"]))
    return {"max_chinese_chars_per_second": round(max_cps, 3), "max_english_chars": max_english_chars, "max_chinese_chars": max_chinese_chars}


def apply_overrides(input_path: Path, overrides_path: Path, output_path: Path) -> None:
    data, override_data = read_json(input_path), read_json(overrides_path)
    overrides = {int(item["index"]): item for item in override_data.get("overrides", [])}
    cues = data.get("cues", [])
    known = {int(cue["index"]) for cue in cues}
    if not overrides or len(overrides) != len(override_data.get("overrides", [])):
        raise ValueError("alignment overrides must contain unique cue indexes")
    if unknown := sorted(set(overrides) - known):
        raise ValueError(f"alignment override cue indexes do not exist: {unknown}")
    updated = []
    for cue in cues:
        override = overrides.get(int(cue["index"]))
        if not override:
            updated.append(cue)
            continue
        chinese = str(override.get("chinese", "")).strip()
        if not chinese or not valid_alignment_text(str(cue["english"]), chinese):
            raise ValueError(f"alignment override cue {cue['index']} lacks Simplified Chinese")
        updated.append({**cue, "pre_platform_chinese": cue["chinese"], "chinese": chinese, "alignment_method": "platform", "platform_review": {"reviewer": str(override.get("reviewer", "platform-native-agent")), "reason": str(override.get("reason", "")).strip()}})
        LOGGER.info("Applied alignment override cue=%s", cue["index"])
    source = read_json(Path(data["source"]))
    units = {int(unit["unit_id"]): unit for unit in source["units"]}
    grouped: dict[int, list[dict[str, Any]]] = {}
    for cue in updated:
        grouped.setdefault(int(cue["unit_id"]), []).append(cue)
    for unit_id, unit_cues in grouped.items():
        unit = units[unit_id]
        value = {"alignments": [{"index": cue["index"], "translation": cue["chinese"]} for cue in unit_cues]}
        validate_alignment(unit, value)
    metrics = validate_cues(updated)
    atomic_write_json(output_path, {**data, "alignment_overrides": str(overrides_path), "summary": {**data.get("summary", {}), "platform_overrides": len(overrides), **metrics}, "cues": updated})
    LOGGER.info("Alignment overrides completed count=%s output=%s", len(overrides), output_path)


def apply_audio_repairs(input_path: Path, repairs_path: Path, output_path: Path) -> None:
    """Apply evidence-backed cue text repairs after localized audio re-transcription."""
    data, repair_data = read_json(input_path), read_json(repairs_path)
    items = repair_data.get("repairs", [])
    repairs = {int(item["index"]): item for item in items}
    cues = data.get("cues", [])
    known = {int(cue["index"]) for cue in cues}
    if not repairs or len(repairs) != len(items):
        raise ValueError("audio repairs must contain unique cue indexes")
    if unknown := sorted(set(repairs) - known):
        raise ValueError(f"audio repair cue indexes do not exist: {unknown}")
    updated = []
    for cue in cues:
        repair = repairs.get(int(cue["index"]))
        if not repair:
            updated.append(cue)
            continue
        english = str(repair.get("english", cue["english"])).strip()
        chinese = str(repair.get("chinese", "")).strip()
        evidence = str(repair.get("evidence", "")).strip()
        if not english or not chinese or not evidence:
            raise ValueError(f"audio repair cue {cue['index']} needs English, Chinese, and evidence")
        updated.append({
            **cue,
            "pre_audio_repair_english": cue["english"],
            "pre_audio_repair_chinese": cue["chinese"],
            "english": english,
            "chinese": chinese,
            "alignment_method": "audio-repair",
            "audio_repair": {
                "reviewer": str(repair.get("reviewer", "platform-native-agent")),
                "evidence": evidence,
            },
        })
        LOGGER.info("Applied audio repair cue=%s", cue["index"])
    metrics = validate_cues(updated)
    atomic_write_json(output_path, {**data, "audio_repairs": str(repairs_path), "summary": {**data.get("summary", {}), "audio_repairs": len(repairs), **metrics}, "cues": updated})
    LOGGER.info("Audio repairs completed count=%s output=%s", len(repairs), output_path)


def subtitle_timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"


def write_srt(path: Path, cues: list[dict[str, Any]], mode: str) -> None:
    lines: list[str] = []
    for number, cue in enumerate(cues, 1):
        lines.extend([str(number), f"{subtitle_timestamp(float(cue['start']))} --> {subtitle_timestamp(float(cue['end']))}"])
        if mode in {"english", "bilingual"}:
            lines.append(cue["english"])
        if mode in {"chinese", "bilingual"}:
            lines.append(cue["chinese"])
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def render(input_path: Path, output_dir: Path, basename: str, max_cps: float) -> None:
    data = read_json(input_path)
    cues = data.get("cues", [])
    source_metrics = validate_cues(cues)
    display_cues = compact_cues_for_reading(cues, max_cps)
    metrics = display_metrics(display_cues)
    if metrics["max_chinese_chars_per_second"] > max_cps:
        raise ValueError(f"subtitle reading speed {metrics['max_chinese_chars_per_second']} exceeds max {max_cps} Chinese chars/second")
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "english": output_dir / f"{basename}.en.srt",
        "chinese": output_dir / f"{basename}.zh.srt",
        "bilingual": output_dir / f"{basename}.bilingual.srt",
    }
    for mode, path in paths.items():
        write_srt(path, display_cues, mode)
    atomic_write_json(output_dir / f"{basename}.render-report.json", {"schema_version": 1, "source": str(input_path), "source_cue_count": len(cues), "display_cue_count": len(display_cues), "source_metrics": source_metrics, "metrics": metrics, "outputs": {key: str(path) for key, path in paths.items()}})
    LOGGER.info("Rendered SRT source_cues=%s display_cues=%s max_cps=%s output=%s", len(cues), len(display_cues), metrics["max_chinese_chars_per_second"], output_dir)


def export_batch(input_path: Path, output_path: Path) -> None:
    data = read_json(input_path)
    cues = data.get("cues", [])
    validate_cues(cues)
    start, end = int(cues[0]["index"]), int(cues[-1]["index"])
    translations = [str(cue["chinese"]).strip() for cue in cues]
    if len(translations) != end - start + 1 or any(not text for text in translations):
        raise ValueError("aligned cues cannot form a contiguous translation batch")
    atomic_write_json(output_path, {"start_index": start, "end_index": end, "translations": translations, "alignment_source": str(input_path)})
    LOGGER.info("Exported translation batch range=%s-%s output=%s", start, end, output_path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    stages = parser.add_subparsers(dest="stage", required=True)
    align_parser = stages.add_parser("align")
    align_parser.add_argument("--input", required=True, type=Path)
    align_parser.add_argument("--editor-input", required=True, type=Path)
    align_parser.add_argument("--output", required=True, type=Path)
    align_parser.add_argument("--model", required=True, type=Path)
    align_parser.add_argument("--max-tokens", type=int, default=1024)
    align_parser.add_argument("--checkpoint-every", type=int, default=5)
    render_parser = stages.add_parser("render")
    render_parser.add_argument("--input", required=True, type=Path)
    render_parser.add_argument("--output-dir", required=True, type=Path)
    render_parser.add_argument("--basename", required=True)
    render_parser.add_argument("--max-cps", type=float, default=12.0)
    override_parser = stages.add_parser("apply-overrides")
    override_parser.add_argument("--input", required=True, type=Path)
    override_parser.add_argument("--overrides", required=True, type=Path)
    override_parser.add_argument("--output", required=True, type=Path)
    repair_parser = stages.add_parser("apply-audio-repairs")
    repair_parser.add_argument("--input", required=True, type=Path)
    repair_parser.add_argument("--repairs", required=True, type=Path)
    repair_parser.add_argument("--output", required=True, type=Path)
    export_parser = stages.add_parser("export-batch")
    export_parser.add_argument("--input", required=True, type=Path)
    export_parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    setup_logging()
    if args.stage == "align":
        align(args.input.resolve(), args.editor_input.resolve(), args.output.resolve(), args.model.resolve(), args.max_tokens, args.checkpoint_every)
    elif args.stage == "apply-overrides":
        apply_overrides(args.input.resolve(), args.overrides.resolve(), args.output.resolve())
    elif args.stage == "apply-audio-repairs":
        apply_audio_repairs(args.input.resolve(), args.repairs.resolve(), args.output.resolve())
    elif args.stage == "export-batch":
        export_batch(args.input.resolve(), args.output.resolve())
    else:
        render(args.input.resolve(), args.output_dir.resolve(), args.basename, args.max_cps)


if __name__ == "__main__":
    main()
