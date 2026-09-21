"""Single source of truth for every machine-specific path and model this skill uses.

Resolution order per setting, first hit wins:

1. an environment variable (the ``NTU_*`` names in ``ENV_KEYS``) -- one-off overrides, CI
2. the config file written by ``scripts/setup_skill.py``
   (default ``~/.config/ntu-learn-downloader/config.json``; move it with ``NTU_SKILL_CONFIG``)
3. a portable default derived from the current working directory, or from this skill's own
   location -- never from any one person's home layout

**Why this module exists**: an earlier version of this skill had one contributor's own
absolute conda interpreter path baked into eight SKILL.md commands, and resolved its
glossaries through a sibling private repo. That made the entire transcription/translation
half unrunnable for anyone else. Nothing in this repo may hardcode an absolute path
outside the skill tree; add a key here instead.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from functools import lru_cache
from pathlib import Path

# <skill>/scripts/python/skill_config.py -> <skill>/
SKILL_ROOT = Path(__file__).resolve().parents[2]

STAGES = ("download", "transcribe", "qwen")

# Stage -> the import that proves the stage's interpreter is actually usable.
STAGE_IMPORTS = {
    "download": ("requests", "bs4", "browser_cookie3", "playwright", "yt_dlp", "imageio_ffmpeg"),
    "transcribe": ("mlx_whisper", "mlx_lm"),
    "qwen": ("mlx_qwen3_asr", "numpy"),
}

REQUIREMENTS = {stage: SKILL_ROOT / f"requirements-{stage}.txt" for stage in STAGES}

MODEL_DEFAULTS = {
    # ASR. Qwen3-ASR takes a vocabulary-bias ``context`` that applies to every inference,
    # which is why it beats Whisper's one-window ``initial_prompt`` on course terminology.
    "asr_model": "Qwen/Qwen3-ASR-1.7B",
    "aligner_model": "Qwen/Qwen3-ForcedAligner-0.6B",
    # Fallback ASR, used when the qwen stage is not installed.
    "whisper_model": "mlx-community/whisper-large-v3-mlx",
    # Subtitle translation.
    "translation_model": "mlx-community/Hy-MT2-7B-4bit",
    # Empty on purpose: a second resident 4-bit model recovered <0.5% of units that
    # isolated retry alone missed. Set it only if you want that last fraction.
    "escalation_model": "",
    # Used by the older queue-based worker (scripts/python/run_local_translation_worker.py).
    "worker_model": "mlx-community/Qwen3-14B-4bit",
}

ENV_KEYS = {
    "workspace_root": "NTU_WORKSPACE_ROOT",
    "courses_dir": "NTU_COURSES_DIR",
    "glossary_dir": "NTU_GLOSSARY_DIR",
    "log_dir": "NTU_LOG_DIR",
    "venv_dir": "NTU_VENV_DIR",
    "download_python": "NTU_DOWNLOAD_PYTHON",
    "transcribe_python": "NTU_TRANSCRIBE_PYTHON",
    "qwen_python": "NTU_QWEN_PYTHON",
    "glossary_normaliser_cmd": "NTU_GLOSSARY_NORMALISER",
    **{key: f"NTU_{key.upper()}" for key in MODEL_DEFAULTS},
}


class SkillConfigError(RuntimeError):
    """Raised when a required interpreter/path is missing, with a fix-it message."""


def config_path() -> Path:
    if env := os.environ.get("NTU_SKILL_CONFIG"):
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base.expanduser() / "ntu-learn-downloader" / "config.json"


@lru_cache(maxsize=1)
def file_config() -> dict:
    path = config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[skill_config] ignoring unreadable {path}: {exc}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def setting(key: str, default=None):
    """Env var > config file > ``default``. Empty strings count as unset."""
    if (env_key := ENV_KEYS.get(key)) and (value := os.environ.get(env_key)):
        return value
    value = file_config().get(key)
    return value if value not in (None, "") else default


def _path_setting(key: str, default: Path) -> Path:
    return Path(setting(key, default)).expanduser()


def workspace_root() -> Path:
    """Where ``learn/``, ``log/`` and ``data/`` are created. Defaults to the CWD, so the
    skill stays runnable from any output directory without configuration."""
    return _path_setting("workspace_root", Path.cwd()).resolve()


def courses_dir() -> Path:
    return _path_setting("courses_dir", workspace_root() / "learn")


def glossary_dir() -> Path:
    return _path_setting("glossary_dir", workspace_root() / "data" / "glossaries")


def log_dir() -> Path:
    return _path_setting("log_dir", workspace_root() / "log")


def venv_dir() -> Path:
    """Parent of the per-stage virtualenvs that ``setup_skill.py --create-venvs`` makes."""
    return _path_setting("venv_dir", workspace_root() / ".venvs")


def interpreter(stage: str) -> Path:
    """The configured interpreter for ``stage``, whether or not it exists yet."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}; expected one of {STAGES}")
    return _path_setting(f"{stage}_python", venv_dir() / stage / "bin" / "python")


