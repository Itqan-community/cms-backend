"""One connection, several publishers: every tool call names its publisher (C21 spec §4.4, §5, §6)."""

import datetime
import importlib
import json
import secrets
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import connection as db_connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker
from oauth2_provider.models import AccessToken, Application

from apps.content.models import Asset, CategoryChoice, Qiraah, Reciter, StatusChoice
from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
    AssetRecitationAudioTracksDirectUploadService,
)
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.mcp import tools
from apps.mcp.auth import McpContext
from apps.mcp.constants import MCP_SCOPE_READ, MCP_SCOPE_WRITE
from apps.mcp.dispatch import call_portal
from apps.mcp.models import McpConnection, McpConnectionPublisher, McpTokenLink, McpToolCall
from apps.mcp.tests.oauth_helpers import make_connection
from apps.mcp.tools import REGISTRY, Tool, call_tool, read
from apps.mcp.tools.base import READ_ANNOTATIONS, NoInput, PublisherInput, ToolInput
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import admin_group
from apps.users.models import User

API_HOST = "api.example.test"
RESOURCE_URI = f"https://{API_HOST}/mcp"
READ_WRITE = f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}"
PERMISSIONS = (
    PermissionChoice.PORTAL_ACCESS,
    PermissionChoice.PORTAL_READ_RECITATION,
    PermissionChoice.PORTAL_UPDATE_RECITATION,
    PermissionChoice.PORTAL_READ_RECITER,
)
NOT_IN_GRANT = (
    "This connection does not include publisher {id}. Call list_my_publishers to see the publishers it covers."
)
PUBLISHER_ID_DESCRIPTION = (
    "The publisher this call acts on. Get it from list_my_publishers. Use the same one for the whole task; never "
    "change it unless the user asks."
)
LOST_ACCESS = "You are no longer a member of {name}. Ask its admin, or pick another publisher from list_my_publishers."


