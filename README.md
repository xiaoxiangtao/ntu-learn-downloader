# NTU-Learn Downloader

English | [中文](README.zh-CN.md)

Keeps a local, incremental copy of your NTULearn (Blackboard Ultra) courses: every file, every
Kaltura lecture recording, Media Gallery recordings, Zoom cloud recordings linked from the course,
and the text written on course pages. Run it again whenever you like; it only fetches what is new.

It works as an [Agent Skill](https://docs.claude.com/en/docs/claude-code/skills) for Claude Code,
Codex and similar agents (`SKILL.md` is what the agent follows), and as a plain command-line tool.
It runs on **Windows, macOS and Linux** with ordinary user permissions.

## What it downloads

| Source on NTULearn | Saved as |
|---|---|
| Files (PDF, PPTX, notebooks, data, zips: any type), including files embedded in pages | `learn/<course>/<same folder structure>/` |
| Kaltura lecture videos | `learn/<course>/videos/*.mp4` |
| Media Gallery recordings (found automatically, whatever the link is called) | `learn/<course>/media_gallery/*.mp4` |
| Zoom cloud recordings linked from the course (passcode taken from the link description) | `learn/<course>/zoom_recordings/*.mp4` |
| Text typed directly on course pages (syllabus, assessment, schedule) | `learn/<course>/course_pages.md` |

Everything is recorded in `learn/<course>/course_manifest.json`, so re-runs skip what you already
have. If you delete a video on purpose and want it to stay deleted, set its manifest `status` to
something starting with `deleted` (e.g. `"deleted_by_me"`).

## Quick start

You need **Python 3.10+** and about 400 MB of disk for the tool itself (mostly its own Chromium).

```bash
git clone https://github.com/xiaoxiangtao/ntu-learn-downloader.git
cd ntu-learn-downloader

python scripts/setup.py          # asks where to save courses and how to sign in, installs, checks
python scripts/ntu.py login      # a browser window opens: sign in to NTULearn once (add --zoom for Zoom recordings)
python scripts/ntu.py courses    # lists your courses
python scripts/ntu.py courses --add CA6115 CA6123
python scripts/ntu.py update     # downloads everything new; run it again any time
```

On Windows use `py` instead of `python` if that is how Python is installed. No admin rights,
`pip install` into your own Python, or virtualenv activation are needed: `setup.py` creates
`.venv/` inside this folder and `ntu.py` uses it automatically.

`python scripts/ntu.py update --course CA6115 --only files,videos` limits a run;
the steps are `files, videos, gallery, zoom, pages`.

The summary at the end also lists, per course, items no step downloads: quizzes and submission
links (expected), links to other sites such as Kaggle notebooks or a video on OneDrive, and content
types the tool does not know yet. Each is in the log with its content id, so you or your agent can
decide whether it matters.

If a Zoom recording fails because its passcode is written in an unusual way, pass it yourself:
`python scripts/ntu.py update --course CA6115 --only zoom --zoom-passcode '_1234567_1=CODE'`
(repeat the option for each link; the content id is in the log). It is used once and not stored.

## Signing in

**Default: the tool's own browser profile.** `ntu.py login` opens a separate Chromium window that
belongs to this tool (stored in `<workspace>/.auth/`). You sign in with NTU SSO and MFA once; later
runs reuse that sign-in invisibly. NTULearn's own session ends when the browser closes, but the
Microsoft SSO sign-in behind it lasts for weeks, so `update` signs back in by itself. When that
expires too, `update` tells you to run `login` again.

This never reads your everyday browser, which is why it works where cookie copying does not:

| Copying cookies from your everyday browser (`--auth cookies`) | Problem |
|---|---|
| macOS | The process reading them needs **Full Disk Access** (System Settings > Privacy & Security), granted to your terminal, IDE or agent app |
| Windows, Chrome/Edge | Cookies are locked while the browser runs and, since Chrome 127, encrypted with an app-bound key that other programs cannot read without admin rights. Firefox usually works |
| Any | Your browser's NTULearn session must be fresh |

Cookie mode is still available (`python scripts/setup.py --auth cookies --browser firefox`) if it
suits your machine. Either way, session cookies and Zoom passcodes are only held in memory: they
are never printed, logged, or written to the manifest. The `.auth/` folder does hold your browser
sign-in, like any browser profile: keep it private and do not sync or share it.

## Checking the setup

```bash
python scripts/ntu.py doctor          # table with a fix for every problem
python scripts/ntu.py doctor --json   # the same for agents
```

It checks Python and packages, that the save folder is writable, that NTULearn, Kaltura and Zoom
are reachable (an agent sandbox may block the network), that the bundled browser can start, that
you are signed in, and on Windows whether deep course folders would exceed the 260-character path
limit. Over-long file names are shortened automatically; choosing a short save folder such as
`C:\NTU` keeps names intact.

**Linux** only: Chromium needs some system libraries; install them once with
`sudo .venv/bin/python -m playwright install-deps chromium`.

## Using it from an agent

Point Claude Code, Codex or another agent at this folder (or install it as a skill) and ask it to
download or update your courses. [SKILL.md](SKILL.md) tells the agent to ask you where files
should go and how to sign in, to leave the one interactive step (signing in) to you, and how to
read each failure. When something is written in a form the tool does not recognise (a passcode,
a link to another site, a new content type), SKILL.md has the agent look at the item, try the
existing options and tell you what it found, and ask before changing any code. What the agent needs:

- **Network**: `ntulearn.ntu.edu.sg`, `ntulearnv1.ntu.edu.sg`, `*.zoom.us`, Kaltura's CDN, the NTU
  sign-in hosts `login.microsoftonline.com` and `sts.ntu.edu.sg`, and PyPI plus Playwright's
  download host during setup.
- **Write access**: this folder (for `.venv/`), the config file (below), the save folder
  (`learn/`, `log/`, `.auth/`, or wherever `NTU_PROFILE_DIR` points), and Playwright's browser cache.
- **Starting a browser** (headless for downloads, visible for `login`). In cookie mode it also reads
  your chosen browser's profile, which on macOS needs Full Disk Access.

Sign in and download on the same machine and user account: the sign-in lives in that machine's
save folder.

## Configuration

Settings live in `~/.config/ntu-learn-downloader/config.json` (Windows:
`%APPDATA%\ntu-learn-downloader\config.json`), written by `setup.py` and `ntu.py courses`.
Environment variables override them for one run: `NTU_WORKSPACE`, `NTU_AUTH_MODE`, `NTU_BROWSER`,
`NTU_PROFILE_DIR`, and `NTU_CONFIG` for the config file's location.

## Layout

```text
SKILL.md              instructions for agents
scripts/setup.py      one-time setup (standard library only)
scripts/ntu.py        doctor | login | courses | update
scripts/ntu_dl/       auth, blackboard, files, videos, zoom, pages, manifest, doctor
references/workflow.md  API and download details, troubleshooting
tests/                offline unit tests (python -m unittest discover tests)
```

## Scope and responsible use

A personal archiving tool: it downloads material from courses **you are enrolled in and can
already open**, with your own sign-in. It circumvents no access control. Lecture recordings and
slides are the copyright of their authors; keep them for your own study and do not redistribute
them. `.gitignore` excludes `learn/` and `.auth/` so course content and your sign-in cannot be
committed by accident.

Not affiliated with, endorsed by, or supported by NTU, Blackboard, Kaltura or Zoom.

## History

Version 0.1 also transcribed recordings and produced bilingual subtitles on Apple Silicon. That
part was removed to keep the tool small and cross-platform; it remains at tag
[`v0.1-with-subtitles`](https://github.com/xiaoxiangtao/ntu-learn-downloader/tree/v0.1-with-subtitles).

## License

[MIT](LICENSE)