def require_interpreter(stage: str) -> Path:
    """Same, but fail with instructions instead of letting a later subprocess die
    on an unhelpful ENOENT."""
    path = interpreter(stage)
    if path.exists():
        return path
    raise SkillConfigError(
        f"no interpreter for the {stage!r} stage at {path}.\n"
        f"Fix with either:\n"
        f"  python {SKILL_ROOT / 'scripts' / 'setup_skill.py'} --create-venvs {stage} --save\n"
        f"  python {SKILL_ROOT / 'scripts' / 'setup_skill.py'} --{stage}-python /path/to/python --save\n"
        f"(or export {ENV_KEYS[f'{stage}_python']} for a one-off run)"
    )


def model(name: str) -> str:
    if name not in MODEL_DEFAULTS:
        raise ValueError(f"unknown model key {name!r}; expected one of {sorted(MODEL_DEFAULTS)}")
    return setting(name, MODEL_DEFAULTS[name])


def glossary_normaliser_cmd() -> list[str]:
    """Command that normalises rule-extracted glossary candidates into canonical spellings.

    Defaults to Claude Code's CLI because ASR bias only works when spellings are exact
    (``scikit-learn``, ``PyTorch``, ``Google Colab``). Point it at any CLI that reads a
    prompt on stdin and writes one term per line on stdout, or leave the tool uninstalled
    and pass ``--no-pdf`` to skip this step entirely.
    """
    raw = setting("glossary_normaliser_cmd")
    if not raw:
        return ["claude", "-p", "--model", "sonnet", "--effort", "low"]
    return raw if isinstance(raw, list) else shlex.split(raw)


def setup_logging(logger_name: str, *, level=None) -> Path:
    """Attach a file handler under ``log_dir()`` plus a stderr handler. Returns the log path.

    Every script logs to ``<log_dir>/<script name>.log`` so a run leaves an audit trail
    next to its outputs rather than in a fixed absolute directory.
    """
    import logging

    directory = log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{logger_name}.log"

    logger = logging.getLogger(logger_name)
    logger.setLevel(level or logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler(sys.stderr)):
        handler.setFormatter(fmt)
        logger.addHandler(handler)
    return path


def save(updates: dict) -> Path:
    """Merge ``updates`` into the config file, dropping keys explicitly set to None."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    current = dict(file_config())
    for key, value in updates.items():
        if value is None:
            current.pop(key, None)
        else:
            current[key] = str(value) if isinstance(value, Path) else value
    path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    file_config.cache_clear()
    return path


def describe() -> dict:
    """Everything resolved, for ``setup_skill.py`` to print and for bug reports."""
    return {
        "config_file": str(config_path()),
        "config_file_exists": config_path().exists(),
        "skill_root": str(SKILL_ROOT),
        "workspace_root": str(workspace_root()),
        "courses_dir": str(courses_dir()),
        "glossary_dir": str(glossary_dir()),
        "log_dir": str(log_dir()),
        "venv_dir": str(venv_dir()),
        **{f"{stage}_python": str(interpreter(stage)) for stage in STAGES},
        **{key: model(key) for key in MODEL_DEFAULTS},
    }


if __name__ == "__main__":
    # No argument: dump everything as JSON. With a key: print just that value, so shell
    # and agent commands can read one setting without parsing JSON:
    #     TRANSCRIBE_PY=$(python scripts/python/skill_config.py transcribe_python)
    if len(sys.argv) > 2:
        sys.exit(f"usage: {Path(sys.argv[0]).name} [key]\nkeys: {', '.join(describe())}")
    if len(sys.argv) == 2:
        resolved = describe()
        if sys.argv[1] not in resolved:
            sys.exit(f"unknown key {sys.argv[1]!r}; expected one of: {', '.join(resolved)}")
        print(resolved[sys.argv[1]])
    else:
        json.dump(describe(), sys.stdout, indent=2, ensure_ascii=False)
        print()
