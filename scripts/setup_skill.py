"""First-run setup and health check for the NTU-Learn Downloader skill.

Run with no arguments to get a report: what is configured, what works, what is missing,
and the exact command that fixes each gap. Nothing is installed or written unless you
ask for it, so the bare check is always safe.

    python scripts/setup_skill.py                        # report only
    python scripts/setup_skill.py --workspace-root ~/ntu --save
    python scripts/setup_skill.py --create-venvs all --save
    python scripts/setup_skill.py --download-models asr,translation
    python scripts/setup_skill.py --json                 # machine-readable, for agents

Stages are deliberately separate virtualenvs: the download stage needs no Apple Silicon,
while `mlx-qwen3-asr` pins versions that clash with `mlx-whisper`/`mlx-lm`.

**It will not install into a conda/mamba environment.** Creating venvs targets
`<venv_dir>/<stage>`, and `--create-venvs` refuses to touch a conda prefix -- an agent
running this must not mutate someone's existing conda setup. To use an environment you
already manage, point at its interpreter with `--transcribe-python` instead.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import venv
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "python"))
import skill_config as cfg  # noqa: E402

# Model key in skill_config -> friendly name for --download-models.
MODEL_GROUPS = {
    "asr": ("asr_model", "aligner_model"),
    "whisper": ("whisper_model",),
    "translation": ("translation_model",),
    "escalation": ("escalation_model",),
    "worker": ("worker_model",),
}
# What a default install actually needs: Qwen ASR + aligner + the translation model.
DEFAULT_MODEL_GROUPS = ("asr", "translation")

OK, MISSING, WARN, SKIP = "ok", "missing", "warn", "skip"
MARK = {OK: "[ok]", MISSING: "[--]", WARN: "[!!]", SKIP: "[  ]"}


# --------------------------------------------------------------------------- probes

def _run(argv, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, **kwargs)


def is_conda_prefix(python: Path) -> bool:
    """True if ``python`` belongs to a conda/mamba environment.

    Decided by ``conda-meta``/``pyvenv.cfg`` in the interpreter's own prefix -- how conda
    and venv respectively mark their environments -- rather than by matching "anaconda" in
    the path, since either can live anywhere.

    **Do not resolve symlinks here.** A venv's ``bin/python`` is a symlink to the
    interpreter it was built from, so resolving it on a venv created from a conda base
    lands in the conda prefix and reports a false positive. ``pyvenv.cfg`` is checked
    first for the same reason: a venv is a venv even when its base is conda, and writing
    into it is safe.
    """
    prefix = Path(os.path.abspath(python)).parent.parent
    if (prefix / "pyvenv.cfg").is_file():
        return False
    return (prefix / "conda-meta").is_dir()


def probe_platform() -> dict:
    system, machine = platform.system(), platform.machine()
    apple_silicon = system == "Darwin" and machine == "arm64"
    return {
        "name": "Apple Silicon (for MLX)",
        "status": OK if apple_silicon else WARN,
        "detail": f"{system} {machine}"
        + ("" if apple_silicon else " -- download stage works; transcription/translation need Apple Silicon"),
        "fix": None if apple_silicon else "Run the download stage here and transcribe on an Apple Silicon Mac.",
    }


def probe_binary(name: str, why: str, fix: str) -> dict:
    found = shutil.which(name)
    return {
        "name": f"{name} ({why})",
        "status": OK if found else MISSING,
        "detail": found or "not on PATH",
        "fix": None if found else fix,
    }


def probe_stage(stage: str) -> dict:
    """Does this stage's interpreter exist, and can it import what the stage needs?"""
    python = cfg.interpreter(stage)
    source = "configured" if cfg.setting(f"{stage}_python") else "default location"
    if not python.exists():
        return {
            "name": f"{stage} stage interpreter",
            "status": MISSING,
            "detail": f"{python} ({source}) does not exist",
            "fix": f"python scripts/setup_skill.py --create-venvs {stage} --save"
                   f"   # or --{stage}-python /path/to/python --save",
        }

    modules = cfg.STAGE_IMPORTS[stage]
    probe = "import importlib,sys;" + "".join(
        f"\ntry: importlib.import_module({m!r})\nexcept Exception: print({m!r})" for m in modules
    )
    result = _run([str(python), "-c", probe])
    absent = [line for line in result.stdout.split() if line]
    if result.returncode != 0:
        return {"name": f"{stage} stage packages", "status": WARN,
                "detail": f"could not probe {python}: {result.stderr.strip()[:200]}", "fix": None}
    if absent:
        req = cfg.REQUIREMENTS[stage].relative_to(cfg.SKILL_ROOT)
        return {
            "name": f"{stage} stage packages",
            "status": MISSING,
            "detail": f"{python} is missing: {', '.join(absent)}",
            "fix": (f"'{python}' -m pip install -r {req}"
                    if not is_conda_prefix(python)
                    else f"{python} is a conda env -- install there yourself, or switch to a venv:\n"
                         f"        python scripts/setup_skill.py --create-venvs {stage} --save"),
        }
    return {"name": f"{stage} stage", "status": OK, "detail": f"{python} ({source}), all imports present", "fix": None}


