"""The recitation upload tools (C17): create a recitation, upload its audio through R2, upload its timings."""

import datetime
import json
import secrets
from typing import Any
from unittest.mock import patch

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection as db_connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker
from oauth2_provider.models import AccessToken, Application

from apps.content.api.portal import recitation_tracks_upload
from apps.content.api.portal.recitation_tracks_upload import (
    AssetRecitationAudioTracksDirectUploadService,
    sync_asset_recitations_json_file,
)
from apps.content.models import (
    Asset,
    CategoryChoice,
    LicenseChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    RecitationWordTiming,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.mcp import views
from apps.mcp.constants import (
    MCP_SCOPE_READ,
    MCP_SCOPE_WRITE,
    MCP_TIMING_MAX_SURAHS,
    MCP_TIMING_UPLOAD_AUDIT_NAME,
    MCP_TIMING_UPLOAD_HEADER,
    MCP_TIMING_UPLOAD_MAX_BYTES,
    MCP_TIMING_UPLOAD_PATH,
    MCP_UPLOAD_MAX_PARTS,
    MCP_UPLOAD_PART_BYTES,
    MCP_UPLOAD_URL_SECONDS,
)
from apps.mcp.dispatch import call_portal
from apps.mcp.models import McpConnection, McpTokenLink, McpToolCall
from apps.mcp.services.publishers import LOST_ACCESS_MESSAGE
from apps.mcp.tests.oauth_helpers import make_connection
from apps.mcp.throttle import allow_call
from apps.mcp.timing_files import TimingUploadGrant, read_grant, sign_grant
from apps.mcp.tools import recitation_upload
from apps.mcp.tools.base import ToolContext
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import admin_group, publisher_role
from apps.users.models import User

API_HOST = "api.example.test"
RESOURCE_URI = f"https://{API_HOST}/mcp"
READ_WRITE = f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}"
MIB = 1024 * 1024
UPLOAD_PERMISSIONS = (
    PermissionChoice.PORTAL_ACCESS,
    PermissionChoice.PORTAL_READ_RECITATION,
    PermissionChoice.PORTAL_CREATE_RECITATION,
    PermissionChoice.PORTAL_UPDATE_RECITATION,
    PermissionChoice.PORTAL_DELETE_RECITATION,
    PermissionChoice.PORTAL_UPLOAD_TIMING,
    PermissionChoice.PORTAL_READ_RECITER,
)
UPLOAD_TOOL_NAMES = {
    "create_recitation",
    "start_recitation_track_upload",
    "finish_recitation_track_upload",
    "abort_recitation_track_upload",
    "upload_recitation_timings",
    "start_recitation_timings_upload",
}


