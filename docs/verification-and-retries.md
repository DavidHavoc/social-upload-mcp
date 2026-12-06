# Verification and retries: the safety contract

Publishing is public and cannot be undone by this tool. A second submission of the same video
creates a duplicate public post. The design therefore follows one rule:

**The server never retries a submission, and agents must not retry either.** One publish call
runs the upstream uploader at most once and clicks the platform's submit button at most once.
When the outcome is unclear, the result is `unconfirmed` and a human decides.

## Statuses

| Status | Set when | Blocks the same video again |
| --- | --- | --- |
| `published` | The platform confirmed the post (see below). | yes |
| `unconfirmed` | The submit click happened, or may have happened, and no confirmation was seen. | yes |
| `failed` | An error happened before any submit click. | no |
| `rejected` | Nothing started (input, missing session, busy lock, duplicate guard). No journal record. | no |
| `resolved_published` | A human ran `submissions resolve ... --outcome published`. | yes |
| `resolved_not_published` | A human ran `submissions resolve ... --outcome not_published`. | no |

While an attempt runs, its record has `status: null` and `phase` `started` (before the submit
click) or `submitting` (from just before the submit click). Records with any other or unknown
status also block, so the guard errs on the side of not posting.

## Where the submit happens

Each adapter calls `SubmissionTracker.mark_submitting()` immediately before the irreversible
click. That call synchronously rewrites the journal record with `phase: "submitting"` and
`submitted: true`. From then on, any error, timeout, cancellation or crash ends as
`unconfirmed`, never as `failed`.

| Platform | Submit action |
| --- | --- |
| YouTube | The YouTube Studio `#done-button` (Publish) click in upstream `YouTubeVideo.upload`. |
| Instagram | The single Share click inside upstream `InstagramUploader.upload`. Upstream sets its result status to `submission_unknown` right before that click; the adapter wraps upstream's result dict so that this status change journals `submitting` synchronously, before the click. If that hook is missing (a changed upstream), the adapter journals `submitting` from the result file after `upload()` ends; a crash in between still ends as `unconfirmed` because stale `started` records are treated as unconfirmed. |
| TikTok | The single Post button click in this project's `click_publish` override. |

## What counts as confirmation

### YouTube Shorts

Adapter: `src/social_upload_mcp/platforms/youtube.py`.

1. The `#done-button` click through upstream `_click_if_present(page, "#done-button", 15000)`
   returned true. A second click on that button within the same call is refused.
2. YouTube Studio showed its post-publish dialog within 30 s of the click: the "Video published"
   share dialog (`ytcp-video-share-dialog`) or the "still processing" dialog
   (`ytcp-uploads-still-processing-dialog`). This dialog is the confirmation.
3. A video id was found, from the first available of:
   - the link inside that post-publish dialog (`youtu.be/`, `/shorts/` or `watch?v=`), waited for
     up to 5 s;
   - the `videoId` in the `/youtubei/v1/upload/createvideo` response;
   - the upstream loguru success line that contains the video URL.

All three give `published` with `post_url` `https://www.youtube.com/shorts/<id>`. If the sources
disagree, the first one wins and the disagreement is added to the evidence.

The `createvideo` id and the "Video link" in the upload dialog's side panel exist from the start of
the upload, before Publish, because YouTube creates a private draft first. They identify the
video but do not prove it was published, so the adapter never treats them as confirmation and only
reads links inside the post-publish dialog.

- If `#done-button` was not clickable within 15 s, the result is `unconfirmed`. Upstream only
  logs a warning in this case. The video most likely stays a private draft in YouTube Studio.
- If the button was clicked but the post-publish dialog did not appear within 30 s, the result is
  `unconfirmed`. YouTube may have shown an error, a blocking check or an upload limit, or kept the
  upload dialog open. When the video id is known, it is returned as `post_id` (with `post_url`
  `null`) and the message names the YouTube Studio page to check.
- If the dialog appeared but no video id was found, the result is `unconfirmed`.
- If upstream raised an error after the click but the dialog appeared and a video id was found,
  the result is still `published`.
- If upstream raised before the click, the result is `failed`. Upstream may already have uploaded
  the file at that point, so a private draft may remain in YouTube Studio.

