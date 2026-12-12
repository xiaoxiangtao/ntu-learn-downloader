"""NTULearn course downloader.

    python scripts/ntu.py doctor [--json]          check environment, permissions and login
    python scripts/ntu.py login [--zoom]           sign in once in a visible browser window
    python scripts/ntu.py courses [--add CODE ...] [--remove CODE ...]
    python scripts/ntu.py update [--course CODE ...] [--only files,videos,gallery,zoom,pages]

Run ``python scripts/setup.py`` first. Any Python works for these commands: they re-run themselves
inside the virtualenv that setup created.
"""
from __future__ import annotations

import argparse
import collections
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ntu_dl import config  # noqa: E402  (stdlib only, safe before the venv check)

STEPS = ("files", "videos", "gallery", "zoom", "pages")


def ensure_venv() -> None:
    venv = config.SKILL_ROOT / ".venv"
    python = config.venv_python(venv)
    if python.exists() and Path(sys.prefix).resolve() != venv.resolve():
        sys.exit(subprocess.run([str(python), *sys.argv], env={**os.environ, "PYTHONUTF8": "1"}).returncode)


def find_courses(wanted: list[str], available: list[dict]) -> list[dict]:
    picked = []
    for w in wanted:
        hits = [c for c in available if w.lower() in (c["id"] or "").lower() or w.lower() in (c["code"] or "").lower()]
        if len(hits) != 1:
            sys.exit(f"{w!r} matches {len(hits)} courses; use a more specific code or the course id.")
        picked.append(hits[0])
    return picked


def cmd_doctor(args) -> int:
    from ntu_dl import doctor
    rows = doctor.run(skip_login=args.skip_login)
    print(json.dumps(rows, indent=2) if args.json else doctor.render(rows))
    return int(any(r["status"] == doctor.MISSING for r in rows))


def cmd_login(args) -> int:
    from ntu_dl import auth
    config.setup_logging("ntu_login")
    auth.login(zoom=args.zoom)
    return 0


def cmd_courses(args) -> int:
    from ntu_dl import auth, blackboard
    selected = {c["id"]: c for c in config.courses()}
    removing = find_courses(args.remove or [], list(selected.values()))  # local list: works offline and after un-enrolling
    if args.remove and not args.add:
        for c in removing:
            selected.pop(c["id"], None)
        config.save(courses=list(selected.values()))
        print(f"{len(selected)} course(s) selected: {', '.join(c['code'] for c in selected.values()) or 'none'}")
        return 0
    with auth.browser_context() as context:
        user = auth.require_login(context)
        available = blackboard.my_courses(auth.requests_session(context), user["id"])
    adding = find_courses(args.add or [], available)
    for c in removing:
        selected.pop(c["id"], None)
    for c in adding:
        selected[c["id"]] = {"id": c["id"], "code": c["code"], "label": c["label"]}
    if args.add or args.remove:  # saved once, only after both lists resolved
        config.save(courses=list(selected.values()))
    for c in sorted(available, key=lambda c: c["code"] or ""):
        print(f"  {'[x]' if c['id'] in selected else '[ ]'} {c['code']:<16} {c['id']:<14} {c['label']}"
              + ("" if c["available"] else "  (not open yet)"))
    print(f"\n{len(selected)} selected. Add with --add <CODE>, e.g. --add CA6115.")
    return 0