@override_settings(
    MCP_ENABLED=True,
    MCP_RESOURCE_URI=RESOURCE_URI,
    MCP_ALLOWED_ORIGINS=[],
    ALLOWED_HOSTS=["testserver", API_HOST],
)
class RecitationUploadToolsTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.publisher = Publisher.objects.create(name="Connection Publisher")
        self.other_publisher = Publisher.objects.create(name="Other Publisher")
        self.user = User.objects.create_user(email="mcp-upload@example.com", password="pass123", name="Admin")
        # A member of both publishers, so a tool that ignored the connection's publisher would reach the other's.
        for publisher in (self.publisher, self.other_publisher):
            self._member(self.user, publisher, UPLOAD_PERMISSIONS)
        self.application = Application.objects.create(
            user=None,
            name="Claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/api/mcp/auth_callback",
        )
        self.connection = self._connection(self.user, self.publisher)
        self.token = self._token(self.connection)

        self.reciter = baker.make(Reciter, name="Mishary Alafasy", name_en="Mishary Alafasy", slug="alafasy")
        self.qiraah = baker.make(Qiraah, name="Asim", name_en="Asim", is_active=True)
        self.riwayah = baker.make(Riwayah, name="Hafs", name_en="Hafs", qiraah=self.qiraah, is_active=True)
        self.recitation = self._recitation(self.publisher)
        self.other_recitation = self._recitation(self.other_publisher)
        self.quality = self.recitation.recitation_qualities.get(is_default=True)

    # ---- helpers -------------------------------------------------------------------------------------------

    @staticmethod
    def _member(user: User, publisher: Publisher, permissions: tuple[PermissionChoice, ...]) -> None:
        PublisherMember.objects.create(
            user=user,
            publisher=publisher,
            group=admin_group(*permissions, publisher=publisher),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

    def _connection(self, user: User, publisher: Publisher) -> McpConnection:
        # last_used_at fresh, so auth costs its two lookups and no UPDATE (§3 budget).
        return make_connection(
            user=user,
            application=self.application,
            publishers=[publisher],
            scope=READ_WRITE,
            last_used_at=timezone.now(),
        )

    def _token(self, connection: McpConnection, scope: str = READ_WRITE) -> str:
        access_token = AccessToken.objects.create(
            user=connection.user,
            application=self.application,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope=scope,
            resource=[RESOURCE_URI],
        )
        McpTokenLink.objects.create(access_token=access_token, connection=connection)
        return access_token.token

    def _limited_token(self, *permissions: PermissionChoice) -> str:
        """A connection of another user on the same publisher, whose portal role has only ``permissions``."""
        user = User.objects.create_user(email=f"limited-{secrets.token_hex(4)}@example.com", name="Limited")
        PublisherMember.objects.create(
            user=user,
            publisher=self.publisher,
            group=publisher_role(self.publisher, "Limited", PermissionChoice.PORTAL_ACCESS, *permissions),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        return self._token(self._connection(user, self.publisher))

    def _recitation(self, publisher: Publisher) -> Asset:
        return baker.make(
            Asset,
            publisher=publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=self.reciter,
            qiraah=self.qiraah,
            riwayah=self.riwayah,
            name="Alafasy Hafs",
        )

    def _track(self, surah_number: int, asset: Asset | None = None) -> RecitationSurahTrack:
        asset = asset or self.recitation
        return baker.make(
            RecitationSurahTrack,
            asset=asset,
            quality=asset.recitation_qualities.get(is_default=True),
            surah_number=surah_number,
            duration_ms=60_000,
        )

    def _key(self, surah_number: int = 2, asset: Asset | None = None, quality: RecitationQuality | None = None) -> str:
        asset = asset or self.recitation
        quality = quality or asset.recitation_qualities.get(is_default=True)
        return f"uploads/assets/{asset.id}/recitations/{quality.id}/{surah_number:03}-0123456789ab.mp3"

    def _call_message(self, name: str, arguments: dict) -> dict:
        # Every tool names its publisher; a test may name another one in arguments.
        arguments = {"publisher_id": self.publisher.id, **arguments}
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}

    def _post(self, message: dict, token: str | None = None):
        return self.client.generic(
            "POST",
            "/mcp/",
            json.dumps(message),
            content_type="application/json",
            headers={"authorization": f"Bearer {token or self.token}", "mcp-protocol-version": "2025-11-25"},
        )

    def _call(self, name: str, arguments: dict, token: str | None = None) -> dict:
        response = self._post(self._call_message(name, arguments), token)
        self.assertEqual(200, response.status_code, response.content)
        return response.json()["result"]

    def _ctx(self) -> ToolContext:
        return ToolContext(
            user=User.objects.get(pk=self.user.pk),
            connection=self.connection,
            publisher=self.publisher,
            scopes=frozenset({MCP_SCOPE_READ, MCP_SCOPE_WRITE}),
        )

    def _start_result(self, surah_number: int = 2, replaces_track_id: int | None = None) -> dict[str, Any]:
        """What the storage service answers when R2 opened the multipart upload."""
        return {
            "replacesTrackId": replaces_track_id,
            "key": self._key(surah_number),
            "uploadId": "upload-1",
            "contentType": "audio/mpeg",
            "surahNumber": surah_number,
            "assetId": self.recitation.id,
            "qualityId": self.quality.id,
            "filename": f"{surah_number:03}.mp3",
        }

    def _patch_start(self, surah_number: int = 2, replaces_track_id: int | None = None):
        return patch.object(
            AssetRecitationAudioTracksDirectUploadService,
            AssetRecitationAudioTracksDirectUploadService.start_upload.__name__,
            return_value=self._start_result(surah_number, replaces_track_id),
        )

    @staticmethod
    def _patch_sign():
        return patch.object(
            AssetRecitationAudioTracksDirectUploadService,
            AssetRecitationAudioTracksDirectUploadService.sign_part.__name__,
            side_effect=lambda key, upload_id, part_number, **kwargs: {
                "url": f"https://r2.example.test/{key}?partNumber={part_number}&uploadId={upload_id}"
            },
        )

    def _finish_result(self, surah_number: int = 2) -> dict[str, Any]:
        return {
            "trackId": 987,
            "assetId": self.recitation.id,
            "qualityId": self.quality.id,
            "surahNumber": surah_number,
            "sizeBytes": 20 * MIB,
            "finishedAt": "2026-12-16T10:00:00+00:00",
            "key": self._key(surah_number),
            "generationStatus": "",
        }

    def _patch_finish(self, surah_number: int = 2, replaced_track_ids: list[int] | None = None):
        return patch.object(
            AssetRecitationAudioTracksDirectUploadService,
            AssetRecitationAudioTracksDirectUploadService.finish_upload.__name__,
            return_value={**self._finish_result(surah_number), "replacedTrackIds": replaced_track_ids or []},
        )

    @staticmethod
    def _patch_sync():
        return patch.object(recitation_tracks_upload, sync_asset_recitations_json_file.__name__)

    @staticmethod
    def _timing(surah_number: int, *, words: bool = False, end_of_first: float = 5.0) -> dict[str, Any]:
        first: dict[str, Any] = {"ayah_number": 1, "start": 0.0, "end": end_of_first}
        if words:
            first["words"] = [
                {"word": "بسم", "start": 0.0, "end": 1.0},
                {"word": "الله", "start": 1.0, "end": 2.5},
            ]
        return {"surah_number": surah_number, "ayahs": [first, {"ayah_number": 2, "start": 5.0, "end": 10.0}]}

    def _create_args(self, **overrides: Any) -> dict[str, Any]:
        return {
            "name_ar": "مشاري العفاسي - حفص",
            "name_en": "Mishary Alafasy - Hafs",
            "reciter_id": self.reciter.id,
            "qiraah_id": self.qiraah.id,
            "riwayah_id": self.riwayah.id,
            "license": LicenseChoice.CC_BY,
            **overrides,
        }

    # ---- listing and scope ---------------------------------------------------------------------------------

    def test_tools_list_where_connection_can_write_should_list_upload_tools_with_annotations(self) -> None:
        # Act
        response = self._post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

        # Assert
        # Each tool's publisher_id (C21) costs about 170 bytes.
        self.assertLess(len(response.content), 26 * 1024)
        listed = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        self.assertLessEqual(UPLOAD_TOOL_NAMES | {"list_reciters", "list_riwayahs"}, set(listed))
        annotations = {name: listed[name]["annotations"] for name in UPLOAD_TOOL_NAMES}
        self.assertEqual(
            {
                "create_recitation": (False, False),
                # replace=true deletes the surah's draft track first.
                "start_recitation_track_upload": (True, False),
                "finish_recitation_track_upload": (True, False),
                "abort_recitation_track_upload": (False, True),
                # Replaces the timings of the ayahs (and the words) it carries.
                "upload_recitation_timings": (True, True),
                # Signing changes nothing, but the upload it allows replaces timings.
                "start_recitation_timings_upload": (True, True),
            },
            {name: (value["destructiveHint"], value["idempotentHint"]) for name, value in annotations.items()},
        )
        self.assertTrue(all(value["readOnlyHint"] is False for value in annotations.values()))
        self.assertIn("Confirm with the user", listed["start_recitation_track_upload"]["description"])

    def test_upload_tool_where_connection_is_read_only_should_be_insufficient_scope(self) -> None:
        # Arrange
        self.connection.scope = MCP_SCOPE_READ
        self.connection.save(update_fields=["scope"])
        token = self._token(self.connection, MCP_SCOPE_READ)

        # Act
        response = self._post(self._call_message("create_recitation", self._create_args()), token)

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertIn('error="insufficient_scope"', response["WWW-Authenticate"])
        self.assertFalse(Asset.objects.filter(name_en="Mishary Alafasy - Hafs").exists())

    # ---- list_reciters / list_riwayahs ---------------------------------------------------------------------

    def test_list_reciters_where_search_matches_should_return_ids_to_create_with(self) -> None:
        # Arrange
        baker.make(Reciter, name="Abdul Basit", name_en="Abdul Basit", slug="abdul-basit")

        # Act
        result = self._call("list_reciters", {"search": "Alafasy"})

        # Assert
        self.assertFalse(result["isError"], result)
        rows = result["structuredContent"]["results"]
        self.assertEqual([self.reciter.id], [row["id"] for row in rows])
        self.assertEqual({"id", "name", "slug", "recitations_count"}, set(rows[0]))

    def test_list_riwayahs_where_qiraah_given_should_return_its_riwayahs(self) -> None:
        # Arrange
        other_qiraah = baker.make(Qiraah, name="Nafi", is_active=True)
        baker.make(Riwayah, name="Warsh", qiraah=other_qiraah, is_active=True)

        # Act
        result = self._call("list_riwayahs", {"qiraah_id": self.qiraah.id})

        # Assert
        self.assertFalse(result["isError"], result)
        self.assertEqual(
            [{"id": self.riwayah.id, "name": "Hafs", "qiraah_id": self.qiraah.id}],
            result["structuredContent"]["results"],
        )

    # ---- create_recitation ---------------------------------------------------------------------------------

    def test_create_recitation_should_create_draft_on_connection_publisher_as_user(self) -> None:
        # Act
        result = self._call("create_recitation", self._create_args(year=2010))

        # Assert
        self.assertFalse(result["isError"], result)
        created = Asset.objects.get(name_en="Mishary Alafasy - Hafs")
        self.assertEqual(self.publisher.id, created.publisher_id)
        self.assertEqual(CategoryChoice.RECITATION, created.category)
        self.assertEqual(self.user.pk, created.history.earliest().history_user_id)
        recitation = result["structuredContent"]
        self.assertEqual(created.id, recitation["id"])
        self.assertEqual(created.slug, recitation["slug"])
        self.assertEqual({"id": self.reciter.id, "name": "Mishary Alafasy"}, recitation["reciter"])
        self.assertEqual(2010, recitation["year"])
        self.assertEqual([True], [quality["is_default"] for quality in recitation["qualities"]])
        # The portal's publisher block is dropped; the one there is the call's own, added by call_tool.
        self.assertEqual({"id": self.publisher.id, "name": self.publisher.name}, recitation["publisher"])
        audit = McpToolCall.objects.get()
        self.assertEqual(("create_recitation", True, 200), (audit.tool, audit.ok, audit.status))

    def test_create_recitation_where_args_name_a_publisher_outside_the_grant_should_be_refused(self) -> None:
        # Act: the user belongs to the other publisher too, but the connection was not granted it.
        result = self._call("create_recitation", self._create_args(publisher_id=self.other_publisher.id))

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn(f"does not include publisher {self.other_publisher.id}", result["content"][0]["text"])
        self.assertFalse(Asset.objects.filter(name_en="Mishary Alafasy - Hafs").exists())

    def test_create_recitation_where_user_lacks_create_permission_should_return_portal_403(self) -> None:
        # Arrange
        token = self._limited_token(PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        result = self._call("create_recitation", self._create_args(), token)

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("403", result["content"][0]["text"])
        self.assertFalse(Asset.objects.filter(name_en="Mishary Alafasy - Hafs").exists())

    def test_create_recitation_where_reciter_does_not_exist_should_return_portal_error(self) -> None:
        # Act
        result = self._call("create_recitation", self._create_args(reciter_id=self.reciter.id + 1000))

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("reciter_not_found", result["content"][0]["text"])
        self.assertIn("404", result["content"][0]["text"])

    # ---- start_recitation_track_upload ---------------------------------------------------------------------

    def test_start_upload_should_return_key_and_a_signed_url_per_part(self) -> None:
        # Arrange: 20 MiB in 8 MiB parts.
        size = 20 * MIB

        # Act
        with self._patch_start() as start, self._patch_sign() as sign:
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": size},
            )

        # Assert
        self.assertFalse(result["isError"], result)
        start.assert_called_once_with(asset_id=self.recitation.id, filename="002.mp3", quality_id=None, replace=False)
        self.assertEqual(3, sign.call_count)
        upload = result["structuredContent"]
        self.assertEqual(
            {
                "publisher": {"id": self.publisher.id, "name": self.publisher.name},
                "recitation_id": self.recitation.id,
                "filename": "002.mp3",
                "quality_id": self.quality.id,
                "surah_number": 2,
                "key": self._key(2),
                "upload_id": "upload-1",
                "size_bytes": size,
                "part_size_bytes": MCP_UPLOAD_PART_BYTES,
                "replace": False,
                "replaces_track_id": None,
            },
            {key: upload[key] for key in upload if key not in ("parts", "expires_in_seconds", "next_step")},
        )
        self.assertEqual(
            [(1, 0, 8 * MIB - 1), (2, 8 * MIB, 16 * MIB - 1), (3, 16 * MIB, size - 1)],
            [(part["part_number"], part["first_byte"], part["last_byte"]) for part in upload["parts"]],
        )
        self.assertTrue(upload["parts"][2]["url"].startswith("https://r2.example.test/"))
        self.assertIn(
            "finish_recitation_track_upload with recitation_id, filename, key and upload_id", upload["next_step"]
        )
        self.assertEqual(3600, upload["expires_in_seconds"])

    def test_start_upload_where_signing_fails_should_abort_the_opened_upload(self) -> None:
        # Arrange: R2 opened the upload, then signing the second part fails.
        def sign(key: str, upload_id: str, part_number: int, **kwargs: Any) -> dict[str, str]:
            if part_number == 2:
                raise RuntimeError("signing failed")
            return {"url": "https://r2.example.test/part"}

        # Act
        with (
            self._patch_start(),
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.sign_part.__name__,
                side_effect=sign,
            ),
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.abort_upload.__name__,
            ) as abort,
        ):
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": 20 * MIB},
            )

        # Assert: the client got no upload id, so the upload it could never finish or abort is aborted here.
        self.assertTrue(result["isError"], result)
        abort.assert_called_once_with(key=self._key(2), upload_id="upload-1")

    def test_start_upload_where_signing_and_abort_fail_should_still_be_error(self) -> None:
        # Act
        with (
            self._patch_start(),
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.sign_part.__name__,
                side_effect=RuntimeError("signing failed"),
            ),
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.abort_upload.__name__,
                side_effect=RuntimeError("abort failed"),
            ) as abort,
        ):
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": 20 * MIB},
            )

        # Assert: the stuck-upload cleanup is left to take it.
        self.assertTrue(result["isError"], result)
        abort.assert_called_once()

    def test_start_upload_where_file_is_large_should_cap_the_part_count(self) -> None:
        # Arrange: 500 MiB would be 63 parts of 8 MiB.
        size = 500 * MIB

        # Act
        with self._patch_start(), self._patch_sign():
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": size},
            )

        # Assert: equal parts (R2 needs every part but the last the same size), whole MiBs.
        upload = result["structuredContent"]
        self.assertEqual(MCP_UPLOAD_MAX_PARTS, len(upload["parts"]))
        self.assertEqual(25 * MIB, upload["part_size_bytes"])
        self.assertEqual(size - 1, upload["parts"][-1]["last_byte"])

    def test_start_upload_where_recitation_is_another_publishers_should_be_not_found(self) -> None:
        # Act: the user is a member of both publishers, but the connection is bound to one.
        with self._patch_start() as start, self._patch_sign():
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.other_recitation.id, "filename": "002.mp3", "size_bytes": MIB},
            )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("asset_not_found", result["content"][0]["text"])
        start.assert_not_called()

    @override_settings(CLOUDFLARE_R2_ENDPOINT="https://r2.example.test")
    def test_start_upload_where_filename_has_no_surah_should_return_portal_error(self) -> None:
        # Act: the real service checks the name before it touches storage.
        result = self._call(
            "start_recitation_track_upload",
            {"recitation_id": self.recitation.id, "filename": "fatiha.mp3", "size_bytes": MIB},
        )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("invalid_filename", result["content"][0]["text"])

    @override_settings(CLOUDFLARE_R2_ENDPOINT="https://r2.example.test")
    def test_start_upload_where_surah_has_a_draft_track_should_refuse_and_keep_it(self) -> None:
        # Arrange
        track = self._track(2)

        # Act: the real service refuses before it touches storage.
        result = self._call(
            "start_recitation_track_upload",
            {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": MIB},
        )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("duplicate_track", result["content"][0]["text"])
        self.assertIn("replace", result["content"][0]["text"])
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=track.pk).exists())

    def test_start_upload_where_replace_should_start_and_keep_the_draft_track_until_finish(self) -> None:
        # Arrange
        track = self._track(2)
        baker.make(RecitationAyahTiming, track=track, ayah_key="2:1", start_ms=0, end_ms=1000)

        # Act
        with self._patch_start(replaces_track_id=track.pk) as start, self._patch_sign():
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": MIB, "replace": True},
            )

        # Assert: nothing is deleted yet, and the answer names the track finishing will replace.
        self.assertFalse(result["isError"], result)
        self.assertEqual(
            (True, track.pk), (result["structuredContent"]["replace"], result["structuredContent"]["replaces_track_id"])
        )
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=track.pk).exists())
        self.assertTrue(RecitationAyahTiming.objects.filter(track_id=track.pk).exists())
        start.assert_called_once_with(asset_id=self.recitation.id, filename="002.mp3", quality_id=None, replace=True)

    def test_start_upload_where_replace_on_another_publishers_recitation_should_delete_nothing(self) -> None:
        # Arrange
        track = self._track(2, self.other_recitation)

        # Act
        with self._patch_start() as start, self._patch_sign():
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.other_recitation.id, "filename": "002.mp3", "size_bytes": MIB, "replace": True},
            )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("asset_not_found", result["content"][0]["text"])
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=track.pk).exists())
        start.assert_not_called()

    def test_start_upload_where_replace_and_no_draft_track_should_just_start(self) -> None:
        # Act
        with self._patch_start() as start, self._patch_sign():
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": MIB, "replace": True},
            )

        # Assert
        self.assertFalse(result["isError"], result)
        self.assertTrue(result["structuredContent"]["replace"])
        start.assert_called_once()

    def test_start_upload_where_replace_without_delete_permission_should_keep_the_track(self) -> None:
        # Arrange
        track = self._track(2)
        token = self._limited_token(PermissionChoice.PORTAL_READ_RECITATION, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        with self._patch_start() as start, self._patch_sign():
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": MIB, "replace": True},
                token,
            )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("403", result["content"][0]["text"])
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=track.pk).exists())
        start.assert_not_called()

    def test_start_upload_where_file_is_too_large_should_be_error(self) -> None:
        # Act
        with self._patch_start() as start:
            result = self._call(
                "start_recitation_track_upload",
                {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": 2 * 1024 * MIB},
            )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("size_bytes", result["content"][0]["text"])
        start.assert_not_called()

    # ---- finish / abort ------------------------------------------------------------------------------------

    def _finish_args(self, **overrides: Any) -> dict[str, Any]:
        return {
            "recitation_id": self.recitation.id,
            "filename": "002.mp3",
            "key": self._key(2),
            "upload_id": "upload-1",
            "parts": [{"part_number": 1, "etag": '"etag-1"'}, {"part_number": 2, "etag": '"etag-2"'}],
            **overrides,
        }

    def test_finish_upload_should_complete_in_the_keys_quality_and_rebuild_json(self) -> None:
        # Act
        with self._patch_finish() as finish, self._patch_sync() as sync:
            result = self._call("finish_recitation_track_upload", self._finish_args(duration_ms=61_000))

        # Assert
        self.assertFalse(result["isError"], result)
        kwargs = finish.call_args.kwargs
        self.assertEqual(
            [{"ETag": '"etag-1"', "PartNumber": 1}, {"ETag": '"etag-2"', "PartNumber": 2}], kwargs["parts"]
        )
        self.assertEqual(
            # No size: the portal measures the stored object, so the track records what really arrived.
            (self.recitation.id, "002.mp3", self._key(2), "upload-1", self.quality.id, 61_000, None),
            (
                kwargs["asset_id"],
                kwargs["filename"],
                kwargs["key"],
                kwargs["upload_id"],
                kwargs["quality_id"],
                kwargs["duration_ms"],
                kwargs["size_bytes"],
            ),
        )
        sync.assert_called_once_with(self.recitation.id, quality_id=self.quality.id)
        self.assertEqual(
            {
                "publisher": {"id": self.publisher.id, "name": self.publisher.name},
                "track_id": 987,
                "recitation_id": self.recitation.id,
                "quality_id": self.quality.id,
                "surah_number": 2,
                "size_bytes": 20 * MIB,
                "finished_at": "2026-12-16T10:00:00Z",
                "generation_status": "",
                "replaced_track_id": None,
            },
            result["structuredContent"],
        )

    def test_finish_upload_where_started_as_a_replacement_should_return_the_replaced_track(self) -> None:
        # Arrange: start put the replaced track in the key.
        key = self._key(2).replace(".mp3", "-r41-abcdef012345.mp3")

        # Act
        with self._patch_finish(replaced_track_ids=[41]) as finish, self._patch_sync():
            result = self._call("finish_recitation_track_upload", self._finish_args(key=key))

        # Assert
        self.assertFalse(result["isError"], result)
        self.assertEqual(key, finish.call_args.kwargs["key"])
        self.assertEqual(41, result["structuredContent"]["replaced_track_id"])

    def test_finish_upload_where_replace_is_passed_should_be_an_input_error(self) -> None:
        # Act: only start decides a replacement.
        with self._patch_finish() as finish:
            result = self._call("finish_recitation_track_upload", {**self._finish_args(), "replace": True})

        # Assert
        self.assertTrue(result["isError"])
        finish.assert_not_called()

    def test_finish_upload_where_duration_does_not_fit_the_column_should_be_error(self) -> None:
        # Act
        with self._patch_finish() as finish:
            result = self._call("finish_recitation_track_upload", self._finish_args(duration_ms=2**31))

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("duration_ms", result["content"][0]["text"])
        finish.assert_not_called()

    def test_finish_upload_where_filename_is_another_surah_than_the_key_should_be_error(self) -> None:
        # Act
        with self._patch_finish() as finish, self._patch_sync():
            result = self._call("finish_recitation_track_upload", self._finish_args(filename="003.mp3"))

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("surah", result["content"][0]["text"])
        finish.assert_not_called()

    def test_finish_upload_where_key_is_another_publishers_should_be_not_found(self) -> None:
        # Act
        with self._patch_finish() as finish, self._patch_sync():
            result = self._call(
                "finish_recitation_track_upload",
                self._finish_args(recitation_id=self.other_recitation.id, key=self._key(2, self.other_recitation)),
            )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("asset_not_found", result["content"][0]["text"])
        finish.assert_not_called()

    def test_finish_upload_where_key_is_not_an_upload_key_should_be_error(self) -> None:
        # Act
        with self._patch_finish() as finish, self._patch_sync():
            result = self._call("finish_recitation_track_upload", self._finish_args(key="media/other/file.mp3"))

        # Assert
        self.assertTrue(result["isError"])
        finish.assert_not_called()

    def test_abort_upload_should_abort_through_the_portal(self) -> None:
        # Act
        with patch.object(
            AssetRecitationAudioTracksDirectUploadService,
            AssetRecitationAudioTracksDirectUploadService.abort_upload.__name__,
            return_value={"aborted": True},
        ) as abort:
            result = self._call("abort_recitation_track_upload", {"key": self._key(2), "upload_id": "upload-1"})

        # Assert
        self.assertFalse(result["isError"], result)
        abort.assert_called_once_with(key=self._key(2), upload_id="upload-1")
        self.assertEqual(
            {
                "publisher": {"id": self.publisher.id, "name": self.publisher.name},
                "key": self._key(2),
                "upload_id": "upload-1",
                "aborted": True,
            },
            result["structuredContent"],
        )

    def test_abort_upload_where_key_is_another_publishers_should_be_not_found(self) -> None:
        # Act
        with patch.object(
            AssetRecitationAudioTracksDirectUploadService,
            AssetRecitationAudioTracksDirectUploadService.abort_upload.__name__,
        ) as abort:
            result = self._call(
                "abort_recitation_track_upload", {"key": self._key(2, self.other_recitation), "upload_id": "u"}
            )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("asset_not_found", result["content"][0]["text"])
        abort.assert_not_called()

    # ---- upload_recitation_timings -------------------------------------------------------------------------

    def test_upload_timings_should_store_ayah_and_word_timings(self) -> None:
        # Arrange
        track = self._track(1)

        # Act
        result = self._call(
            "upload_recitation_timings",
            {"recitation_id": self.recitation.id, "surahs": [self._timing(1, words=True), self._timing(5)]},
        )

        # Assert
        self.assertFalse(result["isError"], result)
        self.assertEqual(2, RecitationAyahTiming.objects.filter(track=track).count())
        self.assertEqual(
            ["بسم", "الله"],
            list(RecitationWordTiming.objects.filter(track=track).order_by("order").values_list("text", flat=True)),
        )
        stats = result["structuredContent"]
        self.assertEqual((2, 2, [5]), (stats["created_total"], stats["words_total"], stats["missing_tracks"]))
        self.assertEqual(self.quality.id, stats["quality_id"])
        self.assertNotIn("synced_file_url", stats)

    def test_upload_timings_where_a_file_is_invalid_should_return_its_error_and_store_nothing(self) -> None:
        # Arrange
        self._track(1)
        self._track(2)

        # Act: the second surah's first ayah ends before it starts.
        result = self._call(
            "upload_recitation_timings",
            {"recitation_id": self.recitation.id, "surahs": [self._timing(1), self._timing(2, end_of_first=-1.0)]},
        )

        # Assert
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertIn("upload_failed", text)
        self.assertIn("surah-002.json", text)
        self.assertIn("end < start", text)
        self.assertFalse(RecitationAyahTiming.objects.exists())

    def test_upload_timings_where_a_surah_repeats_should_return_its_error_and_store_nothing(self) -> None:
        # Arrange
        self._track(1)
        # Both the same file name (surah-001.json) and "1" next to 1 (file-2.json) are caught.
        cases = {"same number": (1, "surah-001.json"), "number as text": ("1", "file-2.json")}

        for label, (second_number, second_name) in cases.items():
            with self.subTest(label):
                # Act
                result = self._call(
                    "upload_recitation_timings",
                    {
                        "recitation_id": self.recitation.id,
                        "surahs": [self._timing(1), {**self._timing(1), "surah_number": second_number}],
                    },
                )

                # Assert
                self.assertTrue(result["isError"])
                self.assertIn(f"{second_name}: surah 1 is also in surah-001.json", result["content"][0]["text"])
                self.assertFalse(RecitationAyahTiming.objects.exists())

    def test_upload_timings_where_text_has_a_lone_surrogate_should_be_an_input_error(self) -> None:
        # Arrange
        self._track(1)

        # Act
        with patch.object(recitation_upload, call_portal.__name__) as portal:
            result = self._call(
                "upload_recitation_timings",
                {"recitation_id": self.recitation.id, "surahs": [{**self._timing(1), "reciter": "\ud800"}]},
            )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("lone surrogate", result["content"][0]["text"])
        portal.assert_not_called()

    def test_upload_timings_where_recitation_is_another_publishers_should_be_not_found(self) -> None:
        # Arrange
        self._track(1, self.other_recitation)

        # Act
        result = self._call(
            "upload_recitation_timings", {"recitation_id": self.other_recitation.id, "surahs": [self._timing(1)]}
        )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("asset_not_found", result["content"][0]["text"])
        self.assertFalse(RecitationAyahTiming.objects.exists())

    def test_upload_timings_where_user_cannot_upload_timings_should_return_portal_403(self) -> None:
        # Arrange
        self._track(1)
        token = self._limited_token(PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        result = self._call(
            "upload_recitation_timings", {"recitation_id": self.recitation.id, "surahs": [self._timing(1)]}, token
        )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("403", result["content"][0]["text"])
        self.assertFalse(RecitationAyahTiming.objects.exists())

    def test_upload_timings_where_no_surah_given_should_be_error(self) -> None:
        # Act
        result = self._call("upload_recitation_timings", {"recitation_id": self.recitation.id, "surahs": []})

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("surahs", result["content"][0]["text"])

    # ---- start_recitation_timings_upload and the timing file upload ---------------------------------------

    def _start_timings(self, **arguments: Any) -> dict[str, Any]:
        result = self._call("start_recitation_timings_upload", {"recitation_id": self.recitation.id, **arguments})
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def _upload_files(self, token: str | None, files: list[tuple[str, Any]], **extra: Any):
        uploads = [
            SimpleUploadedFile(
                name,
                content if isinstance(content, bytes) else json.dumps(content, ensure_ascii=False).encode(),
                content_type="application/json",
            )
            for name, content in files
        ]
        headers = {MCP_TIMING_UPLOAD_HEADER: token} if token is not None else {}
        return self.client.post(MCP_TIMING_UPLOAD_PATH, {"files": uploads}, headers=headers, **extra)

    def _member_connection(self, *permissions: PermissionChoice) -> McpConnection:
        """A connection of a new member of the connection's publisher, whose role has only ``permissions``."""
        user = User.objects.create_user(email=f"member-{secrets.token_hex(4)}@example.com", name="Member")
        PublisherMember.objects.create(
            user=user,
            publisher=self.publisher,
            group=publisher_role(self.publisher, f"Role {user.pk}", PermissionChoice.PORTAL_ACCESS, *permissions),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        return self._connection(user, self.publisher)

    def _grant_token(
        self, connection: McpConnection, recitation: Asset | None = None, publisher: Publisher | None = None
    ) -> str:
        recitation = recitation or self.recitation
        publisher = publisher or self.publisher
        return sign_grant(
            TimingUploadGrant(
                connection_id=connection.pk, publisher_id=publisher.id, recitation_id=recitation.id, quality_id=None
            )
        )

    def _two_publisher_connection(self) -> tuple[McpConnection, str]:
        """A connection granted both publishers the user belongs to, and its bearer token."""
        connection = make_connection(
            user=self.user,
            application=self.application,
            publishers=[self.publisher, self.other_publisher],
            scope=READ_WRITE,
            last_used_at=timezone.now(),
        )
        return connection, self._token(connection)

    def test_start_timings_upload_should_sign_a_grant_for_the_connection_publisher_recitation_and_quality(self) -> None:
        # Act
        result = self._start_timings(quality_id=self.quality.id)

        # Assert
        self.assertEqual(f"https://{API_HOST}{MCP_TIMING_UPLOAD_PATH}", result["upload_url"])
        self.assertEqual(MCP_TIMING_UPLOAD_HEADER, result["header"])
        self.assertEqual(
            TimingUploadGrant(
                connection_id=self.connection.pk,
                publisher_id=self.publisher.id,
                recitation_id=self.recitation.id,
                quality_id=self.quality.id,
            ),
            read_grant(result["upload_token"]),
        )
        self.assertEqual(
            (MCP_UPLOAD_URL_SECONDS, MCP_TIMING_MAX_SURAHS, MCP_TIMING_UPLOAD_MAX_BYTES),
            (result["expires_in_seconds"], result["max_files_per_request"], result["max_bytes_per_request"]),
        )
        # A ready command: the model fills in file paths, never file contents.
        self.assertIn(f"-H '{MCP_TIMING_UPLOAD_HEADER}: {result['upload_token']}'", result["next_step"])
        self.assertIn(f"'{result['upload_url']}'", result["next_step"])

    def test_start_timings_upload_where_quality_is_omitted_should_sign_the_current_default(self) -> None:
        # Arrange: a second quality becomes the default after signing; the token keeps the first.
        self._track(1)
        result = self._start_timings()
        other = baker.make(RecitationQuality, asset=self.recitation, is_default=False)
        RecitationQuality.objects.filter(pk=self.quality.pk).update(is_default=False)
        RecitationQuality.objects.filter(pk=other.pk).update(is_default=True)

        # Act
        response = self._upload_files(result["upload_token"], [("001.json", self._timing(1))])

        # Assert
        self.assertEqual(self.quality.id, result["quality_id"])
        self.assertEqual(self.quality.id, read_grant(result["upload_token"]).quality_id)
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(self.quality.id, response.json()["quality_id"])

    def test_start_timings_upload_where_recitation_or_quality_is_not_the_publishers_should_be_not_found(self) -> None:
        # Arrange
        other_quality = self.other_recitation.recitation_qualities.get(is_default=True)
        cases = {
            "another publisher's recitation": ({"recitation_id": self.other_recitation.id}, "asset_not_found"),
            "another recitation's quality": (
                {"recitation_id": self.recitation.id, "quality_id": other_quality.id},
                "quality_not_found",
            ),
        }

        for label, (arguments, error_name) in cases.items():
            with self.subTest(label):
                # Act
                result = self._call("start_recitation_timings_upload", arguments)

                # Assert: refused before any token exists.
                self.assertTrue(result["isError"])
                self.assertIn(error_name, result["content"][0]["text"])
                self.assertNotIn("structuredContent", result)

    def test_timing_file_upload_should_store_the_files_as_the_portal_does(self) -> None:
        # Arrange
        track = self._track(1)
        token = self._start_timings()["upload_token"]

        # Act
        response = self._upload_files(token, [("001.json", self._timing(1, words=True)), ("005.json", self._timing(5))])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("no-store", response["Cache-Control"])
        stats = response.json()
        self.assertEqual((2, 2, [5]), (stats["created_total"], stats["words_total"], stats["missing_tracks"]))
        self.assertEqual((self.recitation.id, self.quality.id), (stats["asset_id"], stats["quality_id"]))
        self.assertNotIn("synced_file_url", stats)
        self.assertEqual({"id": self.publisher.id, "name": self.publisher.name}, stats["publisher"])
        self.assertEqual(2, RecitationAyahTiming.objects.filter(track=track).count())
        self.assertEqual(
            ["بسم", "الله"],
            list(RecitationWordTiming.objects.filter(track=track).order_by("order").values_list("text", flat=True)),
        )
        audit = McpToolCall.objects.get(tool=MCP_TIMING_UPLOAD_AUDIT_NAME)
        self.assertEqual(
            (self.connection.pk, self.user.pk, self.publisher.pk, self.publisher.pk, True, 200),
            (
                audit.connection_id,
                audit.user_id,
                audit.publisher_id,
                audit.requested_publisher_id,
                audit.ok,
                audit.status,
            ),
        )
        self.assertEqual(64, len(audit.args_sha256))

    def test_timing_file_upload_where_a_file_is_invalid_should_return_its_error_and_store_nothing(self) -> None:
        # Arrange
        self._track(1)
        self._track(2)
        token = self._start_timings()["upload_token"]

        # Act: the second surah's first ayah ends before it starts.
        response = self._upload_files(
            token, [("001.json", self._timing(1)), ("002.json", self._timing(2, end_of_first=-1.0))]
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        body = response.json()
        self.assertEqual("upload_failed", body["error_name"])
        # As a publisher tool's error: the publisher's name first.
        self.assertTrue(body["message"].startswith(f"{self.publisher.name}: "), body["message"])
        self.assertTrue(any(error.startswith("002.json") and "end < start" in error for error in body["file_errors"]))
        self.assertFalse(RecitationAyahTiming.objects.exists())
        audit = McpToolCall.objects.get(tool=MCP_TIMING_UPLOAD_AUDIT_NAME)
        self.assertEqual((False, 400), (audit.ok, audit.status))

    def test_timing_file_upload_where_token_is_missing_forged_or_expired_should_be_unauthorized(self) -> None:
        # Arrange
        self._track(1)
        token = self._start_timings()["upload_token"]
        payload = [self.connection.pk, self.publisher.id, self.recitation.id, None]
        cases = {
            "missing": (None, None),
            # Signed before grants named their publisher: refused, and expired within the hour anyway.
            "old shape without the publisher": (
                signing.dumps([self.connection.pk, self.recitation.id, None], salt="fanar.mcp.timing-files"),
                None,
            ),
            "not a token": ("not-a-token", None),
            "altered": (token[:-1] + ("A" if token[-1] != "A" else "B"), None),
            "signed for something else": (signing.dumps(payload, salt="another-salt"), None),
            "expired": (token, timezone.now() + datetime.timedelta(seconds=MCP_UPLOAD_URL_SECONDS + 1)),
        }

        for label, (sent, now) in cases.items():
            with self.subTest(label), freeze_time(now or timezone.now()):
                # Act
                response = self._upload_files(sent, [("001.json", self._timing(1))])

                # Assert
                self.assertEqual(401, response.status_code, response.content)
                self.assertEqual("invalid_upload_token", response.json()["error_name"])
        self.assertFalse(RecitationAyahTiming.objects.exists())
        self.assertFalse(McpToolCall.objects.filter(tool=MCP_TIMING_UPLOAD_AUDIT_NAME).exists())

    def test_timing_file_upload_where_connection_is_no_longer_valid_should_be_unauthorized(self) -> None:
        # Arrange: the checks run at upload time, not only when the token was signed.
        self._track(1)
        cases = {
            "connection revoked": lambda c: McpConnection.objects.filter(pk=c.pk).update(revoked_at=timezone.now()),
            "user deactivated": lambda c: User.objects.filter(pk=c.user_id).update(is_active=False),
            "no longer a member": lambda c: PublisherMember.objects.filter(user_id=c.user_id).delete(),
        }

        for label, invalidate in cases.items():
            with self.subTest(label):
                connection = self._member_connection(*UPLOAD_PERMISSIONS)
                token = self._grant_token(connection)
                invalidate(connection)

                # Act
                response = self._upload_files(token, [("001.json", self._timing(1))])

                # Assert
                self.assertEqual(401, response.status_code, response.content)
                self.assertEqual("invalid_upload_token", response.json()["error_name"])
        self.assertFalse(RecitationAyahTiming.objects.exists())

    def test_timing_file_upload_where_connection_is_read_only_should_be_insufficient_scope(self) -> None:
        # Arrange
        self._track(1)
        token = self._grant_token(self.connection)
        self.connection.scope = MCP_SCOPE_READ
        self.connection.save(update_fields=["scope"])

        # Act
        response = self._upload_files(token, [("001.json", self._timing(1))])

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("insufficient_scope", response.json()["error_name"])
        self.assertFalse(RecitationAyahTiming.objects.exists())

    def test_timing_file_upload_where_recitation_is_another_publishers_should_be_not_found(self) -> None:
        # Arrange: the user is a member of both publishers; only the connection's counts.
        self._track(1, self.other_recitation)
        token = self._grant_token(self.connection, self.other_recitation)

        # Act
        response = self._upload_files(token, [("001.json", self._timing(1))])

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])
        self.assertFalse(RecitationAyahTiming.objects.exists())

    def test_timing_file_upload_where_start_named_the_second_publisher_should_upload_to_it(self) -> None:
        # Arrange: one connection covers both publishers; the start call names the other one.
        connection, token = self._two_publisher_connection()
        track = self._track(1, self.other_recitation)
        self._track(1)
        result = self._call(
            "start_recitation_timings_upload",
            {"publisher_id": self.other_publisher.id, "recitation_id": self.other_recitation.id},
            token,
        )
        self.assertFalse(result["isError"], result)
        upload_token = result["structuredContent"]["upload_token"]

        # Act
        with patch.object(views, call_portal.__name__, wraps=call_portal) as portal:
            response = self._upload_files(upload_token, [("001.json", self._timing(1))])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(self.other_publisher.id, portal.call_args.args[0].publisher.id)
        self.assertEqual(
            {"id": self.other_publisher.id, "name": self.other_publisher.name}, response.json()["publisher"]
        )
        self.assertEqual(2, RecitationAyahTiming.objects.filter(track=track).count())
        self.assertEqual(2, RecitationAyahTiming.objects.count())
        audit = McpToolCall.objects.get(tool=MCP_TIMING_UPLOAD_AUDIT_NAME)
        self.assertEqual(
            (connection.pk, self.other_publisher.id, self.other_publisher.id, True),
            (audit.connection_id, audit.publisher_id, audit.requested_publisher_id, audit.ok),
        )

    def test_timing_file_upload_where_grants_publisher_was_lost_after_start_should_be_permission_denied(self) -> None:
        # Arrange: the user keeps the first publisher, so the connection itself is still valid.
        connection, token = self._two_publisher_connection()
        self._track(1, self.other_recitation)
        result = self._call(
            "start_recitation_timings_upload",
            {"publisher_id": self.other_publisher.id, "recitation_id": self.other_recitation.id},
            token,
        )
        upload_token = result["structuredContent"]["upload_token"]
        PublisherMember.objects.filter(user=self.user, publisher=self.other_publisher).delete()

        # Act
        with patch.object(views, call_portal.__name__) as portal:
            response = self._upload_files(upload_token, [("001.json", self._timing(1))])

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        body = response.json()
        self.assertEqual("permission_denied", body["error_name"])
        self.assertEqual(LOST_ACCESS_MESSAGE % {"name": self.other_publisher.name}, body["message"])
        portal.assert_not_called()
        self.assertFalse(RecitationAyahTiming.objects.exists())
        audit = McpToolCall.objects.get(tool=MCP_TIMING_UPLOAD_AUDIT_NAME)
        self.assertEqual(
            (connection.pk, None, self.other_publisher.id, False, 403),
            (audit.connection_id, audit.publisher_id, audit.requested_publisher_id, audit.ok, audit.status),
        )

    def test_timing_file_upload_where_grants_publisher_is_outside_the_connection_should_be_permission_denied(
        self,
    ) -> None:
        # Arrange: a grant naming a publisher the connection was never granted (the user belongs to it).
        self._track(1, self.other_recitation)
        token = self._grant_token(self.connection, self.other_recitation, self.other_publisher)

        # Act
        response = self._upload_files(token, [("001.json", self._timing(1))])

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self.assertNotIn(self.other_publisher.name, response.json()["message"])
        self.assertFalse(RecitationAyahTiming.objects.exists())
        audit = McpToolCall.objects.get(tool=MCP_TIMING_UPLOAD_AUDIT_NAME)
        self.assertEqual((None, self.other_publisher.id), (audit.publisher_id, audit.requested_publisher_id))

    def test_timing_file_upload_where_user_cannot_upload_timings_should_return_portal_403(self) -> None:
        # Arrange
        self._track(1)
        token = self._grant_token(self._member_connection(PermissionChoice.PORTAL_READ_RECITATION))

        # Act
        response = self._upload_files(token, [("001.json", self._timing(1))])

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self.assertFalse(RecitationAyahTiming.objects.exists())

    def test_timing_file_upload_where_body_is_over_the_cap_should_be_refused_before_reading(self) -> None:
        # Arrange
        token = self._start_timings()["upload_token"]

        # Act
        with patch.object(views, call_portal.__name__) as portal:
            response = self._upload_files(
                token, [("001.json", self._timing(1))], CONTENT_LENGTH=str(MCP_TIMING_UPLOAD_MAX_BYTES + 1)
            )

        # Assert
        self.assertEqual(413, response.status_code, response.content)
        self.assertEqual("upload_too_large", response.json()["error_name"])
        portal.assert_not_called()

    def test_timing_file_upload_where_more_files_than_the_portal_takes_should_be_bad_request(self) -> None:
        # Arrange
        token = self._start_timings()["upload_token"]
        files = [
            (f"{number:03}.json", self._timing(number % 114 + 1))
            for number in range(settings.DATA_UPLOAD_MAX_NUMBER_FILES + 1)
        ]

        # Act
        with patch.object(views, call_portal.__name__) as portal:
            response = self._upload_files(token, files)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("too_many_files", response.json()["error_name"])
        portal.assert_not_called()

    def test_timing_file_upload_where_no_files_are_sent_should_be_bad_request(self) -> None:
        # Arrange
        token = self._start_timings()["upload_token"]

        # Act
        response = self._upload_files(token, [])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("no_files", response.json()["error_name"])

    def test_timing_file_upload_where_rate_limited_should_be_too_many_requests(self) -> None:
        # Arrange
        token = self._start_timings()["upload_token"]

        # Act
        with patch.object(views, allow_call.__name__, return_value=17) as throttle:
            response = self._upload_files(token, [("001.json", self._timing(1))])

        # Assert
        self.assertEqual(429, response.status_code, response.content)
        self.assertEqual(("rate_limited", "17"), (response.json()["error_name"], response["Retry-After"]))
        throttle.assert_called_once_with(self.connection.pk, is_write=True)

    def test_timing_file_upload_where_request_is_not_a_plain_post_should_be_refused(self) -> None:
        # Arrange
        token = self._start_timings()["upload_token"]

        with self.subTest("GET"):
            # Act
            response = self.client.get(MCP_TIMING_UPLOAD_PATH, headers={MCP_TIMING_UPLOAD_HEADER: token})

            # Assert
            self.assertEqual((405, "POST"), (response.status_code, response["Allow"]))
        with self.subTest("foreign Origin"):
            # Act: CORS allows every origin, so a page could POST here; it never gets past this check.
            response = self._upload_files(token, [("001.json", self._timing(1))], HTTP_ORIGIN="https://evil.example")

            # Assert
            self.assertEqual(403, response.status_code, response.content)
            self.assertEqual("origin_not_allowed", response.json()["error_name"])
        with self.subTest("MCP off"), override_settings(MCP_ENABLED=False):
            # Act
            response = self._upload_files(token, [("001.json", self._timing(1))])

            # Assert
            self.assertEqual(404, response.status_code)

    def test_timing_file_upload_query_budget(self) -> None:
        # Arrange: twin recitations, one through the portal, one through the upload.
        twin = self._recitation(self.publisher)
        self._track(1, twin)
        self._track(1)
        token = self._start_timings()["upload_token"]
        files = [("001.json", self._timing(1, words=True))]
        ctx = self._ctx()
        cache.clear()
        with CaptureQueriesContext(db_connection) as portal_queries:
            portal = call_portal(
                ctx,
                "POST",
                "/portal/timing/upload/",
                body={"asset_id": twin.id},
                files={"files": [(name, json.dumps(content).encode()) for name, content in files]},
            )
            self.assertEqual(200, portal.status, portal.data)
        cache.clear()

        # Act
        with CaptureQueriesContext(db_connection) as upload_queries:
            response = self._upload_files(token, files)

        # Assert: the portal's queries + the connection check + the publisher check + the audit insert.
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(len(portal_queries) + 3, len(upload_queries))

    # ---- performance (§3) ----------------------------------------------------------------------------------

    def _assert_budget(
        self, name: str, arguments: dict, portal_calls: list[tuple[str, str, dict, Any]], extra: int
    ) -> None:
        """The tool costs the portal calls' queries + MCP auth (token, connection) + resolving the call's publisher
        + the audit insert + ``extra``."""
        cache.clear()
        ctx = self._ctx()
        with CaptureQueriesContext(db_connection) as portal_queries:
            for method, path, body, files in portal_calls:
                portal = call_portal(ctx, method, path, body=body, files=files)
                self.assertLess(portal.status, 300, portal.data)
        cache.clear()
        with CaptureQueriesContext(db_connection) as tool_queries:
            result = self._call(name, arguments)
        self.assertFalse(result["isError"], result)
        self.assertEqual(len(portal_queries) + 4 + extra, len(tool_queries), name)

    def test_each_upload_tool_query_budget(self) -> None:
        # Arrange
        start_body = {"asset_id": self.recitation.id, "filename": "002.mp3", "quality_id": None}
        finish_args = self._finish_args()
        finish_body = {
            "asset_id": self.recitation.id,
            "filename": "002.mp3",
            "key": self._key(2),
            "upload_id": "upload-1",
            "parts": [{"ETag": '"etag-1"', "PartNumber": 1}, {"ETag": '"etag-2"', "PartNumber": 2}],
            "quality_id": self.quality.id,
        }
        twin = self._recitation(self.publisher)
        # Surah 1 tracks for the timing uploads of both twins.
        self._track(1, twin)
        self._track(1)
        timing_file = {"files": [("surah-001.json", json.dumps(self._timing(1)).encode())]}

        with (
            self._patch_start(),
            self._patch_sign(),
            self._patch_finish(),
            self._patch_sync(),
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.abort_upload.__name__,
                return_value={"aborted": True},
            ),
        ):
            with self.subTest(tool="create_recitation"):
                # Act / Assert: twin recitations, one through the portal, one as the tool.
                # Explicit slugs: the twins' names would make the same slug, and the second would pay for a suffix.
                body = {**self._create_args(slug="recitation-portal-twin"), "publisher_id": self.publisher.id}
                self._assert_budget(
                    "create_recitation",
                    self._create_args(slug="recitation-tool-twin"),
                    [("POST", "/portal/recitations/", body, None)],
                    0,
                )
            with self.subTest(tool="start_recitation_track_upload"):
                # Signing the parts costs no query.
                self._assert_budget(
                    "start_recitation_track_upload",
                    {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": 20 * MIB},
                    [("POST", "/portal/recitation-tracks/uploads/start/", start_body, None)],
                    0,
                )
            with self.subTest(tool="finish_recitation_track_upload"):
                self._assert_budget(
                    "finish_recitation_track_upload",
                    finish_args,
                    [("POST", "/portal/recitation-tracks/uploads/finish/", finish_body, None)],
                    0,
                )
            with self.subTest(tool="abort_recitation_track_upload"):
                abort_body = {"key": self._key(2), "upload_id": "upload-1"}
                self._assert_budget(
                    "abort_recitation_track_upload",
                    abort_body,
                    [("POST", "/portal/recitation-tracks/uploads/abort/", abort_body, None)],
                    0,
                )
            with self.subTest(tool="upload_recitation_timings"):
                self._assert_budget(
                    "upload_recitation_timings",
                    {"recitation_id": self.recitation.id, "surahs": [self._timing(1)]},
                    [("POST", "/portal/timing/upload/", {"asset_id": twin.id}, timing_file)],
                    0,
                )
            with self.subTest(tool="start_recitation_timings_upload"):
                # The publisher's recitation and its default quality, then signing (no query).
                self._assert_budget("start_recitation_timings_upload", {"recitation_id": self.recitation.id}, [], 2)
            with self.subTest(tool="start_recitation_track_upload (replace)"):
                # Only the portal's start, which lets the upload begin although the surah has a draft track.
                self._track(2)
                self._track(2, twin)
                self._assert_budget(
                    "start_recitation_track_upload",
                    {"recitation_id": self.recitation.id, "filename": "002.mp3", "size_bytes": MIB, "replace": True},
                    [
                        (
                            "POST",
                            "/portal/recitation-tracks/uploads/start/",
                            {**start_body, "asset_id": twin.id, "replace": True},
                            None,
                        )
                    ],
                    0,
                )
