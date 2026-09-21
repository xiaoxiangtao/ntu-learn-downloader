# Batched Local Subtitle Translation (current default)

> **2026-09-18 model switch: the default primary model is now `mlx-community/Hy-MT2-7B-4bit`, not Qwen3.5-4B.**
> The filename and much of this document still say "Qwen" because the pipeline (resegmentation, batching,
> isolated retry, platform escalation, checkpointing, rendering) was built and validated on Qwen and is
> unchanged; only the model call differs. Hy-MT2 is a dedicated MT model that cannot return indexed JSON, so a
> batch is sent as sentences joined by `|||` using Hy-MT2's official *Delimiters* template, together with its
> *Style* template carrying the same informal-lecture requirements as the Qwen prompt (你/你们, never 您; keep
> AI/ML/CV/RL unexpanded; no written register). A delimiter-count mismatch (~20% of batches in testing) or a
> leaked instruction raises, and the batch falls through to the usual isolated per-unit retry.
> Why: on 160 units in the reference batch, with equal style instructions Hy-MT2-7B matched Qwen's tone (formal-register
> words 11 vs 11) and was more accurate on maths/technical sentences ("sum it up" -> 相加 vs Qwen's 总结;
> "one divided by two m" kept the 1). Without the style line it drifted formal (38). The 1.8B variant leaked the
> delimiter instruction into 13/160 outputs and is not used. The user compared all variants and chose this one.
> Use `--primary-model mlx-community/Qwen3.5-4B-MLX-4bit` to run the previous Qwen path.
>
> **Validator changes (2026-09-18):** the acronym-preservation check was removed (the user accepts AI -> 人工智能,
> PM -> 下午, QR code -> 二维码; it only produced false failures), and the number check now compares numeric values:
> spelled English numbers in the source (fifty, two hundred and forty, twenty eighth, zero point five, digit runs,
> month names, 800k) and Chinese numerals in the translation (二百四十, 零点五, 一点半, 80 万) are normalised, and a
> unit fails only if a digit-written source number is missing from the translation or the translation has a digit
> number with no source counterpart. The old exact-digit-list rule caused all 31 unresolved units on the reference batch.

Use this for subtitle translation (English/Chinese/bilingual SRT). It supersedes the isolated-per-Whisper-segment worker described in [transcript-editor-protocol.md](transcript-editor-protocol.md)'s `fast-translation` profile and the older Hy-MT2/Qwen risk-router chain (a `run_hybrid_translation_pilot.py`/`align_reviewed_units_to_cues.py` hybrid pilot that predates this skill's current single-source form and was never carried forward as a documented flow) for subtitle purposes specifically. Both were built to work around problems that turned out to be caused by translating Whisper's own segment grid, not by model quality. Validated in `任务记录/评估本地Qwen翻译工作流.md` (2026-09-03 updates).

## Why the old approach changed

Whisper's segment boundaries are a decoding-time artifact (a pair of consecutive timestamp tokens in its autoregressive output, loosely shaped by training-caption granularity), not a semantic or grammatical decision. They can split an idiom mid-word with zero audio gap between the two halves. Translating each Whisper segment in isolation (with or without a neighbor-context hint) reproduces this failure regardless of model: no context loses idioms and short context-dependent replies (e.g. a bare "No." answering the previous question); with context the model reliably leaks the neighboring segment's content into the current cue instead. This was re-confirmed empirically with Qwen3.5-9B on the same real course segments that broke Qwen3-14B.

The fix is architectural, not a bigger model: resegment using Whisper's own word-level timestamps (already captured by `transcribe_video_audio.py`'s `word_timestamps=True`) into sentence-complete units before translating, then derive subtitle cue timing directly from those same word timestamps. This needs no LLM call to split a translation back onto Whisper's original grid.

## Pipeline

```bash
"$TR" "$SKILL/scripts/python/translation_pipeline/translate_video_batched.py" \
  --transcript "<VIDEO_DIRECTORY>/_generated/transcripts/<VIDEO>.json" \
  --course-label "<COURSE_LABEL>" \
  --output-dir "<VIDEO_DIRECTORY>/_generated/subtitles" \
  --basename "<VIDEO>"
```