`published` means YouTube Studio showed its post-publish dialog for this upload. YouTube can still
be processing the video, and it decides on its own whether the video appears as a Short. The
dialog selectors are YouTube Studio element names; if YouTube renames them, results degrade to
`unconfirmed`, never to a false `published`. They have not been tested against live YouTube
Studio yet, so check the first real YouTube publish by hand (see
[troubleshooting.md](troubleshooting.md#youtube-processing-delays-and-shorts-classification)).

### Instagram Reels

Adapter: `src/social_upload_mcp/platforms/instagram.py`. Upstream is used as is.

Upstream `InstagramUploader.upload` clicks Share exactly once and confirms the post through the
`/api/v1/media/configure` response: the owner id must match the logged-in user and the caption
must match. It writes its progress to `artifacts/<submission_id>/instagram-result.json`:
`not_submitted`, then `submission_unknown` immediately before the Share click, then `processing`,
then `published`.

| Upstream outcome | Result |
| --- | --- |
| `upload()` returns status `published` | `published`, `post_url` `https://www.instagram.com/reel/<code>/` |
| raises, result file says `published` (only the later session save failed) | `published` |
| raises, result file says `not_submitted`, or there is no result file | `failed` |
| raises, result file has any other status (`submission_unknown`, `processing`, an unknown value, or unreadable) | `unconfirmed` |
| returns any status other than `published` | `unconfirmed` |

Only a missing file or `not_submitted` proves that Share was not clicked. Every other status is
treated as "Share may have been clicked", the same rule the journal uses for unknown statuses.

### TikTok

Adapter: `src/social_upload_mcp/platforms/tiktok.py`. It subclasses upstream `TiktokVideo` and
overrides three methods. Upstream's own `click_publish` re-clicks Post every few seconds until
TikTok redirects, which is an automatic re-submission, so it is replaced.

1. `detect_upload_status`: polls for the file upload to finish using the upstream Post button
   check and can re-select the file when TikTok shows a Select file prompt, even if the Post
   button is absent. The adapter propagates cancellation and limits this phase to 60 % of
   `SOCIAL_UPLOAD_TIMEOUT_SEC` (900 s by default). Running out of time is `failed`.
2. `click_publish`: waits up to 60 s for the Post button to be visible and enabled (otherwise
   `failed`). It then opens TikTok Studio's content list in a second tab of the same browser,
   waits for the first post row, records the video ids listed there and closes the tab. Loading
   the tab and waiting for the first row share one 30 s deadline. This step is read-only and never
   fatal. If no row appears within that time, the list counts as unknown rather than as "the
   account has no posts", because TikTok Studio can show the table before its rows load. Then it
   journals `submitting`, clicks Post once, and polls once per second for up to 180 s
   for the browser to reach `https://www.tiktok.com/tiktokstudio/content`. If TikTok shows its
   "Continue to post?" dialog, "Post now" is clicked at most once. The redirect is the
   confirmation. No redirect within 180 s is `unconfirmed`.
3. `get_last_video_id`: reads the newest row of the TikTok Studio content table, polling for up to
   30 s because the new post is often listed a little after the redirect. It takes the row's video
   URL only if all of these hold:
   - the row's video id was not in the list read before the Post click;
   - no earlier submission in the journal recorded that TikTok post id, either as its `post_id`
     or in a `post_url` (including a URL a human recorded with `submissions resolve`);
   - the row text contains the first 30 characters of the title (case-insensitive, whitespace
     collapsed).

   Otherwise `post_url` stays `null` and the message is
   "published, URL not found; check TikTok Studio". This also happens when the list of existing
   posts could not be read before the click or showed no rows: without it, an older post with the
   same title could be reported as the new one, and a wrong URL is worse than none. The cost is
   that the very first post of an account never gets a URL.

Errors raised by upstream after the redirect still give `published`.

## Journal

One JSON file per attempt at `SOCIAL_UPLOAD_HOME/submissions/<submission_id>.json`. The id format
is `YYYYMMDDTHHMMSSZ-<platform>-<8 hex>` (UTC). Files are written atomically (temp file in the same
directory, fsync, rename).

The record is created before the browser starts, rewritten right before the submit click and
rewritten when the call ends. Fields:

| Field | Meaning |
| --- | --- |
| `schema` | Record format version (1). |
| `submission_id`, `platform`, `account` | Identity of the attempt. |
| `status` | `null` while running, then a status from the table above. |
| `phase` | `started`, `submitting`, or the final status. |
| `submitted`, `retry_safe`, `post_url`, `post_id`, `verification`, `message`, `warnings`, `caption_preview` | Same as the publish result. |
| `video_path`, `video_sha256` | The resolved file and the SHA-256 of its content. |
| `fingerprint` | SHA-256 of platform, account and `video_sha256`. Key of the duplicate guard. |
| `started_at`, `finished_at` | UTC timestamps. |
| `journal_file`, `artifacts_dir` | Paths of this record and its artifact directory. |
| `history` | List of `{at, phase, note}` entries, one per change. |
| `resolution` | Added by `submissions resolve`: `{outcome, at, note, post_url}`. |

Read it with the `list_submissions` and `get_submission` tools or with
`social-upload submissions list` and `social-upload submissions show <id>`.

## Duplicate guard

Before a new attempt starts, the server hashes the video file and looks for a blocking record with
the same fingerprint: same video content, same platform, same account. Captions are not part of
the fingerprint, so changing the title does not bypass it, and renaming or copying the file does
not either.

A blocking record makes the call `rejected` with `retry_safe: false` and a `blocking_submission`
summary. The same video can still go to a different platform or a different account.

## Publish lock

Only one publish runs at a time per data home. The lock is an exclusive non-blocking `flock` on
`SOCIAL_UPLOAD_HOME/publish.lock`, shared by every server process (for example a Codex session and
a Claude Code session at the same time). A second call while one runs gets `rejected` with
"another publish is in progress" and does not start anything. `submissions resolve` takes the
same lock.

Because the lock is held during every attempt, a record found in phase `started` or `submitting`
while holding the lock belongs to a process that died (crash, kill, client restart). The server
rewrites it to `unconfirmed` and it blocks like any other unconfirmed record. This also applies
to stale `started` records, even though nothing was clicked yet, because the server cannot prove
it.

## Timeouts and cancellation

- `SOCIAL_UPLOAD_TIMEOUT_SEC` (default 1500) bounds the whole adapter run. When it expires, the
  upload is stopped and the result is `failed` if the submit click had not happened and
  `unconfirmed` if it had.
- Internal limits: TikTok upload phase 60 % of the timeout, TikTok Post button 60 s, TikTok
  existing-post list 30 s in total (tab load and first row), TikTok redirect 180 s, TikTok new
  content row 30 s, YouTube Publish
  button 15 s, YouTube post-publish dialog 30 s, YouTube dialog link 5 s.
- If the MCP client cancels the call or its tool timeout expires, the server receives a
  cancellation and writes the terminal record the same way (`failed` before the click,
  `unconfirmed` after it). The client may not show this result, which is why the client timeout
  must be longer than `SOCIAL_UPLOAD_TIMEOUT_SEC` (see [mcp-clients.md](mcp-clients.md)).
- If the server process is killed, the record stays in `started` or `submitting` and becomes
  `unconfirmed` on the next publish of the same video, as described above.

## Recovery: human only

When a result is `unconfirmed` (or a call was rejected because of an unconfirmed record):

1. The agent stops and reports the `submission_id` and the `message` to the user. It does not call
   any publish tool for that video and platform account again.
2. A person checks the platform:
   - YouTube: YouTube Studio content list, <https://studio.youtube.com>
   - Instagram: the profile's Reels tab
   - TikTok: TikTok Studio content list, <https://www.tiktok.com/tiktokstudio/content>
3. The person records what they found, in their own terminal:

   ```sh
   # The post exists (optionally with its URL):
   uv run social-upload submissions resolve <submission_id> --outcome published --post-url https://...

   # The post does not exist:
   uv run social-upload submissions resolve <submission_id> --outcome not_published --note "not on profile"
   ```

   The command shows the record, asks the person to type `yes`, takes the publish lock and writes
   `resolved_published` or `resolved_not_published`. It refuses to run when stdin is not a
   terminal. That check is a guard against accidental use from a pipe or a plain agent tool call,
   not a security boundary: a pseudo-terminal (for example `script -q /dev/null ...` on macOS)
   passes it. Agents must not run this command at all, whether or not the check would stop them.
4. Only after `not_published` may the same video be submitted to that account again, and only when
   the user asks for it.

`resolve` works on records with status `unconfirmed`, `published`, `resolved_published` or
`resolved_not_published`. `failed` records never block and do not need resolving.

When a human supplies a `vm.tiktok.com` or `vt.tiktok.com` short link, `resolve` reads its redirect
without using a saved session. It stores the full TikTok video URL so later submissions can match its
video id. If the short link cannot be expanded, supply the full video URL or omit `--post-url`. For
an older record with a short link, run `resolve` again with the full video URL to update the journal.

## Rules for agents

- Call a publish tool once per platform per video, only after the user confirmed the details.
- `published`: report `post_url`.
- `unconfirmed`: stop, report `submission_id`, ask the user to check the platform. Never call again.
- `failed`: fix the cause named in `message`. Call again only if `retry_safe` is `true` and the
  user agrees.
- `rejected`: follow `message`. If `retry_safe` is `false`, do not call again on your own.
- Never run `social-upload login` or `social-upload submissions resolve`; both are for humans.
- Never write a loop or script that calls a publish tool repeatedly.