def probe_playwright_browser() -> dict:
    """Packages alone are not enough: Playwright needs its own Chromium download."""
    python = cfg.interpreter("download")
    if not python.exists():
        return {"name": "Playwright Chromium", "status": SKIP,
                "detail": "download stage not installed yet", "fix": None}
    result = _run([str(python), "-c",
                   "from playwright.sync_api import sync_playwright\n"
                   "with sync_playwright() as p: print(p.chromium.executable_path)"])
    path = result.stdout.strip()
    if result.returncode == 0 and path and Path(path).exists():
        return {"name": "Playwright Chromium", "status": OK, "detail": path, "fix": None}
    return {"name": "Playwright Chromium", "status": MISSING,
            "detail": "browser not downloaded" if result.returncode == 0 else result.stderr.strip()[:160],
            "fix": f"'{python}' -m playwright install chromium"}


def hf_cache_dir() -> Path:
    if env := os.environ.get("HF_HOME"):
        return Path(env).expanduser() / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def probe_model(key: str) -> dict:
    """Is the model already in the Hugging Face cache? Absent is fine -- it downloads on
    first use -- but a 4-bit 7B model is several GB, so it is worth flagging up front."""
    repo = cfg.model(key)
    if not repo:
        return {"name": f"model: {key}", "status": SKIP, "detail": "disabled (empty)", "fix": None}
    folder = hf_cache_dir() / ("models--" + repo.replace("/", "--"))
    if folder.is_dir() and any(folder.rglob("*.safetensors")):
        return {"name": f"model: {repo}", "status": OK, "detail": f"cached in {folder.parent}", "fix": None}
    group = next((g for g, keys in MODEL_GROUPS.items() if key in keys), None)
    return {"name": f"model: {repo}", "status": MISSING, "detail": "not in local cache (downloads on first use)",
            "fix": f"python scripts/setup_skill.py --download-models {group}" if group else None}


def probe_paths() -> list[dict]:
    """Writability, not existence: these directories are created on demand."""
    out = []
    for label, path in (("workspace_root", cfg.workspace_root()), ("courses_dir", cfg.courses_dir()),
                        ("glossary_dir", cfg.glossary_dir()), ("log_dir", cfg.log_dir())):
        existing = path
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        writable = os.access(existing, os.W_OK)
        out.append({"name": f"{label} -> {path}", "status": OK if writable else WARN,
                    "detail": "writable" if writable else f"{existing} is not writable",
                    "fix": None if writable else f"pick another location: --{label.replace('_', '-')} PATH --save"})
    return out


def probe_glossary_normaliser() -> dict:
    """Optional: only used when building a course glossary from slide PDFs."""
    argv = cfg.glossary_normaliser_cmd()
    found = shutil.which(argv[0])
    return {"name": f"glossary normaliser ({argv[0]}, optional)", "status": OK if found else WARN,
            "detail": found or f"{argv[0]} not on PATH",
            "fix": None if found else
            "Only needed for `build_course_glossary.py` without --no-pdf. Either install the tool, "
            "set glossary_normaliser_cmd to another stdin->stdout CLI, or pass --no-pdf and add terms with --add."}