@override_settings(
    MCP_ENABLED=True,
    MCP_RESOURCE_URI=RESOURCE_URI,
    MCP_ALLOWED_ORIGINS=[],
    ALLOWED_HOSTS=["testserver", API_HOST],
)
class MultiPublisherToolCallTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.publisher_a = Publisher.objects.create(name="Publisher A")
        self.publisher_b = Publisher.objects.create(name="Publisher B")
        # The user belongs to C too, but the connection was not granted it.
        self.publisher_c = Publisher.objects.create(name="Publisher C")
        self.user = User.objects.create_user(email="mcp-multi@example.com", password="pass123", name="Admin")
        for publisher in (self.publisher_a, self.publisher_b, self.publisher_c):
            self._member(self.user, publisher)
        self.application = Application.objects.create(
            user=None,
            name="Claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/api/mcp/auth_callback",
        )
        self.connection = self._connection(self.user, [self.publisher_a, self.publisher_b])
        self.token = self._token(self.connection)
        self.reciter = baker.make(Reciter, name="Reciter")
        self.qiraah = baker.make(Qiraah, name="Qiraah")
        self.recitation_a = self._recitation(self.publisher_a)
        self.recitation_b = self._recitation(self.publisher_b)

    # ---- helpers -------------------------------------------------------------------------------------------

    @staticmethod
    def _member(user: User, publisher: Publisher) -> PublisherMember:
        return PublisherMember.objects.create(
            user=user,
            publisher=publisher,
            group=admin_group(*PERMISSIONS, publisher=publisher),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

    def _connection(self, user: User, publishers: list[Publisher]) -> McpConnection:
        # last_used_at fresh, so auth costs its two lookups and no UPDATE (§3 budget).
        return make_connection(
            user=user,
            application=self.application,
            publishers=publishers,
            scope=READ_WRITE,
            last_used_at=timezone.now(),
        )

    def _token(self, connection: McpConnection) -> str:
        access_token = AccessToken.objects.create(
            user=connection.user,
            application=self.application,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope=READ_WRITE,
            resource=[RESOURCE_URI],
        )
        McpTokenLink.objects.create(access_token=access_token, connection=connection)
        return access_token.token

    def _recitation(self, publisher: Publisher) -> Asset:
        return baker.make(
            Asset,
            publisher=publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=self.reciter,
            qiraah=self.qiraah,
            name=f"{publisher.name} recitation",
        )

    def _call(self, name: str, arguments: dict, token: str | None = None) -> dict:
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        response = self.client.generic(
            "POST",
            "/mcp/",
            json.dumps(message),
            content_type="application/json",
            headers={"authorization": f"Bearer {token or self.token}", "mcp-protocol-version": "2025-11-25"},
        )
        self.assertEqual(200, response.status_code, response.content)
        return response.json()["result"]

    # ---- per-call publisher --------------------------------------------------------------------------------

    def test_call_tool_where_calls_alternate_publishers_should_send_each_x_tenant(self) -> None:
        # Arrange
        order = [self.publisher_a, self.publisher_b, self.publisher_a]

        # Act
        with patch.object(read, call_portal.__name__, wraps=call_portal) as spy:
            results = [self._call("list_recitations", {"publisher_id": publisher.id}) for publisher in order]

        # Assert
        self.assertEqual([publisher.id for publisher in order], [call.args[0].publisher.id for call in spy.mock_calls])
        self.assertEqual(
            [[self.recitation_a.id], [self.recitation_b.id], [self.recitation_a.id]],
            [[row["id"] for row in result["structuredContent"]["results"]] for result in results],
        )
        self.assertEqual(
            [{"id": publisher.id, "name": publisher.name} for publisher in order],
            [result["structuredContent"]["publisher"] for result in results],
        )

    def test_call_tool_where_publisher_id_missing_should_be_validation_error_naming_it(self) -> None:
        # Act
        result = self._call("list_recitations", {})

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("publisher_id", result["content"][0]["text"])
        row = McpToolCall.objects.get()
        self.assertEqual((422, None, None), (row.status, row.publisher_id, row.requested_publisher_id))

    def test_call_tool_where_publisher_id_is_bool_should_be_validation_error(self) -> None:
        # Act: True is not publisher 1.
        result = self._call("list_recitations", {"publisher_id": True})

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("publisher_id", result["content"][0]["text"])
        row = McpToolCall.objects.get()
        self.assertEqual((422, None), (row.status, row.requested_publisher_id))

    def test_call_tool_where_publisher_not_in_grant_should_refuse_and_audit_requested_id(self) -> None:
        # Act
        with patch.object(read, call_portal.__name__) as portal:
            result = self._call("list_recitations", {"publisher_id": self.publisher_c.id})

        # Assert
        self.assertTrue(result["isError"])
        self.assertEqual(NOT_IN_GRANT.format(id=self.publisher_c.id), result["content"][0]["text"])
        portal.assert_not_called()
        row = McpToolCall.objects.get()
        self.assertEqual(
            (False, 403, None, self.publisher_c.id), (row.ok, row.status, row.publisher_id, row.requested_publisher_id)
        )

    def test_call_tool_where_publisher_does_not_exist_should_be_same_refusal(self) -> None:
        # Arrange
        missing_id = Publisher.objects.order_by("-pk").values_list("pk", flat=True).first() + 1000

        # Act
        result = self._call("list_recitations", {"publisher_id": missing_id})

        # Assert
        self.assertTrue(result["isError"])
        self.assertEqual(NOT_IN_GRANT.format(id=missing_id), result["content"][0]["text"])
        self.assertEqual(missing_id, McpToolCall.objects.get().requested_publisher_id)

    def test_call_tool_where_granted_publisher_was_deleted_should_be_not_in_grant(self) -> None:
        # Arrange
        short_lived = Publisher.objects.create(name="Short-lived")
        self._member(self.user, short_lived)
        connection = self._connection(self.user, [self.publisher_a, short_lived])
        token = self._token(connection)
        deleted_id = short_lived.id
        short_lived.delete()

        # Act
        result = self._call("list_recitations", {"publisher_id": deleted_id}, token=token)

        # Assert
        self.assertTrue(result["isError"])
        self.assertEqual(NOT_IN_GRANT.format(id=deleted_id), result["content"][0]["text"])

    def test_call_tool_where_membership_removed_should_refuse_that_publisher_only(self) -> None:
        # Arrange
        PublisherMember.objects.filter(user=self.user, publisher=self.publisher_b).delete()

        # Act
        refused = self._call("list_recitations", {"publisher_id": self.publisher_b.id})
        allowed = self._call("list_recitations", {"publisher_id": self.publisher_a.id})

        # Assert
        self.assertTrue(refused["isError"])
        self.assertEqual(LOST_ACCESS.format(name=self.publisher_b.name), refused["content"][0]["text"])
        self.assertFalse(allowed["isError"], allowed)
        self.assertEqual(self.publisher_a.id, allowed["structuredContent"]["publisher"]["id"])

    def test_call_tool_where_staff_lost_staff_status_should_refuse_non_member_publisher(self) -> None:
        # Arrange: staff reach every publisher; this one is a member of A only.
        staff = User.objects.create_user(email="mcp-staff@example.com", password="pass123", name="Staff")
        User.objects.filter(pk=staff.pk).update(is_staff=True)
        staff.refresh_from_db()
        self._member(staff, self.publisher_a)
        token = self._token(self._connection(staff, [self.publisher_a, self.publisher_b]))
        self._call("list_reciters", {"publisher_id": self.publisher_b.id}, token=token)
        User.objects.filter(pk=staff.pk).update(is_staff=False)

        # Act
        refused = self._call("list_reciters", {"publisher_id": self.publisher_b.id}, token=token)
        member = self._call("list_reciters", {"publisher_id": self.publisher_a.id}, token=token)

        # Assert: while staff, B was resolved (the portal's own permissions then apply); afterwards it is refused.
        audited = list(McpToolCall.objects.order_by("pk").values_list("publisher_id", flat=True))
        self.assertEqual([self.publisher_b.id, None, self.publisher_a.id], audited)
        self.assertTrue(refused["isError"])
        self.assertEqual(LOST_ACCESS.format(name=self.publisher_b.name), refused["content"][0]["text"])
        self.assertFalse(member["isError"], member)

    def test_call_tool_where_all_connection_user_lost_staff_should_refuse_non_grant_publisher(self) -> None:
        # Arrange: an "all" connection reaches what the user reaches now; they are an active member of A only.
        staff = User.objects.create_user(email="mcp-all-staff@example.com", password="pass123", name="Staff")
        User.objects.filter(pk=staff.pk).update(is_staff=True)
        self._member(staff, self.publisher_a)
        all_connection = make_connection(
            user=staff,
            application=self.application,
            publishers=[],
            all_publishers=True,
            scope=READ_WRITE,
            last_used_at=timezone.now(),
        )
        token = self._token(all_connection)
        as_staff = self._call("list_reciters", {"publisher_id": self.publisher_b.id}, token=token)
        User.objects.filter(pk=staff.pk).update(is_staff=False)

        # Act
        refused = self._call("list_reciters", {"publisher_id": self.publisher_b.id}, token=token)
        allowed = self._call("list_reciters", {"publisher_id": self.publisher_a.id}, token=token)

        # Assert
        # As staff, B resolved (the portal's answer carries its name); only the demotion takes it away.
        self.assertTrue(as_staff["content"][0]["text"].startswith(f"{self.publisher_b.name}: "), as_staff)
        self.assertTrue(refused["isError"])
        self.assertEqual(NOT_IN_GRANT.format(id=self.publisher_b.id), refused["content"][0]["text"])
        self.assertNotIn(self.publisher_b.name, refused["content"][0]["text"])
        self.assertFalse(allowed["isError"], allowed)

    def test_call_tool_where_previous_release_inserted_connection_should_work(self) -> None:
        # Arrange: the previous release's web, still serving during the deploy, approves a connection the old
        # way: publisher_id set, no grant rows (0006's trigger adds the grant).
        with db_connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO mcp_mcpconnection (created_at, updated_at, scope, application_id, publisher_id, user_id)"
                " VALUES (now(), now(), %s, %s, %s, %s) RETURNING id",
                [READ_WRITE, self.application.pk, self.publisher_a.pk, self.user.pk],
            )
            legacy = McpConnection.objects.get(pk=cursor.fetchone()[0])
        McpConnection.objects.filter(pk=legacy.pk).update(last_used_at=timezone.now())

        # Act
        result = self._call("list_reciters", {"publisher_id": self.publisher_a.id}, token=self._token(legacy))

        # Assert
        self.assertFalse(legacy.all_publishers)
        self.assertEqual([self.publisher_a.pk], list(legacy.publishers.values_list("pk", flat=True)))
        self.assertFalse(result["isError"], result)

    def test_migration_0006_catch_up_should_grant_rows_inserted_before_the_trigger(self) -> None:
        # Arrange: an old-shaped row inserted after 0005's copy but before 0006's trigger existed.
        migration = importlib.import_module("apps.mcp.migrations.0006_remove_mcpconnection_publisher")
        with db_connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO mcp_mcpconnection (created_at, updated_at, scope, application_id, publisher_id, user_id)"
                " VALUES (now(), now(), %s, %s, %s, %s) RETURNING id",
                [READ_WRITE, self.application.pk, self.publisher_b.pk, self.user.pk],
            )
            legacy_pk = cursor.fetchone()[0]
        # Without the trigger it would have no grant: remove the one the trigger made.
        McpConnectionPublisher.objects.filter(connection_id=legacy_pk).delete()
        self.assertFalse(McpConnection.objects.get(pk=legacy_pk).publishers.exists())

        # Act
        with db_connection.cursor() as cursor:
            cursor.execute(migration.CATCH_UP_LEGACY_GRANTS)

        # Assert: the missed row is granted, and connections made by this release are untouched.
        self.assertEqual(
            [self.publisher_b.pk], list(McpConnection.objects.get(pk=legacy_pk).publishers.values_list("pk", flat=True))
        )
        self.assertEqual(
            {self.publisher_a.pk, self.publisher_b.pk}, set(self.connection.publishers.values_list("pk", flat=True))
        )

    def test_call_tool_where_success_should_echo_publisher_and_audit_it(self) -> None:
        # Act
        result = self._call("get_publisher_overview", {"publisher_id": self.publisher_b.id})

        # Assert
        self.assertFalse(result["isError"], result)
        publisher = {"id": self.publisher_b.id, "name": self.publisher_b.name}
        self.assertEqual(publisher, result["structuredContent"]["publisher"])
        self.assertEqual(publisher, json.loads(result["content"][0]["text"])["publisher"])
        row = McpToolCall.objects.get()
        self.assertEqual(
            (True, 200, self.publisher_b.id, self.publisher_b.id),
            (row.ok, row.status, row.publisher_id, row.requested_publisher_id),
        )

    def test_call_tool_where_handler_fails_should_prefix_publisher_name(self) -> None:
        # Act: another publisher's recitation is not found at B.
        result = self._call("get_recitation", {"publisher_id": self.publisher_b.id, "slug": self.recitation_a.slug})

        # Assert
        self.assertTrue(result["isError"])
        self.assertTrue(result["content"][0]["text"].startswith(f"{self.publisher_b.name}: "), result)
        row = McpToolCall.objects.get()
        self.assertEqual((404, self.publisher_b.id), (row.status, row.publisher_id))

    def test_finish_track_upload_where_started_at_a_and_finished_naming_b_should_be_portal_error(self) -> None:
        # Arrange: the upload key start_recitation_track_upload gave for A's recitation.
        quality = self.recitation_a.recitation_qualities.get(is_default=True)
        key = f"uploads/assets/{self.recitation_a.id}/recitations/{quality.id}/002-0123456789ab.mp3"
        arguments = {
            "publisher_id": self.publisher_b.id,
            "recitation_id": self.recitation_a.id,
            "filename": "002.mp3",
            "key": key,
            "upload_id": "upload-1",
            "parts": [{"part_number": 1, "etag": '"etag-1"'}],
        }

        # Act
        with patch.object(
            AssetRecitationAudioTracksDirectUploadService,
            AssetRecitationAudioTracksDirectUploadService.finish_upload.__name__,
        ) as finish:
            result = self._call("finish_recitation_track_upload", arguments)

        # Assert
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertTrue(text.startswith(f"{self.publisher_b.name}: "), text)
        self.assertIn("asset_not_found", text)
        finish.assert_not_called()

    def test_tools_list_should_require_publisher_id_on_every_tool(self) -> None:
        # Act
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        response = self.client.generic(
            "POST",
            "/mcp/",
            json.dumps(message),
            content_type="application/json",
            headers={"authorization": f"Bearer {self.token}", "mcp-protocol-version": "2025-11-25"},
        )

        # Assert
        listed = response.json()["result"]["tools"]
        self.assertEqual(set(tools.REGISTRY), {tool["name"] for tool in listed})
        self.assertEqual("list_my_publishers", listed[0]["name"])
        self.assertNotIn("publisher_id", listed[0]["inputSchema"].get("properties", {}))
        for tool in listed[1:]:
            with self.subTest(tool=tool["name"]):
                schema = tool["inputSchema"]
                self.assertIn("publisher_id", schema["required"])
                self.assertEqual(
                    {"type": "integer", "minimum": 1, "description": PUBLISHER_ID_DESCRIPTION},
                    schema["properties"]["publisher_id"],
                )

    def test_call_tool_where_tool_needs_no_publisher_should_pass_connection_context(self) -> None:
        # Arrange: a connection-level tool (list_my_publishers is the one) gets the McpContext, no publisher block.
        seen: list = []
        own_tool = Tool(
            name="connection_level",
            description="Connection level.",
            input_model=ToolInput,
            scope=MCP_SCOPE_READ,
            annotations=READ_ANNOTATIONS,
            handler=lambda ctx, args: seen.append(ctx) or {"ok": True},
            needs_publisher=False,
        )
        ctx = McpContext(user=self.user, connection=self.connection, scopes=frozenset({MCP_SCOPE_READ}))

        # Act
        with (
            patch.object(tools, "REGISTRY", {own_tool.name: own_tool}),
            CaptureQueriesContext(db_connection) as queries,
        ):
            result = call_tool(ctx, own_tool.name, {})

        # Assert
        self.assertEqual([ctx], seen)
        self.assertEqual(({"ok": True}, False, None), (result.structured, result.is_error, result.publisher_id))
        self.assertEqual(0, len(queries))

    def test_call_tool_where_handler_crashes_should_prefix_publisher_name(self) -> None:
        # Arrange
        ctx = McpContext(user=self.user, connection=self.connection, scopes=frozenset({MCP_SCOPE_READ}))

        # Act
        with (
            patch.object(read, call_portal.__name__, side_effect=RuntimeError("boom")),
            self.assertLogs(tools.logger.name, level="ERROR"),
        ):
            result = call_tool(ctx, "list_recitations", {"publisher_id": self.publisher_a.id})

        # Assert
        self.assertEqual(
            (True, 500, f"{self.publisher_a.name}: The tool failed with an internal error.", self.publisher_a.id),
            (result.is_error, result.status, result.content[0]["text"], result.publisher_id),
        )

    def test_call_tool_where_publisher_id_does_not_fit_the_audit_column_should_audit_none(self) -> None:
        # Arrange
        ctx = McpContext(user=self.user, connection=self.connection, scopes=frozenset({MCP_SCOPE_READ}))

        # Act
        too_large = call_tool(ctx, "list_recitations", {"publisher_id": 2**31})
        not_int = call_tool(ctx, "list_recitations", {"publisher_id": "5"})
        negative = call_tool(ctx, "list_recitations", {"publisher_id": -3})

        # Assert
        self.assertEqual((403, None), (too_large.status, too_large.requested_publisher_id))
        self.assertEqual((422, None), (not_int.status, not_int.requested_publisher_id))
        self.assertEqual((422, None), (negative.status, negative.requested_publisher_id))

    # ---- performance (§6) ----------------------------------------------------------------------------------

    def test_tool_call_query_count_should_add_one_query_over_staging(self) -> None:
        # Arrange: on staging (one publisher per connection, no publisher_id) a list_reciters call through /mcp/
        # cost 8 queries: auth (token, connection), the portal's own queries and the audit insert.
        self._call("list_reciters", {"publisher_id": self.publisher_a.id})
        cache.clear()

        # Act
        with CaptureQueriesContext(db_connection) as queries:
            result = self._call("list_reciters", {"publisher_id": self.publisher_a.id})

        # Assert: resolving the publisher is the one extra query.
        self.assertFalse(result["isError"], result)
        self.assertEqual(8 + 1, len(queries), [query["sql"] for query in queries])

    # ---- list_my_publishers (§4.3, §5 M7) --------------------------------------------------------------------

    def test_list_my_publishers_where_one_membership_removed_should_list_only_reachable(self) -> None:
        # Arrange
        PublisherMember.objects.filter(user=self.user, publisher=self.publisher_b).delete()
        ctx = McpContext(user=self.user, connection=self.connection, scopes=frozenset({MCP_SCOPE_READ}))
        handler = REGISTRY["list_my_publishers"].handler

        # Act
        with self.assertNumQueries(1):
            structured = handler(ctx, NoInput())

        # Assert
        self.assertEqual(
            {"publishers": [{"id": self.publisher_a.id, "name": "Publisher A"}], "all_publishers": False}, structured
        )

    def test_list_my_publishers_where_called_should_not_carry_publisher_block_or_audit_publisher(self) -> None:
        # Act
        result = self._call("list_my_publishers", {})

        # Assert
        self.assertFalse(result["isError"], result)
        self.assertNotIn("publisher", result["structuredContent"])
        self.assertEqual(
            [self.publisher_a.id, self.publisher_b.id], [p["id"] for p in result["structuredContent"]["publishers"]]
        )
        row = McpToolCall.objects.get()
        self.assertEqual(
            ("list_my_publishers", True, None, None), (row.tool, row.ok, row.publisher_id, row.requested_publisher_id)
        )

    def test_list_my_publishers_where_all_should_include_publisher_joined_after_approval(self) -> None:
        # Arrange
        connection = make_connection(
            user=self.user,
            application=self.application,
            publishers=[],
            scope=READ_WRITE,
            all_publishers=True,
            last_used_at=timezone.now(),
        )
        token = self._token(connection)
        newer = Publisher.objects.create(name="Joined Later")
        self._member(self.user, newer)

        # Act
        result = self._call("list_my_publishers", {}, token=token)

        # Assert
        structured = result["structuredContent"]
        self.assertTrue(structured["all_publishers"])
        self.assertIn(newer.id, [p["id"] for p in structured["publishers"]])
        self.assertEqual(4, len(structured["publishers"]))

    def test_call_tool_where_publisher_id_missing_should_hint_list_my_publishers(self) -> None:
        # Act
        result = self._call("list_recitations", {})

        # Assert
        self.assertTrue(result["isError"])
        self.assertTrue(result["content"][0]["text"].endswith(" Call list_my_publishers to get one."))

    def test_call_tool_where_other_argument_invalid_should_not_hint_list_my_publishers(self) -> None:
        # Act
        result = self._call("list_recitations", {"publisher_id": self.publisher_a.id, "page": 0})

        # Assert
        self.assertTrue(result["isError"])
        self.assertNotIn("list_my_publishers", result["content"][0]["text"])

    def test_registry_should_have_publisher_input_for_every_tool_but_list_my_publishers(self) -> None:
        # Act
        without_publisher = [tool.name for tool in REGISTRY.values() if not tool.needs_publisher]

        # Assert
        self.assertEqual(["list_my_publishers"], without_publisher)
        self.assertEqual("list_my_publishers", next(iter(REGISTRY)))
        for tool in REGISTRY.values():
            if tool.needs_publisher:
                with self.subTest(tool=tool.name):
                    self.assertTrue(issubclass(tool.input_model, PublisherInput))

    def test_build_registry_where_publisher_tool_lacks_publisher_input_should_raise(self) -> None:
        # Arrange
        bad = Tool(
            name="bad",
            description="",
            input_model=NoInput,
            scope=MCP_SCOPE_READ,
            annotations=READ_ANNOTATIONS,
            handler=lambda ctx, args: {},
        )

        # Act / Assert
        with self.assertRaises(ImproperlyConfigured):
            tools.build_registry((bad,))
