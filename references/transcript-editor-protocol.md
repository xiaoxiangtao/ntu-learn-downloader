# Course Transcript Editor Protocol

Use this protocol for a delegated worker in any agent runtime. It is platform-neutral: Codex, Claude Code, OpenClaw, or an isolated task in a runtime without subagents must use the same input, output, and validation rules.

## Worker contract

The worker receives only:

- the path to one Whisper JSON transcript;
- the course label and optional glossary or source-note paths;
- the required output path `<VIDEO>.learning.json`.

It must not download material, modify the source video or transcript, write subtitle files, or update `course_manifest.json`.

For every non-empty Whisper segment, translate the English text faithfully into natural Simplified Chinese. Preserve technical terms, names, numbers, code, and the exact segment order. Never use prefixes such as `本段内容：` or `中文译文：`, never echo the English sentence as a substitute for translation, and never mix English function words into a Chinese sentence merely to satisfy the count. Then create chronological, semantically distinct topic chapters from the complete transcript. Chapter ranges must be contiguous and cover every segment exactly once.

Write only this JSON object:

```json
{
  "translations": ["one non-empty Chinese translation for every segment, in source order"],
  "chapters": [
    {
      "start_index": 0,
      "end_index": 42,
      "title_en": "English topic",
      "title_zh": "中文主题",
      "summary_en": "A faithful, substantive paragraph covering the chapter's claims, examples, and conclusions.",
      "summary_zh": "忠实概括本章论点、示例和结论的中文段落。"
    }
  ]
}
```

The two summaries must be real chapter-level prose, not a generic template or an unedited concatenation of transcript segments. They are only chapter overviews: the parent renders every source segment and its translation into readable merged paragraphs, so do not omit details from translations. Chapter titles must describe the actual topic and be distinct whenever the content changes. Before returning, validate that translation count equals the count of non-empty segments and that chapters have no gap or overlap. Return a brief completion summary and the output path.

**Note (2026-09-03):** for subtitle SRT output, `fast-translation` as an isolated-per-Whisper-segment worker is superseded by `scripts/python/translation_pipeline/translate_video_batched.py` -- see [batched-qwen-translation.md](batched-qwen-translation.md). This protocol's `fast-translation`/`balanced-outline`/`quality-review` profiles remain current for the separate topic-notes flow (translations + chapters feeding `build_video_learning_assets.py`), which has not yet been reconciled with the batched translator's re-segmented units.

## Execution profiles

| Profile | Work | Reasoning | Quality guard |
|---|---|---|---|
| `fast-translation` | One-to-one translation batches | `low` | Count/order and natural-Chinese sampling are mandatory. |
| `balanced-outline` | Topic chapters, bilingual titles, and bilingual summaries | `low` or `medium` | Ranges must be contiguous; titles and summaries must be topic-specific. |
| `quality-review` | Glossary, numbers, and a sample of difficult segments | `medium` | Revise only identified entries. |

Default to `fast-translation` with a fast, economical model and low reasoning. Use `balanced-outline` after all batches are available. Before returning, sample the beginning, middle, and end of each chapter against the source; reject templated prefixes, source-language copying, identical chapter titles, and fixed-size chapter splitting. Run `quality-review` for technical courses, low-confidence transcription, or when the user requests a higher assurance level. Do not use a high-cost model for all translation batches by default.

A configured local MLX model may implement `fast-translation` if it writes the same batch JSON and passes the same validation gates. Local execution changes only the worker adapter; it does not relax count, order, translation-quality, queue, or review requirements. Keep `balanced-outline` and `quality-review` with a platform-native worker until that local model passes a separate representative long-context pilot.

## Long-transcript batch contract

For a transcript too large for one reliable worker pass, the queue manager creates `_generated/.work/<VIDEO>/editor-input.json`. That compact file contains only non-empty Whisper segments and assigns their contiguous `index` values used by the renderer. Split those indexes into contiguous batches. A `fast-translation` worker receives the editor-input path and one inclusive index range, then writes only:

```json
{"start_index": 0, "end_index": 119, "translations": ["...one Chinese translation per segment..."]}
```

The parent checks that the batch ranges start at zero, have no gap or overlap, and cover every non-empty segment. Once all batches pass, a `balanced-outline` worker receives the complete transcript and writes only `{"chapters": [...]}` using the normal chapter schema. The parent combines both reviewed outputs with `scripts/python/assemble_translation_batches.py`, then invokes the normal renderer and quality gate. Batch workers must never create a partial final `learning.json`.

## Runtime adaptation

- **Codex:** spawn a dedicated transcript-editor subagent with this file and the relevant transcript paths. Give it a fast model tier and low reasoning; keep manifest writes with the parent.
- **Claude Code:** define or invoke a custom subagent with this file as its system instructions or preloaded skill content. Assign its available fast model tier and low thinking setting.
- **OpenClaw:** launch a background subagent with this worker contract in its prompt. Pass only the listed file paths and require the JSON output path in its completion message.
- **No subagent support:** run the same contract in a fresh, isolated agent task. Do not weaken the file contract or validation rules.

Model names and configuration syntax are runtime-specific. Map the profile to the platform's currently available fast/low-reasoning option rather than hard-coding a provider model name in the shared workflow.
