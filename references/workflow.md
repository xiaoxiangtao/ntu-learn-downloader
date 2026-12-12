# How the downloader works

Implementation notes for maintainers and agents debugging a failure. Code references are to
`scripts/ntu_dl/`.

## 1. Session (`auth.py`)

One Playwright Chromium context serves the whole `update` run; plain file downloads use a
`requests` session built from that context's `ntu.edu.sg` cookies.

- **profile mode**: `launch_persistent_context(<workspace>/.auth/browser-profile)`. Blackboard's
  own session cookie has no expiry and is dropped when the browser closes, but Microsoft's
  `ESTSAUTHPERSISTENT` SSO cookie persists for weeks. So when `GET /learn/api/public/v1/users/me`
  returns 401, the tool opens `https://ntulearn.ntu.edu.sg` headlessly and polls `users/me` again:
  SSO completes without MFA. Only when that fails does the user need `ntu.py login`.
- **cookies mode**: `browser_cookie3.<browser>(domain_name=...)` for `ntulearn.ntu.edu.sg`,
  `ntulearnv1.ntu.edu.sg`, `ntu.edu.sg`, `zoom.us`, injected into a fresh context. Failure causes
  are mapped to user-facing messages: `PermissionError` on macOS (TCC: the *responsible app* of the
  process, e.g. the terminal or IDE, lacks Full Disk Access; access granted to one app does not
  carry over to another), locked database and app-bound (`v20`) encryption on Windows.
- Zoom sign-in is checked with `GET https://ntu-sg.zoom.us/profile`: signed in when the final URL
  is not a sign-in page.
- A fixed desktop user agent is set because headless Chromium announces `HeadlessChrome`.

## 2. Courses and content tree (`blackboard.py`)

- Enrolled courses: `GET /learn/api/v1/users/{userId}/memberships?expand=course`. `course.name`
  (e.g. `26S2-CA6115-AI IN BANKING & FINANCE`) is the label and folder name; `course.courseId`
  (`26S2-CA6115`) is the code users type.
- Content: `GET /learn/api/v1/courses/{courseId}/contents/{contentId}/children?@view=Summary&limit=100&offset=N`
  from `ROOT`, recursing into `x-bb-folder`, `x-bb-lesson` and anything with `hasChildren`.
  Some courses have no folders at all. The tree is walked once per course and shared by all steps.

| Handler | Used by |
|---|---|
| `resource/x-bb-file` | files: `contentDetail[handler].file` (`fileName`, `permanentUrl`, ...) |
| `resource/x-bb-document` | files: `<a data-bbfile="{json}">` anchors in `body.rawText`; pages: the body text |
| `resource/x-bb-blti-link` | videos: single Kaltura recording (`launchLink`) |
| `resource/x-bb-bltiplacement-NewUCVGalleryLTI_1_1` | gallery: Media Gallery, whatever its title ("Recorded Lectures" in CA6001) |
| `resource/x-bb-externallink` to `*.zoom.us/rec/share` | zoom: `contentDetail[handler].url`, passcode in `description` |

## 3. Files (`files.py`)

All types are downloaded, over HTTPS only. If a download ends on a sign-in page (session expired
mid-run) that step stops with a sign-in message instead of saving the page as the file. `/bbcswebdav/` URLs get `xythos-download=true`. Downloads stream to
`<name>.part` and are renamed when complete. Names go through `config.safe_name`, unchanged since
v0.1 so existing archives are recognised. If a folder name is needed where an older *file* sits
(an instructor turned a file into a folder), the file is renamed `*.legacy-file` first.

## 4. Kaltura videos and Media Gallery (`videos.py`)

- Open the LTI `launchLink` in the shared context and capture the first request whose URL contains
  `playManifest` (or `serveFlavor`) and `.m3u8`, excluding captions. Hand it to
  `python -m yt_dlp --ffmpeg-location <imageio-ffmpeg>` with `Referer: https://ntulearnv1.ntu.edu.sg/`,
  then remux to MP4 with the same ffmpeg (`-c copy -bsf:a aac_adtstoasc`) into `<name>.remux.mp4`,
  renamed to the final name only when complete, so an interrupted run never leaves a partial file
  that the next run would take for a finished one. No system ffmpeg needed.
