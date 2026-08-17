import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pixiv_filter as app


class StorageAndReportTests(unittest.TestCase):
    def test_rate_limit_uses_retry_after_then_succeeds(self):
        class FakeResponse:
            def __init__(self, status, headers=None):
                self.status_code = status
                self.headers = headers or {}

            def raise_for_status(self):
                return None

            def json(self):
                return {"error": False, "body": {"ok": True}}

        client = app.PixivClient("session", lambda _message: None)
        responses = iter([FakeResponse(429, {"Retry-After": "7"}), FakeResponse(200)])
        client.session.get = lambda *_args, **_kwargs: next(responses)
        waits = []
        client.wait = waits.append
        result = client.get_json("https://example.invalid")
        self.assertEqual([7.0], waits)
        self.assertEqual({"ok": True}, result["body"])

    def test_search_page_range_includes_both_ends(self):
        settings = app.Settings(search_start_page=2, search_end_page=4)
        self.assertEqual([2, 3, 4], list(settings.pages()))
        settings = app.Settings(search_start_page=1, search_end_page=1)
        self.assertEqual([1], list(settings.pages()))

    def test_old_search_pages_setting_migrates_to_end_page(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps({"search_pages": 3}), encoding="utf-8")
            with patch.object(app, "CONFIG_PATH", path):
                settings = app.Settings.load()
        self.assertEqual(1, settings.search_start_page)
        self.assertEqual(3, settings.search_end_page)

    def test_pixiv_search_url_encodes_keyword(self):
        self.assertEqual(
            "https://www.pixiv.net/tags/blue%20archive/artworks",
            app.pixiv_search_url("blue archive"),
        )
        self.assertEqual(
            "https://www.pixiv.net/tags/%E5%A4%A7%E9%B3%B3%28%E3%82%A2%E3%82%BA%E3%83%BC%E3%83%AB%E3%83%AC%E3%83%BC%E3%83%B3%29/artworks",
            app.pixiv_search_url("大鳳(アズールレーン)"),
        )

    def test_settings_returns_only_checked_keywords_in_saved_order(self):
        settings = app.Settings(keyword="cat\ndog\nbird", enabled_keywords=["bird", "cat"])
        self.assertEqual(["cat", "bird"], settings.keywords())

    def test_settings_flattens_only_enabled_group_keywords(self):
        settings = app.Settings(keyword_groups=[
            {"name": "Animals", "keywords": [
                {"word": "cat", "enabled": True}, {"word": "dog", "enabled": False}
            ]},
            {"name": "More", "keywords": [
                {"word": "bird", "enabled": True}, {"word": "cat", "enabled": True}
            ]},
        ])
        self.assertEqual(["cat", "bird"], settings.keywords())

    def test_bookmark_threshold_is_strictly_greater(self):
        self.assertFalse(app.exceeds_bookmark_threshold(500, 500))
        self.assertTrue(app.exceeds_bookmark_threshold(501, 500))

    def test_save_seen_keeps_latest_1000(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "seen_id.json"
            with patch.object(app, "STATE_PATH", path):
                app.save_seen(dict.fromkeys(str(number) for number in range(1005)))
                saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(1000, len(saved))
            self.assertEqual("5", saved[0])
            self.assertEqual("1004", saved[-1])

    def test_report_groups_by_keyword_and_sorts_newest_first(self):
        results = {
            "1": {"id": "1", "title": "Older", "author": "A", "bookmark_count": 501,
                  "create_date": "2026-01-01T00:00:00+00:00", "found_at": "now", "keywords": ["cat"]},
            "2": {"id": "2", "title": "Newest", "author": "B", "bookmark_count": 900,
                  "create_date": "2026-02-01T00:00:00+00:00", "found_at": "now", "keywords": ["cat"]},
            "3": {"id": "3", "title": "Dog", "author": "C", "bookmark_count": 700,
                  "create_date": "2026-03-01T00:00:00+00:00", "found_at": "now", "keywords": ["dog"]},
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.html"
            with patch.object(app, "REPORT_PATH", path):
                app.render_report(results, ["cat", "dog"])
                report = path.read_text(encoding="utf-8")
        self.assertLess(report.index("cat <span>"), report.index("dog <span>"))
        self.assertLess(report.index("Newest"), report.index("Older"))

    def test_html_escapes_titles(self):
        results = {"1": {"id": "1", "title": "<script>x</script>", "author": "A&B",
                         "bookmark_count": 501, "create_date": "", "found_at": "now", "keywords": ["tag"]}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.html"
            with patch.object(app, "REPORT_PATH", path):
                app.render_report(results, ["tag"])
                report = path.read_text(encoding="utf-8")
        self.assertNotIn("<script>x</script>", report)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", report)

    def test_report_renders_local_thumbnail(self):
        results = {"88": {"id": "88", "title": "Picture", "author": "Artist",
                          "bookmark_count": 800, "create_date": "", "found_at": "now",
                          "keywords": ["tag"], "thumbnail_file": "88.jpg"}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.html"
            with patch.object(app, "REPORT_PATH", path):
                app.render_report(results, ["tag"])
                report = path.read_text(encoding="utf-8")
        self.assertIn('src="report_assets/88.jpg"', report)
        self.assertIn('loading="lazy"', report)

    def test_report_hides_found_time_and_styles_visited_links(self):
        results = {"9": {"id": "9", "title": "Work", "author": "Artist", "bookmark_count": 700,
                         "create_date": "2026-01-01", "found_at": "SECRET_TIME", "keywords": ["tag"]}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.html"
            with patch.object(app, "REPORT_PATH", path):
                app.render_report(results, ["tag"])
                report = path.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_TIME", report)
        self.assertIn("a:visited", report)


if __name__ == "__main__":
    unittest.main()
