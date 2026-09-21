"""用 Qwen3-ASR-1.7B 转写音频，带术语偏置，输出 SRT/JSON。

    <qwen 阶段的 python> transcribe_with_qwen.py <音频> --out out.srt [--course <课程代号>]
                                                 [--context "Vocabulary: …"] [--json out.json]

qwen 阶段的解释器路径由 skill_config.py 解析；首次使用先跑：
    python scripts/setup_skill.py --create-venvs qwen --save

为什么用它替代 Whisper：
  · 术语偏置真的有效：8 处已知听错的地方，带术语表 8/8，Whisper 与不带术语的 Qwen 都是 6/8
  · 约 11 倍实时（含时间戳），Whisper large-v3 约 7 倍，且课堂录音上 Whisper 会复读、丢词
  · 时间戳直接来自音频（ForcedAligner），不像苹果 SpeechAnalyzer 的 srt 会与录音漂移十几秒

**context 必须限长**：术语数从 20 加到 150，准确率不再提升，但静音处的"术语表复述"回声
从 219 词涨到 601 词。所以取 60 条，并用 `strip_echo()` 按句去掉复述。
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import skill_config as cfg

MODEL = cfg.model("asr_model")
ALIGNER = cfg.model("aligner_model")
MAX_TERMS = 60
SR = 16000

log = logging.getLogger("transcribe_with_qwen")


def setup_logging() -> None:
    cfg.setup_logging("transcribe_with_qwen", level=logging.DEBUG)


def load_audio(path: Path) -> np.ndarray:
    """16k 单声道 wav 直接读；其它格式交给 ffmpeg 转。"""
    if path.suffix.lower() == ".wav":
        with wave.open(str(path)) as w:
            if w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2:
                return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    import subprocess
    out = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
                          "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(out, dtype=np.int16).astype(np.float32) / 32768.0


def group_words(words: list[dict], full_text: str) -> list[dict]:
    """词级时间戳并成句。

    **标点要从 full_text 贴回来**：ForcedAligner 给的词条不带标点，直接拼出来的 SRT 是
    "So let's get going I'll start with" 这种一句到底的样子，既难读，做笔记时也丢了句界。
    两边词数一一对应（实测 63 vs 63），所以按序替换即可；万一对不上就退回用词条原样。
    断句：句末标点（但太短的不断，否则 "right?" 会自成一条）、停顿超过 0.9 秒、或攒够 16 个词。
    实测第一版（标点就断 + 0.6 秒）平均每条只有 5.8 个词，SRT 碎得没法读。
    """
    if not words:
        return [{"start": 0.0, "end": 0.0, "text": full_text.strip()}] if full_text.strip() else []
    toks = full_text.split()
    if len(toks) == len(words):
        words = [{**w, "text": t} for w, t in zip(words, toks)]
    def seg(ws):
        # 每段附上 Whisper 格式的词级时间戳（"word" 带前导空格）：下游的批量翻译
        # translate_video_batched.py 靠它重新分句，没有这个字段就整段翻不了
        return {"start": round(ws[0]["start"], 2), "end": round(ws[-1]["end"], 2),
                "text": " ".join(x["text"] for x in ws),
                "words": [{"word": " " + x["text"], "start": round(x["start"], 2), "end": round(x["end"], 2)}
                          for x in ws]}

    segs, cur = [], []
    for w in words:
        if cur and (w["start"] - cur[-1]["end"] > 0.9 or len(cur) >= 16
                    or (cur[-1]["text"].endswith((".", "?", "!")) and len(cur) >= 6)):
            segs.append(seg(cur))
            cur = []
        cur.append(w)
    if cur:
        segs.append(seg(cur))
    return segs


def strip_echo(segs: list[dict], context: str) -> list[dict]:
    """去掉静音处把术语表原样背出来的句子。

    判据是**连续三个词能在 context 里连着找到**，而不是"这句话的词都在术语表里"——
    后者会误伤真讲了术语的句子（实测 150 条术语时多删了 110 个真实词）。
    模型复述时是按术语表顺序背的，正常说话不会复现这个顺序。
    """
    if not context:
        return segs
    norm = lambda t: " ".join(re.findall(r"[a-z0-9]+", t.lower()))
    cn = norm(context)
    keep = []
    for s in segs:
        w = norm(s["text"]).split()
        if len(w) >= 3 and any(" ".join(w[i:i + 3]) in cn for i in range(len(w) - 2)):
            continue
        keep.append(s)
    if len(keep) < len(segs):
        log.info(f"去掉 {len(segs) - len(keep)} 句术语表回声")
    return keep


def is_echo_text(text: str, context: str, ratio: float = 0.3) -> bool:
    """这块转写是不是在背术语表：落在"与 context 连续三词重合"片段里的词占比超过 ratio。"""
    norm = lambda t: re.findall(r"[a-z0-9]+", t.lower())
    w, cn = norm(text), " ".join(norm(context))
    if len(w) < 3 or not cn:
        return False
    hit = set()
    for i in range(len(w) - 2):
        if " ".join(w[i:i + 3]) in cn:
            hit.update((i, i + 1, i + 2))
    return len(hit) / len(w) >= ratio


def transcribe(audio, context: str = "", model=None, aligner=None) -> tuple[list[dict], list[dict]]:
    """返回 (句级分段, 词级时间戳)。model/aligner 可传入复用，批量转写时别重复加载。

    **按块转、块级回退**：自己按能量低点切成 ≤30 秒的块，每块先带 context 转；
    判定这块在背术语表就去掉 context 重转这一块。实测只做句级过滤时有两个洞：
      · 回声不只出现在静音处，也会**顶替真实讲话**——某节课 107 分钟处讲小测答案的一整段
        被术语表替换，句级过滤只能删掉回声，删完内容就没了；块级重转能把原话救回来
      · 背出来的术语对不齐音频，时间戳会乱跳（那节课出现 23 处时间倒退），
        而且 1–2 个词的碎片（"SFT," "DPO, GPU,"）躲得过按三词判断的句级过滤
    """
    from mlx_qwen3_asr import transcribe as qwen_transcribe, load_model, ForcedAligner
    from mlx_qwen3_asr.chunking import split_audio_into_chunks
    if model is None:
        model, _ = load_model(MODEL)
    if aligner is None:
        aligner = ForcedAligner(ALIGNER)

    words, fallback = [], 0
    for chunk, offset in split_audio_into_chunks(audio, sr=SR):
        r = qwen_transcribe(chunk, model=model, context=context, language="English",
                            return_timestamps=True, forced_aligner=aligner)
        if context and is_echo_text(r.text or "", context):
            fallback += 1
            r = qwen_transcribe(chunk, model=model, context="", language="English",
                                return_timestamps=True, forced_aligner=aligner)
        chunk_words = r.segments or []
        toks = (r.text or "").split()
        if len(toks) == len(chunk_words):      # 标点按块贴回，块内词数一一对应
            chunk_words = [{**w, "text": t} for w, t in zip(chunk_words, toks)]
        words += [{**w, "start": w["start"] + offset, "end": w["end"] + offset} for w in chunk_words]
    if fallback:
        log.info(f"{fallback} 块判定为术语表回声，已去掉 context 重转")
    # 兜底：时间倒退的词（对不齐音频的残余回声）丢掉，保证 SRT 单调
    mono, last = [], -1.0
    for w in words:
        if w["start"] + 0.5 >= last:
            mono.append(w)
            last = max(last, w["start"])
    if len(mono) < len(words):
        log.info(f"丢弃 {len(words) - len(mono)} 个时间倒退的词")
    text = " ".join(w["text"] for w in mono)
    return strip_echo(group_words(mono, text), context), mono


def to_srt(segs: list[dict]) -> str:
    stamp = lambda s: f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}:{int(s % 60):02d},{int(s % 1 * 1000):03d}"
    return "\n".join(f"{i}\n{stamp(s['start'])} --> {stamp(s['end'])}\n{s['text']}\n"
                     for i, s in enumerate(segs, 1))


def context_for_course(course: str) -> str:
    """课程术语表 → context。术语表由同目录的 build_course_glossary.py 生成。"""
    from build_course_glossary import context_for
    return context_for(course, limit=MAX_TERMS)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--out", help="输出 SRT 路径，默认与音频同名")
    ap.add_argument("--json", dest="json_out", help="同时输出分段 JSON")
    ap.add_argument("--course", help="课程代号，用它的术语表做偏置")
    ap.add_argument("--context", default="", help="直接指定 context，优先于 --course")
    args = ap.parse_args()
    setup_logging()

    audio_path = Path(args.audio).expanduser().resolve()
    context = args.context or (context_for_course(args.course) if args.course else "")
    log.info(f"转写 {audio_path.name}；context {len(context)} 字符：{context[:120]}")

    import time
    t = time.time()
    audio = load_audio(audio_path)
    segs, words = transcribe(audio, context)
    out = Path(args.out) if args.out else audio_path.with_suffix(".qwen.srt")
    out.write_text(to_srt(segs), encoding="utf-8")
    if args.json_out:
        # 词级时间戳一并存下：改了断句规则就能直接重排，不用重跑一遍模型
        Path(args.json_out).write_text(json.dumps({"segments": segs, "words": words, "context": context},
                                                  ensure_ascii=False, indent=1), encoding="utf-8")
    dur, el = len(audio) / SR, time.time() - t
    log.info(f"{len(segs)} 句、{sum(len(s['text'].split()) for s in segs)} 词，"
             f"音频 {dur / 60:.1f} 分钟，用时 {el:.0f}s（{dur / el:.1f}× 实时）→ {out}")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
