"""One-time setup: choose where courses go and how to sign in, install dependencies, then check.

    python scripts/setup.py                                   # asks the two questions
    python scripts/setup.py --workspace ~/NTU --auth profile --yes   # non-interactive (agents)

Uses only the standard library, so any Python 3.10+ can run it. Dependencies go into a virtualenv
at ``<repo>/.venv``; nothing is installed into the Python you run this with, and no admin rights
are needed. Run it again at any time to change a setting or repair the install.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import venv
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ntu_dl import config  # noqa: E402

VENV = config.SKILL_ROOT / ".venv"
AUTH_HELP = {
    "profile": "a browser window owned by this tool; you sign in once there (recommended, works everywhere)",
    "cookies": "reuse the login of a browser you already use (macOS needs Full Disk Access; often blocked on Windows)",
}


def ask(question: str, default: str, interactive: bool) -> str:
    if not interactive:
        return default
    answer = input(f"{question} [{default}]: ").strip()
    return answer or default


def install(auth_mode: str) -> None:
    python = config.venv_python(VENV)
    if not python.exists():
        print(f"Creating virtualenv {VENV}")
        venv.EnvBuilder(with_pip=True).create(VENV)
    pip = [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
    print("Installing Python packages")
    subprocess.run([*pip, "-r", str(config.SKILL_ROOT / "requirements.txt")], check=True)
    if auth_mode == "cookies":
        subprocess.run([*pip, "browser_cookie3"], check=True)
    print("Downloading Playwright Chromium (about 150 MB, once)")
    subprocess.run([str(python), "-m", "playwright", "install", "chromium"], check=True)


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)  # keep our lines in order with the child processes' output
    if sys.version_info < (3, 10):
        sys.exit(f"Python 3.10+ is required, this is {sys.version.split()[0]}.")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", help="folder for downloaded courses (learn/) and logs (log/)")
    parser.add_argument("--auth", choices=config.AUTH_MODES, help="; ".join(f"{k}: {v}" for k, v in AUTH_HELP.items()))
    parser.add_argument("--browser", choices=config.BROWSERS, help="browser to read cookies from (with --auth cookies)")
    parser.add_argument("--yes", action="store_true", help="accept defaults instead of asking")
    parser.add_argument("--skip-install", action="store_true", help="only save settings")
    args = parser.parse_args()
    interactive = sys.stdin.isatty() and not args.yes

    current = config.load()
    previous = current.get("workspace") or current.get("workspace_root") or os.environ.get("NTU_WORKSPACE_ROOT")  # v0.1 names
    workspace = args.workspace or ask("Where should course material go?", previous or str(Path.home() / "NTU"), interactive)
    if previous and Path(workspace).expanduser().resolve() != Path(previous).expanduser().resolve():
        print(f"Note: your existing archive is under {previous}; courses already downloaded there will not be seen from the new folder.")
    if interactive and not args.auth:
        print("How should the downloader sign in to NTULearn?")
        for mode, text in AUTH_HELP.items():
            print(f"  {mode:<8} {text}")
    auth_mode = args.auth or ask("Sign-in method", current.get("auth_mode") or "profile", interactive)
    if auth_mode not in config.AUTH_MODES:
        sys.exit(f"Unknown sign-in method {auth_mode!r}; choose {' or '.join(config.AUTH_MODES)}.")
    browser = args.browser or (ask("Which browser are you signed in with?", current.get("browser") or "chrome", interactive)
                               if auth_mode == "cookies" else None)
    path = config.save(workspace=str(Path(workspace).expanduser().resolve()), auth_mode=auth_mode, browser=browser)
    print(f"Saved settings to {path}")

    if args.skip_install:
        return 0
    try:
        install(auth_mode)
    except subprocess.CalledProcessError as exc:
        print(f"\nInstall step failed: {' '.join(map(str, exc.cmd))}\nCheck the network/proxy and rerun this script.")
        return 1
    # The report is informational here: before login and course selection some rows are expected to be missing.
    subprocess.run([str(config.venv_python(VENV)), str(Path(__file__).with_name("ntu.py")), "doctor", "--skip-login"])
    print("Next: python scripts/ntu.py login     (sign in once; add --zoom if a course uses Zoom recordings)" if auth_mode == "profile"
          else "Next: python scripts/ntu.py doctor    (checks that your browser's NTULearn login can be read)")
    print("Then: python scripts/ntu.py courses   and   python scripts/ntu.py update")
    return 0


if __name__ == "__main__":
    sys.exit(main())