Steps inside the script:

1. **Resegment** (pure code, no model): flatten every non-empty word's timestamp from the raw Whisper JSON, then regroup into sentence-complete units on terminal punctuation, capped by `--max-unit-words` (default 40) and `--max-unit-seconds` (default 20.0).
2. **Batch translate**: send `--batch-size` (default 10) consecutive units per model call, asking for indexed JSON (`{"index": N, "translation": "..."}` per unit) so each translation keeps its 1:1 mapping to a unit and its timestamps — no realignment step. Default primary model is `mlx-community/Qwen3.5-4B-MLX-4bit`.
3. **Render cues** (pure code): a unit becomes multiple SRT cues only if its Chinese text would exceed `--max-cps` (default 12 chars/sec) reading speed; timing comes directly from the unit's own word-derived start/end.

## Failure handling

A batch's parse/validation failure never stops the run:

1. The failed batch's units are retried individually on the primary model.
2. (Optional, off by default) a unit still failing can be escalated to `--escalation-model` (e.g. `mlx-community/Qwen3.5-9B-MLX-4bit`), loaded lazily -- only the first time an escalation is actually needed. **Default is no local escalation model** (2026-09-04): across a full large-course batch (18,112 units), 9B only recovered 73 (0.4%) of what isolated retry alone missed -- too little payoff for keeping a second 5.6 GB model resident. See "Platform escalation" below for what replaced it.
3. A unit still failing after step 1 (and step 2, if enabled) is rendered with its English text as a placeholder in the Chinese cue, tagged `platform_review_required`, and listed under `unresolved_units` in `<basename>.translation-report.json`. It is never silently dropped and never aborts the rest of the video.

This chain was verified by forcing a real failure (an artificially tiny `--max-tokens`) end to end, not just designed on paper.

## Platform escalation (subagent, replaces 9B) (2026-09-04)

The standalone script cannot spawn a subagent itself -- only the orchestrating agent session (Claude Code or Codex) can. So instead of a second local model, every run also writes `<basename>.needs-platform-translation.json` (schema: `{"schema_version":1,"basename":...,"units":[{"unit_id":N,"source":"..."}]}`) listing whatever is still unresolved after isolated retry. To resolve them:

1. Spawn a subagent with the manifest's units and the same house style rules as the main prompt (informal 你/你们, preserve names/numbers/acronyms exactly, don't translate idioms literally, tolerate ASR mishearings). Have it write `{"overrides": [{"unit_id": N, "translation": "..."}]}` to a file.

   **Runtime adaptation** -- use the runtime's own subagent mechanism with the model validated for this specific task (batch-writing files while reporting completion status accurately matters more than general translation quality here; see the reliability history below):
   - **Claude Code:** Agent tool, `model: "sonnet"`.
   - **Codex:** dispatch `luna`.

   Do not substitute an unvalidated model/tier on either runtime without re-running the same kind of reliability check described next -- this section only encodes what has actually been checked, not a generic "any fast model works" claim.

   Reliability history (Claude Code side): 2026-09-03, the first large-course batch used Sonnet -- 229 units cost roughly $0.50-1 total, reliably (3/3 chunks correct first try). 2026-09-04, the user tried switching the default to Haiku to save the (already negligible) cost, but on the first batch of a different course, 2 of 3 parallel Haiku chunks reported "all files written and verified" while actually leaving files missing or with wrong unit counts on disk -- see the verification note below. The user reverted the default back to Sonnet on 2026-09-04 given that reliability gap; don't re-suggest Haiku for this task unless the user asks again. Codex's `luna` has separately been validated as reliable for this same kind of task and is the default for Codex runs.
