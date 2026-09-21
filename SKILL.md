---
name: ntu-learn-downloader
description: Download NTULearn course materials from Blackboard Ultra, including incremental Kaltura and Media Gallery recordings. After video download, optionally create Apple-Silicon-accelerated Whisper transcripts, Chinese and bilingual subtitles, and topic-organized bilingual Markdown notes.
---

# NTU-Learn Downloader

Download course files and recorded videos from NTULearn without assuming a fixed folder structure.

Self-contained: every script this skill calls lives under its own `scripts/` folder
(`scripts/setup_skill.py`, `scripts/download_media_gallery.py`, `scripts/python/...`). Run its
commands from whatever project/output directory you want `learn/`, `log/` etc. created in — pass
this skill's own installation path when invoking a script (e.g.
`<skill_dir>/scripts/python/download_ntulearn_course_general.py`), but keep `--out-dir` and other
data paths relative to your current working directory.

**No absolute path belongs in this document or in any script here.** Every machine-specific
value — interpreter paths, output directories, model names — is resolved by
`scripts/python/skill_config.py` from, in order: an `NTU_*` environment variable, the config file
written by `scripts/setup_skill.py`, then a portable default. Read one value with
`python <skill_dir>/scripts/python/skill_config.py <key>`, or all of them with no argument.

## First run: initialise before doing anything else

Run this once per machine. It is also the right first move whenever a command below fails with a
missing interpreter or module.

```bash
python <skill_dir>/scripts/setup_skill.py          # report only; installs and writes nothing
```

The report lists each dependency as `[ok]` / `[--]` (missing) / `[!!]` (warning), with the exact
command that fixes each gap. Add `--json` for a machine-readable version when you need to branch on
the result.

**Then, before installing anything, ask the user two things** — do not silently pick for them:

1. **Where should course material and logs go?** The default is the current working directory
   (`./learn`, `./log`, `./data/glossaries`). Confirm that or take their path. If they say they
   don't care, use the default and tell them what you chose.
2. **Which stages do they actually want?** The download stage alone is enough to fetch course files
   and videos, and it runs on any platform. Transcription and translation need Apple Silicon and
   about 12 GB of model downloads — don't install them unless the user wants subtitles.

Record the answers, then install only what they asked for:

```bash
# Paths (omit any the user did not specify; --save persists them to the config file)
python <skill_dir>/scripts/setup_skill.py --workspace-root <PATH> --save

# Stages: download | transcribe | qwen | all. Creates one venv per stage under <workspace>/.venvs
python <skill_dir>/scripts/setup_skill.py --create-venvs download --save
python <skill_dir>/scripts/setup_skill.py --create-venvs transcribe,qwen --save

# Or reuse an interpreter the user already manages, instead of creating a venv:
python <skill_dir>/scripts/setup_skill.py --transcribe-python /path/to/python --save

# Local models (several GB each; only for the subtitle stages)
python <skill_dir>/scripts/setup_skill.py --download-models asr,translation
```

Rules for this step:

- **Never install into an environment you did not create.** `--create-venvs` refuses to write into a
  conda/mamba prefix, and you must not `pip install` into a user's existing conda or system Python to
  satisfy a missing module. If their environment already has the packages, point at its interpreter
  with `--<stage>-python` instead.
- **Stages are separate virtualenvs on purpose**: `mlx-qwen3-asr` pins versions that conflict with
  `mlx-whisper`/`mlx-lm`, and the download stage needs neither.
- Models download on first use anyway; `--download-models` only front-loads the wait. Tell the user
  the size before starting it.
- Re-run the bare `setup_skill.py` afterwards to confirm the gaps are closed.

### Prerequisites the setup script only reports on

- The user must be logged into NTULearn in Chrome. Cookies are read with `browser_cookie3`;
  **never print, log, or save cookie values.**
- `ffmpeg` for audio decode/remux (the download stage also ships `imageio-ffmpeg`).
- Apple Silicon for the transcription/translation stages — MLX runs on Metal. The download stage has
  no such requirement, so on other hardware download here and transcribe elsewhere.

