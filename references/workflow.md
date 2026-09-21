# NTULearn Download Workflow Details

## 1. Course Discovery

Course URL format:

```text
https://ntulearn.ntu.edu.sg/ultra/courses/_1234567_1/outline
```

`courseId` is `_1234567_1`.

Use Blackboard public API for course metadata:

```text
GET https://ntulearn.ntu.edu.sg/learn/api/public/v1/courses/{courseId}
```

The response contains:

```json
{
  "id": "_1234567_1",
  "courseId": "<TERM>-<CODE>",
  "name": "<TERM>-<CODE>-<COURSE TITLE>"
}
```

Use `name` as the course label.

## 2. Content Tree

Use the internal Ultra API:

```text
GET https://ntulearn.ntu.edu.sg/learn/api/v1/courses/{courseId}/contents/{contentId}/children?@view=Summary&limit=100&offset=0
```

Start with `ROOT`.

Content handlers:

| Handler | Meaning |
|---|---|
| `resource/x-bb-lesson` | Lesson/container; recurse into it |
| `resource/x-bb-folder` | Folder; recurse into it |
| `resource/x-bb-file` | Direct file attachment |
| `resource/x-bb-document` | Document body; may contain embedded files |
| `resource/x-bb-blti-link` | Kaltura video/LTI link |
| `resource/x-bb-bltiplacement-*` | Tool placement such as Media Gallery |

Do not assume all courses use folders. Some use lessons at top level.

## 3. File Download

Direct file metadata is under:

```json
contentDetail.resource/x-bb-file.file
```

Useful fields:

- `fileName`
- `mimeType`
- `fileSize`
- `permanentUrl`
- `viewerUrl`

Add `xythos-download=true` to `/bbcswebdav/` URLs.

Embedded files are in document HTML:

```html
<a data-bbfile="{...}" href="https://ntulearn.ntu.edu.sg/bbcswebdav/...">
```

Parse `data-bbfile` with `json.loads(html.unescape(...))`.

Target extensions:

- `.pdf`
- `.pptx`
- `.ppt`
- `.docx`
- `.doc`
- `.zip`

Skip decorative images unless requested.

## 4. Video Download

Course videos are usually Kaltura LTI links. The LTI launch link looks like:

```text
/webapps/blackboard/execute/blti/launchLink?course_id={courseId}&content_id={contentId}
```

Use Playwright with Chrome cookies to follow the LTI redirect and capture the HLS manifest. Match requests containing:

```text
/playManifest/
```

or:

```text
/serveFlavor/
```

and ending with `.m3u8`, while excluding caption streams.

Download with `yt-dlp`, then remux to MP4 with `imageio-ffmpeg`.

## 5. Media Gallery

Media Gallery is a Kaltura channel, usually reached after LTI redirect. The final page URL looks like:

```text
https://ntulearnv1.ntu.edu.sg/channel/<TERM>-<CODE>/<channel-id>
```

A direct visit to this channel URL (or to an individual `/media/t/{entry_id}/` page) with only `browser_cookie3`-copied cookies frequently returns "Access Denied" — the Kaltura session for `ntulearnv1.ntu.edu.sg` must first be established by navigating to the course's Media Gallery LTI `launchPlacement` link (found as the `title == "Media Gallery"` entry in the course's LTI resource list) in the same browser context, then reusing that context for the channel page and every per-video HLS capture. Opening a fresh browser/context per request (each seeded only from `browser_cookie3`) reproduces the "Access Denied"/empty-parse failure even when it "usually" works, since the copied cookies don't reliably carry a live Kaltura session token.

Use Playwright to parse `a.item_link` elements. Extract entry IDs from hrefs matching:

```text
/media/t/{entry_id}/
```

Open each media page directly and capture HLS as described above.

## 6. Incremental Runs

`course_manifest.json` stores:

```json
{
  "course_id": "...",
  "course_label": "...",
  "files": [],
  "videos": [],
  "media_gallery": []
}
```

Before downloading, check whether an existing entry has `local_path` and the file still exists. If so, mark it `cached` and skip the network download.

When new course materials are added later, rerun the same scripts with the same `--out-dir`. Existing items remain cached and only new resources are downloaded.

When writing an updated manifest, always merge into the existing file (load it first, only replace the specific keys this run produced) rather than constructing a fresh dict and overwriting the whole file — a script that only knows about `files`/`videos` must not silently drop a `media_gallery` key (or vice versa) that a different script maintains. If a listing/parse step returns zero items, treat that as likely session/auth flakiness rather than ground truth and keep existing entries untouched instead of wiping them — a real empty state should be confirmed by at least one retry with a fresh session first.

## 7. Troubleshooting

- `401` or redirect to login: Chrome login may have expired; ask user to refresh NTULearn in Chrome.
- No HLS manifest captured: ensure Playwright follows the LTI launch, wait longer, and verify cookies include `ntulearn.ntu.edu.sg`, `ntulearnv1.ntu.edu.sg`, and `.ntu.edu.sg`.
- `Protocol not found` from Playwright ffmpeg: do not use the minimal Playwright ffmpeg for HTTPS or MP4; use `imageio-ffmpeg` for remuxing and `yt-dlp` for downloading.
- Incorrect folder/file naming: compare source `displayName` and `linkName`. Prefer course page display names unless the user requests otherwise.
- Duplicate embedded resources: use a stable resource key from `contentId` plus URL or file name.
- A folder/document title on the course page can collide with an existing downloaded file's name (e.g. an instructor renumbers content and a new folder is literally named `Topic 5 (Files).pdf`, identical to the old flat file it replaces). Before creating a directory, check whether that exact path already exists as a file and rename the old file aside first, rather than crashing or silently overwriting.
