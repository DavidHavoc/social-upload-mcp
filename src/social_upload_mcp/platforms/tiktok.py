"""TikTok adapter around upstream ``uploader/tk_uploader/main_chrome.py``.

Upstream ``TiktokVideo.upload`` is reused as-is for login, file selection and
caption entry. Three methods are overridden in a subclass:

* ``detect_upload_status``: polls for upload completion with a timeout that
  propagates cancellation. Upstream's file-selection recovery runs only
  before Post.
* ``click_publish``: replaces the upstream loop that re-clicks Post every few
  seconds until TikTok redirects (an automatic re-submission). Post is
  clicked exactly once; TikTok's "Continue to post?" dialog is answered with
  "Post now" at most once.
* ``get_last_video_id``: never raises, and accepts the newest content row
  only when it shows this caption and its video id is new: it was not in the
  content list read in a second tab just before the Post click, and no
  earlier submission in the journal recorded it (as ``post_id`` or in a
  ``post_url``). If that list showed no rows, the URL is not reported.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from urllib.parse import urljoin

from .. import upstream
from ..config import Settings
from ..journal import Journal, SubmissionTracker
from ..models import AdapterOutcome, NotSubmittedError, SubmissionUnconfirmedError
from ..validation import PreparedPost

MODULE = "uploader.tk_uploader.main_chrome"
TIKTOK_BASE_URL = "https://www.tiktok.com"
CONTENT_URL_PREFIX = "https://www.tiktok.com/tiktokstudio/content"
POST_BUTTON_SELECTOR = "div.button-group button"
UPLOAD_STATUS_SELECTOR = "div.button-group > button >> text=Post"
UPLOAD_RETRY_SELECTOR = 'button[aria-label="Select file"]'
POST_NOW_SELECTOR = 'button:has-text("Post now")'
TABLE_SELECTOR = 'div[data-tt="components_PostTable_Container"]'
ROW_SELECTOR = TABLE_SELECTOR + ' div[data-tt="components_PostInfoCell_Container"]'
ROW_LINK_SELECTOR = ROW_SELECTOR + " a"

POST_BUTTON_WAIT_SEC = 60.0
CONFIRM_WINDOW_SEC = 180.0
POLL_INTERVAL_SEC = 1.0
TABLE_WAIT_MS = 30_000
SNAPSHOT_WAIT_SEC = 30.0  # one deadline for loading the pre-Post content tab and seeing a row
SNAPSHOT_MAX_ROWS = 30
NEW_ROW_WAIT_SEC = 30.0
UPLOAD_PHASE_SHARE = 0.6
UPLOAD_POLL_INTERVAL_SEC = 2.0
TITLE_MATCH_CHARS = 30

_VIDEO_ID_RE = re.compile(r"video/(\d+)")


def _norm(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def _video_id(href: str | None) -> str | None:
    match = _VIDEO_ID_RE.search(href or "")
    return match.group(1) if match else None


def journal_tiktok_post_ids(settings: Settings) -> set[str]:
    """TikTok post ids already recorded by earlier submissions.

    Includes ids found by this adapter (``post_id``) and ids in post URLs that a
    human recorded with ``submissions resolve`` (``post_url`` only).
    """
    ids: set[str] = set()
    for record in Journal(settings).list_records(limit=None):
        if record.get("platform") != "tiktok":
            continue
        if record.get("post_id"):
            ids.add(str(record["post_id"]))
        resolution = record.get("resolution")
        urls = [record.get("post_url")]
        if isinstance(resolution, dict):
            urls.append(resolution.get("post_url"))
        for url in urls:
            video_id = _video_id(url) if isinstance(url, str) else None
            if video_id:
                ids.add(video_id)
    return ids


def make_tiktok_class(base: type) -> type:
    """Subclass upstream TiktokVideo (or a test fake) with single-click publishing."""

    class McpTiktokVideo(base):  # type: ignore[misc, valid-type]
        mcp_settings: Settings | None = None
        mcp_tracker: SubmissionTracker | None = None
        mcp_title: str = ""
        mcp_post_url: str | None = None
        mcp_post_id: str | None = None
        mcp_redirect_seen: bool = False
        mcp_post_clicks: int = 0
        mcp_post_now_clicks: int = 0
        # Video ids listed in TikTok Studio before the Post click; None if they could not be read.
        mcp_existing_ids: set[str] | None = None
        mcp_journal_ids: frozenset[str] = frozenset()

        def _evidence(self, text: str) -> None:
            if self.mcp_tracker is not None:
                self.mcp_tracker.add_evidence(text)

        async def detect_upload_status(self, page):
            limit = self.mcp_settings.upload_timeout_sec * UPLOAD_PHASE_SHARE
            post = self.locator_base.locator(UPLOAD_STATUS_SELECTOR)
            select_file = self.locator_base.locator(UPLOAD_RETRY_SELECTOR)
            try:
                # Upstream catches CancelledError, so a timeout around its loop can be swallowed.
                async with asyncio.timeout(limit):
                    while True:
                        try:
                            # The upload error UI can replace Post with Select file entirely.
                            if await post.count() and await post.get_attribute("disabled") is None:
                                break
                            if await select_file.count():
                                await self.handle_upload_error(page)
                        except Exception:
                            pass
                        await asyncio.sleep(UPLOAD_POLL_INTERVAL_SEC)
            except TimeoutError as exc:
                raise NotSubmittedError(
                    f"TikTok video upload did not finish within {limit:.0f} s; Post was not clicked"
                ) from exc
            self._evidence("TikTok reported the video upload finished (Post button enabled)")

        async def _wait_post_button(self, button) -> None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + POST_BUTTON_WAIT_SEC
            try:
                await button.wait_for(state="visible", timeout=int(POST_BUTTON_WAIT_SEC * 1000))
            except Exception as exc:
                raise NotSubmittedError(f"TikTok Post button did not appear ({type(exc).__name__})") from exc
            while True:
                try:
                    if await button.is_enabled():
                        return
                except Exception:
                    pass
                if loop.time() >= deadline:
                    raise NotSubmittedError(
                        f"TikTok Post button stayed disabled for {POST_BUTTON_WAIT_SEC:.0f} s; Post was not clicked"
                    )
                await asyncio.sleep(POLL_INTERVAL_SEC)

        async def _click_post_now_once(self, page) -> None:
            if self.mcp_post_now_clicks:
                return
            for scope in (self.locator_base, page):
                if scope is None:
                    continue
                try:
                    candidate = scope.locator(POST_NOW_SELECTOR)
                    if not await candidate.count():
                        continue
                    target = candidate.first
                    if not await target.is_visible():
                        continue
                except Exception:
                    continue
                self.mcp_post_now_clicks += 1
                self._evidence("TikTok 'Continue to post?' dialog appeared; clicked 'Post now' once")
                try:
                    await target.click()
                except Exception as exc:
                    self._evidence(f"'Post now' click raised {type(exc).__name__}: {exc}")
                return

        async def _snapshot_existing_posts(self, page) -> None:
            """Read the content list in a second tab before Post (read-only, never fatal).

            Loading the tab and waiting for its first row share one deadline of
            ``SNAPSHOT_WAIT_SEC``. TikTok Studio can show the table before its rows
            arrive, so a list without rows is treated as unknown (``None``), never
            as "the account has no posts".
            """
            snapshot = None
            loop = asyncio.get_running_loop()
            deadline = loop.time() + SNAPSHOT_WAIT_SEC

            def remaining_ms() -> int:
                return max(1, int((deadline - loop.time()) * 1000))

            step = "load the TikTok Studio content page"
            try:
                snapshot = await page.context.new_page()
                await snapshot.goto(CONTENT_URL_PREFIX, wait_until="domcontentloaded", timeout=remaining_ms())
                step = "see a post row"
                links = snapshot.locator(ROW_LINK_SELECTOR)
                await links.first.wait_for(state="attached", timeout=remaining_ms())
                step = "read the post rows"
                count = min(await links.count(), SNAPSHOT_MAX_ROWS)
                ids: set[str] = set()
                for index in range(count):
                    video_id = _video_id(await links.nth(index).get_attribute("href"))
                    if video_id:
                        ids.add(video_id)
                if ids:
                    self.mcp_existing_ids = ids
                    self._evidence(f"TikTok Studio listed {len(ids)} existing post(s) before the Post click")
                else:
                    self.mcp_existing_ids = None
                    self._evidence(
                        "TikTok Studio post rows before the Post click had no video ids; "
                        "the post URL will not be reported"
                    )
            except Exception as exc:
                self.mcp_existing_ids = None
                self._evidence(
                    f"could not read existing TikTok Studio posts before the Post click: did not {step} "
                    f"within {SNAPSHOT_WAIT_SEC:.0f} s ({type(exc).__name__}); the post URL will not be reported"
                )
            finally:
                if snapshot is not None:
                    try:
                        await snapshot.close()
                    except Exception:
                        pass
                try:
                    await page.bring_to_front()
                except Exception:
                    pass

        async def click_publish(self, page):
            button = self.locator_base.locator(POST_BUTTON_SELECTOR).nth(0)
            await self._wait_post_button(button)
            await self._snapshot_existing_posts(page)
            self.mcp_tracker.mark_submitting("clicking TikTok Post")
            self.mcp_post_clicks += 1
            await button.click()
            self._evidence("TikTok Post button clicked once")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + CONFIRM_WINDOW_SEC
            while True:
                if str(page.url).startswith(CONTENT_URL_PREFIX):
                    self.mcp_redirect_seen = True
                    self._evidence(f"redirected to TikTok Studio content page: {page.url}")
                    return
                if loop.time() >= deadline:
                    break
                await self._click_post_now_once(page)
                await asyncio.sleep(POLL_INTERVAL_SEC)
            raise SubmissionUnconfirmedError(
                f"TikTok did not redirect to TikTok Studio content within {CONFIRM_WINDOW_SEC:.0f} s after "
                "the single Post click"
            )

        async def _read_first_row(self, page) -> tuple[str | None, str]:
            links = page.locator(ROW_LINK_SELECTOR)
            if not await links.count():
                return None, ""
            href = await links.nth(0).get_attribute("href")
            row_text = await page.locator(ROW_SELECTOR).nth(0).inner_text()
            return href, row_text

        async def get_last_video_id(self, page):
            if self.mcp_existing_ids is None:
                self._evidence("post URL not looked up: no list of existing posts from before the Post click")
                return None
            try:
                await page.wait_for_selector(TABLE_SELECTOR, timeout=TABLE_WAIT_MS)
            except Exception as exc:
                self._evidence(f"TikTok Studio content table not read ({type(exc).__name__})")
                return None
            expected = _norm(self.mcp_title)[:TITLE_MATCH_CHARS]
            known = set(self.mcp_existing_ids) | set(self.mcp_journal_ids)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + NEW_ROW_WAIT_SEC
            reason = "TikTok Studio content table has no rows"
            # The redirect can land before the new post is listed: poll until a new row shows up.
            while True:
                try:
                    href, row_text = await self._read_first_row(page)
                except Exception as exc:
                    self._evidence(f"TikTok Studio content table not read ({type(exc).__name__})")
                    return None
                video_id = _video_id(href)
                if href is None:
                    reason = "TikTok Studio content table has no rows"
                elif not video_id:
                    reason = f"newest row link has no video id: {href!r}"
                elif video_id in known:
                    reason = f"newest row {video_id} already existed before this submission"
                elif not expected or expected not in _norm(row_text):
                    reason = "newest row did not match caption"
                else:
                    self.mcp_post_id = video_id
                    self.mcp_post_url = urljoin(TIKTOK_BASE_URL, href)
                    self._evidence(f"newest TikTok Studio row is new and matches the caption: {self.mcp_post_url}")
                    return video_id
                if loop.time() >= deadline:
                    self._evidence(reason)
                    return None
                await asyncio.sleep(POLL_INTERVAL_SEC)

    return McpTiktokVideo


async def run(
    settings: Settings,
    prepared: PreparedPost,
    video_path: Path,
    session_file: Path,
    tracker: SubmissionTracker,
    headless: bool,
) -> AdapterOutcome:
    main = upstream.import_upstream(MODULE, settings)
    cls = make_tiktok_class(main.TiktokVideo)
    app = cls(prepared.upstream_title, str(video_path), list(prepared.upstream_tags), 0, str(session_file))
    app.headless = headless
    app.local_executable_path = settings.chrome_path or None
    app.mcp_settings = settings
    app.mcp_tracker = tracker
    app.mcp_title = prepared.title
    app.mcp_journal_ids = frozenset(journal_tiktok_post_ids(settings))

    account = session_file.stem
    try:
        await app.main()
    except (NotSubmittedError, SubmissionUnconfirmedError):
        raise
    except Exception as exc:
        if app.mcp_redirect_seen:
            tracker.add_evidence(f"upstream raised after the publish redirect: {type(exc).__name__}: {exc}")
        elif tracker.submitting:
            raise
        else:
            raise NotSubmittedError(
                f"TikTok upload failed before the Post click ({type(exc).__name__}: {exc}). "
                f"If the session expired, a human must run `social-upload login tiktok --account {account}`."
            ) from exc

    if not app.mcp_redirect_seen:
        if tracker.submitting:
            raise SubmissionUnconfirmedError("TikTok Post was clicked but no redirect was observed")
        raise NotSubmittedError("The upstream uploader returned without clicking Post")

    method = "TikTok Studio redirect to /tiktokstudio/content after a single Post click"
    if app.mcp_post_url:
        return AdapterOutcome(
            confirmed=True,
            post_url=app.mcp_post_url,
            post_id=app.mcp_post_id,
            method=method + "; URL from the newest content row, new since the Post click and matching the caption",
            message=f"Published on TikTok: {app.mcp_post_url}",
        )
    return AdapterOutcome(
        confirmed=True,
        method=method,
        message="published, URL not found; check TikTok Studio",
    )
