---
name: ntu-learn-downloader
description: Download and incrementally update NTULearn (Blackboard Ultra) course material - files of any type, Kaltura lecture videos, Media Gallery and Zoom recordings, and course page text - on Windows, macOS or Linux. Use when the user asks to download, sync, back up or check for new NTULearn course files or lecture recordings.
---

# NTU-Learn Downloader

All commands are run from this skill's folder (`<skill_dir>`). `scripts/setup.py` needs only the
standard library; `scripts/ntu.py` re-runs itself inside `<skill_dir>/.venv`, so call both with
whatever `python` (Windows: `py`) is available and never activate the venv.

```text
python scripts/setup.py [--workspace PATH] [--auth profile|cookies] [--browser NAME] [--yes]
python scripts/ntu.py doctor [--json] [--skip-login]
python scripts/ntu.py login [--zoom]
python scripts/ntu.py courses [--add CODE ...] [--remove CODE ...]
python scripts/ntu.py update [--course CODE ...] [--only files,videos,gallery,zoom,pages]
                     [--gallery-url URL] [--zoom-passcode 'CONTENT_ID=CODE'] (repeat the option per link)
```

## 1. First run: initialise with the user

Start with `python scripts/ntu.py doctor --json --skip-login`. If the `Config file` row is
`missing` or `warn` (absent or unreadable) or packages are missing, run setup; every row's `fix`
field says exactly what to run. **Ask the user these two questions first; do not choose for them:**

1. **Where should course material go?** Suggest `~/NTU` (Windows: `C:\NTU`; a short path avoids
   the 260-character limit). Files land in `<workspace>/learn/<course>/`, logs in `<workspace>/log/`.
2. **How should it sign in?** Recommend `profile`: a browser window owned by this tool where they
   sign in once. Offer `cookies` (reuse the sign-in of their everyday browser) only with its
   limits: on macOS the app running you needs Full Disk Access; on Windows Chrome/Edge cookies are
   usually unreadable (app-bound encryption, locked while the browser runs), Firefox usually works.

If they choose `cookies`, also ask **which browser** they are signed in to NTULearn with
(`chrome`, `edge`, `firefox`, `brave`, `chromium`); never assume Chrome.

Then run setup non-interactively with their answers, e.g.
`python scripts/setup.py --workspace "C:\NTU" --auth profile --yes` or
`python scripts/setup.py --workspace ~/NTU --auth cookies --browser firefox --yes`. It creates
`.venv`, installs packages and Playwright's Chromium (~150 MB, tell the user), saves the config and
prints a doctor table (exit code 0 means installed; "Courses selected" is expected to be missing at
this point). It never installs into an existing Python or conda environment and needs no admin rights.

What the tool reads and writes, so you can request the right permissions: `<skill_dir>/.venv`,
the config file (`%APPDATA%\ntu-learn-downloader\config.json` on Windows,
`~/.config/ntu-learn-downloader/config.json` elsewhere), the workspace (`learn/`, `log/`, and
`.auth/` for the sign-in profile, or the folder `NTU_PROFILE_DIR`/`profile_dir` points to), and
Playwright's browser cache. Network: `ntulearn.ntu.edu.sg`, `ntulearnv1.ntu.edu.sg`, `*.zoom.us`,
Kaltura's CDN, the sign-in hosts `login.microsoftonline.com` and `sts.ntu.edu.sg`, and PyPI plus
Playwright's download host during setup. Cookie mode additionally
reads the chosen browser's profile.

**Profile mode: signing in needs the user, not you.** `python scripts/ntu.py login` opens a visible
window and waits up to 10 minutes. Tell the user a window is opening and that they must complete
NTU SSO/MFA in it. Add `--zoom` only if a course has Zoom recordings (the summary or doctor will
say so). The sign-in lives in this machine's workspace, so `login` and `update` must run on the
same machine, user account and config. If you cannot open a visible window (headless server,
remote sandbox), tell the user the downloader has to run where they can sign in, rather than
having them sign in elsewhere.

**Cookie mode:** there is no `login` step. Ask the user to make sure they are signed in to
NTULearn (and Zoom, if needed) in their chosen browser, then run `python scripts/ntu.py doctor`.
If it reports a permission or decryption problem, explain it (table below) and offer profile mode.

