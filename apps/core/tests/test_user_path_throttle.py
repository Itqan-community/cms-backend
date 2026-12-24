"""The log-only ``NinjaUserPathRateThrottle``: reports bursts of the same request
from our web app, never blocks."""

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.http import HttpRequest
from django.test import override_settings

from apps.core.ninja_utils import throttle as throttle_module
from apps.core.ninja_utils.throttle import NinjaUserPathRateThrottle
from apps.core.tests.base import BaseTestCase


def _make_request(**headers: str) -> HttpRequest:
    request = HttpRequest()
    request.user = AnonymousUser()
    request.META["REMOTE_ADDR"] = "10.0.0.1"
    request.META.update(headers)
    request.path = "/cms-api/assets/"
    return request


def _burst(request: HttpRequest) -> list[bool]:
    throttle = NinjaUserPathRateThrottle()
    throttle.num_requests = 1
    throttle.duration = 60
    return [throttle.allow_request(request) for _ in range(2)]


@override_settings(CSRF_TRUSTED_ORIGINS=["https://cms.itqan.dev", "https://staging.cms.itqan.dev"])
class NinjaUserPathRateThrottleTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_allow_request_where_browser_page_repeats_request_should_log_error_and_allow(self):
        # Arrange
        request = _make_request(HTTP_ORIGIN="https://cms.itqan.dev")

        # Act
        with self.assertLogs(throttle_module.logger, level="ERROR") as logs:
            allowed = _burst(request)

        # Assert
        self.assertEqual([True, True], allowed)
        self.assertIn("UserPathRateThrottle error for", logs.output[0])

    def test_allow_request_where_page_sends_only_referer_should_log_error(self):
        # Arrange
        request = _make_request(HTTP_REFERER="https://staging.cms.itqan.dev/gallery")

        # Act
        with self.assertLogs(throttle_module.logger, level="ERROR") as logs:
            _burst(request)

        # Assert
        self.assertEqual(1, len(logs.output))

    def test_allow_request_where_server_side_client_repeats_request_should_allow_without_logging(self):
        # Arrange — a server (here another site's Cloudflare Worker) sends no Origin or Referer
        request = _make_request(HTTP_CF_WORKER="example.pages.dev", HTTP_USER_AGENT="Next.js Middleware")

        # Act
        with self.assertNoLogs(throttle_module.logger, level="ERROR"):
            allowed = _burst(request)

        # Assert
        self.assertEqual([True, True], allowed)

    def test_allow_request_where_another_sites_page_repeats_request_should_allow_without_logging(self):
        # Arrange (another site's pages call the API from their visitors' browsers)
        request = _make_request(HTTP_ORIGIN="https://quran.tech", HTTP_REFERER="https://quran.tech/")

        # Act
        with self.assertNoLogs(throttle_module.logger, level="ERROR"):
            allowed = _burst(request)

        # Assert
        self.assertEqual([True, True], allowed)

    def test_allow_request_where_page_asks_one_path_with_different_queries_should_allow_without_logging(self):
        # Arrange (a dashboard asking for several breakdowns of one endpoint at once)
        by_country = _make_request(HTTP_ORIGIN="https://cms.itqan.dev", QUERY_STRING="dimension=country")
        by_app = _make_request(HTTP_ORIGIN="https://cms.itqan.dev", QUERY_STRING="dimension=app")
        throttle = NinjaUserPathRateThrottle()
        throttle.num_requests = 1
        throttle.duration = 60

        # Act
        with self.assertNoLogs(throttle_module.logger, level="ERROR"):
            allowed = [throttle.allow_request(by_country), throttle.allow_request(by_app)]

        # Assert
        self.assertEqual([True, True], allowed)

    def test_allow_request_where_page_repeats_request_with_query_should_log_without_raw_query(self):
        # Arrange - a portal search can carry a developer's email address
        request = _make_request(HTTP_ORIGIN="https://cms.itqan.dev", QUERY_STRING="search=dev%40example.com")

        # Act
        with self.assertLogs(throttle_module.logger, level="ERROR") as logs:
            _burst(request)

        # Assert
        self.assertIn("/cms-api/assets/", logs.output[0])
        self.assertNotIn("example.com", logs.output[0])