2. **Always verify the written override file against the manifest before applying it -- do not trust the subagent's final summary**, regardless of which runtime or model produced it. This is what caught the Haiku failures above, and costs nothing to keep doing on either runtime: diff the output file's `unit_id` set against the manifest's for every video the chunk claimed to handle before applying anything. If a video's file is missing or its `unit_id` set doesn't match exactly, re-dispatch a fresh, narrowly-scoped agent for just that video (asking it to explicitly read its own output back before finishing helps) -- don't resume the agent that failed, and don't apply a partial/mismatched file.
3. Apply it without touching the model or re-translating anything else:
   ```bash
   python scripts/python/translation_pipeline/translate_video_batched.py \
     --output-dir "<VIDEO_DIRECTORY>/_generated/subtitles" --basename "<VIDEO>" \
     --apply-overrides <path/to/overrides.json>
   ```
   This updates the matching units (tier becomes `platform_override`), re-renders all SRT/report files, and rewrites the manifest to only whatever (if anything) is still unresolved.
4. If a manifest has 0 units after a run, it is deleted automatically -- its mere presence on disk means a video still has open items.

`--apply-overrides` only requires a non-empty translation; it no longer hard-rejects a reviewed override for missing Chinese/passthrough-shape (it logs a warning instead). That check was tuned for automated single-fragment output and was too narrow for legitimate reviewed content like `"R, G, D."` (three separate short variable-name tokens -- that course was a programming course) exceeding the passthrough rule's 2-word limit. A subagent or human that already reviewed the content gets the benefit of the doubt; the warning keeps such cases visible in the log without blocking the whole batch.

On the 2026-09-04 large-course batch this cut real remaining failures from 287 units to 229 (58 were reclassified as legitimate passthrough, see the validator note below) before any subagent translation was needed -- keep that reclassification step in mind before assuming every `unresolved_units` entry needs a full re-translation.

## Checkpointing and progress (2026-09-03)

A full-length lecture (hours, 1000+ units) does real translation work for tens of minutes before anything used to be written to disk -- the script wrote its SRT/report only once, at the very end. A live production run hit a crash (`IndexError` in cue rendering, see below) after finishing all translation for a ~2-hour video and lost that entire run. The script now checkpoints:

- Every `--checkpoint-every` (default 3) primary-tier batches, and after every individually-resolved isolated-retry/escalation unit, it atomically writes `<output-dir>/.checkpoints/<basename>.checkpoint.json` (fingerprinted by transcript content + resegmentation params) and a human-readable `<output-dir>/<basename>.progress.md` (units done/total, percent, this-run elapsed and ETA, tier counts).
- On startup, if a checkpoint exists whose fingerprint matches the current transcript+params, the script resumes: already-translated units are skipped and only the remainder is processed.
- On successful completion, both the checkpoint and the progress file are deleted -- their presence always means a video is mid-run or was interrupted.

This was verified by force-killing (`kill -9`) a run partway through and confirming a plain re-run resumes from the checkpoint rather than restarting.

`render_cues` also had two bugs found while investigating that crash, both fixed: (1) the reading-speed-driven cue split count could exceed the translated string's own character count, which crashed `split_text_balanced` with a negative-index `IndexError` -- fixed by clamping the split count to `min(computed, len(translation), len(source))`; (2) the "round up" arithmetic for the reading-speed split count silently truncated instead of rounding up (`-(-int(x) // 1)` is not a ceiling of `x`), so some over-fast cues were never actually split -- fixed with `math.ceil`.

## Reading speed: splitting alone cannot fix it (2026-09-04)

The two fixes just above made the split-count arithmetic correct, but a live 11-video large-course run then showed `max_reading_speed_cps` of 150-2200 (limit is 12) with some cues at 0 seconds duration. Root cause: **splitting one cue into more, shorter time slices does not lower its reading speed** -- character count and duration shrink by the same factor, so chars/second is unchanged. `render_cues` was replaced by `render_video_cues`, which operates on the whole video's unit sequence at once (not per-unit) and does what actually works:

