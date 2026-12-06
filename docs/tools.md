# Tool and CLI reference

Server name: `social-upload` (stdio). Tools are defined in `src/social_upload_mcp/server.py`.

| Tool | Purpose | Opens a browser | Changes anything |
| --- | --- | --- | --- |
| `publish_youtube_short` | Publish a video as a public YouTube Short now | yes | yes, public post |
| `publish_instagram_reel` | Publish a video as a public Instagram Reel now | yes | yes, public post |
| `publish_tiktok_video` | Publish a video publicly on TikTok now | yes | yes, public post |
| `check_session` | Check that a saved session still works | yes, headless | no |
| `list_accounts` | List saved sessions | no | no |
| `list_submissions` | List recent publish attempts from the journal | no | no |
| `get_submission` | Full journal record of one attempt | no | no |
| `doctor` | Diagnose the local setup | no | no |

The publish tools carry the MCP annotations `readOnlyHint: false`, `destructiveHint: false`,
`idempotentHint: false`, `openWorldHint: true`. The read-only tools carry `readOnlyHint: true`
and `idempotentHint: true`; `check_session` also has `openWorldHint: true` because it contacts
the platform.

## Publish tools

`publish_youtube_short`, `publish_instagram_reel` and `publish_tiktok_video` take the same
parameters:

