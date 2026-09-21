"""Translate one course video's transcript with word-level-timestamp resegmentation
and batched local translation.

Default model since 2026-09-18: Hy-MT2-7B (MLX 4bit) with a colloquial-lecture style instruction,
replacing Qwen3.5-4B. On a 160-unit lecture batch it matched Qwen's informal tone once given the same
style requirements (formal-register words 11 vs Qwen 11; 38 without the style line) while being more
accurate on maths/technical sentences ("sum it up" -> 相加, Qwen: 总结).
Hy-MT2 is a dedicated MT model and
cannot return indexed JSON, so a batch is sent as sentences joined by a delimiter using Hy-MT2's official
Delimiters template; a delimiter-count mismatch (~20% of batches) raises and falls through to the existing
isolated per-unit retry. Pass --primary-model mlx-community/Qwen3.5-4B-MLX-4bit to use the old Qwen path.

Pipeline:
1. Resegment Whisper word timestamps into sentence-complete units (pure code; does not rely
   on Whisper's own segment grid, which can split idioms mid-phrase).
2. Translate units in batches of one model call per --batch-size units, returning indexed
   JSON so each translation keeps its 1:1 mapping to a unit/timestamp (no LLM realignment
   needed downstream).
3. On a batch parse/validation failure, do not stop the run: retry that batch's units in
   isolation on the primary model, then escalate any still-failing unit to the (larger,
   slower, more reliable) escalation model. A unit that fails even the escalation model is
   rendered with its English text as a placeholder and recorded in the translation report
   for platform review -- it never silently drops out of the subtitle.
4. Render subtitle cues purely from timing + reading-speed pacing (no LLM cue-alignment
   call): a unit becomes multiple cues only if its Chinese text would exceed --max-cps.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any

WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
LOGGER = logging.getLogger("translate_video_batched")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_local_translation_worker import parse_json_response, resolve_cached_model  # noqa: E402
from align_reviewed_units_to_cues import compact_cues_for_reading, write_srt  # noqa: E402
from manage_learning_asset_queue import atomic_write_json  # noqa: E402
import skill_config as cfg  # noqa: E402

TERMINAL = re.compile(r"[.!?][\"')\]]*$")

# Hy-MT2 path. The style text mirrors the house style in batch_prompt() (Qwen path); without it Hy-MT2
# drifts into written register (其/存在/等同于), expands AI/ML and sometimes uses 您.
HY_SEP = "|||"
HY_STYLE = ("老师在课堂上给研究生口语化地讲课：用“你/你们”，绝不用“您”；AI、ML、CV、RL 等英文缩写保持原样不展开；"
            "语气自然随意，像字幕一样简短，避免“其”“存在”“等同于”“进行”这类书面腔")


def model_family(model_name: str) -> str:
    return "hymt2" if "hy-mt" in model_name.lower() else "qwen"


def hy_prompt(texts: list[str]) -> str:
    """Hy-MT2 official Style template, plus the Delimiters template when translating a batch."""
    head = f"请将以下文本翻译为简体中文。\n注意翻译的风格要严格符合【{HY_STYLE}】。\n"
    if len(texts) == 1:
        return head + "\n" + texts[0]
    return (head + "你必须在译文中保留等量的分隔符，绝对不可遗漏、转义或翻译该符号，并注意分隔符的位置。\n\n"
            + f" {HY_SEP} ".join(texts))
MIN_CUE_SECONDS = 0.3


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LOGGER.setLevel(logging.INFO)
    LOGGER.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_DIR / "translate_video_batched.log", encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        LOGGER.addHandler(handler)


def flatten_words(segments: list[dict[str, Any]], end_time_cutoff: float | None = None) -> list[dict[str, Any]]:
    words = []
    for segment in segments:
        for word in segment.get("words", []):
            if end_time_cutoff is not None and word["end"] > end_time_cutoff:
                return words
            words.append(word)
    return words


def make_unit(words: list[dict[str, Any]]) -> dict[str, Any]:
    text = "".join(w["word"] for w in words).strip()
    return {"start": words[0]["start"], "end": words[-1]["end"], "source": text, "word_count": len(words)}


def resegment(words: list[dict[str, Any]], max_words: int, max_seconds: float) -> list[dict[str, Any]]:
    units, current = [], []
    for word in words:
        current.append(word)
        text = word["word"].strip()
        duration = current[-1]["end"] - current[0]["start"]
        if TERMINAL.search(text) or len(current) >= max_words or duration >= max_seconds:
            units.append(make_unit(current))
            current = []
    if current:
        units.append(make_unit(current))
    for index, unit in enumerate(units):
        unit["index"] = index
    return units


def input_fingerprint(transcript_path: Path, max_unit_words: int, max_unit_seconds: float, end_time_cutoff: float | None) -> str:
    digest = hashlib.sha256()
    with transcript_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    digest.update(f"|{max_unit_words}|{max_unit_seconds}|{end_time_cutoff}".encode())
    return digest.hexdigest()


def checkpoint_path(output_dir: Path, basename: str) -> Path:
    return output_dir / ".checkpoints" / f"{basename}.checkpoint.json"


def progress_path(output_dir: Path, basename: str) -> Path:
    return output_dir / f"{basename}.progress.md"


def load_checkpoint(path: Path, fingerprint: str) -> dict[int, dict[str, Any]]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("fingerprint") != fingerprint:
        LOGGER.warning("Existing checkpoint %s belongs to a different input/config; ignoring it and starting fresh", path)
        return {}
    results = {int(key): value for key, value in data.get("results", {}).items()}
    LOGGER.info("Resuming from checkpoint %s: %s unit(s) already translated", path, len(results))
    return results


def write_progress(path: Path, basename: str, total_units: int, results: dict[int, dict[str, Any]], started: float, preexisting_count: int) -> None:
    completed = len(results)
    elapsed = time.perf_counter() - started
    done_this_run = max(0, completed - preexisting_count)
    rate = elapsed / done_this_run if done_this_run else None
    remaining_units = total_units - completed
    eta = rate * remaining_units if rate else None
    tier_counts: dict[str, int] = {}
    for entry in results.values():
        tier_counts[entry["tier"]] = tier_counts.get(entry["tier"], 0) + 1
    percent = 100 * completed / total_units if total_units else 100
    lines = [
        f"# {basename} translation progress",
        "",
        f"- units: {completed}/{total_units} ({percent:.1f}%)" + (f", {preexisting_count} resumed from checkpoint" if preexisting_count else ""),
        f"- elapsed this run: {elapsed:.0f}s ({done_this_run} unit(s) done this run)",
        f"- estimated remaining: {eta:.0f}s (~{eta / 60:.1f} min)" if eta is not None else "- estimated remaining: n/a (no units completed yet this run)",
        f"- tiers so far: {tier_counts}",
        f"- last updated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def batch_prompt(course_label: str, segments: list[dict[str, Any]]) -> str:
    numbered = "\n".join(f"{item['index']}: {item['text']}" for item in segments)
    start, end = segments[0]["index"], segments[-1]["index"]
    return f"""Translate each numbered English sentence below into natural, faithful Simplified Chinese, as if subtitling a professor speaking informally to postgraduate students.
