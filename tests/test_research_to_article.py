from __future__ import annotations

from datetime import datetime, timedelta, timezone
from datetime import time as datetime_time
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout
from io import StringIO
import subprocess
import sys

from scripts import research_to_article as research
from scripts import install_daily_research_task as daily_task


class FeedParsing(unittest.TestCase):
    def test_rss_parser_extracts_metadata_and_strips_markup(self):
        xml = b"""<?xml version="1.0"?>
        <rss version="2.0"><channel><item>
          <title>Solar &amp; storage outlook</title>
          <link>https://example.org/story</link>
          <guid>story-1</guid>
          <pubDate>Tue, 13 Oct 2026 06:00:00 +0000</pubDate>
          <description><![CDATA[<p>New <b>capacity</b> and grid data.</p>]]></description>
        </item></channel></rss>"""
        rows = research.parse_feed(xml, {"name": "Example", "source_type": "institutional"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Solar & storage outlook")
        self.assertEqual(rows[0]["summary"], "New capacity and grid data.")
        self.assertEqual(rows[0]["url"], "https://example.org/story")
        self.assertTrue(rows[0]["published_at"].startswith("2026-10-13T06:00:00"))

    def test_atom_parser_uses_alternate_link_and_updated_date(self):
        xml = b"""<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry><title>Wind forecasting</title><id>tag:example.org,2026:1</id>
            <updated>2026-10-12T10:00:00Z</updated>
            <link rel="self" href="https://example.org/feed"/>
            <link rel="alternate" href="https://example.org/wind"/>
            <summary>Forecasting and operations.</summary>
          </entry>
        </feed>"""
        rows = research.parse_feed(xml, {"name": "Example"})
        self.assertEqual(rows[0]["url"], "https://example.org/wind")
        self.assertEqual(rows[0]["published_at"], "2026-10-12T10:00:00+00:00")

    def test_non_http_story_links_are_dropped(self):
        xml = b"""<rss><channel><item><title>Bad link</title>
        <link>javascript:alert(1)</link></item></channel></rss>"""
        self.assertEqual(research.parse_feed(xml, {"name": "Example"}), [])


class ResearchPipeline(unittest.TestCase):
    def _record(self, url: str, published_at: str | None = None):
        return {
            "id": url,
            "title": "India solar asset performance analytics",
            "url": url,
            "published_at": published_at or datetime.now(timezone.utc).isoformat(),
            "summary": "Operations and performance data.",
            "source": "Test feed",
            "source_type": "industry publication",
            "collected_at": datetime.now(timezone.utc).isoformat(),
        }

    def test_rank_excludes_stories_outside_lookback(self):
        old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
        stories = research.rank_stories([self._record("https://example.org/old", old)], days=30)
        self.assertEqual(stories, [])

    def test_rank_scores_topic_relevance(self):
        story = self._record("https://example.org/story")
        ranked = research.rank_stories([story], topic="India solar", days=30)
        self.assertGreater(ranked[0]["relevance_score"], 0)
        self.assertEqual(ranked[0]["category"], "Asset operations and performance")

    def test_pipeline_persists_new_stories_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pipeline.json"
            record = self._record("https://example.org/story")
            first = research.merge_pipeline(path, [record])
            second = research.merge_pipeline(path, [record])
            saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(saved["articles"][0]["status"], "researched")
        self.assertEqual(saved["articles"][0]["fact_check_status"], "not checked")

    def test_draft_prompt_marks_feed_text_as_untrusted(self):
        prompt = research.build_draft_prompt(self._record("https://example.org/story"))
        self.assertIn("untrusted source data", prompt)
        self.assertIn("Do not publish or schedule", prompt)

    def test_image_decision_prompt_requires_strict_json_and_fact_safe_visuals(self):
        prompt = research.build_feed_post_prompt(
            self._record("https://example.org/story"),
            decide_image=True,
        )
        self.assertIn('"post_text"', prompt)
        self.assertIn('"image_prompt"', prompt)
        self.assertIn("Do not depict charts, labels, text, numbers, logos, or factual diagrams", prompt)
        self.assertIn("untrusted source data", prompt)

    def test_feed_post_response_parses_null_and_image_prompt(self):
        post_text, image_prompt = research.parse_feed_post_response(json.dumps({
            "post_text": "  A concise post.  ",
            "image_prompt": None,
        }))
        self.assertEqual(post_text, "A concise post.")
        self.assertIsNone(image_prompt)

        post_text, image_prompt = research.parse_feed_post_response(json.dumps({
            "post_text": "A post.",
            "image_prompt": "An editorial solar illustration.",
        }))
        self.assertEqual(post_text, "A post.")
        self.assertEqual(image_prompt, "An editorial solar illustration.")

    def test_feed_post_response_rejects_invalid_image_prompt(self):
        with self.assertRaisesRegex(ValueError, "valid JSON"):
            research.parse_feed_post_response("not JSON")
        with self.assertRaisesRegex(ValueError, "exactly"):
            research.parse_feed_post_response(json.dumps({
                "post_text": "A post.",
                "image_prompt": None,
                "unexpected": "extra data",
            }))
        with self.assertRaisesRegex(ValueError, "image_prompt"):
            research.parse_feed_post_response(json.dumps({
                "post_text": "A post.",
                "image_prompt": "",
            }))

    def test_generate_optional_image_requires_pixfaro_hosted_url(self):
        image = {
            "backend": "pixfaro",
            "url": "https://images.example.org/generated.png",
            "id": "img_123",
            "model": "nano-banana-2",
            "cost": 0.01,
        }
        with mock.patch("lib.illustrate", return_value=image) as illustrate:
            result = research.generate_optional_image("Solar panels at sunrise")
        self.assertEqual(result, image)
        illustrate.assert_called_once_with(
            "Solar panels at sunrise",
            kind="post",
            aspect_ratio="4:5",
            resolution="1K",
        )
        with mock.patch("lib.illustrate", return_value={"backend": "manual"}):
            with self.assertRaisesRegex(ValueError, "Pixfaro is not configured"):
                research.generate_optional_image("Solar panels at sunrise")
        with mock.patch("lib.illustrate", return_value={
            "backend": "pixfaro",
            "url": "http://images.example.org/generated.png",
        }):
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                research.generate_optional_image("Solar panels at sunrise")

    def test_llm_configuration_error_does_not_fall_back_silently(self):
        with mock.patch("lib._env.load_env"), mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "RESEARCH_LLM_API_KEY"):
                research.llm_draft("prompt")

    def test_direct_script_import_adds_repo_root_for_lib_imports(self):
        script_path = str(Path(research.__file__).resolve())
        code = """
import runpy
import sys
from pathlib import Path
script = Path(sys.argv[1])
repo_root = script.parent.parent.resolve()
sys.path[:] = [
    entry for entry in sys.path
    if Path(entry or ".").resolve() not in {repo_root, script.parent.resolve()}
]
namespace = runpy.run_path(str(script), run_name="research_script_import_test")
assert str(repo_root) in sys.path
namespace["llm_draft"]
"""
        result = subprocess.run(
            [sys.executable, "-c", code, script_path],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_llm_uses_local_freellmapi_defaults(self):
        response = mock.Mock()
        response.json.return_value = {
            "choices": [{"message": {"content": "Draft article"}}],
        }
        with mock.patch.dict(
            "os.environ",
            {"RESEARCH_LLM_API_KEY": "test-unified-key"},
            clear=True,
        ), mock.patch("lib._env.load_env"), \
                mock.patch.object(research.requests, "post", return_value=response) as post:
            result = research.llm_draft("Write this")
        self.assertEqual(result, "Draft article")
        self.assertEqual(
            post.call_args.args[0],
            "http://localhost:3001/v1/chat/completions",
        )
        self.assertEqual(post.call_args.kwargs["json"]["model"], "auto")
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bearer test-unified-key",
        )

    def test_llm_reports_provider_error_and_fallback_trail(self):
        response = mock.Mock()
        response.ok = False
        response.status_code = 502
        response.reason = "Bad Gateway"
        response.headers = {"X-Fallback-Trail": "provider-a/model-x: upstream timeout"}
        response.json.return_value = {
            "error": {
                "message": "Provider error (Model X): upstream timeout",
                "type": "provider_error",
            },
        }
        with mock.patch.dict(
            "os.environ",
            {"RESEARCH_LLM_API_KEY": "test-unified-key"},
            clear=True,
        ), mock.patch("lib._env.load_env"), \
                mock.patch.object(research.requests, "post", return_value=response):
            with self.assertRaisesRegex(
                    research.requests.HTTPError,
                "HTTP 502: Provider error \\(Model X\\): upstream timeout; fallback trail:",
            ):
                research.llm_draft("Write this")

    def test_remote_llm_endpoint_requires_https(self):
        with mock.patch.dict(
            "os.environ",
            {
                "RESEARCH_LLM_BASE_URL": "http://api.example.com/v1",
                "RESEARCH_LLM_API_KEY": "test-key",
            },
            clear=True,
        ), mock.patch("lib._env.load_env"):
            with self.assertRaisesRegex(ValueError, "must use HTTPS"):
                research.llm_draft("prompt")

    def test_daily_publora_draft_is_created_as_unscheduled_and_tracked(self):
        story = self._record("https://example.org/story")
        with tempfile.TemporaryDirectory() as directory:
            pipeline_path = Path(directory) / "pipeline.json"
            research.merge_pipeline(pipeline_path, [story])
            with mock.patch("lib.active_backend", return_value="publora"), \
                    mock.patch("lib.publish", return_value={"success": True, "postGroupId": "draft-123"}) as publish:
                post_id = research.save_publora_draft("A concise feed post", pipeline_path, story["url"])
            payload = json.loads(pipeline_path.read_text(encoding="utf-8"))

        self.assertEqual(post_id, "draft-123")
        self.assertEqual(publish.call_args.args[0], "post")
        self.assertEqual(publish.call_args.args[1], "A concise feed post")
        self.assertNotIn("scheduled_time", publish.call_args.kwargs)
        saved = payload["articles"][0]
        self.assertEqual(saved["status"], "publora_draft")
        self.assertEqual(saved["publora_draft_id"], "draft-123")
        self.assertEqual(saved["publishing_status"], "draft")

    def test_scheduled_post_time_is_converted_from_local_to_utc(self):
        now = datetime(2026, 10, 18, 10, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        local, scheduled_utc = research.next_schedule_time(datetime_time(11, 0), now=now)
        self.assertEqual(local.isoformat(), "2026-10-18T11:00:00+05:30")
        self.assertEqual(scheduled_utc, "2026-10-18T05:30:00+00:00")

    def test_scheduled_post_time_moves_to_next_day_if_time_has_passed(self):
        now = datetime(2026, 10, 18, 11, 1, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        local, scheduled_utc = research.next_schedule_time(datetime_time(11, 0), now=now)
        self.assertEqual(local.isoformat(), "2026-10-19T11:00:00+05:30")
        self.assertEqual(scheduled_utc, "2026-10-19T05:30:00+00:00")

    def test_daily_publora_post_schedules_at_requested_time_and_tracks_status(self):
        story = self._record("https://example.org/scheduled")
        scheduled_time = "2026-10-18T05:30:00+00:00"
        with tempfile.TemporaryDirectory() as directory:
            pipeline_path = Path(directory) / "pipeline.json"
            research.merge_pipeline(pipeline_path, [story])
            with mock.patch("lib.active_backend", return_value="publora"), \
                    mock.patch("lib.publish", return_value={"success": True, "postGroupId": "scheduled-789"}) as publish:
                post_id = research.save_publora_draft(
                    "A scheduled feed post",
                    pipeline_path,
                    story["url"],
                    scheduled_time=scheduled_time,
                )
            saved = json.loads(pipeline_path.read_text(encoding="utf-8"))["articles"][0]

        self.assertEqual(post_id, "scheduled-789")
        self.assertEqual(publish.call_args.kwargs["scheduled_time"], scheduled_time)
        self.assertEqual(saved["status"], "scheduled")
        self.assertEqual(saved["scheduled_time"], scheduled_time)
        self.assertEqual(saved["publishing_status"], "scheduled")

    def test_publora_post_attaches_and_tracks_generated_image(self):
        story = self._record("https://example.org/with-image")
        image = {
            "backend": "pixfaro",
            "id": "img_123",
            "url": "https://images.example.org/generated.png",
            "model": "nano-banana-2",
            "cost": 0.01,
        }
        with tempfile.TemporaryDirectory() as directory:
            pipeline_path = Path(directory) / "pipeline.json"
            research.merge_pipeline(pipeline_path, [story])
            with mock.patch("lib.active_backend", return_value="publora"), \
                    mock.patch("lib.publish", return_value={
                        "success": True,
                        "postGroupId": "image-draft-789",
                    }) as publish:
                post_id = research.save_publora_draft(
                    "A post with an illustration",
                    pipeline_path,
                    story["url"],
                    image=image,
                )
            saved = json.loads(pipeline_path.read_text(encoding="utf-8"))["articles"][0]

        self.assertEqual(post_id, "image-draft-789")
        self.assertEqual(
            publish.call_args.kwargs["media_urls"],
            ["https://images.example.org/generated.png"],
        )
        self.assertEqual(saved["image"]["id"], "img_123")
        self.assertEqual(saved["image"]["cost"], 0.01)

    def test_cli_schedules_feed_post_when_schedule_time_is_requested(self):
        story = self._record("https://example.org/scheduled-cli")
        with tempfile.TemporaryDirectory() as directory:
            output = StringIO()
            with mock.patch.object(research, "fetch_feed", return_value=[story]), \
                    mock.patch.object(research.time, "sleep"), \
                    mock.patch.object(research, "llm_draft", return_value="Scheduled feed copy."), \
                    mock.patch.object(research, "next_schedule_time", return_value=(
                        datetime(2026, 10, 18, 11, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))),
                        "2026-10-18T05:30:00+00:00",
                    )), \
                    mock.patch("lib.active_backend", return_value="publora"), \
                    mock.patch("lib.publish", return_value={"success": True, "postGroupId": "scheduled-cli-id"}) as publish, \
                    redirect_stdout(output):
                result = research.main([
                    "--output-dir", directory,
                    "--draft",
                    "--publora-draft",
                    "--schedule-at", "11:00",
                ])

        self.assertEqual(result, 0)
        self.assertEqual(publish.call_args.kwargs["scheduled_time"], "2026-10-18T05:30:00+00:00")
        self.assertIn("Scheduled in Publora for 2026-10-18T11:00:00+05:30", output.getvalue())
        self.assertNotIn("Nothing was published or scheduled.", output.getvalue())

    def test_cli_generates_and_saves_a_publora_feed_post_draft(self):
        story = self._record("https://example.org/story")
        with tempfile.TemporaryDirectory() as directory:
            output = StringIO()
            with mock.patch.object(research, "fetch_feed", return_value=[story]), \
                    mock.patch.object(research.time, "sleep"), \
                    mock.patch.object(research, "llm_draft", return_value="Draft feed copy."), \
                    mock.patch("lib.active_backend", return_value="publora"), \
                    mock.patch("lib.publish", return_value={"success": True, "postGroupId": "draft-456"}) as publish, \
                    redirect_stdout(output):
                result = research.main([
                    "--output-dir", directory,
                    "--draft",
                    "--publora-draft",
                ])
            draft_file = Path(directory) / "feed-post-draft.txt"
            draft_text = draft_file.read_text(encoding="utf-8").strip()
            pipeline = json.loads((Path(directory) / "pipeline.json").read_text(encoding="utf-8"))

        self.assertEqual(result, 0)
        self.assertEqual(draft_text, "Draft feed copy.")
        self.assertEqual(publish.call_args.args[0], "post")
        self.assertNotIn("scheduled_time", publish.call_args.kwargs)
        self.assertEqual(pipeline["articles"][0]["publora_draft_id"], "draft-456")
        self.assertIn("unscheduled Publora draft", output.getvalue())

    def test_cli_skips_image_generation_when_model_returns_null(self):
        story = self._record("https://example.org/no-image")
        model_response = json.dumps({
            "post_text": "A text-only feed post.",
            "image_prompt": None,
        })
        with tempfile.TemporaryDirectory() as directory:
            output = StringIO()
            with mock.patch.object(research, "fetch_feed", return_value=[story]), \
                    mock.patch.object(research.time, "sleep"), \
                    mock.patch.object(research, "llm_draft", return_value=model_response), \
                    mock.patch("lib.illustrate") as illustrate, \
                    mock.patch("lib.active_backend", return_value="publora"), \
                    mock.patch("lib.publish", return_value={
                        "success": True,
                        "postGroupId": "text-only-789",
                    }) as publish, \
                    redirect_stdout(output):
                result = research.main([
                    "--output-dir", directory,
                    "--draft",
                    "--publora-draft",
                    "--image-if-useful",
                ])
            draft_text = (Path(directory) / "feed-post-draft.txt").read_text(
                encoding="utf-8"
            ).strip()

        self.assertEqual(result, 0)
        illustrate.assert_not_called()
        self.assertNotIn("media_urls", publish.call_args.kwargs)
        self.assertIn("No image was needed", output.getvalue())
        self.assertEqual(draft_text, "A text-only feed post.")

    def test_image_option_requires_feed_post_draft_mode(self):
        with self.assertRaises(SystemExit) as raised:
            research.main(["--image-if-useful"])
        self.assertEqual(raised.exception.code, 2)

    def test_cli_generates_and_attaches_recommended_image(self):
        story = self._record("https://example.org/image-cli")
        model_response = json.dumps({
            "post_text": "A feed post with an image.",
            "image_prompt": "Editorial illustration of solar panels.",
        })
        image = {
            "backend": "pixfaro",
            "id": "img_cli",
            "url": "https://images.example.org/cli.png",
            "model": "nano-banana-2",
            "cost": 0.01,
        }
        with tempfile.TemporaryDirectory() as directory:
            output = StringIO()
            with mock.patch.object(research, "fetch_feed", return_value=[story]), \
                    mock.patch.object(research.time, "sleep"), \
                    mock.patch.object(research, "llm_draft", return_value=model_response), \
                    mock.patch("lib.illustrate", return_value=image) as illustrate, \
                    mock.patch("lib.active_backend", return_value="publora"), \
                    mock.patch("lib.publish", return_value={
                        "success": True,
                        "postGroupId": "image-cli-789",
                    }) as publish, \
                    redirect_stdout(output):
                result = research.main([
                    "--output-dir", directory,
                    "--draft",
                    "--publora-draft",
                    "--image-if-useful",
                ])

        self.assertEqual(result, 0)
        illustrate.assert_called_once()
        self.assertEqual(
            publish.call_args.kwargs["media_urls"],
            ["https://images.example.org/cli.png"],
        )
        self.assertIn("Generated and attached Pixfaro image", output.getvalue())

    def test_cli_does_not_create_post_if_recommended_image_is_unavailable(self):
        story = self._record("https://example.org/image-failure")
        model_response = json.dumps({
            "post_text": "Keep this draft locally.",
            "image_prompt": "Editorial illustration of solar panels.",
        })
        with tempfile.TemporaryDirectory() as directory:
            output = StringIO()
            with mock.patch.object(research, "fetch_feed", return_value=[story]), \
                    mock.patch.object(research.time, "sleep"), \
                    mock.patch.object(research, "llm_draft", return_value=model_response), \
                    mock.patch("lib.illustrate", return_value={"backend": "manual"}), \
                    mock.patch("lib.active_backend", return_value="publora"), \
                    mock.patch("lib.publish") as publish, \
                    redirect_stdout(output):
                with mock.patch("sys.stderr", new_callable=StringIO) as error_output:
                    result = research.main([
                        "--output-dir", directory,
                        "--draft",
                        "--publora-draft",
                        "--image-if-useful",
                    ])
            draft_text = (Path(directory) / "feed-post-draft.txt").read_text(
                encoding="utf-8"
            ).strip()

        self.assertEqual(result, 1)
        publish.assert_not_called()
        self.assertIn("Pixfaro is not configured", error_output.getvalue())
        self.assertEqual(draft_text, "Keep this draft locally.")

    def test_rejects_overlength_publora_feed_post_before_sending(self):
        with mock.patch("lib.publish") as publish, \
                self.assertRaisesRegex(ValueError, "at most 3000"):
            research.save_publora_draft("x" * 3001, Path("unused.json"), "https://example.org/story")
        publish.assert_not_called()

    def test_daily_task_action_uses_current_python_and_draft_mode(self):
        action = daily_task.build_task_action(
            r"C:\project\.venv\Scripts\python.exe",
            script=Path(r"C:\project\scripts\research_to_article.py"),
            days=7,
            schedule_at="11:00",
        )
        self.assertIn("--publora-draft", action)
        self.assertIn("--draft", action)
        self.assertIn("--image-if-useful", action)
        self.assertIn("--schedule-at 11:00", action)
        self.assertIn("--days 7", action)
        self.assertIn("research_to_article.py", action)

    def test_daily_task_time_requires_hhmm(self):
        self.assertEqual(daily_task.validate_time("11:00"), "11:00")
        with self.assertRaisesRegex(ValueError, "HH:MM"):
            daily_task.validate_time("11am")

    def test_load_feeds_requires_https(self):
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            research.load_feeds(None, ["Example=http://example.org/feed"])

    def test_cli_saves_brief_and_prompt_without_publishing(self):
        story = self._record("https://example.org/story")
        with tempfile.TemporaryDirectory() as directory:
            output = StringIO()
            with mock.patch.object(research, "fetch_feed", return_value=[story]), \
                    mock.patch.object(research.time, "sleep"), redirect_stdout(output):
                result = research.main(["--output-dir", directory])
            root = Path(directory)
            self.assertEqual(result, 0)
            self.assertTrue((root / "pipeline.json").is_file())
            self.assertTrue((root / "research-brief.md").is_file())
            self.assertTrue((root / "article-draft-prompt.md").is_file())
            self.assertIn("Nothing was published or scheduled.", output.getvalue())

    def test_draft_reuses_a_story_saved_by_an_earlier_run(self):
        story = self._record("https://example.org/story")
        with tempfile.TemporaryDirectory() as directory:
            first_output = StringIO()
            second_output = StringIO()
            with mock.patch.object(research, "fetch_feed", return_value=[story]), \
                    mock.patch.object(research.time, "sleep"), redirect_stdout(first_output):
                self.assertEqual(research.main(["--output-dir", directory]), 0)

            with mock.patch.object(research, "fetch_feed", return_value=[story]), \
                    mock.patch.object(research.time, "sleep"), \
                    mock.patch.object(research, "llm_draft", return_value="# Article"), \
                    redirect_stdout(second_output):
                self.assertEqual(research.main(["--output-dir", directory, "--draft"]), 0)

            self.assertIn("New stories saved: 0", second_output.getvalue())
            self.assertIn("Article draft:", second_output.getvalue())
            self.assertTrue((Path(directory) / "article-draft.md").is_file())


if __name__ == "__main__":
    unittest.main()
