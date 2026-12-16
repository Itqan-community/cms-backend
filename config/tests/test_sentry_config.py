"""Tests for Sentry tracing configuration."""

from django.test import SimpleTestCase
from tornado.web import HTTPError

from apps.mcp.constants import MCP_SENTRY_TAG
from config.helpers.sentry import before_send, before_send_transaction, traces_sampler


def wsgi_context(path: str) -> dict:
    return {
        "transaction_context": {"name": "generic WSGI request", "op": "http.server"},
        "wsgi_environ": {"PATH_INFO": path},
    }


def asgi_context(path: str) -> dict:
    return {
        "transaction_context": {"name": "generic ASGI request", "op": "http.server"},
        "asgi_scope": {"path": path},
    }


class TestTracesSampler(SimpleTestCase):
    """Reciter endpoints must be excluded from performance monitoring."""

    def test_traces_sampler_where_path_is_public_reciters_should_return_zero(self):
        # Arrange
        context = wsgi_context("/reciters/")

        # Act
        rate = traces_sampler(context)

        # Assert
        self.assertEqual(rate, 0.0)

    def test_traces_sampler_where_path_is_mounted_reciters_should_return_zero(self):
        # Arrange
        paths = [
            "/cms-api/reciters/",
            "/tenant/reciters/",
            "/portal/reciters/",
            "/portal/reciters/42/",
            "/reciters/mishary-alafasy/",
        ]

        for path in paths:
            with self.subTest(path=path):
                # Act
                rate = traces_sampler(wsgi_context(path))

                # Assert
                self.assertEqual(rate, 0.0)

    def test_traces_sampler_where_asgi_path_is_reciters_should_return_zero(self):
        # Arrange
        context = asgi_context("/tenant/reciters/")

        # Act
        rate = traces_sampler(context)

        # Assert
        self.assertEqual(rate, 0.0)

    def test_traces_sampler_where_transaction_name_is_reciters_path_should_return_zero(self):
        # Arrange: no wsgi/asgi keys, transaction already named after the URL
        context = {"transaction_context": {"name": "/reciters/", "op": "http.server"}}

        # Act
        rate = traces_sampler(context)

        # Assert
        self.assertEqual(rate, 0.0)

    def test_traces_sampler_where_path_is_other_endpoint_should_return_default_rate(self):
        # Arrange
        paths = ["/recitations/", "/portal/mushafs/", "/cms-api/auth/login/"]

        for path in paths:
            with self.subTest(path=path):
                # Act
                rate = traces_sampler(wsgi_context(path))

                # Assert
                self.assertEqual(rate, 1.0)

    def test_traces_sampler_where_path_merely_contains_reciters_word_should_return_default_rate(
        self,
    ):
        # Arrange: "reciters" must be a full path segment followed by a slash
        paths = ["/reciters", "/top-reciters/", "/portal/reciters-export/"]

        for path in paths:
            with self.subTest(path=path):
                # Act
                rate = traces_sampler(wsgi_context(path))

                # Assert
                self.assertEqual(rate, 1.0)

    def test_traces_sampler_where_transaction_is_celery_task_should_return_default_rate(self):
        # Arrange: Celery sampling contexts carry no request path
        context = {"transaction_context": {"name": "apps.content.tasks.sync", "op": "queue.task"}}

        # Act
        rate = traces_sampler(context)

        # Assert
        self.assertEqual(rate, 1.0)


def raised(exc: BaseException) -> tuple:
    try:
        raise exc
    except BaseException as caught:
        return (type(caught), caught, caught.__traceback__)