The sentences are consecutive lines from the same lecture; use each sentence's neighbors only to resolve meaning/reference, but translate each sentence on its own -- do not merge, omit, or reorder any of them.
Use consistent informal second person (你/你们), never 您. Preserve names, numbers, acronyms, and technical terms exactly. Never translate an idiom or figure of speech word-for-word; render its actual pragmatic meaning in plain natural Chinese.
This is an ASR transcript and may contain mishearings; if a word is clearly nonsensical in context but a similar-sounding word would make sense, translate the sensible intended meaning instead.
Minor stylistic imperfection is acceptable; do not omit facts or invent new ones.
Course: {course_label}
Return JSON only: {{"start_index": {start}, "end_index": {end}, "translations": [{{"index": N, "translation": "..."}}, ...]}} with exactly one entry per input line, in order.
/no_think
{numbered}"""


# ---- number check -------------------------------------------------------------------------------
# The old rule required the list of Arabic numerals in source and translation to be identical. ASR text
# spells numbers out ("fifty percent", "twenty eighth October") while a good translation writes 50%, 10 月 28 日,
# so every one of the 31 unresolved units in a reference test batch (Hy-MT2-7B) was this false positive. Now both sides
# are reduced to numeric values first; a unit fails only if a numeral written as digits in the source is absent
# from the translation (dropped/changed), or the translation has a digit numeral with no source counterpart
# (invented, or leaked from a neighbouring unit -- the batch-misalignment signal the old rule was also for).
_UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * (i + 2) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_ORD = {"first": 1, "second": 2, "third": 3, "fifth": 5, "eighth": 8, "ninth": 9, "twelfth": 12}
_ORD.update({w + "th": v for w, v in _UNITS.items() if v >= 4 and w + "th" not in ("eightth", "nineth", "twelveth")})
_ORD.update({w[:-1] + "ieth": v for w, v in _TENS.items()})
_MONTHS = {m: i + 1 for i, m in enumerate("january february march april may june july august september october "
                                          "november december".split())}
_ZH_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_ZH_UNIT = {"十": 10, "百": 100, "千": 1000}


def _word_value(tok: str) -> int | None:
    return _UNITS.get(tok, _TENS.get(tok, _ORD.get(tok)))


def english_number_values(text: str) -> set[float]:
    """Every number the English text can mean: digit literals (plus k/m scaling), spelled cardinals and
    ordinals (compounded: "two hundred and forty", "twenty-five", "twenty eighth"), "zero point five",
    runs of single digits ("CA six zero zero one" -> 6001), month names (a translation writes 10 月 for October)."""
    vals: set[float] = set()
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*([kKmM])?\b", text):
        v = float(m.group(1))
        vals.add(v)
        if m.group(2):
            vals.add(v * (1000 if m.group(2) in "kK" else 1_000_000))
    toks = re.findall(r"[a-z]+", text.lower().replace("-", " "))
    vals.update(_MONTHS[t] for t in toks if t in _MONTHS)
    vals.update({12} if "dozen" in toks else set())
    vals.update({0.5, 30, 50} if "half" in toks else set())
    i, n = 0, len(toks)
    while i < n:
        if _word_value(toks[i]) is None:
            i += 1
            continue
        # One run of number words: "two hundred and forty", "twenty eighth", "six zero zero one", "zero point five"
        total, cur, singles, j = 0, 0, [], i
        while j < n:
            t, w = toks[j], _word_value(toks[j])
            if w is not None:
                vals.add(w)                       # each word on its own also counts ("thirteen, thirteen")
                cur += w
                singles.append(w if w < 10 else None)
            elif t == "hundred" and cur:
                cur *= 100
            elif t == "thousand":
                total, cur = total + (cur or 1) * 1000, 0
            elif t == "and" and j > i and j + 1 < n and _word_value(toks[j + 1]) is not None:
                pass
            elif t == "point" and j + 1 < n and _UNITS.get(toks[j + 1], 99) < 10:
                vals.add(total + cur + _UNITS[toks[j + 1]] / 10)
                j += 2
                break
            else:
                break
            j += 1
        vals.add(total + cur)
        if len(singles) >= 3 and None not in singles:   # "CA six zero zero one" -> 6001
            vals.add(int("".join(map(str, singles))))
        i = max(j, i + 1)
    return vals


def _zh_int(s: str) -> int | None:
    if not s: return None
    total, cur = 0, 0
    for ch in s:
        if ch in _ZH_DIGIT: cur = _ZH_DIGIT[ch]
        elif ch in _ZH_UNIT: total += (cur or 1) * _ZH_UNIT[ch]; cur = 0
        elif ch == "万": total = (total + cur) * 10000; cur = 0
        else: return None
    return total + cur


def chinese_number_values(text: str) -> set[float]:
    """Numbers a Chinese translation expresses, in digits or Chinese numerals: 80 万, 二百四十, 零点五,
    一点半 / 1 点半 (-> 1 and 30), 3 点 15 分."""
    vals: set[float] = set()
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*万?", text):
        v = float(m.group(1)); vals.add(v)
        if m.group(0).rstrip().endswith("万"): vals.add(v * 10000)
    for m in re.finditer(r"[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?", text):
        whole, _, frac = m.group(0).partition("点")
        n = _zh_int(whole)
        if n is not None:
            vals.add(n)
            if frac and all(c in _ZH_DIGIT for c in frac):
                vals.add(float(f"{n}.{''.join(str(_ZH_DIGIT[c]) for c in frac)}"))
    if re.search(r"点半", text): vals.add(30)
    return vals


def check_numbers(source: str, translation: str) -> str | None:
    """Return a failure reason, or None if the numbers are consistent."""
    zh_vals = chinese_number_values(translation)
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*([kKmM])?\b", source):
        v = float(m.group(1))
        options = {v} | ({v * (1000 if m.group(2) in "kK" else 1_000_000)} if m.group(2) else set())
        if not options & zh_vals:
            return f"number {m.group(0)} missing from translation"
    src_vals = english_number_values(source)
    for m in re.finditer(r"\d+(?:\.\d+)?", translation):
        v = float(m.group(0))
        if v not in src_vals and not any(abs(v - s * 10000) < 1e-9 or abs(v * 10000 - s) < 1e-9 for s in src_vals):
            return f"number {m.group(0)} in translation has no counterpart in source"
    return None


def normalize_for_passthrough(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def allowed_passthrough(source: str, translation: str) -> bool:
    """A short proper noun (Android, iOS, NTU) or a pure number/punctuation fragment
    ($5,000., 1.) is correctly translated by leaving it exactly as-is -- it should not be
    forced to clear a Chinese-character-coverage bar meant for actual sentences.
    """
    words = re.findall(r"[A-Za-z]+", source)
    short_name = 0 < len(words) <= 2 and normalize_for_passthrough(source) == normalize_for_passthrough(translation)
    nonlinguistic = not re.search(r"[A-Za-z一-鿿]", source) and source.strip() == translation.strip()
    return short_name or nonlinguistic


def validate_batch_translation(data: dict[str, Any], segments: list[dict[str, Any]]) -> list[str]:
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
    for source_item, translated in zip(segments, translations):
        source_text = source_item["text"].strip()
        passthrough = allowed_passthrough(source_text, translated)
        if not passthrough and not any("一" <= ch <= "鿿" for ch in translated):
            raise ValueError(f"insufficient Simplified Chinese coverage at index {source_item['index']}")
        if not passthrough and len(re.findall(r"[A-Za-z]", source_text)) >= 12 and source_text.casefold() == translated.casefold():
            raise ValueError(f"source text copied without translation at index {source_item['index']}")
        number_problem = check_numbers(source_text, translated)
        if number_problem:
            raise ValueError(f"numbers changed or crossed a segment boundary at index {source_item['index']}: {number_problem}")
        # No acronym-preservation check (removed 2026-09-18): expanding AI -> 人工智能, PM -> 下午, QR code -> 二维码
        # is a correct translation and is accepted by design. The check only produced false failures --
        # 11 of 23 failed batches in a reference test batch (Qwen) and most early Hy-MT2 failures were this.
    return translations


def call_model(model, tokenizer, sampler, segments: list[dict[str, Any]], course_label: str, max_tokens: int,
               family: str = "qwen") -> list[str]:
    from mlx_lm.generate import batch_generate

    if family == "hymt2":
        texts = [item["text"] for item in segments]
        tokens = tokenizer.apply_chat_template([{"role": "user", "content": hy_prompt(texts)}], tokenize=True,
                                               add_generation_prompt=True)
        response = batch_generate(model, tokenizer, [tokens], max_tokens=max_tokens, sampler=sampler,
                                  completion_batch_size=1, prefill_batch_size=1).texts[0].strip()
        parts = [p.strip() for p in response.split(HY_SEP)] if len(texts) > 1 else [response]
        if len(parts) != len(segments):
            raise ValueError(f"delimiter count mismatch: {len(parts)} parts for {len(segments)} units")
        # 1.8B leaked the delimiter instruction into the first unit of a batch (13/160); 7B did not, but
        # a leak must never reach a subtitle, so treat it as a failed batch.
        if any("分隔符" in p or "风格要严格" in p for p in parts):
            raise ValueError("prompt instruction leaked into the translation")
        data = {"start_index": segments[0]["index"], "end_index": segments[-1]["index"], "translations": parts}
        return validate_batch_translation(data, segments)

    prompt = batch_prompt(course_label, segments)
    tokens = tokenizer.apply_chat_template([{"role": "user", "content": prompt}], tokenize=True, add_generation_prompt=True, enable_thinking=False)
    response = batch_generate(model, tokenizer, [tokens], max_tokens=max_tokens, sampler=sampler, completion_batch_size=1, prefill_batch_size=1).texts[0]
    data = parse_json_response(response)
    return validate_batch_translation(data, segments)


def contiguous_batches(pending: list[dict[str, Any]], batch_size: int) -> list[list[dict[str, Any]]]:
    """Chunk pending units into batches that never straddle a gap in unit indexes.

    The batch prompt tells the model these lines are consecutive and asks it to echo their
    exact indexes, so a batch spanning a resume gap would both mislead the model and fail
    index validation.
    """
    runs: list[list[dict[str, Any]]] = []
    for unit in pending:
        if runs and unit["index"] == runs[-1][-1]["index"] + 1:
            runs[-1].append(unit)
        else:
            runs.append([unit])
    return [run[offset : offset + batch_size] for run in runs for offset in range(0, len(run), batch_size)]


def translate_units(
    units: list[dict[str, Any]],
    batch_size: int,
    course_label: str,
    max_tokens: int,
    primary: dict,
    load_escalation,
    preexisting: dict[int, dict[str, Any]],
    checkpoint_every: int,
    on_progress,
) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
    results: dict[int, dict[str, Any]] = dict(preexisting)
    pending = [unit for unit in units if unit["index"] not in results]
    if len(pending) < len(units):
        LOGGER.info("Skipping %s already-completed unit(s) from checkpoint", len(units) - len(pending))
    failed_batches: list[list[dict[str, Any]]] = []
    batches_since_checkpoint = 0

    for batch in contiguous_batches(pending, batch_size):
        segments = [{"index": u["index"], "text": u["source"]} for u in batch]
        try:
            translations = call_model(primary["model"], primary["tokenizer"], primary["sampler"], segments, course_label, max_tokens, primary["family"])
            for unit, translation in zip(batch, translations):
                results[unit["index"]] = {"translation": translation, "tier": "primary_batch"}
            LOGGER.info("Batch %s-%s translated on primary model (%s/%s units done)", batch[0]["index"], batch[-1]["index"], len(results), len(units))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Batch %s-%s failed on primary model (%s); will retry isolated", batch[0]["index"], batch[-1]["index"], exc)
            failed_batches.append(batch)
        batches_since_checkpoint += 1
        if batches_since_checkpoint >= checkpoint_every:
            on_progress(results)
            batches_since_checkpoint = 0

    still_failed = []
    for batch in failed_batches:
        for unit in batch:
            segments = [{"index": unit["index"], "text": unit["source"]}]
            try:
                translations = call_model(primary["model"], primary["tokenizer"], primary["sampler"], segments, course_label, max_tokens, primary["family"])
                results[unit["index"]] = {"translation": translations[0], "tier": "primary_isolated_retry"}
                LOGGER.info("Unit %s recovered on isolated primary retry (%s/%s units done)", unit["index"], len(results), len(units))
                on_progress(results)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Unit %s failed isolated primary retry (%s)", unit["index"], exc)
                still_failed.append(unit)

    unresolved = []
    escalation = None
    for unit in still_failed:
        if load_escalation is None:
            unresolved.append(unit)
            continue
        if escalation is None:
            LOGGER.info("Loading escalation model on first escalation need (unit %s)", unit["index"])
            escalation = load_escalation()
        segments = [{"index": unit["index"], "text": unit["source"]}]
        try:
            translations = call_model(escalation["model"], escalation["tokenizer"], escalation["sampler"], segments, course_label, max_tokens, escalation["family"])
            results[unit["index"]] = {"translation": translations[0], "tier": "escalation_model"}
            LOGGER.info("Unit %s recovered on escalation model (%s/%s units done)", unit["index"], len(results), len(units))
            on_progress(results)
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("Unit %s failed even on escalation model (%s); needs platform review", unit["index"], exc)
            unresolved.append(unit)

    for unit in unresolved:
        results[unit["index"]] = {"translation": unit["source"], "tier": "unresolved_placeholder"}
    on_progress(results)

    # Report every placeholder still standing, including ones restored from an earlier run's
    # checkpoint -- not just the units that failed during this run.
    all_unresolved = [unit for unit in units if results[unit["index"]]["tier"] == "unresolved_placeholder"]
    return results, all_unresolved


def chinese_char_count(text: str) -> int:
    return sum("一" <= ch <= "鿿" for ch in text)


def render_video_cues(unit_records: list[dict[str, Any]], max_cps: float) -> list[dict[str, Any]]:
    """Build display cues for a whole video in one pass.

    Splitting a single cue into shorter time slices does NOT lower its reading speed --
    character count and duration shrink by the same factor, leaving chars/second unchanged.
    The only things that actually help are (a) extending a too-fast cue into the silent gap
    before the next one starts, and (b) merging it with a neighbor when there is no gap.
    Step (a) needs the next unit's start time; step (b) needs the whole sequence -- so this
    renders per-video, not per-unit like the old (buggy) render_cues.
    """
    base_cues = []
    for position, unit in enumerate(unit_records):
        start, end = unit["start"], unit["end"]
        next_start = unit_records[position + 1]["start"] if position + 1 < len(unit_records) else end
        if end <= start:
            end = start + MIN_CUE_SECONDS
        chinese_chars = chinese_char_count(unit["translation"])
        if next_start > end and chinese_chars / max(end - start, 0.001) > max_cps:
            end = max(end, min(next_start, start + chinese_chars / max_cps))
        end = max(end, start + MIN_CUE_SECONDS)  # final floor even if next_start <= start
        base_cues.append({"index": unit["index"], "start": start, "end": end, "english": unit["source"], "chinese": unit["translation"]})

    try:
        return compact_cues_for_reading(base_cues, max_cps)
    except ValueError:
        LOGGER.warning("compact_cues_for_reading could not satisfy max_cps=%s everywhere; using gap-extended cues as-is", max_cps)
        return base_cues


def load_model(model_name: str) -> dict[str, Any]:
    from mlx_lm import load
    from mlx_lm.sample_utils import make_sampler

    model_path = resolve_cached_model(model_name)
    LOGGER.info("Loading model=%s path=%s", model_name, model_path)
    model, tokenizer = load(str(model_path))
    return {"model": model, "tokenizer": tokenizer, "sampler": make_sampler(temp=0.0), "family": model_family(model_name)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcript", type=Path, help="Raw Whisper JSON with word_timestamps=True segments (not needed with --apply-overrides)")
    parser.add_argument("--course-label", help="(not needed with --apply-overrides)")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--basename", required=True)
    parser.add_argument("--primary-model", default=cfg.model("translation_model"),
                        help="Local MLX translation model. Default Hy-MT2-7B (colloquial style, delimiter batches); mlx-community/Qwen3.5-4B-MLX-4bit for the previous Qwen path. Change the default with setup_skill.py --translation-model")
    parser.add_argument("--escalation-model", default=cfg.model("escalation_model") or None, help="Optional local MLX model for a second automated retry tier. Default: none -- units that survive isolated retry go straight to the platform-translation manifest instead (escalation volume is too low, ~0.4%%, to justify keeping a second model resident for it)")
    parser.add_argument("--apply-overrides", type=Path, default=None, help="Skip translation: apply a {\"overrides\":[{\"unit_id\",\"translation\"}]} file to the existing <basename>.units.json and re-render, without calling any model")
    parser.add_argument("--rerender-only", action="store_true", help="Skip translation: reclassify any unresolved_placeholder unit that now qualifies as a legitimate short/nonlinguistic passthrough, then re-render cues from the existing <basename>.units.json (e.g. after a render_video_cues or validator fix)")
    parser.add_argument("--batch-size", type=int, default=10)
    parser.add_argument("--max-tokens", type=int, default=1200)
    parser.add_argument("--max-unit-words", type=int, default=40)
    parser.add_argument("--max-unit-seconds", type=float, default=20.0)
    parser.add_argument("--max-cps", type=float, default=12.0)
    parser.add_argument("--end-time-cutoff", type=float, default=None, help="Only translate words ending before this timestamp (for testing on a clip)")
    parser.add_argument("--checkpoint-every", type=int, default=3, help="Write a resumable checkpoint + progress file every N primary-tier batches (and after every isolated retry/escalation unit)")
    args = parser.parse_args()
    skip_translation = args.apply_overrides is not None or args.rerender_only
    if not skip_translation and (args.transcript is None or args.course_label is None):
        parser.error("--transcript and --course-label are required unless --apply-overrides or --rerender-only is given")

    setup_logging()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    if args.apply_overrides is not None:
        LOGGER.info("Applying overrides basename=%s overrides=%s", args.basename, args.apply_overrides)
        apply_overrides_and_rerender(args.output_dir, args.basename, args.apply_overrides, args.max_cps)
        return
    if args.rerender_only:
        LOGGER.info("Rerendering basename=%s from existing units.json", args.basename)
        reclassify_and_rerender(args.output_dir, args.basename, args.max_cps)
        return

    LOGGER.info("Starting transcript=%s course_label=%s", args.transcript, args.course_label)
    raw = json.loads(args.transcript.read_text(encoding="utf-8"))
    words = flatten_words(raw["segments"], args.end_time_cutoff)
    units = resegment(words, args.max_unit_words, args.max_unit_seconds)
    LOGGER.info("Resegmented %s words -> %s units", len(words), len(units))

    fingerprint = input_fingerprint(args.transcript, args.max_unit_words, args.max_unit_seconds, args.end_time_cutoff)
    ckpt_path = checkpoint_path(args.output_dir, args.basename)
    prog_path = progress_path(args.output_dir, args.basename)
    preexisting = load_checkpoint(ckpt_path, fingerprint)

    primary = load_model(args.primary_model)
    load_escalation = (lambda: load_model(args.escalation_model)) if args.escalation_model else None

    started = time.perf_counter()

    def on_progress(results: dict[int, dict[str, Any]]) -> None:
        atomic_write_json(ckpt_path, {"fingerprint": fingerprint, "results": {str(key): value for key, value in results.items()}})
        write_progress(prog_path, args.basename, len(units), results, started, len(preexisting))

    results, unresolved = translate_units(units, args.batch_size, args.course_label, args.max_tokens, primary, load_escalation, preexisting, args.checkpoint_every, on_progress)
    elapsed = time.perf_counter() - started

    unit_records = []
    for unit in units:
        result = results[unit["index"]]
        translation, tier = result["translation"], result["tier"]
        needs_review = tier == "unresolved_placeholder"
        unit_records.append({**unit, "translation": translation, "tier": tier, "platform_review_required": needs_review})

    recompute_and_write(args.output_dir, args.basename, unit_records, args.max_cps, {"transcript": str(args.transcript), "course_label": args.course_label, "seconds": round(elapsed, 2)})

    ckpt_path.unlink(missing_ok=True)
    prog_path.unlink(missing_ok=True)

    if unresolved:
        LOGGER.warning("%s unit(s) need platform review; rendered with English placeholder: %s", len(unresolved), [u["index"] for u in unresolved])


def write_outputs(output_dir: Path, basename: str, unit_records: list[dict[str, Any]], all_cues: list[dict[str, Any]], report: dict[str, Any]) -> None:
    (output_dir / f"{basename}.units.json").write_text(json.dumps(unit_records, ensure_ascii=False, indent=2), encoding="utf-8")
    (output_dir / f"{basename}.translation-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    write_srt(output_dir / f"{basename}.en.srt", all_cues, "english")
    write_srt(output_dir / f"{basename}.zh.srt", all_cues, "chinese")
    write_srt(output_dir / f"{basename}.bilingual.srt", all_cues, "bilingual")


def write_platform_manifest(output_dir: Path, basename: str, unresolved: list[dict[str, Any]]) -> Path | None:
    manifest_path = output_dir / f"{basename}.needs-platform-translation.json"
    if not unresolved:
        manifest_path.unlink(missing_ok=True)
        return None
    manifest = {
        "schema_version": 1,
        "basename": basename,
        "instructions": "Translate each unit's English 'source' into natural Simplified Chinese, preserving names/numbers/acronyms exactly. Write results back via --apply-overrides as {\"overrides\": [{\"unit_id\": <index>, \"translation\": \"...\"}]}.",
        "units": [{"unit_id": u["index"], "source": u["source"]} for u in unresolved],
    }
    atomic_write_json(manifest_path, manifest)
    LOGGER.info("Wrote platform-translation manifest for %s unit(s): %s", len(unresolved), manifest_path)
    return manifest_path


def recompute_and_write(output_dir: Path, basename: str, unit_records: list[dict[str, Any]], max_cps: float, extra_report_fields: dict[str, Any]) -> None:
    review_indexes = {record["index"] for record in unit_records if record["platform_review_required"]}
    all_cues = render_video_cues(unit_records, max_cps)
    for cue in all_cues:
        if review_indexes & set(cue.get("source_indices", [cue["index"]])):
            cue["platform_review_required"] = True

    tier_counts: dict[str, int] = {}
    for record in unit_records:
        tier_counts[record["tier"]] = tier_counts.get(record["tier"], 0) + 1
    still_unresolved = [{"index": r["index"], "source": r["source"]} for r in unit_records if r["tier"] == "unresolved_placeholder"]
    max_cps_actual = max((chinese_char_count(c["chinese"]) / max(c["end"] - c["start"], 0.01) for c in all_cues), default=0)
    report = {
        "basename": basename,
        "unit_count": len(unit_records),
        "cue_count": len(all_cues),
        "tier_counts": tier_counts,
        "unresolved_units": still_unresolved,
        "max_reading_speed_cps": round(max_cps_actual, 3),
        **extra_report_fields,
    }
    write_outputs(output_dir, basename, unit_records, all_cues, report)
    write_platform_manifest(output_dir, basename, still_unresolved)
    LOGGER.info("Rewrote %s: tiers=%s unresolved=%s max_cps=%s", basename, tier_counts, len(still_unresolved), report["max_reading_speed_cps"])


def reclassify_and_rerender(output_dir: Path, basename: str, max_cps: float) -> None:
    units_path = output_dir / f"{basename}.units.json"
    unit_records = json.loads(units_path.read_text(encoding="utf-8"))
    reclassified = 0
    for record in unit_records:
        if record["tier"] == "unresolved_placeholder" and allowed_passthrough(record["source"], record["translation"]):
            record["tier"] = "passthrough_exempt"
            record["platform_review_required"] = False
            reclassified += 1
    if reclassified:
        LOGGER.info("Reclassified %s unit(s) from unresolved_placeholder to passthrough_exempt", reclassified)
    recompute_and_write(output_dir, basename, unit_records, max_cps, {"reclassified_passthrough": reclassified})


def apply_overrides_and_rerender(output_dir: Path, basename: str, overrides_path: Path, max_cps: float) -> None:
    units_path = output_dir / f"{basename}.units.json"
    unit_records = json.loads(units_path.read_text(encoding="utf-8"))
    overrides_data = json.loads(overrides_path.read_text(encoding="utf-8"))
    overrides = {int(item["unit_id"]): item for item in overrides_data.get("overrides", [])}
    if not overrides or len(overrides) != len(overrides_data.get("overrides", [])):
        raise ValueError("overrides file must contain unique unit_id values")
    known_ids = {int(record["index"]) for record in unit_records}
    if unknown := sorted(set(overrides) - known_ids):
        raise ValueError(f"override unit_ids do not exist in {units_path}: {unknown}")

    applied = 0
    for record in unit_records:
        override = overrides.get(int(record["index"]))
        if not override:
            continue
        translation = str(override.get("translation", "")).strip()
        if not translation:
            raise ValueError(f"override for unit {record['index']} is empty")
        # allowed_passthrough's <=2-word rule was tuned for automated single/short-fragment
        # output; a subagent-reviewed override may legitimately list several short tokens
        # (e.g. "R, G, D." for named channels/variables) that it still exceeds. Overrides are
        # already human/subagent-reviewed, so only warn here instead of blocking the batch.
        if not any("一" <= ch <= "鿿" for ch in translation) and not allowed_passthrough(record["source"], translation):
            LOGGER.warning("Override for unit %s has no Simplified Chinese and isn't a recognized passthrough shape -- accepted anyway (reviewed override): source=%r translation=%r", record["index"], record["source"], translation)
        record["translation"] = translation
        record["tier"] = "platform_override"
        record["platform_review_required"] = False
        applied += 1
    LOGGER.info("Applied %s override(s) from %s", applied, overrides_path)
    recompute_and_write(output_dir, basename, unit_records, max_cps, {"reapplied_overrides_from": str(overrides_path)})


if __name__ == "__main__":
    main()