| Parameter | Type | Default | Notes |
| --- | --- | --- | --- |
| `video_path` | string | required | Absolute path to a local file (a path starting with `~` is also accepted). Relative paths are rejected because the MCP client's working directory is unpredictable. |
| `title` | string | required | Must not be blank. Leading and trailing whitespace is removed. |
| `description` | string | `""` | Optional. Leading and trailing whitespace is removed. |
| `hashtags` | list of strings or null | `null` | Optional. See [Hashtag rules](#hashtag-rules). |
| `account` | string | `"default"` | Local account name of a saved session (see [login-and-sessions.md](login-and-sessions.md)). |

Publishing is immediate and public. There is no draft, schedule or privacy parameter. One call
is one submission attempt; the server never retries. A call usually takes several minutes.

Uploads open a visible Chrome window unless `SOCIAL_UPLOAD_HEADLESS` is set to `1`, `true` or
`yes` in the server environment.

### Order of checks

Each call goes through these steps. The first failing step decides the result.

1. Input validation (path, extension, title, caption limits, hashtags). On error: `rejected`,
   `retry_safe: true`.
2. Session file exists at `SOCIAL_UPLOAD_HOME/sessions/<platform>/<account>.json`. If not:
   `rejected`, `retry_safe: true`, with a `login_command` field. The session is not checked
   online here; an expired session shows up later as `failed`.
3. Publish lock. If another publish is running in any server process that uses the same data
   home: `rejected`, `retry_safe: false`, message "another publish is in progress; wait for it to
   finish and call again (this call did not start an upload)".
4. Duplicate guard on the video content (SHA-256 of the file) for this platform and account. If
   an earlier attempt is published, unconfirmed or still marked in progress: `rejected`,
   `retry_safe: false`, with a `blocking_submission` field.
5. A journal record is written, then the upstream uploader runs once. The result is
   `published`, `unconfirmed` or `failed`.

Details are in [verification-and-retries.md](verification-and-retries.md).

### Per-platform limits

Enforced by `src/social_upload_mcp/validation.py` before anything starts.

| Rule | YouTube Shorts | Instagram Reels | TikTok |
| --- | --- | --- | --- |
| File extensions | `.mp4 .mov .avi .mkv .m4v .webm .flv .wmv` | `.mp4 .mov` | `.mp4 .mov .webm` |
| File must exist, be a regular file and not be empty | yes | yes | yes |
| Title length | at most 100 characters | no separate limit | no separate limit |
| `<` or `>` | rejected in title and description | allowed | allowed |
| Caption or description limit | description including hashtags at most 5000 characters | full caption at most 2200 characters | full caption at most 2200 characters |
| Hashtag count | no limit (warning if the tag field exceeds 500 characters) | at most 30 | no limit |
| `#Shorts` | added automatically | no | no |
| Shape and duration | warnings only, when `ffprobe` is installed: landscape video, or longer than 180 s | not checked | not checked |

Warnings do not stop a publish. They are returned in the `warnings` field.

### Hashtag rules

- Pass a list with one tag per item, for example `["running", "#fitness"]`.
- A leading `#` is optional and removed. The tool adds it back where the platform needs it.
- Leading and trailing whitespace is removed; empty items are skipped.
- A tag that contains whitespace is rejected ("use one word per tag").
- A tag that contains `#` after the leading one is rejected ("pass tags separately").
- Every item must be a string.
- Duplicates are removed case-insensitively; the first spelling wins and the order is kept.

### How title, description and hashtags map to each platform

Example input: `title="Morning run"`, `description="5 km before work."`,
`hashtags=["running", "#fitness"]`.

**YouTube Shorts** (`uploader/youtube_uploader/main.py`, `YouTubeVideo`)

- Title field: `Morning run`
- Description field: the description, a blank line, then the hashtags with `#Shorts` added
  unless a `shorts` tag is already present:

  ```
  5 km before work.

  #running #fitness #Shorts
  ```

  With an empty description the field contains only the hashtag line.
- Tags field (in "Show more"): `running, fitness` (a `shorts` tag is left out of this field).
- Visibility: public.
- `caption_preview`: title, blank line, then the description field.

**Instagram Reels** (`uploader/meta_uploader/insgraph_uploader/main.py`, `InstagramUploader`)

- One caption made of title, description and hashtags, separated by blank lines. Empty parts are
  left out:

  ```
  Morning run

  5 km before work.

  #running #fitness
  ```

**TikTok** (`uploader/tk_uploader/main_chrome.py`, `TiktokVideo`)

- Upstream has no description field. The title and description are joined with a blank line and
  typed first. Upstream then types each hashtag as `#tag` followed by a space, which TikTok turns
  into hashtag links:

  ```
  Morning run

  5 km before work. #running #fitness
  ```

- The post URL is read from TikTok Studio only if the newest post is new (its id was not listed
  in TikTok Studio before the Post click and no earlier journal record has it as `post_id` or in
  `post_url`) and shows the first 30 characters of the title (compared case-insensitively with
  whitespace collapsed). Otherwise `post_url` is `null`. It is also `null` when TikTok Studio
  listed no posts before the click, so an account's first post never gets a URL.

`caption_preview` in every result shows the text that was built for the platform.

## Result schema

Every publish tool returns one JSON object with these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `submission_id` | string or null | Journal id, for example `20250101T120000Z-youtube-1a2b3c4d`. `null` for `rejected`, because rejected calls do not create a journal record. |
| `platform` | string | `youtube`, `instagram` or `tiktok`. |
| `account` | string | Local account name. |
| `status` | string | `published`, `unconfirmed`, `failed` or `rejected`. |
| `submitted` | bool | `true` once the submit click (Publish, Share or Post) was performed or may have been performed. |
| `retry_safe` | bool | `true` only when nothing could have been posted. Never retry when it is `false`. |
| `post_url` | string or null | Public URL when known. |
| `post_id` | string or null | Platform id when known (YouTube video id, Instagram media id, TikTok video id). |
| `verification` | object | `{"method": string or null, "evidence": [string, ...]}`: how the result was decided and what was observed. |
| `message` | string | Human-readable outcome and the next step. |
| `warnings` | list of strings | Non-fatal issues found during validation. |
| `caption_preview` | string or null | Text built for the platform. |
| `video_path` | string or null | Resolved absolute path of the video. |
| `started_at`, `finished_at` | string | UTC timestamps in ISO 8601. |
| `journal_file` | string or null | Path of the journal record. `null` for `rejected`. |
| `artifacts_dir` | string or null | Per-attempt directory under `SOCIAL_UPLOAD_HOME/artifacts/`. `null` for `rejected`. |

Some `rejected` results have one extra field:

- `login_command`: when the session file is missing, for example
  `social-upload login tiktok --account default`.
- `blocking_submission`: when the duplicate guard blocks the call. It holds the summary of the
  earlier attempt (same fields as `list_submissions`).

### Status meaning and what to do

| Status | Meaning | `retry_safe` | Next step |
| --- | --- | --- | --- |
| `published` | The platform confirmed the post. | `false` | Report `post_url`. For TikTok it can be `null`; then the message says "published, URL not found; check TikTok Studio". |
| `unconfirmed` | The submit click happened (or may have happened) but no confirmation was seen. | `false` | Stop. Do not call again. A human checks the platform and runs `social-upload submissions resolve`. |
| `failed` | An error happened before any submit click. Nothing was posted. | `true` | Fix the cause in `message` (often an expired session), then call again if the user agrees. A YouTube failure can leave a private draft in YouTube Studio. |
| `rejected` | Nothing started. | `true` for input and missing-session errors, `false` for the busy lock and the duplicate guard | Read `message`. |

### Example: published

```json
{
  "submission_id": "20250101T120000Z-youtube-1a2b3c4d",
  "platform": "youtube",
  "account": "default",
  "status": "published",
  "submitted": true,
  "retry_safe": false,
  "post_url": "https://www.youtube.com/shorts/AbCdEfGhIjK",
  "post_id": "AbCdEfGhIjK",
  "verification": {
    "method": "YouTube Studio 'Video published' dialog after the Publish click; video id from publish dialog link and createvideo response",
    "evidence": [
      "createvideo response videoId=AbCdEfGhIjK",
      "YouTube Studio Publish/Save (#done-button) clicked",
      "YouTube Studio 'Video published' dialog appeared",
      "publish dialog link: https://youtube.com/shorts/AbCdEfGhIjK",
      "video id AbCdEfGhIjK from: publish dialog link, createvideo response"
    ]
  },
  "message": "Published on YouTube Shorts: https://www.youtube.com/shorts/AbCdEfGhIjK",
  "warnings": [],
  "caption_preview": "Morning run\n\n5 km before work.\n\n#running #fitness #Shorts",
  "video_path": "/Users/you/Movies/run.mp4",
  "started_at": "2025-01-01T12:00:00.123456+00:00",
  "finished_at": "2025-01-01T12:04:31.654321+00:00",
  "journal_file": "/Users/you/.social-upload-mcp/submissions/20250101T120000Z-youtube-1a2b3c4d.json",
  "artifacts_dir": "/Users/you/.social-upload-mcp/artifacts/20250101T120000Z-youtube-1a2b3c4d"
}
```

### Example: unconfirmed

```json
{
  "submission_id": "20250101T121500Z-tiktok-9f8e7d6c",
  "platform": "tiktok",
  "account": "default",
  "status": "unconfirmed",
  "submitted": true,
  "retry_safe": false,
  "post_url": null,
  "post_id": null,
  "verification": {
    "method": null,
    "evidence": [
      "TikTok reported the video upload finished (Post button enabled)",
      "TikTok Post button clicked once",
      "error: SubmissionUnconfirmedError: TikTok did not redirect to TikTok Studio content within 180 s after the single Post click"
    ]
  },
  "message": "TikTok: TikTok did not redirect to TikTok Studio content within 180 s after the single Post click. A submit action was performed but the platform did not confirm the post. Do NOT retry. Ask the user to check TikTok Studio content list (https://www.tiktok.com/tiktokstudio/content), then record what they find with `social-upload submissions resolve 20250101T121500Z-tiktok-9f8e7d6c --outcome published` (post exists) or `social-upload submissions resolve 20250101T121500Z-tiktok-9f8e7d6c --outcome not_published` (post does not exist).",
  "warnings": [],
  "caption_preview": "Morning run\n\n5 km before work. #running #fitness",
  "video_path": "/Users/you/Movies/run.mp4",
  "started_at": "2025-01-01T12:15:00.000001+00:00",
  "finished_at": "2025-01-01T12:21:12.000002+00:00",
  "journal_file": "/Users/you/.social-upload-mcp/submissions/20250101T121500Z-tiktok-9f8e7d6c.json",
  "artifacts_dir": "/Users/you/.social-upload-mcp/artifacts/20250101T121500Z-tiktok-9f8e7d6c"
}
```

### Example: failed

```json
{
  "submission_id": "20250101T123000Z-instagram-0a1b2c3d",
  "platform": "instagram",
  "account": "default",
  "status": "failed",
  "submitted": false,
  "retry_safe": true,
  "post_url": null,
  "post_id": null,
  "verification": {
    "method": null,
    "evidence": [
      "upstream result file status: not_submitted",
      "upstream stage: identity",
      "error: NotSubmittedError: Instagram upload failed before Share (RuntimeError: ...). If the session expired, a human must run `social-upload login instagram --account default`."
    ]
  },
  "message": "Instagram Reels publish failed before anything was submitted: Instagram upload failed before Share (RuntimeError: ...). If the session expired, a human must run `social-upload login instagram --account default`. It is safe to call again after fixing the cause.",
  "warnings": [],
  "caption_preview": "Morning run\n\n5 km before work.\n\n#running #fitness",
  "video_path": "/Users/you/Movies/run.mp4",
  "started_at": "2025-01-01T12:30:00.000001+00:00",
  "finished_at": "2025-01-01T12:30:41.000002+00:00",
  "journal_file": "/Users/you/.social-upload-mcp/submissions/20250101T123000Z-instagram-0a1b2c3d.json",
  "artifacts_dir": "/Users/you/.social-upload-mcp/artifacts/20250101T123000Z-instagram-0a1b2c3d"
}
```

Upstream error texts are often in Chinese. They are passed through unchanged inside the message.

### Example: rejected (duplicate guard)

```json
{
  "submission_id": null,
  "platform": "tiktok",
  "account": "default",
  "status": "rejected",
  "submitted": false,
  "retry_safe": false,
  "post_url": null,
  "post_id": null,
  "verification": {"method": null, "evidence": []},
  "message": "This video file was already submitted to tiktok account 'default' as 20250101T121500Z-tiktok-9f8e7d6c (status: unconfirmed). It will not be submitted again automatically. A human must check the platform and, only if the post does not exist, run `social-upload submissions resolve 20250101T121500Z-tiktok-9f8e7d6c --outcome not_published` before this video can be submitted again.",
  "warnings": [],
  "caption_preview": "Morning run\n\n5 km before work. #running #fitness",
  "video_path": "/Users/you/Movies/run.mp4",
  "started_at": "2025-01-01T13:00:00.000001+00:00",
  "finished_at": "2025-01-01T13:00:00.200002+00:00",
  "journal_file": null,
  "artifacts_dir": null,
  "blocking_submission": {
    "submission_id": "20250101T121500Z-tiktok-9f8e7d6c",
    "platform": "tiktok",
    "account": "default",
    "status": "unconfirmed",
    "phase": "unconfirmed",
    "submitted": true,
    "post_url": null,
    "video_path": "/Users/you/Movies/run.mp4",
    "started_at": "2025-01-01T12:15:00.000001+00:00",
    "finished_at": "2025-01-01T12:21:12.000002+00:00",
    "message": "TikTok: TikTok did not redirect ..."
  }
}
```

Other rejections:

- Input error: message starts with `Invalid input:`; `video_path`, `caption_preview` and
  `warnings` may be `null` or empty because validation stopped early.
- Missing session: message "No saved tiktok session for account 'default'. A human must run
  `social-upload login tiktok --account default` in a terminal first." plus `login_command`.
- Busy: message "another publish is in progress; ...".

## check_session

| Parameter | Type | Default |
| --- | --- | --- |
| `platform` | `"youtube"`, `"instagram"` or `"tiktok"` | required |
| `account` | string | `"default"` |

Opens a headless browser with the saved session. Returns
`{platform, account, session_file, exists, valid, detail, login_command}`. A missing file returns
`exists: false` without a browser. Details per platform are in
[login-and-sessions.md](login-and-sessions.md#check-a-session).

## list_accounts

No parameters. Returns a list of `{platform, account, path, modified_at, size}` for each saved
session file. Does not read file contents.

## list_submissions

| Parameter | Type | Default |
| --- | --- | --- |
| `limit` | integer | `20` (clamped to 1..500) |

Returns journal summaries, newest first:
`{submission_id, platform, account, status, phase, submitted, post_url, video_path, started_at,
finished_at, message}`. `status` is `null` and `phase` is `started` or `submitting` while an
attempt is in progress.

## get_submission

| Parameter | Type | Default |
| --- | --- | --- |
| `submission_id` | string | required |

Returns the full journal record (all result fields plus `schema`, `phase`, `video_sha256`,
`fingerprint`, `history` and, after a human resolution, `resolution`). The id must match
`YYYYMMDDTHHMMSSZ-<platform>-<8 hex>`. The record format is described in
[verification-and-retries.md](verification-and-retries.md#journal).

## doctor

No parameters. Returns `{ok, error_count, warning_count, settings, items}`. `ok` is `true` when
no item has level `error`. Each item is `{check, level, detail}` with level `ok`, `warning`,
`error` or `info`. Checks:

| `check` | What it looks at |
| --- | --- |
| `host` | macOS and arm64. |
| `python` | Python 3.11 or 3.12. |
| `upstream` | Required files of the social-auto-upload checkout. |
| `package:fastmcp`, `package:patchright`, `package:playwright`, `package:loguru` | Installed in the running Python. |
| `chrome` | Google Chrome binary (`SOCIAL_UPLOAD_CHROME_PATH` or the default path). |
| `playwright-chromium` | Playwright's bundled Chromium (needed by the TikTok session check). |
| `data-home` | `SOCIAL_UPLOAD_HOME` exists with mode 0700. |
| `sessions` or `session:<platform>/<account>` | Saved session files and their modes. Validity is not checked. |
| `ffprobe` | Optional, for YouTube Shorts warnings. |
| `codex-timeout`, `claude-timeout` | Reminders of the client timeout settings. |

`doctor` never opens a browser. Fixes for each item are in
[troubleshooting.md](troubleshooting.md).

## CLI reference

The `social-upload` command (from `.venv/bin/social-upload` or `uv run social-upload`) is for
humans. It prints JSON to stdout. On a configuration error it prints
`{"error": ..., "error_type": ...}` and exits with code 1. `social-upload --version` prints the
version.

| Command | What it does | Exit code |
| --- | --- | --- |
| `social-upload login <youtube\|instagram\|tiktok> [--account NAME]` | Interactive browser login, then a session check. Needs a terminal. | 0 valid, 1 not valid, 2 no terminal |
| `social-upload check <youtube\|instagram\|tiktok> [--account NAME]` | Check a saved session (headless). | 0 valid, 1 not valid |
| `social-upload accounts` | List saved sessions. | 0 |
| `social-upload doctor` | Print the doctor report. | 0 no errors, 1 errors |
| `social-upload serve` | Run the MCP server over stdio. Same as `social-upload-mcp`. | 1 if fastmcp is not installed |
| `social-upload submissions list [--limit N]` | Journal summaries, newest first (default 20). | 0 |
| `social-upload submissions show <submission_id>` | Full journal record. | 0, 1 unknown id |
| `social-upload submissions resolve <submission_id> --outcome published\|not_published [--post-url URL] [--note TEXT]` | Record what a human found on the platform. Needs a terminal and a typed `yes`. | 0 changed, 1 resolution failed or declined, 2 no terminal |

`--account` defaults to `default` everywhere. `--post-url` must start with `https://` and is only
allowed with `--outcome published`. For TikTok, resolution expands `vm.tiktok.com` and `vt.tiktok.com`
links that redirect to a full TikTok video URL. If expansion fails, use the full video URL or omit
`--post-url`. There is no CLI publish command; publishing goes through the MCP tools.

`social-upload-mcp` is the server entry point that MCP clients start. It takes no arguments.
