"""File-based submission journal, duplicate guard and single-publish lock.

One JSON file per publish attempt lives in ``<home>/submissions/<id>.json``.
Files are written atomically (temp file in the same directory, fsync,
os.replace) so a crash never leaves a half-written record.

Pure standard library (fcntl is available on macOS).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings, ensure_home
from .models import (
    IN_PROGRESS_PHASES,
    NON_BLOCKING_STATUSES,
    PHASE_STARTED,
    PHASE_SUBMITTING,
    PUBLISHED,
    RESOLVED_NOT_PUBLISHED,
    RESOLVED_PUBLISHED,
    RESULT_FIELDS,
    UNCONFIRMED,
)

SCHEMA_VERSION = 1
HASH_CHUNK = 1024 * 1024
_SUBMISSION_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[a-z]+-[0-9a-f]{8}$")
RESOLVE_OUTCOMES = {"published": RESOLVED_PUBLISHED, "not_published": RESOLVED_NOT_PUBLISHED}
# Records a human may resolve: everything that blocks plus earlier resolutions.
RESOLVABLE_STATUSES = frozenset({UNCONFIRMED, PUBLISHED, RESOLVED_PUBLISHED, RESOLVED_NOT_PUBLISHED})


class PublishBusyError(RuntimeError):
    """Another publish holds the publish lock."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_submission_id(platform: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{platform}-{secrets.token_hex(4)}"


def validate_submission_id(submission_id: str) -> str:
    if not isinstance(submission_id, str) or not _SUBMISSION_ID_RE.fullmatch(submission_id):
        raise ValueError(
            f"Invalid submission id {submission_id!r}; expected something like "
            "20250101T120000Z-youtube-1a2b3c4d"
        )
    return submission_id