## Workflow

Throughout, `$DL` / `$TR` / `$QW` stand for each stage's interpreter. Resolve them once per session:

```bash
SKILL=<skill_dir>
DL=$(python "$SKILL/scripts/python/skill_config.py" download_python)
TR=$(python "$SKILL/scripts/python/skill_config.py" transcribe_python)
```

1. From a course URL, extract `courseId`. It has the form `_1234567_1`.
2. Query the course label:

```bash
curl -sS https://ntulearn.ntu.edu.sg/learn/api/public/v1/courses/<courseId> -H 'Cookie: ...'
```

Use `browser_cookie3` or the existing Chrome session instead of putting cookies in shell history.

3. Choose an output folder that includes the course label:

```text
learn/<COURSE_LABEL>
```

4. Download files:

```bash
"$DL" "$SKILL/scripts/python/download_ntulearn_course_general.py" \
  --course-id <courseId> \
  --label <COURSE_LABEL> \
  --out-dir "learn/<COURSE_LABEL>"
```

5. Download LTI/Kaltura videos:

```bash
"$DL" "$SKILL/scripts/python/download_ntulearn_videos_general.py" \
  --course-id <courseId> \
  --label <COURSE_LABEL> \
  --out-dir "learn/<COURSE_LABEL>"
```

6. If the course has a Media Gallery, download it. A direct visit to the Kaltura channel/media URLs
returns "Access Denied" unless a Kaltura session was first established via the course's Blackboard LTI
launch redirect, so pass `--lti-launch-url` — the browser cookies copied via `browser_cookie3` are not
enough on their own. Find this URL by looking for the `title == "Media Gallery"` entry in the `videos`
array that step 4/5 wrote into `course_manifest.json` (its `launch_link`, of the form
`.../execute/blti/launchPlacement?blti_placement_id=...&content_id=...&course_id=<courseId>&wrapped=true`);
if step 4/5 already replaced that array with only actual lecture videos, rerun step 4 once to repopulate
the raw LTI list, note the Media Gallery launch link, then proceed:

```bash
"$DL" "$SKILL/scripts/download_media_gallery.py" \
  --label <COURSE_LABEL> \
  --out-dir "learn/<COURSE_LABEL>" \
  --gallery-url <final-kaltura-channel-url> \
  --lti-launch-url <the Media Gallery launch_link found above>
```

If the channel page parses to 0 items, that is very likely session/auth flakiness (or a missing
`--lti-launch-url`), not an actually-empty gallery — the script keeps existing `media_gallery` manifest
entries untouched in that case rather than wiping them, but confirm by retrying with a fresh
`--lti-launch-url` before concluding the gallery is really empty.

7. When the user requests subtitles or transcript notes, process each successfully validated MP4 after
   download.

   **ASR engine: Qwen3-ASR-1.7B by default** (`--engine qwen`, the default of
   `scripts/python/transcribe_video_audio.py`), with a per-course glossary as context bias. It runs in
   the `qwen` stage venv via the sibling `scripts/python/transcribe_with_qwen.py`, and falls back to
   Whisper automatically if that venv is missing. Why: on 8 known misrecognitions it got 8/8 with the
   glossary vs Whisper 6/8 and Apple SpeechAnalyzer 0/8, ~7–11x realtime, timestamps come from the
   audio itself. It chunks audio at ≤30 s and re-transcribes any chunk that recites the glossary
   instead of the speech (context echo) without context. Output JSON segments carry Whisper-style
   `words` so the translator below works unchanged. `--engine whisper` restores the mlx-whisper path
   (which must run with `word_timestamps=True`, already its default).

   **Course-specific terminology lives only in the glossary file, never in code.** Build one per
   course before transcribing it:

