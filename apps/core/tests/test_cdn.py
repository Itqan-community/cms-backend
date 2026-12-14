from unittest.mock import MagicMock, patch

from django.test import override_settings
import httpx

from apps.core.cdn import purge_cdn_urls
from apps.core.tests.base import BaseTestCase


@override_settings(CLOUDFLARE_ZONE_ID="zone-1", CLOUDFLARE_CACHE_PURGE_TOKEN="token-1")
class PurgeCdnUrlsTests(BaseTestCase):
    @patch("apps.core.cdn.httpx.post")
    def test_purge_cdn_urls_where_configured_should_post_files_in_batches_of_30(self, post):
        # Arrange
        post.return_value = MagicMock(status_code=200, json=lambda: {"success": True})
        urls = [f"https://storage.example/media/{i}.json" for i in range(31)]

        # Act
        purge_cdn_urls(urls)

        # Assert
        self.assertEqual(post.call_count, 2)
        first = post.call_args_list[0]
        self.assertEqual(first.args[0], "https://api.cloudflare.com/client/v4/zones/zone-1/purge_cache")
        self.assertEqual(first.kwargs["headers"]["Authorization"], "Bearer token-1")
        self.assertEqual(first.kwargs["json"], {"files": urls[:30]})
        self.assertEqual(post.call_args_list[1].kwargs["json"], {"files": urls[30:]})

    @patch("apps.core.cdn.httpx.post")
    def test_purge_cdn_urls_where_request_fails_should_log_and_not_raise(self, post):
        # Arrange
        post.side_effect = httpx.ConnectError("down")

        # Act
        with self.assertLogs("apps.core.cdn", level="WARNING") as logs:
            purge_cdn_urls(["https://storage.example/media/a.json"])

        # Assert
        self.assertIn("CDN purge failed", logs.output[0])

    @patch("apps.core.cdn.httpx.post")
    def test_purge_cdn_urls_where_cloudflare_refuses_should_log_and_not_raise(self, post):
        # Arrange
        post.return_value = MagicMock(status_code=403, json=lambda: {"success": False, "errors": [{"code": 10000}]})

        # Act
        with self.assertLogs("apps.core.cdn", level="WARNING") as logs:
            purge_cdn_urls(["https://storage.example/media/a.json"])

        # Assert
        self.assertIn("CDN purge refused", logs.output[0])

    @override_settings(CLOUDFLARE_ZONE_ID="", CLOUDFLARE_CACHE_PURGE_TOKEN="")
    @patch("apps.core.cdn.httpx.post")
    def test_purge_cdn_urls_where_not_configured_should_skip_with_an_info_log(self, post):
        # Act
        with self.assertLogs("apps.core.cdn", level="INFO") as logs:
            purge_cdn_urls(["https://storage.example/media/a.json"])

        # Assert
        post.assert_not_called()
        self.assertIn("CDN purge skipped", logs.output[0])
        self.assertTrue(logs.output[0].startswith("INFO:"))

    @patch("apps.core.cdn.httpx.post")
    def test_purge_cdn_urls_where_no_urls_should_do_nothing(self, post):
        # Act
        purge_cdn_urls([])

        # Assert
        post.assert_not_called()
