"""FastMCP stdio server exposing the publish, session and journal tools.

Only fastmcp is imported at module import time. Upstream uploaders and
patchright/playwright are imported on the first publish or session check, so
the server starts quickly. Stdout carries JSON-RPC only: upstream output is
redirected to stderr and Python logging goes to stderr.
"""

import logging
import sys
from typing import Literal

from fastmcp import FastMCP

INSTRUCTIONS = """\
Publishes local video files to YouTube Shorts, Instagram Reels and TikTok through a real
browser using sessions saved on this machine.

Rules for agents:
- Publishing is immediate and public. Only call a publish tool when the user asked to post
  that exact video with that caption on that platform.
- One call is one submission attempt. Calls take minutes (upload plus processing); let them
  finish.
- Result status: 'published' (confirmed; report post_url to the user, it may be null for
  TikTok when the URL could not be read), 'unconfirmed' (a submit click happened but no
  confirmation was seen), 'failed' (nothing was submitted; retry_safe is true, you may call
  again after fixing the cause), 'rejected' (nothing started; read message).
- NEVER retry an 'unconfirmed' result and never retry when retry_safe is false. Tell the user
  to check the platform; a human resolves it with `social-upload submissions resolve`.
  For TikTok, a human can pass the full video URL or a supported TikTok short link as
  `--post-url` with `--outcome published`.
- The same video file cannot be submitted twice to the same platform account while an earlier
  submission is unconfirmed or published; the server rejects it.
- Sessions are created only by a human running `social-upload login <platform> --account
  <name>` in a terminal. If a session is missing or expired, tell the user that command.
- video_path must be an absolute path to a local file.
"""

PUBLISH_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}
READ_ONLY_LOCAL = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
READ_ONLY_REMOTE = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

TOOL_NAMES = (
    "publish_youtube_short",
    "publish_instagram_reel",
    "publish_tiktok_video",
    "check_session",
    "list_accounts",
    "list_submissions",
    "get_submission",
    "doctor",
)

mcp = FastMCP("social-upload", instructions=INSTRUCTIONS)


def _settings():
    from .config import load_settings

    return load_settings()


async def _publish(platform: str, video_path: str, title: str, description: str,
                   hashtags: list[str] | None, account: str) -> dict:
    from . import publisher

    return await publisher.publish(
        _settings(), platform, account, video_path, title,
        description=description, hashtags=hashtags,
    )


@mcp.tool(annotations=PUBLISH_ANNOTATIONS)
async def publish_youtube_short(
    video_path: str,
    title: str,
    description: str = "",
    hashtags: list[str] | None = None,
    account: str = "default",
) -> dict:
    """Publish a local vertical video as a public YouTube Short right now.

    One call is one submission attempt. Never retry a result whose status is
    'unconfirmed' or whose retry_safe is false. '#Shorts' is added automatically.

    Args:
        video_path: Absolute path to a local video file (.mp4, .mov, .webm and similar).
        title: Video title, at most 100 characters, no '<' or '>'.
        description: Optional description text.
        hashtags: Optional hashtags without spaces, with or without a leading '#'.
        account: Local account name of the saved YouTube session (default 'default').
    """
    return await _publish("youtube", video_path, title, description, hashtags, account)


@mcp.tool(annotations=PUBLISH_ANNOTATIONS)
async def publish_instagram_reel(
    video_path: str,
    title: str,
    description: str = "",
    hashtags: list[str] | None = None,
    account: str = "default",
) -> dict:
    """Publish a local video as a public Instagram Reel right now.

    One call is one submission attempt. Never retry a result whose status is
    'unconfirmed' or whose retry_safe is false. The caption is title, description
    and hashtags (at most 2200 characters and 30 hashtags).

    Args:
        video_path: Absolute path to a local .mp4 or .mov file.
        title: First line of the caption.
        description: Optional caption text after the title.
        hashtags: Optional hashtags without spaces, with or without a leading '#'.
        account: Local account name of the saved Instagram session (default 'default').
    """
    return await _publish("instagram", video_path, title, description, hashtags, account)


@mcp.tool(annotations=PUBLISH_ANNOTATIONS)
async def publish_tiktok_video(
    video_path: str,
    title: str,
    description: str = "",
    hashtags: list[str] | None = None,
    account: str = "default",
) -> dict:
    """Publish a local video publicly on TikTok right now.

    One call is one submission attempt. Never retry a result whose status is
    'unconfirmed' or whose retry_safe is false. post_url can be null on a
    'published' result when TikTok Studio did not show the new post yet.

    Args:
        video_path: Absolute path to a local .mp4, .mov or .webm file.
        title: Caption text typed first.
        description: Optional caption text after the title.
        hashtags: Optional hashtags without spaces, with or without a leading '#'.
        account: Local account name of the saved TikTok session (default 'default').
    """
    return await _publish("tiktok", video_path, title, description, hashtags, account)


@mcp.tool(annotations=READ_ONLY_REMOTE)
async def check_session(
    platform: Literal["youtube", "instagram", "tiktok"],
    account: str = "default",
) -> dict:
    """Check whether a saved login session still works (opens a headless browser).

    Args:
        platform: One of youtube, instagram, tiktok.
        account: Local account name of the saved session (default 'default').
    """
    from .sessions import check_session as _check

    return await _check(_settings(), platform, account)


@mcp.tool(annotations=READ_ONLY_LOCAL)
async def list_accounts() -> list[dict]:
    """List saved login sessions (platform, account, file path, modification time). No browser."""
    from .sessions import list_accounts as _list

    return _list(_settings())


@mcp.tool(annotations=READ_ONLY_LOCAL)
async def list_submissions(limit: int = 20) -> list[dict]:
    """List recent publish attempts from the local journal, newest first.

    Args:
        limit: Maximum number of submissions to return (default 20).
    """
    from .journal import Journal, summary_view

    return [summary_view(r) for r in Journal(_settings()).list_records(limit=max(1, min(int(limit), 500)))]


@mcp.tool(annotations=READ_ONLY_LOCAL)
async def get_submission(submission_id: str) -> dict:
    """Return the full journal record of one publish attempt, including verification evidence.

    Args:
        submission_id: Id returned by a publish tool, for example 20250101T120000Z-youtube-1a2b3c4d.
    """
    from .journal import Journal

    return Journal(_settings()).get_record(submission_id)


@mcp.tool(annotations=READ_ONLY_LOCAL)
async def doctor() -> dict:
    """Diagnose the local setup: Apple Silicon, Python, upstream checkout, packages, Chrome, sessions."""
    from .doctor import run_doctor

    return run_doctor(_settings())


def main() -> None:
    """Run the MCP server over stdio."""
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    sys.stdout.flush()
    mcp.run()


if __name__ == "__main__":
    main()