def cmd_update(args) -> int:
    from ntu_dl import auth, blackboard, files, manifest, pages, videos, zoom
    log = config.setup_logging("ntu_update")
    steps = set(args.only.split(",")) if args.only else set(STEPS)
    if unknown := steps - set(STEPS):
        sys.exit(f"unknown step(s) {sorted(unknown)}; choose from {', '.join(STEPS)}")
    courses = config.courses()
    if args.course:
        courses = find_courses(args.course, courses)
    if not courses:
        sys.exit("No courses selected. Run `python scripts/ntu.py courses` and add some with --add.")
    if args.gallery_url and (not args.course or len(courses) != 1):
        sys.exit("--gallery-url belongs to one course: also pass --course <CODE>.")
    passcodes = dict(x.split("=", 1) for x in args.zoom_passcode if "=" in x)
    if len(passcodes) != len(args.zoom_passcode) or not all(k and v for k, v in passcodes.items()):
        sys.exit("--zoom-passcode takes CONTENT_ID=CODE, once per link")
    summary, problems, notes = [], [], []
    with auth.browser_context() as context:
        auth.require_login(context)
        session = auth.requests_session(context)
        for course in courses:
            result = {"course": course["code"]}
            try:
                course_dir = config.courses_dir() / config.folder_name(course["label"])
                course_dir.mkdir(parents=True, exist_ok=True)
                path = course_dir / "course_manifest.json"
                data = manifest.load(path)
                if data.get("zoom_recordings"):  # v0.1 stored passcodes: clean before anything, backups included
                    data["zoom_recordings"] = zoom._clean(data["zoom_recordings"])
                manifest.backup(path, data)
                data.update(course_id=course["id"], course_label=course["label"])
                items = blackboard.walk(session, course["id"])
            except Exception as exc:  # e.g. 403/404 after leaving a course: report it, carry on with the others
                problems.append(f"{course['code']}: could not read the course ({config.redact(exc)[:160]})")
                summary.append(result)
                continue
            entries = videos.lti_entries(items)
            if skipped := _not_handled(items, entries, blackboard, zoom):
                for it in skipped:
                    logging.getLogger("update").info("Not handled by any step course=%s content_id=%s handler=%s title=%s",
                                                     course["code"], it["id"], it.get("contentHandler"), it.get("title"))
                kinds = collections.Counter((it.get("contentHandler") or "?").rsplit("/", 1)[-1] for it in skipped)
                notes.append(f"{course['code']}: {len(skipped)} item(s) no step handles ("
                             + ", ".join(f"{k} {n}" for k, n in kinds.most_common()) + f"), listed in {log}")
            work = {"files": lambda: files.sync(session, items, course_dir, data),
                    "videos": lambda: videos.sync_videos(context, entries, course_dir, data),
                    "gallery": lambda: videos.sync_gallery(context, entries, course_dir, data, args.gallery_url),
                    "zoom": lambda: zoom.sync(context, items, course_dir, data, passcodes),
                    "pages": lambda: pages.sync(items, course_dir, course["label"])}
            for step in (s for s in STEPS if s in steps):
                try:
                    result[step] = work[step]()
                except auth.AuthError as exc:
                    result[step] = {"error": str(exc)}
                    problems.append(f"{course['code']} {step}: {exc}")
                except Exception as exc:  # an unexpected failure in one step must not lose the other steps' work
                    log_error = config.redact(exc)[:200]
                    result[step] = {"error": log_error}
                    problems.append(f"{course['code']} {step}: {type(exc).__name__}: {log_error}")
                manifest.save(path, data)
                if result[step].get("failed"):
                    problems.append(f"{course['code']} {step}: {result[step]['failed']} failed, see {log}")
            summary.append(result)
    print("\nSummary (new / already here / failed)")
    for r in summary:
        cells = [f"{s} {r[s]['new']}/{r[s]['cached']}/{r[s]['failed']}" for s in STEPS[:4] if s in r and "new" in r[s]]
        if "pages" in r and "pages" in r["pages"]:
            cells.append(f"pages {r['pages']['pages']}{' (updated)' if r['pages']['changed'] else ''}")
        print(f"  {r['course']:<16} " + "  ".join(cells))
    for n in notes:
        print(f"  - {n}")
    for p in problems:
        print(f"  ! {p}")
    return int(bool(problems))


HANDLED = ("resource/x-bb-folder", "resource/x-bb-lesson", "resource/x-bb-file", "resource/x-bb-document")


def _not_handled(items, entries, blackboard, zoom) -> list[dict]:
    """Items no step downloads (non-Zoom links, tests, other LTI tools, new content types), so an agent can judge them."""
    videos = {e["content_id"] for e in entries if e.get("launch_link")}

    def handled(it):
        handler = it.get("contentHandler") or ""
        if handler in HANDLED or it.get("id") in videos:
            return True
        return handler == "resource/x-bb-externallink" and zoom.is_zoom((blackboard.detail(it) or {}).get("url") or "")
    return [it for it in items if not handled(it)]


def main() -> int:
    ensure_venv()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("doctor", help="check environment, permissions and login")
    p.add_argument("--json", action="store_true")
    p.add_argument("--skip-login", action="store_true", help="do not open the browser to test the login")
    p = sub.add_parser("login", help="sign in to NTULearn (and Zoom) in a visible window")
    p.add_argument("--zoom", action="store_true", help="also sign in to Zoom, needed only for Zoom recordings")
    p = sub.add_parser("courses", help="list your courses and choose which to download")
    p.add_argument("--add", nargs="+", metavar="CODE")
    p.add_argument("--remove", nargs="+", metavar="CODE")
    p = sub.add_parser("update", help="download everything new for the selected courses")
    p.add_argument("--course", nargs="+", metavar="CODE", help="only these selected courses")
    p.add_argument("--only", help=f"comma-separated subset of {','.join(STEPS)}")
    p.add_argument("--gallery-url", help="Media Gallery channel URL, only if automatic discovery fails")
    p.add_argument("--zoom-passcode", action="append", default=[], metavar="CONTENT_ID=CODE",
                   help="passcode for a Zoom link whose description is not recognised (repeatable; never stored)")
    args = parser.parse_args()
    try:
        return {"doctor": cmd_doctor, "login": cmd_login, "courses": cmd_courses, "update": cmd_update}[args.command](args)
    except config.AuthError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
