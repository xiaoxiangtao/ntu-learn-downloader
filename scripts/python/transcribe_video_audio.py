"""提取视频/音频中的语音并转写为文字。
默认引擎 Qwen3-ASR-1.7B（--engine qwen），课程术语表做偏置；mlx-whisper large-v3 作为备选（--engine whisper）。

为什么默认换成 Qwen：
  · 术语偏置每次推理都生效，8 处已知听错的地方带术语表 8/8；Whisper 的 initial_prompt 只影响开头
    一个 30 秒窗口，同样的测试 6/8，写成描述句还会让它整段丢内容
  · 约 11 倍实时，Whisper 约 7 倍
Qwen 装在独立 venv（它固定的版本与 mlx-whisper 冲突），所以这里用子进程调同目录的
transcribe_with_qwen.py；那个 venv 不在就自动退回 whisper。

课程专属知识（术语写法、口音/学科上下文）一律来自术语表 JSON，不写死在代码里：
用 build_course_glossary.py 生成，Qwen 的 context 与 Whisper 的 initial_prompt 共用同一份。

依赖：ffmpeg、transcribe 阶段的 mlx-whisper、qwen 阶段的 mlx-qwen3-asr。
路径与模型全部由 skill_config.py 解析；首次使用先跑 scripts/setup_skill.py。

用法：
    python transcribe_video_audio.py <输入文件> --course-label "<课程代号> ..."
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

import mlx_whisper
from mlx_whisper.writers import get_writer

sys.path.insert(0, str(Path(__file__).resolve().parent))
import skill_config as cfg

MLX_WRITER_FORMATS = {"txt", "srt", "json", "tsv"}

# Qwen 引擎住在自己的 venv 里（由 skill_config 解析），脚本是本目录的同级文件。
QWEN_SCRIPT = Path(__file__).resolve().parent / "transcribe_with_qwen.py"

DEFAULT_MODEL = cfg.model("whisper_model")

# 没有课程术语表时的通用提示词。刻意不提具体学校与课程：
# 无关的机构/地点信息只会挤占 Whisper 那个 30 秒提示窗口。
GENERIC_PROMPT = (
    "English university lecture. Technical terms, acronyms, names, numbers, and course terminology."
)

PROMPT_ECHOES = {"transcribe faithfully in english"}


def setup_logger():
    import logging

    cfg.setup_logging("transcribe_video_audio")
    return logging.getLogger("transcribe_video_audio")


def format_timestamp(seconds):
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def write_markdown(result, input_path, output_dir):
    out_path = output_dir / f"{input_path.stem}.md"
    lines = [f"# {input_path.stem}", ""]
    lines.append(f"- 语言: {result.get('language')}")
    lines.append("")
    for seg in result.get("segments", []):
        ts = format_timestamp(seg["start"])
        text = seg["text"].strip()
        lines.append(f"**[{ts}]** {text}")
        lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def remove_prompt_echoes(result):
    """Drop exact prompt echoes occasionally hallucinated over silent opening audio."""
    kept, removed = [], 0
    for segment in result.get("segments", []):
        normalized = " ".join(str(segment.get("text", "")).lower().replace(".", " ").split())
        if normalized in PROMPT_ECHOES:
            removed += 1
            continue
        kept.append(segment)
    result["segments"] = kept
    return removed


def prompt_for_course(course_label, explicit_prompt):
    """Whisper 的 initial_prompt：显式指定 > 课程术语表 > 通用提示词。

    课程知识只存在术语表 JSON 里（build_course_glossary.py 生成），所以换一门课
    不需要改代码。术语表里的可选 prompt_context 字段用来写学科/口音这类上下文。
    """
    if explicit_prompt:
        return explicit_prompt
    code = course_code(course_label)
    if not code:
        return GENERIC_PROMPT
    try:
        from build_course_glossary import load, context_for
    except ImportError:
        return GENERIC_PROMPT
    data = load(code)
    terms = context_for(code)
    if not terms:
        return GENERIC_PROMPT
    # context_for() 给的是 "Vocabulary: a, b, c."，对 Whisper 换成它更认的 "Terms: a; b; c."
    listed = terms.removeprefix("Vocabulary: ").rstrip(".").replace(", ", "; ")
    note = (data.get("prompt_context") or "").strip()
    return " ".join(part for part in (note or GENERIC_PROMPT, f"Terms: {listed}.") if part)


def course_code(course_label):
    """从 "<学期>-<课程代号>-<课程名>" 这类标签里取出课程代号，用来找术语表。

    默认按 2 个字母 + 4 位数字（NTULearn 的课程代号形状）匹配；其它学校的编号规则
    用 skill_config 的 course_code_pattern 覆盖，不必改代码。
    """
    pattern = cfg.setting("course_code_pattern", r"[A-Z]{2}\d{4}")
    m = re.search(pattern, (course_label or "").upper())
    return m.group(0) if m else None


def transcribe_with_qwen(input_path: Path, course_label, logger):
    """调独立 venv 里的 Qwen3-ASR，返回与 mlx-whisper 同构的 result（好复用下面的 writer）。"""
    code = course_code(course_label)
    qwen_python = cfg.require_interpreter("qwen")
    out_json = input_path.with_suffix(".qwen.json")
    cmd = [str(qwen_python), str(QWEN_SCRIPT), str(input_path),
           "--json", str(out_json), "--out", str(input_path.with_suffix(".qwen.srt"))]
    if code:
        cmd += ["--course", code]
    logger.info("Qwen3-ASR 转写: %s（术语表 %s）", input_path.name, code or "无")
    subprocess.run(cmd, check=True)
    segments = json.loads(out_json.read_text())["segments"]
    out_json.unlink(missing_ok=True)
    input_path.with_suffix(".qwen.srt").unlink(missing_ok=True)   # 正式产物由下面的 writer 统一写
    return {"segments": segments, "language": "en",
            "text": " ".join(s["text"] for s in segments)}


def default_output_dir(input_path: Path) -> Path:
    """Keep derived files grouped beneath, but separate from, source MP4s."""
    return input_path.parent / "_generated" / "transcripts"


def transcribe(input_path, model, language, output_dir, formats, initial_prompt, logger,
               engine="qwen", course_label=None):
    input_path = Path(input_path).expanduser().resolve()
    if not input_path.exists():
        raise FileNotFoundError(f"输入文件不存在: {input_path}")

    output_dir = Path(output_dir).expanduser().resolve() if output_dir else default_output_dir(input_path)
    output_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"开始转写: {input_path}")
    if engine == "qwen" and not cfg.interpreter("qwen").exists():
        logger.warning("找不到 qwen 阶段的解释器 %s，退回 mlx-whisper"
                       "（装它: python scripts/setup_skill.py --create-venvs qwen --save）",
                       cfg.interpreter("qwen"))
        engine = "whisper"
    if engine == "qwen":
        result = transcribe_with_qwen(input_path, course_label, logger)
        logger.info("转写完成, 片段数: %s", len(result["segments"]))
        write_outputs(result, input_path, output_dir, formats, logger)
        return result

    logger.info(f"使用模型: {model}, 语言: {language or '自动检测'}")
    result = mlx_whisper.transcribe(
        str(input_path),
        path_or_hf_repo=model,
        language=language,
        initial_prompt=initial_prompt,
        verbose=True,
        word_timestamps=True,
    )
    removed = remove_prompt_echoes(result)
    if removed:
        logger.warning("已移除 %s 个疑似初始提示词回显片段", removed)

    detected_lang = result.get("language")
    logger.info(f"转写完成, 检测语言: {detected_lang}, 片段数: {len(result.get('segments', []))}")

    write_outputs(result, input_path, output_dir, formats, logger)
    return result


def write_outputs(result, input_path, output_dir, formats, logger):
    for fmt in formats:
        if fmt == "md":
            out_path = write_markdown(result, input_path, output_dir)
        else:
            writer = get_writer(fmt, str(output_dir))
            # mlx-whisper treats an absolute ``output_name`` as a complete
            # destination, silently bypassing its configured output directory.
            # Pass only the filename so JSON/SRT always stay in output_dir.
            writer(result, input_path.name)
            out_path = output_dir / f"{input_path.stem}.{fmt}"
        logger.info(f"已输出 {fmt} 文件到: {out_path}")


def parse_args():
    parser = argparse.ArgumentParser(description="视频/音频语音转文字（Qwen3-ASR / mlx-whisper）")
    parser.add_argument("input", help="输入视频/音频文件路径")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="mlx-whisper 模型仓库，默认 large-v3")
    parser.add_argument("--language", default=None, help="指定语言代码（如 zh/en），默认自动检测")
    parser.add_argument("--output-dir", default=None, help="输出目录，默认输入视频目录下 _generated/transcripts")
    parser.add_argument("--formats", default="json,srt,md", help="输出格式，逗号分隔: txt,srt,json,tsv,md")
    parser.add_argument("--course-label", default=None, help="课程标签，用它的术语表做偏置")
    parser.add_argument("--initial-prompt", default=None, help="覆盖课程提示词的自定义初始提示（仅 whisper 引擎）")
    parser.add_argument("--engine", default="qwen", choices=["qwen", "whisper"],
                        help="转写引擎，默认 qwen（Qwen3-ASR + 课程术语表）")
    return parser.parse_args()


def main():
    logger = setup_logger()
    args = parse_args()
    formats = [f.strip() for f in args.formats.split(",") if f.strip()]

    try:
        initial_prompt = prompt_for_course(args.course_label, args.initial_prompt)
        if args.engine == "whisper":
            logger.info("使用课程提示词: %s", "custom" if args.initial_prompt else (args.course_label or "generic"))
        transcribe(args.input, args.model, args.language or "en", args.output_dir, formats, initial_prompt, logger,
                   engine=args.engine, course_label=args.course_label)
    except Exception:
        logger.exception("转写失败")
        raise


if __name__ == "__main__":
    main()