class TestBeforeSend(SimpleTestCase):
    """Flower's web server reports every rejected request; those are not our errors."""

    def test_before_send_where_flower_rejects_login_should_drop_event(self):
        # Arrange
        hint = {"exc_info": raised(HTTPError(401))}

        # Act
        result = before_send({"level": "error"}, hint)

        # Assert
        self.assertIsNone(result)

    def test_before_send_where_flower_page_is_not_found_should_drop_event(self):
        # Arrange
        hint = {"exc_info": raised(HTTPError(404))}

        # Act
        result = before_send({"level": "error"}, hint)

        # Assert
        self.assertIsNone(result)

    def test_before_send_where_flower_fails_with_server_error_should_keep_event(self):
        # Arrange
        event = {"level": "error"}
        hint = {"exc_info": raised(HTTPError(500))}

        # Act
        result = before_send(event, hint)

        # Assert
        self.assertIs(result, event)

    def test_before_send_where_exception_is_ours_should_keep_event(self):
        # Arrange
        event = {"level": "error"}
        hint = {"exc_info": raised(ValueError("boom"))}

        # Act
        result = before_send(event, hint)

        # Assert
        self.assertIs(result, event)

    def test_before_send_where_event_has_no_exception_should_keep_event(self):
        # Arrange
        event = {"level": "error", "message": "logged"}

        # Act
        result = before_send(event, {})

        # Assert
        self.assertIs(result, event)


def request_event(url: str, **extra: object) -> dict:
    return {"level": "error", "request": {"url": url, "method": "POST", "data": {"arguments": "secret"}}, **extra}


class TestBeforeSendMcpRequestBody(SimpleTestCase):
    """MCP tool arguments (replies, rejection reasons) must never reach Sentry (spec S13)."""

    def test_before_send_where_event_is_from_mcp_endpoint_should_drop_request_body(self):
        # Arrange
        urls = ["https://api.cms.itqan.dev/mcp", "https://api.cms.itqan.dev/mcp/", "http://localhost:8000/mcp/"]

        for url in urls:
            with self.subTest(url=url):
                # Act
                result = before_send(request_event(url), {})

                # Assert
                self.assertNotIn("data", result["request"])
                self.assertEqual(url, result["request"]["url"])

    def test_before_send_where_event_is_tagged_mcp_should_drop_request_body(self):
        # Arrange: an inner portal call the MCP dispatcher made carries the portal URL, not /mcp/.
        events = [
            request_event("https://api.cms.itqan.dev/portal/issue-reports/1/", tags={MCP_SENTRY_TAG: "true"}),
            request_event("https://api.cms.itqan.dev/portal/issue-reports/1/", tags=[[MCP_SENTRY_TAG, "true"]]),
        ]

        for event in events:
            with self.subTest(tags=event["tags"]):
                # Act
                result = before_send(event, {})

                # Assert
                self.assertNotIn("data", result["request"])

    def test_before_send_where_event_is_not_mcp_should_keep_request_body(self):
        # Arrange
        urls = ["https://api.cms.itqan.dev/portal/issue-reports/1/", "https://api.cms.itqan.dev/mcp-docs/"]

        for url in urls:
            with self.subTest(url=url):
                # Act
                result = before_send(request_event(url), {})

                # Assert
                self.assertEqual({"arguments": "secret"}, result["request"]["data"])


class TestBeforeSendTransactionMcpRequestBody(SimpleTestCase):
    """Performance (transaction) events carry the request body too; before_send never sees them."""

    def test_before_send_transaction_where_event_is_mcp_should_drop_request_body(self):
        # Arrange
        events = [
            request_event("https://api.cms.itqan.dev/mcp/"),
            request_event("https://api.cms.itqan.dev/portal/issue-reports/1/", tags={MCP_SENTRY_TAG: "true"}),
        ]

        for event in events:
            with self.subTest(url=event["request"]["url"]):
                # Act
                result = before_send_transaction(event, {})

                # Assert
                self.assertNotIn("data", result["request"])

    def test_before_send_transaction_where_event_is_not_mcp_should_keep_request_body(self):
        # Act
        result = before_send_transaction(request_event("https://api.cms.itqan.dev/portal/issue-reports/1/"), {})

        # Assert
        self.assertEqual({"arguments": "secret"}, result["request"]["data"])
