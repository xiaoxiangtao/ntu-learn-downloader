# Local Qwen MLX Translation

**Superseded for subtitle translation** (2026-09-03): translating Whisper's own per-segment grid in isolation -- with or without neighbor context -- turned out to be the root cause of this file's Qwen3-14B failures below, and the same failures were reproduced with Qwen3.5-9B on the same real segments. Subtitle translation now uses word-level-timestamp resegmentation + batched translation; read [batched-qwen-translation.md](batched-qwen-translation.md) and use `scripts/python/translation_pipeline/translate_video_batched.py` instead. This file is kept for its documented failure analysis (still relevant background) and because its `fast-translation`/topic-outlining/quality-review distinction still applies to the separate, unresolved topic-notes flow described in [transcript-editor-protocol.md](transcript-editor-protocol.md).

Use this mode only for one-to-one `fast-translation` batches after the requested MLX model is already cached locally. It does not replace Whisper, topic outlining, quality review, deterministic rendering, or the file-backed queue.

## Preconditions

- Run on an Apple Silicon host process with Metal access. An agent sandbox may not expose Metal even when the user's terminal does.
- Use one persistent model process. Never load a 14B model once per batch or launch parallel model copies on a 16 GB machine.
- Resolve the model from the local Hugging Face cache by default; do not download or upgrade it implicitly.
- Complete one claimed batch as a pilot before using `--max-jobs 0`.

## Worker

Run with the Python environment that contains `mlx-lm`:

```bash
python scripts/python/run_local_translation_worker.py \
  --source-dir "learn/<COURSE_LABEL>/videos" \
  --course-label "<COURSE_LABEL>" \
  --model "mlx-community/Qwen3-14B-4bit" \
  --max-jobs 1
```

The worker loads the model once, claims only translation jobs, and uses MLX continuous batching to run several isolated single-segment prompts together. Never expose adjacent Whisper segments in the same prompt: Qwen3 may otherwise move meaning across subtitle timestamps even when instructed not to. It disables Qwen3 thinking through the chat template, uses deterministic decoding, validates exact indexes/count/order, Chinese coverage, numbers, and technical acronyms for every response, then atomically writes the queue's required output path. Invalid raw responses stay under that video's `_generated/.work/` directory for diagnosis. A failed claim is released immediately or marked failed at the queue's attempt limit instead of waiting for lease expiry. Keep the default isolated batch size of 8 unless a representative pilot proves another value is faster without exceeding memory.

After the pilot, inspect source/translation pairs from the beginning, middle, and end. Check terminology, numbers, names, formulas, omissions, invented explanations, English copying, and natural Chinese. Only after this inspection passes may `--max-jobs 0` process all currently available translation batches.

## Current Qwen3-14B boundary

The `mlx-community/Qwen3-14B-4bit` pilot on a 16 GB M1 Pro did not pass final subtitle quality. Shared prompts moved meaning across adjacent Whisper indexes; isolated prompts preserved indexes but produced context-sensitive errors such as interpreting `No.` as an abbreviation and mistranslating idioms split across segments. Automated structural gates did not catch every semantic error. Treat this model's output as a draft only and do not run `--max-jobs 0` for formal assets unless one of these safeguards is added and piloted:

- a platform-native worker reviews and repairs every local draft batch before promotion to the queue's final translation path; or
- the pipeline is redesigned around sentence-level translation units and renders subtitle cues from those units instead of requiring one translation per Whisper fragment.

Do not mark a local candidate batch complete merely because its JSON, indexes, Chinese coverage, numbers, and acronyms pass automated validation.

Use a platform-native `balanced-outline` worker after translations complete. Do not send a full long lecture to this 14B/16 GB local worker for chapter outlining unless a separate memory and semantic-quality pilot passes.
