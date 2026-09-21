# Learning Asset Quality Gate

Read this before generating translated subtitles or topic-organized notes.

## 1. Whisper preflight

Inspect the first, middle, and final non-empty transcript segments. Reject or re-transcribe if an initial prompt, silence-loop text, or another repeated non-audio phrase appears. Use a compact terminology-only initial prompt; do not put instructions such as “transcribe faithfully” in the prompt.

## 2. Single-video pilot

Use the transcript-editor protocol for exactly one representative video before a batch. The parent must run the local renderer and inspect:

- three source/Chinese pairs from the beginning, middle, and end: Chinese is natural and faithful rather than a prefixed source echo or English-Chinese word substitution;
- every chapter title: it describes that time range and is not a fixed generic label;
- the rendered note: each time-bounded topic has concise English and Chinese summaries, not a concatenated transcript;
- subtitle files: timestamps and source/Chinese pairing align.

Only then may the remaining videos use the same workflow. For long courses, repeat the inspection on at least one item per distinct lecture type (lecture, tutorial, short clip).

## 3. Completion and recovery

Automated checks reject template prefixes, inadequate Chinese coverage, repeated chapter titles, and missing summaries. Treat any failure as a failed asset, not a completed one. Do not update the manifest to `completed` or tell the user that the batch is complete until the gate passes.

Subtitle sidecars are the only subtitle output. Generate SRT only; never create VTT or a separate embedded-subtitle MP4. If generated assets fail review, preserve videos and raw Whisper JSON/SRT/MD. Remove or mark only the derived translation, subtitle, and note assets after confirming the exact targets with the user.