- Media Gallery: opening the gallery's launch link both establishes the Kaltura session (direct
  visits to `ntulearnv1` otherwise return "Access Denied") and reveals the channel URL
  `https://ntulearnv1.ntu.edu.sg/channel/<code>/<id>` in the page or one of its frames. It is saved
  as `media_gallery_channel`; `--gallery-url` overrides it. Entries are the `a.item_link` anchors
  (`/media/t/<entry_id>/`), scrolled until no more load. Each media page is then captured as above.
- A channel that parses to 0 entries is treated as a failed session, not an empty gallery: the
  manifest is left untouched.

## 5. Zoom (`zoom.py`)

Open the share URL in the shared (Zoom-signed-in) context, fill the passcode if a password box is
shown, capture the `ssrweb.zoom.us/...mp4?...` request, then stream it with the context's
`zoom.us` cookies and `Referer: https://ntu-sg.zoom.us/`, checking `Content-Length`. Passcode
matching accepts `Passcode` and `Access Passcode` (`Password`/`密码` only when there is no Passcode
label), with an optional space and a half- or full-width colon; several different codes count as
unrecognised. Those are passed with `update --zoom-passcode CONTENT_ID=CODE`. Share pages with several
recordings: only the first is downloaded (logged as a warning). Passcodes are never stored.

## 6. Manifest (`manifest.py`)

`learn/<course>/course_manifest.json` keeps `course_id`, `course_label`, `files`, `videos`,
`media_gallery`, `media_gallery_channel`, `zoom_recordings`, plus any keys added by hand. Each run:

1. copies the current file to `.manifest-backups/course_manifest.<timestamp>.json` (last 10 kept);
2. merges each step's results by a stable key (`content_id|file_name`, `content_id`, `entry_id`,
   `share_url`) instead of replacing arrays: extra fields survive, entries whose `status` starts
   with `deleted` are never touched or re-downloaded, entries no longer listed online get
   `"online": false`;
3. writes atomically (through an exclusively created `.ntu-*.tmp` file) after every step, so an
   interrupted run loses at most the current step.

Zoom passcodes and `?pwd=` queries that v0.1 stored are removed when a manifest is loaded, before
the backup is written. `local_path` is stored relative to the workspace, or absolute for an archive
outside it (a v0.1 `courses_dir`).

Two resources that would get the same name in the same folder (or a file named like one of the
tool's own entries at the course root) get their id appended, e.g. `Lab (2717_1).ipynb`; the path
an existing manifest entry already owns always stays with that entry. Errors stored in the manifest
or logs pass through `config.redact`, which strips signed tokens (query strings, Kaltura `/ks/...`)
from URLs; Zoom share links are stored without their query string.

`local_path` is relative to the workspace. An entry counts as present only if that file exists
and is non-empty, so deleting a file (without marking it `deleted`) makes the next run fetch it again.

## 7. Windows specifics

- venv interpreter `.venv\Scripts\python.exe` (`config.venv_python`); `ntu.py` re-executes itself
  with it, so PowerShell's execution policy (which blocks `Activate.ps1`) never matters.
- Paths that, including a 16-character allowance for `.part`/`.remux.mp4` temporaries, would pass
  259 characters are shortened to `<stem>~<sha1-8><suffix>` (`config.fit_path`), deterministically,
  so re-runs find them; device names (`CON`, `NUL`, ...) get a leading `_`; a folder too deep to
  fit any name raises an error asking for a shorter workspace. Doctor warns when the workspace makes this likely and
  `LongPathsEnabled` is off.
- Course folder names drop `<>:"/\|?*`; `&` and `,` are legal and kept.
- Child processes get `PYTHONUTF8=1`; logs are UTF-8.
- Not yet verified on a physical Windows machine; CI runs setup, Chromium launch, doctor and the
  unit tests on `windows-latest`.

## 8. Troubleshooting

- `401` from the API after `login` succeeded: the profile is open elsewhere or SSO now requires
  MFA again; rerun `login`.
- No HLS manifest: the LTI tool is not a video (e.g. a quiz) or Kaltura changed its player; look at
  the item in the browser.
- Wrong or changed file names: Blackboard's `displayName` and `linkName` can differ from what the
  page shows; the manifest keeps the original metadata for comparison.
- A teacher replaces a file under the same name: the downloader skips by path, so it is not
  noticed. Delete the local file to fetch it again.