def file_sha256(path: Path) -> str:
    """Stream the whole file through sha256."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint_for(platform: str, account: str, video_sha256: str) -> str:
    """Duplicate-guard key: same video content to the same platform account.

    Captions are deliberately not part of it, so editing the caption does not
    bypass the guard; renamed or copied files are caught by content hash.
    """
    return hashlib.sha256(f"{platform}\n{account}\n{video_sha256}".encode("utf-8")).hexdigest()


def atomic_write_json(path: Path, data: object) -> None:
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def effective_status(record: dict) -> str | None:
    """Terminal or resolved status, else the in-progress phase."""
    return record.get("status") or record.get("phase")


def is_blocking(record: dict) -> bool:
    """Unknown or missing statuses block too: when in doubt, do not resubmit."""
    return effective_status(record) not in NON_BLOCKING_STATUSES


def result_view(record: dict) -> dict:
    """The publish-tool result fields of a journal record."""
    return {name: record.get(name) for name in RESULT_FIELDS}


def summary_view(record: dict) -> dict:
    return {
        "submission_id": record.get("submission_id"),
        "platform": record.get("platform"),
        "account": record.get("account"),
        "status": record.get("status"),
        "phase": record.get("phase"),
        "submitted": record.get("submitted"),
        "post_url": record.get("post_url"),
        "video_path": record.get("video_path"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "message": record.get("message"),
    }


class Journal:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.directory = settings.home / "submissions"

    def path_for(self, submission_id: str) -> Path:
        return self.directory / f"{validate_submission_id(submission_id)}.json"

    def artifacts_dir_for(self, submission_id: str) -> Path:
        return self.settings.home / "artifacts" / validate_submission_id(submission_id)

    # -- writing ---------------------------------------------------------

    def write(self, record: dict) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_json(self.path_for(record["submission_id"]), record)

    def create(
        self,
        *,
        platform: str,
        account: str,
        video_path: Path,
        video_sha256: str,
        fingerprint: str,
        caption_preview: str,
        warnings: list[str],
        note: str = "publish started",
    ) -> dict:
        ensure_home(self.settings)
        submission_id = new_submission_id(platform)
        while self.path_for(submission_id).exists():  # practically never
            submission_id = new_submission_id(platform)
        now = utc_now()
        record = {
            "schema": SCHEMA_VERSION,
            "submission_id": submission_id,
            "platform": platform,
            "account": account,
            "status": None,
            "phase": PHASE_STARTED,
            "submitted": False,
            "retry_safe": False,
            "post_url": None,
            "post_id": None,
            "verification": {"method": None, "evidence": []},
            "message": "Publish in progress",
            "warnings": list(warnings),
            "caption_preview": caption_preview,
            "video_path": str(video_path),
            "video_sha256": video_sha256,
            "fingerprint": fingerprint,
            "started_at": now,
            "finished_at": None,
            "journal_file": str(self.path_for(submission_id)),
            "artifacts_dir": str(self.artifacts_dir_for(submission_id)),
            "history": [{"at": now, "phase": PHASE_STARTED, "note": note}],
        }
        self.write(record)
        return record

    def set_phase(self, record: dict, phase: str, note: str) -> None:
        record["phase"] = phase
        record.setdefault("history", []).append({"at": utc_now(), "phase": phase, "note": note})
        self.write(record)

    def finish(self, record: dict, status: str, note: str, **fields: object) -> dict:
        now = utc_now()
        record.update(fields)
        record["status"] = status
        record["phase"] = status
        record["finished_at"] = now
        record.setdefault("history", []).append({"at": now, "phase": status, "note": note})
        self.write(record)
        return record

    def mark_stale(self, record: dict) -> dict:
        """An in-progress record found while holding the lock belongs to a dead process."""
        phase = record.get("phase")
        message = (
            f"The server process stopped while this submission was in phase '{phase}' "
            "(crash, kill or restart). A submission may have reached the platform. "
            "Check the platform, then run "
            f"`social-upload submissions resolve {record.get('submission_id')} --outcome published|not_published`."
        )
        return self.finish(
            record,
            UNCONFIRMED,
            f"stale '{phase}' record from a process that ended; treated as unconfirmed",
            retry_safe=False,
            message=message,
        )

    def resolve(
        self,
        submission_id: str,
        outcome: str,
        post_url: str | None = None,
        note: str | None = None,
    ) -> dict:
        """Human-only resolution of an unconfirmed (or published) record.

        Callers must hold :func:`publish_lock`, so an in-progress record is stale.
        """
        if outcome not in RESOLVE_OUTCOMES:
            raise ValueError(f"outcome must be one of: {', '.join(RESOLVE_OUTCOMES)}")
        record = self.get_record(submission_id)
        current = effective_status(record)
        if current not in RESOLVABLE_STATUSES and current not in IN_PROGRESS_PHASES:
            raise ValueError(
                f"Submission {submission_id} has status '{current}'; only unconfirmed or published "
                "submissions need resolving (failed and rejected ones never block a new publish)"
            )
        if post_url is not None and outcome != "published":
            raise ValueError("--post-url only makes sense with --outcome published")
        if post_url is not None and not re.match(r"^https://", post_url):
            raise ValueError("post_url must start with https://")
        if post_url is not None and record.get("platform") == "tiktok":
            from .platforms.tiktok_urls import expand_short_url

            post_url = expand_short_url(post_url)
        if current in IN_PROGRESS_PHASES:
            # Callers hold the publish lock, so an in-progress record is stale.
            record = self.mark_stale(record)
        status = RESOLVE_OUTCOMES[outcome]
        now = utc_now()
        record["status"] = status
        record["phase"] = status
        record["retry_safe"] = status == RESOLVED_NOT_PUBLISHED
        if post_url:
            record["post_url"] = post_url
        record["resolution"] = {"outcome": outcome, "at": now, "note": note, "post_url": post_url}
        history_note = f"resolved by a human as {outcome}" + (f": {note}" if note else "")
        record.setdefault("history", []).append({"at": now, "phase": status, "note": history_note})
        self.write(record)
        return record

    # -- reading ---------------------------------------------------------

    def get_record(self, submission_id: str) -> dict:
        path = self.path_for(submission_id)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ValueError(f"No submission with id {submission_id}") from None

    def _iter_records(self) -> Iterator[dict]:
        if not self.directory.is_dir():
            return
        for path in self.directory.glob("*.json"):
            if not _SUBMISSION_ID_RE.fullmatch(path.stem):
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(record, dict):
                yield record

    def list_records(self, limit: int | None = 20) -> list[dict]:
        """Newest first."""
        records = sorted(
            self._iter_records(),
            key=lambda r: (str(r.get("started_at") or ""), str(r.get("submission_id") or "")),
            reverse=True,
        )
        if limit is not None:
            records = records[: max(int(limit), 0)]
        return records

    def find_blocking(self, fingerprint: str) -> dict | None:
        """Newest record with this fingerprint that forbids a new submission."""
        for record in self.list_records(limit=None):
            if record.get("fingerprint") == fingerprint and is_blocking(record):
                return record
        return None


class SubmissionTracker:
    """Handed to adapters so they can journal the moment before an irreversible click."""

    def __init__(self, journal: Journal, record: dict) -> None:
        self._journal = journal
        self._record = record
        self._submitting = False
        self.evidence: list[str] = []

    @property
    def submission_id(self) -> str:
        return self._record["submission_id"]

    @property
    def submitting(self) -> bool:
        return self._submitting

    @property
    def artifacts_dir(self) -> Path:
        path = self._journal.artifacts_dir_for(self.submission_id)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path

    def mark_submitting(self, note: str) -> None:
        """Synchronously journal phase 'submitting'. Call BEFORE the submit click."""
        if self._submitting:
            self._record.setdefault("history", []).append(
                {"at": utc_now(), "phase": PHASE_SUBMITTING, "note": note}
            )
            self._journal.write(self._record)
            return
        self._submitting = True
        self._record["submitted"] = True
        self._journal.set_phase(self._record, PHASE_SUBMITTING, note)

    def add_evidence(self, text: str) -> None:
        self.evidence.append(str(text))


@contextlib.contextmanager
def publish_lock(settings: Settings) -> Iterator[None]:
    """Exclusive, non-blocking lock shared by every server process using this data home."""
    ensure_home(settings)
    path = settings.home / "publish.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as exc:
            raise PublishBusyError("another publish is in progress") from exc
        try:
            with contextlib.suppress(OSError):
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()}\n".encode())
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
