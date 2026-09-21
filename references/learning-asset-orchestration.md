# Resumable Learning-Asset Orchestration

Use the file-backed queue whenever more than one video needs translation, subtitles, or notes. It prevents completed worker files from being stranded when an interactive agent turn ends.

## Queue lifecycle

Initialize or resume a source directory:

```bash
python3 scripts/python/manage_learning_asset_queue.py sync \
  --source-dir "learn/<COURSE_LABEL>/videos" \
  --course-label "<COURSE_LABEL>"
```

The queue is stored at `videos/_generated/.pipeline/learning_asset_queue.json`; the human-readable report is `videos/_generated/processing-progress.md`. Intermediate editor inputs, translations, chapter files, leases, and retries live beneath `videos/_generated/.work/<VIDEO>/`. Final transcript, subtitle, and note directories remain uncluttered.

The states are `missing_transcript`, `translation_pending`, `translating`, `outline_pending`, `outlining`, `ready_to_render`, `completed`, and `failed`. A worker result is not progress-complete until the deterministic renderer succeeds and the manifest is updated.

## Runtime loop

1. Run `sync` to discover completed files and release expired claims.
2. Claim up to the runtime's available worker slots:

```bash
python3 scripts/python/manage_learning_asset_queue.py claim \
  --source-dir "learn/<COURSE_LABEL>/videos" \
  --course-label "<COURSE_LABEL>" \
  --kind translation --limit 3
```

3. Give each returned job to a `fast-translation` worker using the transcript-editor protocol. The worker must write exactly the returned `output_path`.
4. Run `sync`; claim outline jobs with `--kind outline` and use `balanced-outline` workers.
5. Run `advance --manifest <course_manifest.json>`. It assembles only complete contiguous batches, applies the normal quality gate, renders SRT/notes, and updates the manifest.
6. Repeat until the status report says every video is `completed`, or stop and report a concrete `failed` error.

Claims have expiring leases, so a crashed or ended runtime does not permanently strand work. A job becomes `failed` after three unsuccessful claims instead of retrying forever; after inspection, `sync --retry-failed` resets only failed work. The next Codex, Claude Code, or OpenClaw invocation resumes from the same queue. Runtime-specific agents are adapters only; queue state, validation, and rendering stay platform-neutral.

Queue claims use an operating-system file lock around the complete read-modify-write cycle, preventing two local runtimes from claiming the same batch. A claim payload is self-contained:

```json
{
  "kind": "translation or outline",
  "video": "video stem",
  "course_label": "course label",
  "editor_input_path": "compact non-empty indexed transcript",
  "transcript_path": "original complete Whisper JSON",
  "segment_count": 519,
  "output_path": "required worker output",
  "attempt": 1,
  "start_index": 0,
  "end_index": 74
}
```

`start_index` and `end_index` occur only on translation jobs. Outline workers use `transcript_path` for the complete transcript and `editor_input_path` for the exact contiguous indexes. The renderer always rebuilds `learning.json` from the queue's current completed batches and chapter file; an old standalone `learning.json` never makes a video ready.
