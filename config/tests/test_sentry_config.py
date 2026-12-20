"""Tests for Sentry tracing configuration."""

import json

from django.test import SimpleTestCase
from tornado.web import HTTPError

from apps.mcp.constants import MCP_SENTRY_TAG, MCP_TIMING_UPLOAD_HEADER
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

    def test_before_send_where_event_is_from_timing_upload_should_drop_body_and_upload_token(self):
        # Arrange: send_default_pii keeps headers, and the upload token is a bearer secret.
        headers = {MCP_TIMING_UPLOAD_HEADER.lower(): "signed-token", "User-Agent": "curl/8.7.1"}
        event = request_event("https://api.cms.itqan.dev/mcp/uploads/timings/", headers=dict(headers))
        event["request"]["headers"] = event.pop("headers")

        # Act
        result = before_send(event, {})

        # Assert
        self.assertNotIn("data", result["request"])
        self.assertEqual({"User-Agent": "curl/8.7.1"}, result["request"]["headers"])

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


_FRAME_SENTINEL = "mcp-frame-secret-7f3a"


def frames_event(request: dict | None = None, **extra) -> dict:
    """An error event whose stack frames captured a tool argument in their local variables."""

    def frames() -> list[dict]:
        return [
            {"function": "call_tool", "vars": {"args": {"reply": _FRAME_SENTINEL}}},
            {"function": "update_issue_report", "vars": {"validated": f"reply='{_FRAME_SENTINEL}'"}},
        ]

    event = {
        "level": "error",
        "exception": {"values": [{"type": "ValueError", "stacktrace": {"frames": frames()}}]},
        "threads": {"values": [{"id": 1, "stacktrace": {"frames": frames()}}]},
        **extra,
    }
    if request is not None:
        event["request"] = request
    return event


class TestMcpFrameVariables(SimpleTestCase):
    """Frame locals hold the raw tool arguments, so MCP events lose them even without a request body (S13)."""

    def test_callbacks_where_event_is_mcp_should_drop_frame_variables(self):
        # Arrange: from /mcp/ without a body, and an inner portal call tagged MCP (with and without a request).
        events = {
            "mcp-url-no-body": lambda: frames_event({"url": "https://api.cms.itqan.dev/mcp/", "method": "POST"}),
            "tagged": lambda: frames_event(
                {"url": "https://api.cms.itqan.dev/portal/issue-reports/1/"}, tags={MCP_SENTRY_TAG: "true"}
            ),
            "tagged-no-request": lambda: frames_event(tags=[[MCP_SENTRY_TAG, "true"]]),
        }

        for callback in (before_send, before_send_transaction):
            for label, make_event in events.items():
                with self.subTest(callback=callback.__name__, event=label):
                    # Act
                    result = callback(make_event(), {})

                    # Assert
                    self.assertNotIn(_FRAME_SENTINEL, json.dumps(result))
                    frame = result["exception"]["values"][0]["stacktrace"]["frames"][0]
                    self.assertEqual("call_tool", frame["function"])
                    self.assertNotIn("vars", frame)

    def test_callbacks_where_event_is_not_mcp_should_keep_frame_variables(self):
        for callback in (before_send, before_send_transaction):
            with self.subTest(callback=callback.__name__):
                # Arrange
                event = frames_event({"url": "https://api.cms.itqan.dev/portal/issue-reports/1/"})

                # Act
                result = callback(event, {})

                # Assert
                frames = result["exception"]["values"][0]["stacktrace"]["frames"]
                self.assertEqual({"args": {"reply": _FRAME_SENTINEL}}, frames[0]["vars"])
                self.assertIn(_FRAME_SENTINEL, json.dumps(result["threads"]))
