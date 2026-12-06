# Architecture

This project is a thin local wrapper. The browser automation comes from
[dreammis/social-auto-upload](https://github.com/dreammis/social-auto-upload) (MIT license),
vendored as a git submodule. This repository adds an MCP server, a CLI, input validation, a
journal, a duplicate guard and per-platform verification.

## Components

All code is in `src/social_upload_mcp/`.

| Module | Role |
| --- | --- |
| `server.py` | FastMCP stdio server `social-upload`. Defines the eight tools and the agent `instructions`. Imports only `fastmcp` at startup; everything else loads on the first tool call. Entry point `social-upload-mcp`. |
| `cli.py` | `social-upload` command: `login`, `check`, `accounts`, `doctor`, `serve`, `submissions list/show/resolve`. |
| `publisher.py` | `publish()`: validation, session presence, publish lock, duplicate guard, journal, one adapter run under `asyncio.timeout`, and the mapping of outcomes and errors to `published`, `unconfirmed` or `failed`. |
| `journal.py` | File journal (`Journal`), `SubmissionTracker` (journals `submitting` before the click), `publish_lock`, content hashing and fingerprints, atomic JSON writes. |
| `models.py` | Status constants, the result field list, `AdapterOutcome`, `NotSubmittedError`, `SubmissionUnconfirmedError`. |
| `platforms/youtube.py`, `platforms/instagram.py`, `platforms/tiktok.py` | One adapter per platform. Each exposes `async run(settings, prepared, video_path, session_file, tracker, headless) -> AdapterOutcome`. |
| `upstream.py` | Makes the upstream checkout importable: synthetic `conf` module, stealth script symlink, `sys.path`, imports with stdout redirected to stderr. |
| `sessions.py` | Session paths, `list_accounts`, `check_session`, interactive `login` (upstream for YouTube and Instagram, own implementation for TikTok). |
| `validation.py` | Path and text validation, hashtag normalization, per-platform caption building (`prepare_post`), optional ffprobe warnings. |
| `config.py` | `Settings` from `SOCIAL_UPLOAD_*` environment variables, data home creation. |
| `doctor.py` | Environment report. Never opens a browser. |

Only `server.py` imports a third-party package at module import time. The rest is standard library
until upstream code is needed, so the unit tests run with a bare Python.

## Call flow of a publish tool

```
MCP client (Codex / Claude Code)
  -> server.publish_<platform>(video_path, title, description, hashtags, account)
    -> publisher.publish()
       1. validation.validate_video_path + prepare_post          -> rejected on error
       2. sessions.session_path exists?                          -> rejected + login_command
       3. journal.publish_lock (flock on publish.lock)           -> rejected if busy
       4. file_sha256 + fingerprint, journal.find_blocking       -> rejected + blocking_submission
       5. journal.create (phase 'started')
       6. with stdout_to_stderr, asyncio.timeout(SOCIAL_UPLOAD_TIMEOUT_SEC):
            platforms.<platform>.run(...)
              -> upstream.import_upstream(...)
              -> upstream uploader, with this project's overrides
              -> tracker.mark_submitting() right before the submit click
       7. journal.finish -> published | unconfirmed | failed
  <- result dict (journal.result_view)
```

Nothing in this flow calls an adapter twice.

## Upstream integration

### Submodule

`vendor/social-auto-upload` is a git submodule pinned to commit
`ea113097bd14956975129f0008ecccd221d02218`. It is read-only for this project: nothing in it is
edited. `SOCIAL_AUTO_UPLOAD_DIR` can point to another checkout.

`upstream.REQUIRED_UPSTREAM_FILES` lists the files that must exist:

- `uploader/youtube_uploader/main.py`
- `uploader/tk_uploader/main_chrome.py`
- `uploader/meta_uploader/insgraph_uploader/main.py`
- `utils/stealth.min.js`

### Injected `conf` module

Upstream modules import a top-level `conf` module that the upstream repository does not ship
(only `conf.example.py`). `upstream.prepare_upstream()` puts a synthetic module into
`sys.modules["conf"]`:

| Attribute | Value |
| --- | --- |
| `BASE_DIR` | the data home (`SOCIAL_UPLOAD_HOME`) |
| `LOCAL_CHROME_PATH` | `SOCIAL_UPLOAD_CHROME_PATH` or the default Chrome path |
| `LOCAL_CHROME_HEADLESS` | `True` (only read by upstream cookie checks and TikTok defaults; uploads set headless explicitly) |
| `YT_PROXY` | `SOCIAL_UPLOAD_YT_PROXY` |
| `DEBUG_MODE` | `False` |
| `BROWSER_LAUNCH_ARGS` | `[]` |
| `XHS_SERVER` | `http://127.0.0.1:11901` (unused, required by upstream imports) |

With `BASE_DIR` set to the data home, upstream side effects land there instead of in the
repository: `cookies/` directories created at import time and loguru log files in `logs/`.
Upstream's `set_init_script` loads `BASE_DIR/utils/stealth.min.js`, so the data home gets a symlink
`utils/stealth.min.js` pointing at the upstream file. `prepare_upstream` runs once per process
and refuses to switch to a different data home or checkout in the same process.

### Stdout protection

MCP stdio uses stdout for JSON-RPC. Upstream `utils/log.py` adds a loguru sink on `sys.stdout` at
import time, which would corrupt the protocol. Therefore:

- `upstream.import_upstream()` imports upstream modules inside `stdout_to_stderr()`, so loguru
  binds its console sink to stderr;
- after the import, any loguru handler still bound to the real stdout is moved to stderr;
- every adapter run and session check also runs inside `stdout_to_stderr()`. Tool calls overlap
  on one event loop and `sys.stdout` is process-global, so the redirect is reference-counted: the
  first active scope swaps `sys.stdout` for stderr and only the last one to exit restores it.
  Scopes can end in any order without stdout coming back while upstream code still runs;
- `server.main()` sends Python logging to stderr.

### Overrides of upstream behaviour

| Platform | Upstream code | What this project changes | Why |
| --- | --- | --- | --- |
| YouTube | `uploader/youtube_uploader/main.py`, `YouTubeVideo` | For the duration of one call, replaces the module globals `set_init_script` (adds a listener for the `createvideo` response) and `_click_if_present` (for `#done-button` only: journal `submitting`, refuse a second click, wait for the post-publish "Video published" dialog and read the link inside it). Both are restored in `finally`. A loguru sink collects the upstream success line. | Upstream only logs the video URL and treats a missing Publish button as a warning. The wrappers make the click journaled and single, require a post-publish signal for `published`, and give a verifiable video id. |
| TikTok | `uploader/tk_uploader/main_chrome.py`, `TiktokVideo` | Subclass `McpTiktokVideo` (built by `make_tiktok_class`) overrides `detect_upload_status` (bounded, with cancellation propagated), `click_publish` (reads the existing content list in a second tab, waiting for its first row; a list without rows counts as unknown, then one Post click, one optional "Post now", redirect wait) and `get_last_video_id` (never raises; the row must be new since the Post click, unknown to the journal by `post_id` or `post_url`, and match the caption). `headless` and `local_executable_path` are set on the instance. | Upstream `click_publish` loops and re-clicks Post until a redirect, which is an automatic re-submission. Upstream `detect_upload_status` loops indefinitely and catches cancellation, so wrapping it in a timeout is insufficient. Upstream `get_last_video_id` takes the first row, which can be an older post. |
| TikTok login | `get_tiktok_cookie` | Not used. `sessions._tiktok_login` opens Chrome and waits for the `sessionid` cookie. | Upstream relies on `page.pause()` (Playwright Inspector). |
| Instagram | `uploader/meta_uploader/insgraph_uploader/main.py`, `InstagramUploader` | Used as is, with `result_file` in the attempt's artifact directory and `contextlib.chdir(SOCIAL_UPLOAD_HOME)` around `upload()`. The instance's `result` dict is replaced by `JournalingResult`, which journals `submitting` when upstream sets the status `submission_unknown` right before the Share click. | Upstream already clicks Share once and verifies the post. The dict wrapper puts the journal write before the click. Upstream writes error evidence to `.local/instagram-errors` relative to the working directory, so the chdir keeps it in the data home. |

Upstream YouTube and Instagram use `patchright` with `channel="chrome"`. Upstream TikTok uses
`playwright`. Both packages are dependencies in `pyproject.toml`.

## Updating the upstream pin

1. Read the upstream changes between the current pin and the new commit, especially the functions
   listed in the overrides table, the constructor signatures of `YouTubeVideo`, `TiktokVideo` and
   `InstagramUploader`, the Instagram result-file statuses, and `utils/log.py`.
2. Move the pin:

   ```sh
   cd vendor/social-auto-upload
   git fetch origin
   git checkout <new-commit>
   cd ../..
   git add vendor/social-auto-upload
   ```

3. Update the commit hash in this document, [README.md](../README.md) and
   [setup-macos.md](setup-macos.md).
4. Run the test suite (`uv run python -m unittest discover -s tests -v`). The tests most affected
   by upstream changes are `tests/test_upstream_bridge.py`, `tests/test_youtube_adapter.py`,
   `tests/test_tiktok_adapter.py`, `tests/test_instagram_adapter.py` and
   `tests/test_stdio_smoke.py` (the last one needs the installed dependencies and the submodule).
   The adapter tests use fake upstream modules from `tests/fakes.py`; update the fakes if upstream
   behaviour changed.
5. Run `uv run social-upload doctor`, then a real publish of a throwaway video on each platform with
   a test account and check the result against the platform.

## Non-goals

- No official platform APIs. All publishing goes through the browser uploaders.
- No scheduler. Every publish is immediate.
- No database. The journal is plain JSON files.
- No dashboard or web UI.
- No background daemon. The server runs only while an MCP client keeps it open.
- No automatic retries of any kind.

## Credits

Browser upload code: [dreammis/social-auto-upload](https://github.com/dreammis/social-auto-upload),
MIT license, used unmodified as a submodule.
