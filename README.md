# NTU-Learn Downloader

An [Agent Skill](https://docs.claude.com/en/docs/claude-code/skills) that archives NTULearn
(Blackboard Ultra) course material — files, Kaltura lecture recordings, Media Gallery
recordings — and optionally turns those recordings into transcripts and bilingual
English/Chinese subtitles entirely on-device.

It is written for an agent runtime such as Claude Code or Codex: `SKILL.md` is the
instruction set the agent follows, and `scripts/` holds the Python it calls. The scripts are
plain CLIs, so you can also run the whole pipeline by hand.

## What it actually does

| Stage | Needs | Result |
|---|---|---|
| **Download** | Any OS, Chrome logged into NTULearn | Course files (PDF/PPTX/notebooks/…), Kaltura lecture videos, Media Gallery recordings, all recorded in an incremental `course_manifest.json` |
| **Transcribe** | Apple Silicon | Word-level-timestamped transcripts via Qwen3-ASR (mlx-whisper as fallback), biased with a per-course glossary |
| **Translate** | Apple Silicon | English / Chinese / bilingual `.srt`, translated locally with an MLX model — no API key, nothing leaves the machine |

Design points that took the most iteration, in case you are building something similar:

- **Incremental by default.** Every run merges into the existing manifest instead of
  overwriting it, and skips anything already on disk. Re-running on a course you already
  downloaded only fetches what is new.
- **Media Gallery needs a real Kaltura session.** Copied browser cookies alone return
  "Access Denied"; you have to follow the course's Blackboard LTI launch redirect in the same
  browser context first. See [references/workflow.md](references/workflow.md).
- **Glossary bias beats prompt priming for ASR.** Qwen3-ASR applies a vocabulary `context` on
  every inference; on 8 known misrecognitions it scored 8/8 against Whisper's 6/8, whose
  `initial_prompt` only reaches the first 30-second window.
- **Subtitles are re-segmented before translation.** Translating Whisper's own segment grid
  segment-by-segment was the root cause of most failures: it splits sentences mid-idiom. The
  pipeline rebuilds sentence-complete units from word timestamps first.
- **Reading speed is enforced across the whole video**, not per cue — splitting a too-fast cue
  into shorter cues does not lower its characters-per-second.

## Requirements

- **Python 3.10+**
- **Chrome**, logged into NTULearn. Cookies are read with `browser_cookie3`; the scripts never
  print, log, or store cookie values.
- **ffmpeg** for audio decode/remux.
- **Apple Silicon** for the transcribe/translate stages only — they run on [MLX](https://github.com/ml-explore/mlx)
  via Metal. The download stage has no such requirement, so you can download on any machine and
  transcribe on a Mac.
- Roughly **12 GB** of model downloads if you want subtitles.

## Quick start

```bash
git clone https://github.com/xiangtaoxiao/ntu-learn-downloader.git
cd /wherever/you/want/courses/to/land

# 1. See what is missing. Installs and writes nothing.
python /path/to/ntu-learn-downloader/scripts/setup_skill.py

# 2. Tell it where things go, and install only the stages you need.
python /path/to/ntu-learn-downloader/scripts/setup_skill.py --workspace-root . --save
python /path/to/ntu-learn-downloader/scripts/setup_skill.py --create-venvs download --save

# Subtitles too? Add the Apple-Silicon stages and pre-fetch their models.
python /path/to/ntu-learn-downloader/scripts/setup_skill.py --create-venvs transcribe,qwen --save
python /path/to/ntu-learn-downloader/scripts/setup_skill.py --download-models asr,translation
```

`setup_skill.py` reports every dependency as `[ok]` / `[--]` missing / `[!!]` warning, each with
the exact command that fixes it. `--json` gives an agent the same thing machine-readably.

Already manage your own environment? Point at its interpreter instead of creating a venv:

```bash
python scripts/setup_skill.py --transcribe-python /path/to/your/python --save
```

**It will not install into an environment it did not create.** `--create-venvs` refuses to write
into a conda/mamba prefix, so it cannot disturb an existing conda setup.

Then follow [SKILL.md](SKILL.md) — or just point your agent at this directory and ask it to
download a course.

## Configuration

Nothing machine-specific is hardcoded. Every path and model resolves through
`scripts/python/skill_config.py`, first hit wins:

1. an environment variable (`NTU_WORKSPACE_ROOT`, `NTU_TRANSCRIBE_PYTHON`, `NTU_TRANSLATION_MODEL`, …)
2. the config file written by `setup_skill.py --save` — `~/.config/ntu-learn-downloader/config.json`
3. a portable default derived from the current working directory

Inspect what resolved:

```bash
python scripts/python/skill_config.py                    # everything, as JSON
python scripts/python/skill_config.py transcribe_python  # one value
```

| Key | Default |
|---|---|
| `workspace_root` | current working directory |
| `courses_dir` | `<workspace>/learn` |
| `glossary_dir` | `<workspace>/data/glossaries` |
| `log_dir` | `<workspace>/log` |
| `asr_model` | `Qwen/Qwen3-ASR-1.7B` (+ `Qwen/Qwen3-ForcedAligner-0.6B`) |
| `whisper_model` | `mlx-community/whisper-large-v3-mlx` (fallback engine) |
| `translation_model` | `mlx-community/Hy-MT2-7B-4bit` |
| `course_code_pattern` | `[A-Z]{2}\d{4}` — change it for other institutions' course numbering |

### Course glossaries

Course-specific terminology lives in one place only: a glossary JSON per course. Both ASR
engines read it — Qwen3-ASR as its vocabulary bias, Whisper as its `initial_prompt` — so
adding a course never means editing code.

```bash
python scripts/python/build_course_glossary.py AB1234
python scripts/python/build_course_glossary.py AB1234 --add "scikit-learn,Kaltura"
python scripts/python/build_course_glossary.py AB1234 --context "Lecture on applied ML."
```

Terms are extracted from the course's slide PDFs and normalised by an LLM CLI (by default
`claude -p`; set `glossary_normaliser_cmd` to any stdin→stdout command) because ASR bias only
works when spellings are exactly right: `scikit-learn` biases correctly, `Scikit Learn` does
not. No such CLI? Use `--no-pdf` and add terms with `--add`. See
[examples/glossary.example.json](examples/glossary.example.json).

## Layout

```text
SKILL.md                  # the agent-facing instruction set
scripts/
  setup_skill.py          # first-run setup + health check
  download_media_gallery.py
  python/
    skill_config.py       # all path/model resolution
    build_course_glossary.py
    download_ntulearn_*.py
    transcribe_*.py
    translation_pipeline/
references/               # API details, translation pipeline design, quality gates
examples/
requirements-*.txt        # one per stage; they are intentionally separate venvs
```

Stages are separate virtualenvs on purpose: `mlx-qwen3-asr` pins versions that conflict with
`mlx-whisper`/`mlx-lm`, and the download stage needs neither.

## Scope and responsible use

This is a personal archiving tool: it downloads material from courses **you are already
enrolled in and can already access**, using your own browser session. It circumvents no
access control and stores no credentials.

You remain responsible for complying with your institution's acceptable-use policy and with
copyright. Lecture recordings, slides and generated transcripts are the copyright of their
authors — keep them for your own study, and do not redistribute them. `.gitignore` excludes
`learn/` and `data/glossaries/` so course content and slide-derived glossaries cannot be
committed by accident.

Not affiliated with, endorsed by, or supported by NTU, Blackboard, or Kaltura.

## Status

Extracted from a personal workspace and released as-is, so expect rough edges outside the
paths its author uses. The topic-organized Markdown notes flow
(`build_video_learning_assets.py` and the worker protocol in `references/`) is **paused** and
not reconciled with the current subtitle pipeline — the code and docs are kept for whenever it
resumes. Issues and PRs welcome.

## License

[MIT](LICENSE)