Then `python scripts/ntu.py courses` lists their enrolled courses. Show the list and ask which to
keep updated, then `--add` those codes (e.g. `--add CA6115 CA6123`).

## 2. Updating

`python scripts/ntu.py update` downloads everything new for the selected courses and prints a
summary per course: `new / already here / failed` for files, videos, gallery and Zoom, plus the
number of course pages exported. Long recordings take minutes each; run it as a background job
your runtime tracks if many videos are new. Report the summary to the user, including failures.

Nothing is re-downloaded if it is on disk. A manifest entry whose `status` starts with `deleted`
is skipped forever; set that (keeping the entry) when the user deletes something on purpose.
Entries that vanished from the course page are kept and marked `"online": false`.

## 3. When something fails

| Symptom | Meaning | What to do |
|---|---|---|
| `Not signed in to NTULearn, or the session expired` | The SSO sign-in expired (weeks) | Ask the user to run/complete `ntu.py login` |
| `Zoom asked to sign in` | Zoom recordings need a Zoom sign-in | `ntu.py login --zoom`, user completes it |
| `macOS blocked this process from reading ...` | Cookie mode without Full Disk Access | Explain; recommend switching to `--auth profile`. Do not change macOS privacy settings yourself |
| `app-bound` / `locked` (Windows, cookie mode) | Chrome/Edge cookies unreadable | Recommend `--auth profile`, or `--browser firefox` |
| `profile is already open` | A login window or another run holds the profile | Close it, retry |
| Network rows `missing` in doctor | Offline, VPN/proxy, or your sandbox blocks network | Tell the user which host; ask for network access |
| `Playwright Chromium ... cannot launch` | Browser not installed, or sandbox forbids it; Linux missing libs | Rerun `setup.py`; on Linux `sudo .venv/bin/python -m playwright install-deps chromium` |
| Gallery `failed` / 0 entries | Kaltura session or channel discovery failed | Retry once; else ask the user for the channel URL (`https://ntulearnv1.ntu.edu.sg/channel/...`) and pass `--gallery-url` |
| Zoom `needs a passcode that was not recognised` | The description writes the passcode in a form the parser does not know | See "Formats the tool has not seen" below; rerun with `--zoom-passcode CONTENT_ID=CODE` |
| Video `no_hls_manifest` | The LTI link is not a video, or the player changed | Look at the item (below); report it; not fatal |
| Doctor warns about Windows path length | Deep folders under a long workspace | Suggest a shorter workspace; names are shortened automatically anyway |

### Formats the tool has not seen

The tool knows the layouts NTULearn courses have used so far. Teachers keep finding new ones: a
passcode written as `Code - x` or in an image caption, a recording on YouTube or Panopto, a gallery
under an unusual name, a new content type. When a step fails or skips something for a reason like
that, do not stop at relaying the error, and never report "nothing new" for that course. The
summary also prints `- <course>: N item(s) no step handles (...)`, with each item listed in the log:
tests, quizzes and submission links are expected there; external links (Kaggle or Colab notebooks,
a video on another site) and unfamiliar types are worth a look. For anything that needs it:

1. Look at the raw item: `GET https://ntulearn.ntu.edu.sg/learn/api/v1/courses/<course id>/contents/<content id>`
   with the signed-in session (the `content_id` is in the manifest or the log), and read its title,
   `contentHandler`, description and body.
2. Judge what it is and whether the existing options cover it: `--zoom-passcode` when you can tell
   which token is the passcode, `--gallery-url` for a gallery channel, or a link the user can open
   themselves. Try that once.
3. Tell the user what you found, what you tried and the result. If it needs a code change or a new
   source type, describe the change and ask before making it; if you change the code, add the new
   form to the tests.

Keep the passcode out of everything you write back: refer to it as "the passcode in the description".

## Rules

- Never print, log or store cookie values, session tokens or Zoom passcodes. The `.auth/` folder
  holds the user's sign-in: never upload, copy or commit it.
- Do not install packages into the user's own Python/conda, and do not change OS security or
  privacy settings without the user's explicit request.
- Only download courses the user selected. Course material is copyrighted; it stays on the user's
  machine.
- Do not claim "no new material" after a failed or unauthenticated run; report the failure.

More detail (APIs, Kaltura and Zoom specifics, manifest format): [references/workflow.md](references/workflow.md).