```bash
"$TR" "$SKILL/scripts/python/build_course_glossary.py" <COURSE_CODE>
"$TR" "$SKILL/scripts/python/build_course_glossary.py" <COURSE_CODE> --add "term one,term two"
"$TR" "$SKILL/scripts/python/build_course_glossary.py" <COURSE_CODE> --context "Lecture on <subject>."
```

   Glossaries are written to the configured `glossary_dir` (default `<workspace>/data/glossaries/`);
   see `examples/glossary.example.json` for the format. Terms are extracted from the course's slide
   PDFs and normalised by an LLM CLI (default `claude -p`, configurable via `glossary_normaliser_cmd`)
   because ASR bias only works when spellings are exactly right — `scikit-learn`, not `Scikit Learn`.
   No such CLI installed? Pass `--no-pdf` and supply terms with `--add`.

   Keep a glossary focused on high-risk terms and, in `prompt_context`, on genuinely useful delivery
   context. Do not add irrelevant institution or location metadata — it only crowds out Whisper's
   30-second prompt window. Do not call an external translation API unless the user explicitly requests
   unattended API automation.

   Pass `--course-label` so the script can find the matching glossary. The course code is matched with
   the `course_code_pattern` setting (default: two letters plus four digits); override it for other
   institutions' numbering rather than editing code.

For a single video:

```bash
"$TR" "$SKILL/scripts/python/transcribe_video_audio.py" "<VIDEO>.mp4" \
  --course-label "<COURSE_LABEL>" \
  --output-dir "<VIDEO_DIRECTORY>/_generated/transcripts" \
  --formats json,srt,md
```

For every MP4 in a course (or a single subfolder such as `media_gallery/`), incrementally: skips
videos whose transcript JSON already exists.

```bash
"$TR" "$SKILL/scripts/python/transcribe_course_videos.py" \
  --course-dir "learn/<COURSE_LABEL>/media_gallery" \
  --course-label "<COURSE_LABEL>-media_gallery"
```

**Subtitles (current default)**: read [batched-qwen-translation.md](references/batched-qwen-translation.md)
and run `scripts/python/translation_pipeline/translate_video_batched.py` directly per video. It
resegments the transcript's word-level timestamps into sentence-complete units (pure code, sidesteps
Whisper's own segment grid, which can split an idiom mid-word), translates them in batches with a local
MLX model — **default Hy-MT2-7B-4bit with a colloquial-lecture style instruction** (judged better than
Qwen3.5-4B once given the same informal-tone requirements; more accurate on maths/technical sentences;
batches are sent via Hy-MT2's Delimiters template and a delimiter mismatch falls through to isolated
retry; `--primary-model mlx-community/Qwen3.5-4B-MLX-4bit` restores Qwen, and
`setup_skill.py --translation-model` changes the default) — and renders English/Chinese/bilingual SRT
purely from timing, with no LLM cue-realignment call needed. Batch/unit failures retry in isolation
rather than aborting the video; anything still unresolved is placed with an English placeholder, listed
in `<basename>.translation-report.json`, and written to `<basename>.needs-platform-translation.json`
for a subagent to translate and apply via `--apply-overrides` — see batched-qwen-translation.md's
"Platform escalation" section. Nothing is ever silently dropped. Minor translation imperfection is
acceptable as long as cues stay aligned; do not inject a course-specific glossary into its prompt.

```bash
"$TR" "$SKILL/scripts/python/translation_pipeline/translate_video_batched.py" \
  --transcript "<VIDEO_DIRECTORY>/_generated/transcripts/<VIDEO>.json" \
  --course-label "<COURSE_LABEL>" \
  --output-dir "<VIDEO_DIRECTORY>/_generated/subtitles" \
  --basename "<VIDEO>"
```

`scripts/python/manage_learning_asset_queue.py` has not been updated to invoke this script yet, so for
multi-video subtitle work loop over videos directly rather than through the queue.

**Tidy up after translation is confirmed complete**: once every video in a course's batch shows
`unresolved_units: []` in its `<basename>.translation-report.json` (and any
`<basename>.needs-platform-translation.json` from that batch has been resolved), run:

