import json
import os
import shutil
import stat
import unittest
from pathlib import Path
from unittest import mock

from social_upload_mcp import journal as journal_mod
from social_upload_mcp.journal import (
    Journal,
    PublishBusyError,
    SubmissionTracker,
    atomic_write_json,
    file_sha256,
    fingerprint_for,
    publish_lock,
)
from fakes import PublishEnv


class JournalTestCase(unittest.TestCase):
    def setUp(self):
        self._env = PublishEnv()
        self.env = self._env.__enter__()
        self.settings = self.env.settings
        self.journal = Journal(self.settings)

    def tearDown(self):
        self._env.__exit__(None, None, None)

    def make_record(self, fingerprint="fp", platform="youtube", status=None, phase="started"):
        record = self.journal.create(
            platform=platform, account="default", video_path=Path("/v.mp4"), video_sha256="abc",
            fingerprint=fingerprint, caption_preview="caption", warnings=[],
        )
        if status is not None:
            self.journal.finish(record, status, "test")
        elif phase != "started":
            self.journal.set_phase(record, phase, "test")
        return record


class AtomicWriteTests(JournalTestCase):
    def test_write_and_no_temp_files(self):
        path = self.settings.home / "submissions" / "x.json"
        atomic_write_json(path, {"a": 1})
        self.assertEqual(json.loads(path.read_text()), {"a": 1})
        self.assertEqual([p.name for p in path.parent.iterdir()], ["x.json"])

    def test_failed_write_keeps_old_content(self):
        path = self.settings.home / "submissions" / "x.json"
        atomic_write_json(path, {"a": 1})
        with self.assertRaises(TypeError):
            atomic_write_json(path, {"a": object()})
        self.assertEqual(json.loads(path.read_text()), {"a": 1})
        self.assertEqual([p.name for p in path.parent.iterdir()], ["x.json"])

    def test_fsync_and_replace_used(self):
        path = self.settings.home / "submissions" / "y.json"
        with mock.patch.object(journal_mod.os, "fsync", wraps=os.fsync) as fsync, \
                mock.patch.object(journal_mod.os, "replace", wraps=os.replace) as replace:
            atomic_write_json(path, {"b": 2})
        self.assertGreaterEqual(fsync.call_count, 1)
        replace.assert_called_once()

    def test_record_file_layout(self):
        record = self.make_record()
        sid = record["submission_id"]
        self.assertRegex(sid, r"^\d{8}T\d{6}Z-youtube-[0-9a-f]{8}$")
        path = self.settings.home / "submissions" / f"{sid}.json"
        self.assertEqual(record["journal_file"], str(path))
        on_disk = json.loads(path.read_text())
        self.assertEqual(on_disk["phase"], "started")
        self.assertIsNone(on_disk["status"])
        self.assertEqual(on_disk["history"][0]["phase"], "started")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class FingerprintTests(JournalTestCase):
    def test_same_content_copies_and_renames(self):
        a = Path(self.env.video("a.mp4", b"same bytes" * 1000))
        b = self.env.root / "elsewhere" / "renamed.mov"
        b.parent.mkdir()
        shutil.copy(a, b)
        self.assertEqual(file_sha256(a), file_sha256(b))
        self.assertEqual(
            fingerprint_for("youtube", "default", file_sha256(a)),
            fingerprint_for("youtube", "default", file_sha256(b)),
        )

    def test_different_content_platform_account(self):
        a = Path(self.env.video("a.mp4", b"one"))
        b = Path(self.env.video("b.mp4", b"two"))
        self.assertNotEqual(file_sha256(a), file_sha256(b))
        digest = file_sha256(a)
        self.assertNotEqual(fingerprint_for("youtube", "default", digest), fingerprint_for("tiktok", "default", digest))
        self.assertNotEqual(fingerprint_for("youtube", "default", digest), fingerprint_for("youtube", "brand", digest))

    def test_streams_large_file(self):
        a = Path(self.env.video("big.mp4", b"x" * (journal_mod.HASH_CHUNK * 2 + 17)))
        import hashlib

        self.assertEqual(file_sha256(a), hashlib.sha256(a.read_bytes()).hexdigest())


