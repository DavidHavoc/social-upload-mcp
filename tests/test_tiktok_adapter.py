import asyncio
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from social_upload_mcp import publisher
from social_upload_mcp.journal import Journal
from social_upload_mcp.platforms import tiktok
from fakes import TK_OLD_ROW, FakeUpstream, PublishEnv

TITLE = "Morning run along the river with the dog"
ROW_HREF = "/@me/video/7312345678901234567"


class TikTokAdapterTestCase(unittest.TestCase):
    def setUp(self):
        self._env = PublishEnv()
        self.env = self._env.__enter__()
        self._fake = FakeUpstream()
        self.fake = self._fake.__enter__()
        self.scenario = self.fake.tiktok
        self.video = self.env.video()
        self._patches = [
            mock.patch.object(tiktok, "CONFIRM_WINDOW_SEC", 0.3),
            mock.patch.object(tiktok, "POLL_INTERVAL_SEC", 0.01),
            mock.patch.object(tiktok, "POST_BUTTON_WAIT_SEC", 0.2),
            mock.patch.object(tiktok, "NEW_ROW_WAIT_SEC", 0.05),
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self):
        for patch in self._patches:
            patch.stop()
        self._fake.__exit__(None, None, None)
        self._env.__exit__(None, None, None)

    def publish(self, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            result = asyncio.run(publisher.publish(
                self.env.settings, "tiktok", "default", self.video, TITLE,
                description="Best part of the day", hashtags=["run", "dog"], **kwargs,
            ))
        self.assertEqual(out.getvalue(), "")
        json.dumps(result)
        return result

    @property
    def page(self):
        pages = self.fake.tiktok_module.PAGES
        self.assertEqual(len(pages), 1)
        return pages[0]

    def matching_row(self):
        self.scenario.rows = [(ROW_HREF, f"{TITLE}\nBest part of the day #run #dog\nPublic"), TK_OLD_ROW]


class TikTokPostTests(TikTokAdapterTestCase):
    def test_redirect_and_matching_row_published_with_url(self):
        self.matching_row()
        result = self.publish()
        self.assertEqual(result["status"], "published", result["message"])
        self.assertEqual(result["post_url"], "https://www.tiktok.com/@me/video/7312345678901234567")
        self.assertEqual(result["post_id"], "7312345678901234567")
        self.assertEqual(self.page.post_clicks, 1)
        self.assertEqual(self.fake.tiktok_module.LOGGED_VIDEO_IDS, ["7312345678901234567"])

    def test_existing_posts_read_in_second_tab_before_post_click(self):
        self.matching_row()
        result = self.publish()
        context = self.page.context
        self.assertEqual(len(context.pages), 1)
        self.assertEqual(context.post_clicks_at_snapshot, [0])
        self.assertTrue(context.pages[0].closed)
        self.assertGreaterEqual(self.page.brought_to_front, 1)
        self.assertIn("TikTok Studio listed 1 existing post(s) before the Post click",
                      result["verification"]["evidence"])
        record = json.loads(self.env.journal_files()[0].read_text())
        self.assertIn("submitting", [h["phase"] for h in record["history"]])

    def test_older_row_with_same_caption_not_reported(self):
        # The new post is not listed yet; the first row is an older post with the same title.
        old = ("/@me/video/7300000000000000099", f"{TITLE}\nlast week's run\nPublic")
        self.scenario.rows_before = [old]
        self.scenario.rows = [old]
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["post_url"])
        self.assertIsNone(result["post_id"])
        self.assertIn("newest row 7300000000000000099 already existed before this submission",
                      result["verification"]["evidence"])

    def test_post_id_already_in_journal_not_reported(self):
        journal = Journal(self.env.settings)
        earlier = journal.create(
            platform="tiktok", account="default", video_path=self.env.root / "other.mp4",
            video_sha256="0" * 64, fingerprint="f" * 64, caption_preview=TITLE, warnings=[],
        )
        journal.finish(earlier, "published", "earlier post", post_id="7312345678901234567")
        self.scenario.rows = [(ROW_HREF, TITLE)]
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["post_url"])
        self.assertIn("newest row 7312345678901234567 already existed before this submission",
                      result["verification"]["evidence"])

    def test_post_url_resolved_by_human_not_reported(self):
        # A human resolved an earlier unconfirmed record with a URL; the record has no post_id.
        journal = Journal(self.env.settings)
        earlier = journal.create(
            platform="tiktok", account="default", video_path=self.env.root / "other.mp4",
            video_sha256="0" * 64, fingerprint="f" * 64, caption_preview=TITLE, warnings=[],
        )
        journal.finish(earlier, "unconfirmed", "no redirect", retry_safe=False)
        resolved = journal.resolve(earlier["submission_id"], "published",
                                   post_url="https://www.tiktok.com" + ROW_HREF)
        self.assertNotIn("post_id", {k for k, v in resolved.items() if v})
        self.assertIn("7312345678901234567", tiktok.journal_tiktok_post_ids(self.env.settings))
        self.scenario.rows = [(ROW_HREF, TITLE)]
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["post_url"])
        self.assertIn("newest row 7312345678901234567 already existed before this submission",
                      result["verification"]["evidence"])

    def test_snapshot_rows_rendering_late_are_waited_for(self):
        # The table mounts before its rows; counting right away would see no existing posts.
        old = ("/@me/video/7300000000000000099", f"{TITLE}\nlast week's run\nPublic")
        self.scenario.rows_before = [old]
        self.scenario.rows = [old]
        self.scenario.snapshot_rows_late = True
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["post_url"])
        self.assertIn("TikTok Studio listed 1 existing post(s) before the Post click",
                      result["verification"]["evidence"])
        self.assertIn("newest row 7300000000000000099 already existed before this submission",
                      result["verification"]["evidence"])

    def test_snapshot_without_rows_treated_as_unknown(self):
        # No rows before the click is not proof of "no posts": the URL is not reported.
        self.matching_row()
        self.scenario.rows_before = []
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["post_url"])
        self.assertEqual(result["message"], "published, URL not found; check TikTok Studio")
        self.assertEqual(self.page.post_clicks, 1)
        evidence = result["verification"]["evidence"]
        self.assertTrue(any("did not see a post row" in e for e in evidence), evidence)
        self.assertIn("post URL not looked up: no list of existing posts from before the Post click", evidence)

    def test_snapshot_load_and_row_wait_share_one_deadline(self):
        self.matching_row()
        self.scenario.snapshot_load_delay = 0.15
        with mock.patch.object(tiktok, "SNAPSHOT_WAIT_SEC", 0.2):
            result = self.publish()
        self.assertEqual(result["status"], "published")
        snapshot = self.page.context.pages[0]
        self.assertEqual(len(snapshot.goto_timeouts), 1)
        self.assertLessEqual(snapshot.goto_timeouts[0], 200)
        self.assertEqual(len(snapshot.wait_timeouts), 1)
        self.assertLess(snapshot.wait_timeouts[0], 100)

    def test_snapshot_unavailable_published_without_url(self):
        self.matching_row()
        self.scenario.snapshot_fails = True
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["post_url"])
        self.assertEqual(self.page.post_clicks, 1)
        self.assertEqual(result["message"], "published, URL not found; check TikTok Studio")
        self.assertTrue(any("could not read existing TikTok Studio posts" in e
                            for e in result["verification"]["evidence"]))

    def test_no_redirect_unconfirmed_after_single_click(self):
        self.scenario.redirect_after_post_clicks = None
        result = self.publish()
        self.assertEqual(result["status"], "unconfirmed")
        self.assertFalse(result["retry_safe"])
        self.assertTrue(result["submitted"])
        self.assertEqual(self.page.post_clicks, 1)

    def test_upstream_would_reclick_but_override_does_not(self):
        # Upstream's loop would click 3 times before this redirect; the override clicks once.
        self.scenario.redirect_after_post_clicks = 3
        result = self.publish()
        self.assertEqual(result["status"], "unconfirmed")
        self.assertEqual(self.page.post_clicks, 1)

    def test_post_now_modal_clicked_once(self):
        self.matching_row()
        self.scenario.post_now_modal = True
        result = self.publish()
        self.assertEqual(result["status"], "published", result["message"])
        self.assertEqual(self.page.post_clicks, 1)
        self.assertEqual(self.page.post_now_clicks, 1)
        self.assertTrue(any("Post now" in e for e in result["verification"]["evidence"]))

    def test_post_now_modal_without_redirect_clicked_at_most_once(self):
        self.scenario.post_now_modal = True
        self.scenario.redirect_after_post_now = False
        self.scenario.redirect_after_post_clicks = None
        result = self.publish()
        self.assertEqual(result["status"], "unconfirmed")
        self.assertEqual(self.page.post_clicks, 1)
        self.assertEqual(self.page.post_now_clicks, 1)

    def test_non_matching_row_published_without_url(self):
        self.scenario.rows = [(ROW_HREF, "Some older video caption")]
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["post_url"])
        self.assertIsNone(result["post_id"])
        self.assertEqual(result["message"], "published, URL not found; check TikTok Studio")
        self.assertIn("newest row did not match caption", result["verification"]["evidence"])

    def test_missing_table_published_without_url(self):
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["post_url"])

    def test_failure_before_post_failed(self):
        self.scenario.fail_before_post = TimeoutError('waiting for navigation to "https://www.tiktok.com/tiktokstudio/upload"')
        result = self.publish()
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["retry_safe"])
        self.assertIn("social-upload login tiktok --account default", result["message"])
        self.assertEqual(self.page.post_clicks, 0)

    def test_disabled_post_button_failed(self):
        self.scenario.post_button_enabled = False
        result = self.publish()
        self.assertEqual(result["status"], "failed")
        self.assertIn("disabled", result["message"])
        self.assertEqual(self.page.post_clicks, 0)

    def test_upload_stuck_failed(self):
        self.env.with_timeout(0.5)
        self.scenario.upload_hang = True
        result = self.publish()
        self.assertEqual(result["status"], "failed")
        self.assertIn("did not finish", result["message"])
        self.assertEqual(self.page.post_clicks, 0)

    def test_recovers_when_upload_error_replaces_post_button(self):
        self.env.with_timeout(0.5)
        self.scenario.upload_error = True
        self.matching_row()
        with mock.patch.object(tiktok, "UPLOAD_POLL_INTERVAL_SEC", 0.01):
            result = self.publish()
        self.assertEqual(result["status"], "published", result["message"])
        self.assertEqual(self.page.post_clicks, 1)

    def test_error_after_redirect_still_published(self):
        self.matching_row()
        self.scenario.raise_after_publish = RuntimeError("storage_state failed")
        result = self.publish()
        self.assertEqual(result["status"], "published")
        self.assertEqual(self.page.post_clicks, 1)

    def test_upstream_arguments(self):
        self.matching_row()
        self.publish(headless=True)
        app = self.fake.tiktok_module.INSTANCES[0]
        self.assertEqual(app.title, f"{TITLE}\n\nBest part of the day")
        self.assertEqual(app.tags, ["run", "dog"])
        self.assertEqual(app.publish_date, 0)
        self.assertTrue(app.account_file.endswith("sessions/tiktok/default.json"))
        self.assertTrue(app.headless)
        self.assertEqual(app.local_executable_path, "/fake/chrome")
        self.assertEqual(len(self.fake.tiktok_module.INSTANCES), 1)

    def test_timeout_after_post_click_single_click(self):
        self.scenario.redirect_after_post_clicks = None
        self.env.with_timeout(0.15)
        with mock.patch.object(tiktok, "CONFIRM_WINDOW_SEC", 30):
            result = self.publish()
        self.assertEqual(result["status"], "unconfirmed")
        self.assertIn("timed out", result["message"])
        self.assertEqual(self.page.post_clicks, 1)


class MakeClassTests(unittest.TestCase):
    def test_subclass_of_given_base(self):
        class Base:
            pass
        cls = tiktok.make_tiktok_class(Base)
        self.assertTrue(issubclass(cls, Base))
        self.assertIsNot(tiktok.make_tiktok_class(Base), cls)


if __name__ == "__main__":
    unittest.main()