```bash
"$TR" "$SKILL/scripts/python/organize_video_generated_outputs.py" \
  --generated-dir "<VIDEO_DIRECTORY>/_generated"
```

This leaves only `<basename>.bilingual.srt` and `<basename>.en.srt` in `subtitles/` (the two subtitle
deliverables users actually want browsing that folder) and moves everything else out of the way without
deleting it: `.zh.srt` / `.units.json` / `.translation-report.json` go to `subtitles/.archive/`; when a
re-render creates a newer process artifact with an already-archived name, the newer revision goes to
`subtitles/.archive/revisions/` instead of being left at the root or overwriting audit history. The
older `notes/`, `.pipeline/`, `.work/` directories (paused topic-notes pipeline byproducts, if present)
go to `_generated/.archive/`. It also backfills `subtitles/<basename>.en.srt` from
`transcripts/<basename>.srt` for any video whose subtitles came from the older worker pipeline (which
never wrote an `.en.srt` into `subtitles/`). Safe to re-run — already-organized files are left alone,
nothing is ever overwritten. Do not run this before confirming translation is actually done; it does not
check completeness itself, only reorganizes what's already on disk.

**Topic notes (paused)**: this step is on hold — do not run
`scripts/python/build_video_learning_assets.py` or the `fast-translation`/`balanced-outline`/
`quality-review` worker flow below unless the user explicitly asks to resume it. Only produce subtitles
(above) for now. The description of the flow is kept for when it resumes, since it's not being
redesigned, just deferred:

`scripts/python/build_video_learning_assets.py`'s topic-organized bilingual Markdown notes need a
`<VIDEO>.learning.json` combining per-segment translations and chapters, produced by a worker following
[the transcript-editor protocol](references/transcript-editor-protocol.md) (`fast-translation` for the
translations, `balanced-outline` for topic boundaries, `quality-review` for targeted terminology checks).
This path is independent of the subtitle SRT above and has not been reconciled with the batched
translator's re-segmented units — see [batched-qwen-translation.md](references/batched-qwen-translation.md)'s
"Known gap" section. For a long transcript, use the protocol's **Long-transcript batch contract**; for
multi-video work, read [the resumable orchestration workflow](references/learning-asset-orchestration.md)
and use `scripts/python/manage_learning_asset_queue.py`, which stores expiring worker claims and
recoverable stage state and only marks a video complete after deterministic assembly and rendering
succeed.

```json
{
  "translations": ["one Chinese translation for every Whisper segment, in order"],
  "chapters": [
    {
      "start_index": 0,
      "end_index": 42,
      "title_en": "English topic",
      "title_zh": "中文主题",
      "summary_en": "Substantive English chapter summary.",
      "summary_zh": "实质性的中文章节摘要。"
    }
  ]
}
```

Chapter ranges must be contiguous and cover every segment exactly once. The parent validates the
returned JSON for structural and semantic-quality gates before rendering: translation count and Chinese
coverage, no template-prefix/source-copying outputs, meaningful English/Chinese chapter titles, distinct
topic boundaries, and substantive bilingual chapter overviews. Never render or update a manifest from a
worker result that fails these gates. Each Markdown chapter contains a concise overview followed by
paragraph-merged English lecture prose and its complete Chinese translation, separated by a horizontal
rule without repetitive language headings; it must retain the lecture's details rather than replacing
them with a summary.

```bash
"$TR" "$SKILL/scripts/python/build_video_learning_assets.py" \
  --video "<VIDEO>.mp4" \
  --transcript-json "<VIDEO>.json" \
  --learning-data "<VIDEO>.learning.json" \
  --course-label "<COURSE_LABEL>" \
  --manifest "learn/<COURSE_LABEL>/course_manifest.json"
```

