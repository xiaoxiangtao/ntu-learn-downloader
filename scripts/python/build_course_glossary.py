"""生成/更新一门课的术语表，供 ASR 术语偏置使用（Qwen3-ASR 的 context、Whisper 的 initial_prompt）。

    python build_course_glossary.py <课程代号>                      # 生成或增量更新
    python build_course_glossary.py <课程代号> --show                # 只打印拼好的 context
    python build_course_glossary.py <课程代号> --add "Kaltura,LTI"   # 手工补词
    python build_course_glossary.py <课程代号> --no-pdf              # 跳过讲义与规范化那一步
    python build_course_glossary.py <课程代号> --context "..."       # 写入学科/口音上下文

术语来源（按可信度合并，去重不区分大小写）：
  1. 人工条目——只增不删，重跑不会被覆盖
  2. 已有的翻译术语表（可选，translation_glossary_dir）的 source_forms——同一批专有名词，两用
  3. 讲义 PDF：规则抽候选（缩写/驼峰/连字符术语/高频专有名词）后交给一个 LLM CLI
     规范化写法并剔噪

**为什么要过一遍 LLM**：ASR 偏置靠的是"写法准确"——scikit-learn、PyTorch、Google Colab
大小写连字符写错就等于没给。规则抽出来的候选大小写全是 PDF 里的排版样子，不能直接用。
用哪个 CLI 由 skill_config 的 glossary_normaliser_cmd 决定（默认 `claude -p`）；
没装就加 --no-pdf，用 --add 手工补词。

**课程专属内容一律只存在这里**，不写进代码：换一门课只需要跑一次本脚本。
产物：<glossary_dir>/<课程代号>.json；日志：<log_dir>/build_course_glossary.log
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import skill_config as cfg

MAX_TERMS = 60          # 上限来自实测：加到 150 条准确率不再提升，但静音处的术语表回声翻了三倍
PDF_CHAR_BUDGET = 60000  # 送给规范化模型的讲义文本上限，够覆盖一门课的全部讲义标题与正文样本

STOP = set("""the and for with that this from have has are was were you your our their they them then than
into over under about above below between within without which while when where what who whom whose why how
will would shall should can could may might must not only also more most such some any all each both few
other another same own very just even still yet because since during before after again once here there
figure table example note chapter section slide lecture week page university course student students""".split())

log = logging.getLogger("build_course_glossary")


def setup_logging() -> None:
    cfg.setup_logging("build_course_glossary", level=logging.DEBUG)


def out_dir() -> Path:
    return cfg.glossary_dir()


def translation_glossary_dir() -> Path | None:
    """可选的第二来源。只有配置了才用——大多数人没有这批翻译术语表。"""
    configured = cfg.setting("translation_glossary_dir")
    return Path(configured).expanduser() if configured else None


def course_dir(course: str) -> Path | None:
    """在 courses_dir() 下按课程代号找已下载的课程目录（讲义 PDF 就在里面）。"""
    root = cfg.courses_dir()
    if not root.is_dir():
        log.warning(f"{root} 不存在，跳过讲义 PDF 这一来源")
        return None
    hits = [p for p in root.iterdir() if p.is_dir() and course.upper() in p.name.upper()]
    if not hits:
        log.warning(f"{root} 下找不到 {course} 的课程目录，只用其它来源")
    return hits[0] if hits else None


def terms_from_translation_glossary(course: str) -> list[str]:
    directory = translation_glossary_dir()
    if not directory:
        return []
    f = directory / f"{course.lower()}.json"
    if not f.exists():
        return []
    data = json.loads(f.read_text())
    out = [form for e in data.get("entries", []) for form in e.get("source_forms", [])]
    log.info(f"翻译术语表 {f.name}：{len(out)} 个写法")
    return out


def pdf_text(folder: Path) -> str:
    import pdfplumber
    chunks, total = [], 0
    for pdf in sorted(folder.rglob("*.pdf")):
        try:
            with pdfplumber.open(pdf) as doc:
                for page in doc.pages:
                    t = page.extract_text() or ""
                    chunks.append(t)
                    total += len(t)
                    if total > PDF_CHAR_BUDGET:
                        raise StopIteration
        except StopIteration:
            break
        except Exception as e:                    # 加密/损坏的 PDF 不该让整条链挂掉
            log.warning(f"读不了 {pdf.name}：{e}")
    log.info(f"讲义 PDF 抽到 {total} 字符")
    return "\n".join(chunks)


def candidates(text: str, limit: int = 200) -> list[str]:
    """规则粗筛：缩写、驼峰、连字符术语、重复出现的专有名词短语。"""
    pats = [r"\b[A-Z]{2,6}\b", r"\b[a-z]+[A-Z][A-Za-z]+\b", r"\b[a-z]+(?:-[a-z]+){1,2}\b",
            r"\b(?:[A-Z][a-z]{2,}\s){1,2}[A-Z][a-z]{2,}\b"]
    c = Counter()
    for p in pats:
        for m in re.findall(p, text):
            w = m.strip()
            if w.lower() in STOP or len(w) < 3:
                continue
            c[w] += 1
    return [w for w, n in c.most_common(limit) if n >= 2]


def normalise_terms(course: str, raw: list[str], sample: str) -> list[str]:
    """把候选交给配置的 LLM CLI 规范化写法。CLI 不在就跳过这一来源，不让整条链挂掉。"""
    argv = cfg.glossary_normaliser_cmd()
    instruction = (
        f"You are building an ASR vocabulary bias list for the university course {course}.\n"
        f"Below are candidate strings extracted from the course slides, plus a text sample.\n"
        f"Return at most {MAX_TERMS} terms that a speech recogniser would plausibly get wrong in a spoken "
        "lecture: technical terms, library/tool names, acronyms, proper nouns, course-specific jargon.\n"
        "Rules: write each term with its correct canonical spelling and capitalisation (scikit-learn, PyTorch, "
        "Google Colab, NTULearn); drop generic English words, headings, page furniture and anything that is "
        "not a term; one term per line; no numbering, no explanation, no markdown.\n"
        "Exclude: personal names, student names and group/team member lists, file names, "
        "slide/exercise numbers, URLs, and words that any general-purpose recogniser already gets right.\n\n"
        f"Candidates:\n{', '.join(raw[:200])}\n\nSample text:\n{sample[:4000]}"
    )
    try:
        p = subprocess.run(argv, input=instruction, capture_output=True, text=True,
                           timeout=600, cwd=tempfile.gettempdir())
    except FileNotFoundError:
        log.warning(f"找不到规范化命令 {argv[0]}，跳过讲义这一来源"
                    f"（改用 --no-pdf + --add，或配置 glossary_normaliser_cmd）")
        return []
    except subprocess.TimeoutExpired:
        log.error(f"{argv[0]} 超时，跳过讲义这一来源")
        return []
    if p.returncode != 0:
        log.error(f"{argv[0]} 规范化失败：{p.stderr[:300]}")
        return []
    out = [ln.strip(" -•\t") for ln in p.stdout.splitlines() if ln.strip()]
    out = [t for t in out if 2 <= len(t) <= 60 and not t.endswith(":")]
    log.info(f"规范化后 {len(out)} 条")
    return out


def merge(*lists: list[str]) -> list[str]:
    seen, out = set(), []
    for lst in lists:
        for t in lst:
            t = " ".join(t.split())
            if t and t.lower() not in seen:
                seen.add(t.lower())
                out.append(t)
    return out


def load(course: str) -> dict:
    f = out_dir() / f"{course.upper()}.json"
    if f.exists():
        return json.loads(f.read_text())
    # prompt_context：这门课的学科/口音上下文，只给 Whisper 的 initial_prompt 用（可留空）
    return {"course": course.upper(), "prompt_context": "", "manual": [], "terms": []}


def save(course: str, data: dict) -> Path:
    directory = out_dir()
    directory.mkdir(parents=True, exist_ok=True)
    f = directory / f"{course.upper()}.json"
    data["updated"] = date.today().isoformat()
    f.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return f


def context_for(course: str, limit: int = MAX_TERMS, extra: list[str] | None = None) -> str:
    """拼成 Qwen3-ASR 的 context。所有调用方都走这个函数，写法只有一处。"""
    data = load(course)
    terms = merge(data.get("manual", []), extra or [], data.get("terms", []))[:limit]
    return "Vocabulary: " + ", ".join(terms) + "." if terms else ""


def main() -> int:
    ap = argparse.ArgumentParser(description="生成/更新一门课的 ASR 术语表")
    ap.add_argument("course", help="课程代号，例如 AB1234")
    ap.add_argument("--show", action="store_true", help="只打印拼好的 context")
    ap.add_argument("--add", default="", help="手工补词，逗号分隔；只增不删")
    ap.add_argument("--context", default=None,
                    help="这门课的学科/口音上下文，写进 prompt_context（Whisper 的提示词用）")
    ap.add_argument("--no-pdf", action="store_true", help="跳过讲义 PDF 与 LLM 规范化那一步")
    args = ap.parse_args()
    setup_logging()
    course = args.course.upper()

    if args.show:
        print(context_for(course))
        return 0

    data = load(course)
    if args.context is not None:
        data["prompt_context"] = args.context
        log.info(f"prompt_context 已更新：{args.context[:80]}")
    if args.add:
        data["manual"] = merge(data.get("manual", []), [t for t in args.add.split(",") if t.strip()])
        log.info(f"人工条目现有 {len(data['manual'])} 条")

    from_pdf: list[str] = []
    if not args.no_pdf and (d := course_dir(course)):
        text = pdf_text(d)
        if text.strip():
            from_pdf = normalise_terms(course, candidates(text), text)

    # 讲义重抽过就以新结果为准，不再累积上一轮的自动条目（否则旧噪音永远留在表里）；
    # 人工条目在 context_for() 里单独合并，不受影响。
    previous = [] if from_pdf else data.get("terms", [])
    from_translation = terms_from_translation_glossary(course)
    data["terms"] = merge(from_pdf, from_translation, previous)
    data["sources"] = {"pdf": len(from_pdf), "translation_glossary": len(from_translation),
                       "manual": len(data.get("manual", []))}
    f = save(course, data)
    log.info(f"{course}：共 {len(data['terms'])} 条（{data['sources']}），写入 {f}")
    print(f"{course} 术语表 {len(data['terms'])} 条 → {f}")
    print("前 {} 条 context：{}".format(MAX_TERMS, context_for(course)[:300]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