def collect_report() -> list[dict]:
    report = [probe_platform(),
              probe_binary("ffmpeg", "audio decode/remux", "brew install ffmpeg  # or rely on imageio-ffmpeg"),
              *probe_paths(),
              *(probe_stage(stage) for stage in cfg.STAGES),
              probe_playwright_browser(),
              *(probe_model(key) for key in cfg.MODEL_DEFAULTS),
              probe_glossary_normaliser()]
    return report


# --------------------------------------------------------------------------- actions

def create_venvs(stages: list[str], *, upgrade: bool = False) -> dict:
    results = {}
    for stage in stages:
        target = cfg.venv_dir() / stage
        python = target / "bin" / "python"
        configured = cfg.setting(f"{stage}_python")
        if configured and Path(configured).expanduser() != python:
            print(f"[{stage}] note: config points at {configured}; creating {python} and "
                  f"only --save will switch to it")
        if is_conda_prefix(python) if python.exists() else False:
            results[stage] = "refused: target is a conda environment"
            continue
        print(f"[{stage}] creating venv at {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        venv.EnvBuilder(with_pip=True, clear=False, upgrade=upgrade).create(target)
        req = cfg.REQUIREMENTS[stage]
        print(f"[{stage}] installing {req.name}")
        install = subprocess.run([str(python), "-m", "pip", "install", "-q", "--upgrade", "pip"],
                                 capture_output=True, text=True)
        if install.returncode != 0:
            results[stage] = f"pip bootstrap failed: {install.stderr.strip()[:200]}"
            continue
        install = subprocess.run([str(python), "-m", "pip", "install", "-r", str(req)], text=True)
        if install.returncode != 0:
            results[stage] = "pip install failed (see output above)"
            continue
        if stage == "download":
            print("[download] downloading Playwright Chromium")
            subprocess.run([str(python), "-m", "playwright", "install", "chromium"], text=True)
        results[stage] = f"ready: {python}"
    return results


def download_models(groups: list[str]) -> dict:
    """Pre-fetch into the HF cache using the stage interpreter that will load each model."""
    stage_for = {"asr_model": "qwen", "aligner_model": "qwen"}
    results = {}
    for group in groups:
        for key in MODEL_GROUPS[group]:
            repo = cfg.model(key)
            if not repo:
                results[key] = "skipped (disabled)"
                continue
            stage = stage_for.get(key, "transcribe")
            try:
                python = cfg.require_interpreter(stage)
            except cfg.SkillConfigError as exc:
                results[repo] = f"cannot download: {exc.args[0].splitlines()[0]}"
                continue
            print(f"[{repo}] downloading via {stage} stage")
            result = subprocess.run(
                [str(python), "-c",
                 "import sys;from huggingface_hub import snapshot_download;"
                 "snapshot_download(sys.argv[1])", repo],
                text=True)
            results[repo] = "cached" if result.returncode == 0 else "download failed (see output above)"
    return results


def apply_config(args) -> dict:
    """Only keys the caller actually passed; everything else keeps its current value."""
    updates = {}
    for key in ("workspace_root", "courses_dir", "glossary_dir", "log_dir", "venv_dir",
                "download_python", "transcribe_python", "qwen_python", "glossary_normaliser_cmd",
                *cfg.MODEL_DEFAULTS):
        value = getattr(args, key, None)
        if value is not None:
            updates[key] = str(Path(value).expanduser()) if key.endswith(("_root", "_dir", "_python")) else value
    return updates


# --------------------------------------------------------------------------- cli

def parse_args():
    p = argparse.ArgumentParser(
        description="First-run setup and health check for the NTU-Learn Downloader skill.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="With no flags it only reports. Add --save to persist any path/model flags.")
    p.add_argument("--json", action="store_true", help="machine-readable report (for agents)")
    p.add_argument("--save", action="store_true", help=f"write path/model flags to {cfg.config_path()}")
    p.add_argument("--create-venvs", metavar="STAGES",
                   help="comma-separated stages to create virtualenvs for, or 'all' "
                        f"(stages: {', '.join(cfg.STAGES)})")
    p.add_argument("--download-models", metavar="GROUPS", nargs="?", const=",".join(DEFAULT_MODEL_GROUPS),
                   help=f"pre-fetch models; groups: {', '.join(MODEL_GROUPS)}, or 'all' "
                        f"(default: {','.join(DEFAULT_MODEL_GROUPS)})")

    paths = p.add_argument_group("paths (persist with --save)")
    paths.add_argument("--workspace-root", help="base for learn/, log/, data/ (default: current directory)")
    paths.add_argument("--courses-dir", help="where downloaded courses go (default: <workspace>/learn)")
    paths.add_argument("--glossary-dir", help="course glossaries (default: <workspace>/data/glossaries)")
    paths.add_argument("--log-dir", help="script logs (default: <workspace>/log)")
    paths.add_argument("--venv-dir", help="parent of per-stage venvs (default: <workspace>/.venvs)")
    for stage in cfg.STAGES:
        paths.add_argument(f"--{stage}-python", help=f"existing interpreter to use for the {stage} stage")
    paths.add_argument("--glossary-normaliser-cmd",
                       help="stdin->stdout CLI that canonicalises glossary terms (default: claude -p)")

    models = p.add_argument_group("model overrides (persist with --save)")
    for key in cfg.MODEL_DEFAULTS:
        models.add_argument(f"--{key.replace('_', '-')}", dest=key,
                            help=f"default: {cfg.MODEL_DEFAULTS[key] or '(disabled)'}")
    return p.parse_args()


def resolve_stages(raw: str) -> list[str]:
    if raw.strip().lower() == "all":
        return list(cfg.STAGES)
    stages = [s.strip() for s in raw.split(",") if s.strip()]
    if bad := [s for s in stages if s not in cfg.STAGES]:
        sys.exit(f"unknown stage(s): {', '.join(bad)}; expected {', '.join(cfg.STAGES)} or 'all'")
    return stages


def resolve_groups(raw: str) -> list[str]:
    if raw.strip().lower() == "all":
        return list(MODEL_GROUPS)
    groups = [g.strip() for g in raw.split(",") if g.strip()]
    if bad := [g for g in groups if g not in MODEL_GROUPS]:
        sys.exit(f"unknown model group(s): {', '.join(bad)}; expected {', '.join(MODEL_GROUPS)} or 'all'")
    return groups


def print_report(report: list[dict]) -> None:
    width = max(len(row["name"]) for row in report) + 2
    print("\nEnvironment\n" + "-" * (width + 40))
    for row in report:
        print(f"  {MARK[row['status']]} {row['name']:<{width}} {row['detail']}")

    fixes = [row for row in report if row["fix"]]
    blocking = [row for row in fixes if row["status"] == MISSING]
    if fixes:
        print("\nNext steps")
        for row in fixes:
            print(f"  - {row['name']}:\n        {row['fix']}")
    print()
    if not blocking:
        print("Ready: no blocking gaps. Start with step 1 of SKILL.md.\n")
    else:
        print(f"{len(blocking)} blocking gap(s) above. The download stage alone is enough to "
              "fetch course files and videos; transcription/translation need their stages.\n")


def main() -> int:
    args = parse_args()

    if updates := apply_config(args):
        if args.save:
            path = cfg.save(updates)
            print(f"wrote {len(updates)} setting(s) to {path}")
        else:
            print("note: --save not given, so these flags apply to this run only:")
            for key, value in updates.items():
                print(f"  {key} = {value}")
                os.environ[cfg.ENV_KEYS[key]] = str(value)
            cfg.file_config.cache_clear()

    actions = {}
    if args.create_venvs:
        actions["venvs"] = create_venvs(resolve_stages(args.create_venvs))
        if args.save:
            cfg.save({f"{stage}_python": cfg.venv_dir() / stage / "bin" / "python"
                      for stage, outcome in actions["venvs"].items() if outcome.startswith("ready")})
    if args.download_models:
        actions["models"] = download_models(resolve_groups(args.download_models))

    report = collect_report()
    if args.json:
        json.dump({"config": cfg.describe(), "report": report, "actions": actions},
                  sys.stdout, indent=2, ensure_ascii=False)
        print()
    else:
        for name, outcome in actions.items():
            print(f"\n{name}:")
            for key, value in outcome.items():
                print(f"  {key}: {value}")
        print_report(report)
    return 1 if any(row["status"] == MISSING for row in report) else 0


if __name__ == "__main__":
    sys.exit(main())