This creates original Whisper JSON, English SRT, Chinese SRT, bilingual SRT, and topic-organized
bilingual Markdown notes. Prefer the batched translator's SRT output over this path's SRT output for the
actual subtitle files; use this path mainly for the Markdown notes it produces. Generate subtitle
sidecars only: never create an embedded-subtitle or duplicate MP4, and never generate VTT. The source
MP4, raw JSON, and agent-reviewed learning JSON are immutable inputs. Record derivative paths in the
relevant `videos` or `media_gallery` manifest entry only after the complete post-processing succeeds.

Store video-derived files under the source directory's `_generated/` child. Source MP4s remain directly
under `videos/` or `media_gallery/`:

```text
media_gallery/
├── <VIDEO>.mp4
└── _generated/
    ├── transcripts/       # JSON, English SRT, raw MD, learning JSON
    ├── subtitles/         # Chinese and bilingual SRT only
    └── notes/             # detailed, topic-organized bilingual Markdown
```

For an existing course that has legacy sidecar files beside MP4s, migrate only the raw Whisper files
before resuming work:

```bash
"$TR" "$SKILL/scripts/python/organize_video_assets.py" \
  --course-dir "learn/<COURSE_LABEL>" \
  --course-label "<COURSE_LABEL>"
```

## Learning-asset quality gate

This checklist targets the older worker-based topic-notes flow (translations + chapters + rendered
Markdown). Before processing a batch through that flow, read
[the quality-gate checklist](references/learning-asset-quality.md) and complete it on one representative
video. A worker's count/range report is necessary but not sufficient: the parent must inspect source,
Chinese translation, chapter boundaries, and the rendered Markdown sample before declaring the pilot
valid or starting the remaining videos. If the pilot fails, stop post-processing, retain source videos
and raw Whisper files, invalidate only derived assets with user authorization
(`scripts/python/invalidate_video_learning_assets.py`), and fix the workflow before retrying. Never
report assets as complete until both automated validation and the pilot inspection pass.

For the batched subtitle translator, the equivalent checks are in
[batched-qwen-translation.md](references/batched-qwen-translation.md): read
`<basename>.translation-report.json` for `unresolved_units` and reading-speed, and spot-check a few cues
against the known residual error classes listed there — these are accepted as minor errors under the
relaxed quality bar, not failures requiring a re-run.

For English lectures, set `language=en` and rely on the course glossary for terminology. The glossary
must not be used to request translation or summarization from Whisper.

## Incremental / Append Behavior

- Each run reads `course_manifest.json` in the output directory.
- File downloads are not restricted by type (csv/txt/ipynb/etc. included). Only entries without a URL
  are skipped. Also check nested folders/documents: embedded attachments in `ultraDocumentBody` pages
  are collected by the script.
- Existing downloaded files and videos are skipped when their `local_path` still exists.
- New resources are added without deleting previous entries.
- Re-running with the same course folder is safe.
- Skip post-processing only when all expected learning assets are present in the manifest and on disk.
  If only part of an earlier run exists, retain the source JSON and regenerate missing derivatives;
  never infer accurate end timestamps from Markdown alone.
- For a multi-video post-processing request, keep running the resumable queue loop until every requested
  video reaches `completed` or a concrete `failed` state is reported. Ending an interactive turn must not
  discard queue state; the next runtime invocation resumes expired or pending jobs. Launch long
  transcription/translation batches in the background (your runtime's background-execution mechanism,
  not a manual trailing `&`) so completion is reported back automatically instead of silently detaching.

## Naming Rules

- Course output directory must include the course label, not only `courseId`.
- Preserve the source folder hierarchy for lessons and folders.
- Use the course page display name when source metadata has mismatched `displayName` and `linkName`.
- Files may be flattened if the user says the course page shows direct PDFs rather than visible folders.
- Logs go to the configured `log_dir` with names matching the script and course label.
- Never log browser cookie values or raw authorization headers. Do not create or require an API key for
  the worker-first translation flow.

## When Stuck

- `python <skill_dir>/scripts/setup_skill.py` — environment gaps, with the fix for each.
- [references/workflow.md](references/workflow.md) — API endpoints, Blackboard content-type handling,
  Kaltura HLS capture, and troubleshooting.