1. First, extend a too-fast cue's end time into the silent gap before the next unit starts (free -- most lecture speech has small gaps, and this alone fixed ~61% of violations in the large-course data), capped so it can never overlap the next cue, with a `MIN_CUE_SECONDS` floor so a zero-duration unit never reaches the renderer.
2. Then run the existing `compact_cues_for_reading` from `align_reviewed_units_to_cues.py` (already used by the older hybrid pipeline) over the whole sequence -- it still splits an overly *long* cue into balanced pieces, but merges an overly *fast* cue with a neighbor instead of trying to split it, which is the operation that actually reduces chars/second.

After this fix, the same large-course batch went from `max_reading_speed_cps` 150-2200 down to exactly 12.0 on every video, with 0 zero-duration cues. Re-render already-translated videos (no model call, no re-translation) with:
```bash
python scripts/python/translation_pipeline/translate_video_batched.py --output-dir <dir> --basename <VIDEO> --rerender-only
```
This also reclassifies any `unresolved_placeholder` unit that now passes the passthrough exemption below (translation unchanged, just relabeled) before re-rendering.

## Validation false-positives on short proper nouns (2026-09-04)

`validate_batch_translation`'s Chinese-coverage check used to require Chinese characters in every translation, so a source like `"Android."`, `"iOS."`, or `"$5,000."` -- correctly translated by leaving it exactly as-is -- was rejected, forced through isolated retry and escalation, and usually ended up as an `unresolved_placeholder` anyway (its "failed" output was identical to the correct one). `allowed_passthrough(source, translation)` now exempts this specific shape: ≤2 English words with the translation an exact (case/spacing-insensitive) copy, or a source with no letters at all (pure numbers/punctuation) copied exactly. On the large-course batch this reclassified 58 of 287 flagged units (20%) with zero model calls. It does not relax the number-token or acronym-preservation checks for anything else -- a real untranslated long sentence still fails validation exactly as before (verified with a regression test).

## Quality bar and known residual errors

The user has explicitly relaxed the quality bar for this pipeline: minor translation imperfection is acceptable, the priority is that subtitle cues stay correctly aligned to audio. Do not inject a course-specific glossary into the translation prompt -- the prompt must stay general-purpose so it works unmodified on courses that have no glossary. Known residual error classes that batching and prompt tuning did not close, and should be treated as acceptable minor errors rather than blockers:

- An idiom (e.g. "touch wood") is often translated literally rather than by its pragmatic meaning, regardless of how much context the model is given. This is a stubborn Qwen3.5 habit on this specific model, not a context-availability problem.
- A course- or pronunciation-specific ASR mishearing that is not obviously nonsensical in context (e.g. "assessable" transcribed as "accessible") will not be corrected without a course glossary, which this pipeline deliberately does not use.
- 4B vs 9B: 4B is roughly 1.8x faster than 9B at the same batch size, but on real lecture content (not simple prose) it produced at least one meaning-changing error 9B did not (translating "we do moderate your marks" -- an official grade-adjustment process -- as "we can help you change your grade", which reads like favoritism). The user has chosen 4B as primary anyway; if a translated video reads as containing policy/grading-relevant mistranslations, consider re-running that video with 9B as primary via `--primary-model` (structural validation, not this kind of semantic drift, is what `--escalation-model` and the platform-manifest step catch).

## Known gap: chapters and notes

This script produces subtitle SRT files only (`<basename>.en.srt` / `.zh.srt` / `.bilingual.srt`), plus `<basename>.units.json` and `<basename>.translation-report.json`. It does **not** produce the `<VIDEO>.learning.json` that `build_video_learning_assets.py` expects for topic-organized bilingual Markdown notes -- that file's schema still assumes translations aligned 1:1 to Whisper's original segment indices, which this script's re-segmented units no longer are. Until that's reconciled, chapter/notes generation still follows the older `balanced-outline`/`quality-review` flow in [transcript-editor-protocol.md](transcript-editor-protocol.md) as a separate step, and `manage_learning_asset_queue.py` has not been updated to invoke this script -- run it directly per video for now rather than through the queue's claim/sync/advance lifecycle.