class FindBlockingTests(JournalTestCase):
    def test_blocking_statuses(self):
        for status in ("unconfirmed", "published"):
            with self.subTest(status=status):
                record = self.make_record(fingerprint=f"fp-{status}", status=status)
                found = self.journal.find_blocking(f"fp-{status}")
                self.assertEqual(found["submission_id"], record["submission_id"])

    def test_stale_in_progress_records_block(self):
        started = self.make_record(fingerprint="fp-started")
        submitting = self.make_record(fingerprint="fp-submitting", phase="submitting")
        self.assertEqual(self.journal.find_blocking("fp-started")["submission_id"], started["submission_id"])
        self.assertEqual(self.journal.find_blocking("fp-submitting")["submission_id"], submitting["submission_id"])

    def test_non_blocking_statuses(self):
        for status in ("failed", "rejected"):
            with self.subTest(status=status):
                self.make_record(fingerprint=f"fp-{status}", status=status)
                self.assertIsNone(self.journal.find_blocking(f"fp-{status}"))

    def test_other_fingerprint_does_not_block(self):
        self.make_record(fingerprint="fp-a", status="published")
        self.assertIsNone(self.journal.find_blocking("fp-b"))

    def test_resolve_not_published_unblocks(self):
        record = self.make_record(fingerprint="fp", status="unconfirmed")
        updated = self.journal.resolve(record["submission_id"], "not_published", note="checked studio")
        self.assertEqual(updated["status"], "resolved_not_published")
        self.assertEqual(updated["history"][-1]["phase"], "resolved_not_published")
        self.assertIn("checked studio", updated["history"][-1]["note"])
        self.assertIsNone(self.journal.find_blocking("fp"))

    def test_resolve_published_keeps_blocking(self):
        record = self.make_record(fingerprint="fp", status="unconfirmed")
        updated = self.journal.resolve(record["submission_id"], "published",
                                       post_url="https://www.youtube.com/shorts/abcdefghijk")
        self.assertEqual(updated["status"], "resolved_published")
        self.assertEqual(updated["post_url"], "https://www.youtube.com/shorts/abcdefghijk")
        self.assertEqual(self.journal.find_blocking("fp")["submission_id"], record["submission_id"])

    def test_resolve_tiktok_short_link_records_full_video_url(self):
        record = self.make_record(platform="tiktok", status="unconfirmed")
        submission_id = record["submission_id"]
        with mock.patch("http.client.HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 302
            response.getheader.return_value = "https://www.tiktok.com/@me/video/7312345678901234567?_r=1"
            self.journal.resolve(submission_id, "published", post_url="https://vm.tiktok.com/ZExample/")
        saved = self.journal.get_record(submission_id)
        self.assertEqual(saved["status"], "resolved_published")
        self.assertEqual(saved["post_url"], "https://www.tiktok.com/@me/video/7312345678901234567")
        self.assertEqual(saved["resolution"]["post_url"], saved["post_url"])

    def test_resolve_tiktok_short_link_accepts_older_mobile_redirect(self):
        record = self.make_record(platform="tiktok", status="unconfirmed")
        with mock.patch("http.client.HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 302
            response.getheader.return_value = "https://m.tiktok.com/v/7312345678901234567.html"
            updated = self.journal.resolve(
                record["submission_id"], "published", post_url="https://vm.tiktok.com/ZExample/",
            )
        self.assertEqual(updated["post_url"], "https://www.tiktok.com/@/video/7312345678901234567")

    def test_resolve_tiktok_short_link_rejects_non_tiktok_destination(self):
        record = self.make_record(platform="tiktok", status="unconfirmed")
        submission_id = record["submission_id"]
        with mock.patch("http.client.HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 302
            response.getheader.return_value = "https://example.test/@me/video/7312345678901234567"
            with self.assertRaisesRegex(ValueError, "full TikTok video URL"):
                self.journal.resolve(submission_id, "published", post_url="https://vm.tiktok.com/ZExample/")
            connect.assert_called_once()
        self.assertEqual(self.journal.get_record(submission_id)["status"], "unconfirmed")

    def test_resolve_stale_record(self):
        record = self.make_record(fingerprint="fp", phase="submitting")
        updated = self.journal.resolve(record["submission_id"], "not_published")
        self.assertEqual(updated["status"], "resolved_not_published")
        phases = [h["phase"] for h in updated["history"]]
        self.assertEqual(phases, ["started", "submitting", "unconfirmed", "resolved_not_published"])

    def test_resolve_rejects_failed_and_bad_input(self):
        record = self.make_record(fingerprint="fp", status="failed")
        with self.assertRaises(ValueError):
            self.journal.resolve(record["submission_id"], "not_published")
        other = self.make_record(fingerprint="fp2", status="unconfirmed")
        with self.assertRaises(ValueError):
            self.journal.resolve(other["submission_id"], "maybe")
        with self.assertRaises(ValueError):
            self.journal.resolve(other["submission_id"], "published", post_url="javascript:alert(1)")
        with self.assertRaises(ValueError):
            self.journal.resolve(other["submission_id"], "not_published", post_url="https://x.test/")
        with self.assertRaises(ValueError):
            self.journal.resolve("../../etc/passwd", "not_published")

    def test_newest_blocking_record_returned(self):
        self.make_record(fingerprint="fp", status="failed")
        first = self.make_record(fingerprint="fp", status="unconfirmed")
        self.journal.resolve(first["submission_id"], "not_published")
        second = self.make_record(fingerprint="fp", status="published")
        self.assertEqual(self.journal.find_blocking("fp")["submission_id"], second["submission_id"])


class ReadTests(JournalTestCase):
    def test_list_records_newest_first_with_limit(self):
        ids = [self.make_record(fingerprint=str(i), status="failed")["submission_id"] for i in range(3)]
        listed = [r["submission_id"] for r in self.journal.list_records(limit=2)]
        self.assertEqual(listed, [ids[2], ids[1]])
        self.assertEqual(len(self.journal.list_records(limit=None)), 3)

    def test_get_record(self):
        record = self.make_record()
        self.assertEqual(self.journal.get_record(record["submission_id"])["fingerprint"], "fp")
        with self.assertRaises(ValueError):
            self.journal.get_record("20250101T000000Z-youtube-00000000")
        with self.assertRaises(ValueError):
            self.journal.get_record("../secrets")

    def test_ignores_temp_and_corrupt_files(self):
        self.make_record(status="failed")
        directory = self.settings.home / "submissions"
        (directory / ".tmp.json.tmp").write_text("{")
        (directory / "20250101T000000Z-youtube-0000000a.json").write_text("{broken")
        self.assertEqual(len(self.journal.list_records(limit=None)), 1)


class TrackerTests(JournalTestCase):
    def test_mark_submitting_writes_before_returning(self):
        record = self.make_record()
        tracker = SubmissionTracker(self.journal, record)
        self.assertFalse(tracker.submitting)
        tracker.mark_submitting("about to click")
        self.assertTrue(tracker.submitting)
        on_disk = self.journal.get_record(record["submission_id"])
        self.assertEqual(on_disk["phase"], "submitting")
        self.assertTrue(on_disk["submitted"])
        self.assertEqual(on_disk["history"][-1]["note"], "about to click")
        tracker.mark_submitting("again")
        self.assertEqual(self.journal.get_record(record["submission_id"])["phase"], "submitting")

    def test_artifacts_dir_created_on_demand(self):
        record = self.make_record()
        tracker = SubmissionTracker(self.journal, record)
        expected = self.settings.home / "artifacts" / record["submission_id"]
        self.assertFalse(expected.exists())
        self.assertEqual(tracker.artifacts_dir, expected)
        self.assertTrue(expected.is_dir())


class PublishLockTests(JournalTestCase):
    def test_second_attempt_is_busy(self):
        with publish_lock(self.settings):
            with self.assertRaises(PublishBusyError) as ctx:
                with publish_lock(self.settings):
                    self.fail("second lock acquired")
            self.assertIn("another publish is in progress", str(ctx.exception))
        with publish_lock(self.settings):  # released after the first block
            pass

    def test_lock_released_on_error(self):
        with self.assertRaises(RuntimeError):
            with publish_lock(self.settings):
                raise RuntimeError("boom")
        with publish_lock(self.settings):
            pass


if __name__ == "__main__":
    unittest.main()
