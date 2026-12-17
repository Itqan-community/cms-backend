from unittest.mock import patch

from django.test import override_settings
from model_bakery import baker

from apps.content.api.portal import recitation_tracks_upload
from apps.content.api.portal.recitation_tracks_upload import (
    AssetRecitationAudioTracksDirectUploadService,
    sync_asset_recitations_json_file,
)
from apps.content.models import (
    Asset,
    CategoryChoice,
    Qiraah,
    RecitationQuality,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.core.ninja_utils.errors import ItqanError
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.users.models import User


class RecitationTracksUploadAPITest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create_user(
            email="staff@example.com",
            name="Staff User",
            is_staff=True,
        )
        self.non_staff_user = User.objects.create_user(
            email="user@example.com",
            name="Regular User",
            is_staff=False,
        )

        self.publisher = baker.make(Publisher, name="Portal Publisher")
        self.member_publisher = baker.make(Publisher, name="Member Publisher")
        self.publisher_member = baker.make(
            PublisherMember,
            publisher=self.member_publisher,
            user=self.non_staff_user,
            group=baker.make("auth.Group", name="Recitation uploader"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.reciter = baker.make(Reciter, name="Portal Reciter")
        self.qiraah = baker.make(Qiraah, name="Portal Qiraah")
        self.riwayah = baker.make(Riwayah, name="Portal Riwayah", qiraah=self.qiraah)

        self.recitation_asset = baker.make(
            Asset,
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=self.reciter,
            qiraah=self.qiraah,
            riwayah=self.riwayah,
            name="Portal Recitation",
        )
        self.upload_quality = self.recitation_asset.recitation_qualities.get(is_default=True)
        self.upload_key = (
            f"uploads/assets/{self.recitation_asset.id}/recitations/{self.upload_quality.id}/002-0123456789ab.mp3"
        )

        self.non_recitation_asset = baker.make(
            Asset,
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.MUSHAF,
            reciter=None,
            qiraah=None,
            riwayah=None,
            name="Portal Mushaf",
        )

        self.existing_track = baker.make(
            RecitationSurahTrack,
            asset=self.recitation_asset,
            quality=self.recitation_asset.recitation_qualities.get(is_default=True),
            surah_number=1,
            audio_file=f"uploads/assets/{self.recitation_asset.id}/recitations/001.mp3",
            original_filename="001.mp3",
        )

    def test_validate_upload_where_all_files_are_new_should_return_valid(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {"asset_id": self.recitation_asset.id, "filenames": ["002.mp3", "003.mp3"]},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("valid", body["status"])
        self.assertEqual("All files are valid and ready to upload.", body["message"])
        self.assertEqual(
            [
                {"filename": "002.mp3", "status": "valid"},
                {"filename": "003.mp3", "status": "valid"},
            ],
            body["files"],
        )

    def test_validate_upload_where_reader_arabic_should_return_the_message_in_arabic(self):
        # Arrange
        self.authenticate_user(self.staff_user, language="ar")
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {"asset_id": self.recitation_asset.id, "filenames": ["002.mp3"]},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("كل الملفات صالحة وجاهزة للرفع.", response.json()["message"])

    def test_validate_upload_where_mix_of_new_existing_and_invalid_should_return_invalid(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {
                "asset_id": self.recitation_asset.id,
                "filenames": ["002.mp3", "001.mp3", "bad.mp3", "002.mp3"],
            },
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("invalid", body["status"])
        self.assertEqual(
            "Some files are invalid (either for naming or extension or duplication). Fix them and try again.",
            body["message"],
        )
        self.assertEqual(
            [
                {"filename": "002.mp3", "status": "valid"},
                {"filename": "001.mp3", "status": "skip"},
                {"filename": "bad.mp3", "status": "invalid"},
                {"filename": "002.mp3", "status": "invalid"},
            ],
            body["files"],
        )

    def test_validate_upload_where_filename_extension_is_not_mp3_should_return_invalid(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {"asset_id": self.recitation_asset.id, "filenames": ["002.wav"]},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("invalid", body["status"])
        self.assertEqual(
            "Some files are invalid (either for naming or extension or duplication). Fix them and try again.",
            body["message"],
        )
        self.assertEqual(
            [{"filename": "002.wav", "status": "invalid"}],
            body["files"],
        )

    def test_validate_upload_where_all_files_exist_should_return_invalid(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {"asset_id": self.recitation_asset.id, "filenames": ["001.mp3"]},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("invalid", body["status"])
        self.assertEqual(
            "All submitted files already have uploaded tracks. No new files to upload.",
            body["message"],
        )

    def test_validate_upload_where_empty_list_should_return_invalid(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {"asset_id": self.recitation_asset.id, "filenames": []},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("invalid", body["status"])
        self.assertEqual([], body["files"])

    def test_validate_upload_where_asset_not_found_should_return_404(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {"asset_id": 999999, "filenames": ["001.mp3"]},
            format="json",
        )

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_validate_upload_where_unauthenticated_should_return_401(self):
        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {"asset_id": self.recitation_asset.id, "filenames": ["001.mp3"]},
            format="json",
        )

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_error", response.json()["error_name"])

    def test_validate_upload_where_user_lacks_permission_should_return_403(self):
        # Arrange
        self.authenticate_user(self.non_staff_user)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/validate-upload/",
            {"asset_id": self.recitation_asset.id, "filenames": ["001.mp3"]},
            format="json",
        )

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])

    def test_upload_endpoints_where_asset_belongs_to_another_publisher_should_return_asset_not_found(self):
        # Arrange
        # The user has the global permission but belongs only to member_publisher;
        # recitation_asset belongs to a different publisher.
        self.authenticate_user(self.non_staff_user)
        self.give_permission(self.non_staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        requests = [
            (
                "/portal/recitation-tracks/validate-upload/",
                {"asset_id": self.recitation_asset.id, "filenames": ["002.mp3"]},
            ),
            (
                "/portal/recitation-tracks/uploads/start/",
                {"asset_id": self.recitation_asset.id, "filename": "002.mp3"},
            ),
            (
                "/portal/recitation-tracks/uploads/sign-part/",
                {"key": self.upload_key, "upload_id": "foreign-upload", "part_number": 1},
            ),
            (
                "/portal/recitation-tracks/uploads/finish/",
                {
                    "asset_id": self.recitation_asset.id,
                    "filename": "002.mp3",
                    "key": self.upload_key,
                    "upload_id": "foreign-upload",
                    "parts": [{"ETag": '"etag-1"', "PartNumber": 1}],
                },
            ),
            (
                "/portal/recitation-tracks/uploads/abort/",
                {"key": self.upload_key, "upload_id": "foreign-upload"},
            ),
        ]

        # Act
        with (
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.start_upload.__name__,
            ) as start_upload,
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.sign_part.__name__,
            ) as sign_part,
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.finish_upload.__name__,
            ) as finish_upload,
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.abort_upload.__name__,
            ) as abort_upload,
        ):
            for url, payload in requests:
                with self.subTest(url=url):
                    response = self.client.post(url, payload, format="json")

                    # Assert
                    self.assertEqual(404, response.status_code, response.content)
                    self.assertEqual("asset_not_found", response.json()["error_name"])

        # Assert
        start_upload.assert_not_called()
        sign_part.assert_not_called()
        finish_upload.assert_not_called()
        abort_upload.assert_not_called()

    def test_start_upload_should_delegate_to_service(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        with patch(
            "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService.start_upload",
            return_value={
                "key": "uploads/assets/1/recitations/002.mp3",
                "uploadId": "upload-123",
                "qualityId": self.recitation_asset.recitation_qualities.get(is_default=True).id,
                "contentType": "audio/mpeg",
                "surahNumber": 2,
            },
        ) as start_upload:
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/start/",
                {
                    "asset_id": self.recitation_asset.id,
                    "filename": "002.mp3",
                    "duration_ms": 1000,
                    "size_bytes": 1024,
                },
                format="json",
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            {
                "key": "uploads/assets/1/recitations/002.mp3",
                "upload_id": "upload-123",
                "content_type": "audio/mpeg",
                "surah_number": 2,
                "quality_id": self.recitation_asset.recitation_qualities.get(is_default=True).id,
                "replaces_track_id": None,
            },
            response.json(),
        )
        start_upload.assert_called_once_with(
            asset_id=self.recitation_asset.id, filename="002.mp3", quality_id=None, replace=False
        )

    def test_start_upload_where_service_raises_should_propagate_itqan_error(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_CREATE_RECITATION)

        with patch(
            "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService.start_upload",
            side_effect=ItqanError("duplicate_track", "Track already exists", status_code=409),
        ):
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/start/",
                {"asset_id": self.recitation_asset.id, "filename": "001.mp3"},
                format="json",
            )

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("duplicate_track", response.json()["error_name"])

    @override_settings(CLOUDFLARE_R2_ENDPOINT="")
    def test_start_upload_where_storage_is_not_configured_should_return_503_with_message(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        tracks_before = RecitationSurahTrack.objects.count()

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/uploads/start/",
            {"asset_id": self.recitation_asset.id, "filename": "002.mp3"},
            format="json",
        )

        # Assert
        self.assertEqual(503, response.status_code, response.content)
        self.assertEqual("upload_storage_unavailable", response.json()["error_name"])
        self.assertEqual(
            "File storage is not set up on this server, so audio files cannot be uploaded.",
            response.json()["message"],
        )
        self.assertEqual(tracks_before, RecitationSurahTrack.objects.count())

    def test_sign_part_should_return_presigned_url(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        with patch(
            "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService.sign_part",
            return_value={"url": "https://example.test/presigned"},
        ) as sign_part:
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/sign-part/",
                {"key": self.upload_key, "upload_id": "upload-123", "part_number": 1},
                format="json",
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({"url": "https://example.test/presigned"}, response.json())
        sign_part.assert_called_once_with(
            key=self.upload_key,
            upload_id="upload-123",
            part_number=1,
        )

    def test_finish_upload_should_delegate_to_service(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        with patch(
            "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService.finish_upload",
            return_value={
                "trackId": 55,
                "qualityId": self.recitation_asset.recitation_qualities.get(is_default=True).id,
                "assetId": self.recitation_asset.id,
                "surahNumber": 2,
                "sizeBytes": 777,
                "finishedAt": "2026-04-08T12:00:00+03:00",
                "key": "uploads/assets/1/recitations/002.mp3",
            },
        ) as finish_upload:
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/finish/",
                {
                    "asset_id": self.recitation_asset.id,
                    "filename": "002.mp3",
                    "key": self.upload_key,
                    "upload_id": "upload-123",
                    "parts": [{"ETag": '"etag-1"', "PartNumber": 1}],
                    "duration_ms": 2000,
                    "size_bytes": 777,
                },
                format="json",
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(55, response.json()["track_id"])
        self.assertEqual(self.recitation_asset.id, response.json()["asset_id"])
        self.assertEqual(2, response.json()["surah_number"])
        self.assertEqual(777, response.json()["size_bytes"])
        finish_upload.assert_called_once_with(
            key=self.upload_key,
            upload_id="upload-123",
            parts=[{"ETag": '"etag-1"', "PartNumber": 1}],
            asset_id=self.recitation_asset.id,
            filename="002.mp3",
            duration_ms=2000,
            size_bytes=777,
            quality_id=self.upload_quality.id,  # the key's quality, not the request's
            generation_bitrates_kbps=[],
            allow_replace=True,
        )

    def test_finish_upload_where_body_quality_or_surah_differs_from_key_should_return_400_and_finish_nothing(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        other_quality = baker.make(RecitationQuality, asset=self.recitation_asset, name="Other", slug="other")
        cases = {
            "quality": {"filename": "002.mp3", "quality_id": other_quality.id},
            "surah": {"filename": "003.mp3"},
        }
        for label, mismatch in cases.items():
            with (
                self.subTest(label),
                patch(
                    "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService.finish_upload"
                ) as finish_upload,
            ):
                # Act
                response = self.client.post(
                    "/portal/recitation-tracks/uploads/finish/",
                    {
                        "asset_id": self.recitation_asset.id,
                        "key": self.upload_key,
                        "upload_id": "upload-123",
                        "parts": [{"ETag": '"etag-1"', "PartNumber": 1}],
                        **mismatch,
                    },
                    format="json",
                )

                # Assert
                self.assertEqual(400, response.status_code, response.content)
                self.assertEqual("upload_key_mismatch", response.json()["error_name"])
                finish_upload.assert_not_called()

    def test_upload_where_replacing_without_delete_permission_should_return_403_and_call_nothing(self):
        # Arrange: may upload, may not delete, so may not replace.
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        service = "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService"
        calls = {
            "start": ({"asset_id": self.recitation_asset.id, "filename": "002.mp3", "replace": True}, "start_upload"),
            "finish": (
                {
                    "asset_id": self.recitation_asset.id,
                    "filename": "002.mp3",
                    # Started as a replacement of track 41.
                    "key": self.upload_key.replace(".mp3", "-r41-abcdef012345.mp3"),
                    "upload_id": "upload-123",
                    "parts": [{"ETag": '"etag-1"', "PartNumber": 1}],
                },
                "finish_upload",
            ),
        }
        for step, (body, method) in calls.items():
            with self.subTest(step), patch(f"{service}.{method}") as service_call:
                # Act
                response = self.client.post(f"/portal/recitation-tracks/uploads/{step}/", body, format="json")

                # Assert
                self.assertEqual(403, response.status_code, response.content)
                service_call.assert_not_called()

    def test_finish_upload_where_duration_does_not_fit_the_column_should_return_400_and_finish_nothing(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        with patch(
            "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService.finish_upload"
        ) as finish_upload:
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/finish/",
                {
                    "asset_id": self.recitation_asset.id,
                    "filename": "002.mp3",
                    "key": self.upload_key,
                    "upload_id": "upload-123",
                    "parts": [{"ETag": '"etag-1"', "PartNumber": 1}],
                    "duration_ms": 2**31,
                },
                format="json",
            )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("validation_error", response.json()["error_name"])
        finish_upload.assert_not_called()

    def test_finish_upload_where_key_names_a_track_and_user_may_delete_should_return_it_and_clear_caches(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)
        generated_quality = baker.make(RecitationQuality, asset=self.recitation_asset, name="64k", slug="64k")
        with (
            patch(
                "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService.finish_upload",
                return_value={
                    "trackId": 56,
                    "qualityId": self.upload_quality.id,
                    "assetId": self.recitation_asset.id,
                    "surahNumber": 2,
                    "sizeBytes": 777,
                    "finishedAt": "2026-04-08T12:00:00+03:00",
                    "key": self.upload_key,
                    "replacedTrackIds": [41],
                    # The draft's own quality and the quality of one of its generated copies.
                    "replacedQualityIds": [self.upload_quality.id, generated_quality.id],
                },
            ) as finish_upload,
            patch("apps.content.api.portal.recitation_tracks_upload.invalidate_recitation_quality_cache") as invalidate,
        ):
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/finish/",
                {
                    "asset_id": self.recitation_asset.id,
                    "filename": "002.mp3",
                    "key": self.upload_key.replace(".mp3", "-r41-abcdef012345.mp3"),
                    "upload_id": "upload-123",
                    "parts": [{"ETag": '"etag-1"', "PartNumber": 1}],
                },
                format="json",
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(41, response.json()["replaced_track_id"])
        self.assertEqual(
            self.upload_key.replace(".mp3", "-r41-abcdef012345.mp3"), finish_upload.call_args.kwargs["key"]
        )
        self.assertEqual(
            {self.upload_quality.id, generated_quality.id}, {call.args[1].id for call in invalidate.call_args_list}
        )

    def test_finish_upload_where_the_json_rebuild_fails_should_still_return_the_saved_track(self):
        # Arrange: the track is committed by then; a failed rebuild is queued again, not reported as failure.
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        module = "apps.content.api.portal.recitation_tracks_upload"
        with (
            patch(
                f"{module}.AssetRecitationAudioTracksDirectUploadService.finish_upload",
                return_value={
                    "trackId": 56,
                    "qualityId": self.upload_quality.id,
                    "assetId": self.recitation_asset.id,
                    "surahNumber": 2,
                    "sizeBytes": 777,
                    "finishedAt": "2026-04-08T12:00:00+03:00",
                    "key": self.upload_key,
                },
            ),
            patch(f"{module}.{sync_asset_recitations_json_file.__name__}", side_effect=RuntimeError("storage down")),
            patch(f"{module}.sync_recitations_json_task") as task,
        ):
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/finish/",
                {
                    "asset_id": self.recitation_asset.id,
                    "filename": "002.mp3",
                    "key": self.upload_key,
                    "upload_id": "upload-123",
                    "parts": [{"ETag": '"etag-1"', "PartNumber": 1}],
                },
                format="json",
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(56, response.json()["track_id"])
        task.delay.assert_called_once_with(asset_id=self.recitation_asset.id, quality_id=self.upload_quality.id)

    def test_finish_upload_where_upload_succeeds_should_sync_recitations_json_file(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        with (
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.finish_upload.__name__,
                return_value={
                    "trackId": 55,
                    "qualityId": self.recitation_asset.recitation_qualities.get(is_default=True).id,
                    "assetId": self.recitation_asset.id,
                    "surahNumber": 2,
                    "sizeBytes": 777,
                    "finishedAt": "2026-04-08T12:00:00+03:00",
                    "key": "uploads/assets/1/recitations/002.mp3",
                },
            ),
            patch.object(
                recitation_tracks_upload,
                sync_asset_recitations_json_file.__name__,
            ) as sync_json,
        ):
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/finish/",
                {
                    "asset_id": self.recitation_asset.id,
                    "filename": "002.mp3",
                    "key": self.upload_key,
                    "upload_id": "upload-123",
                    "parts": [{"ETag": '"etag-1"', "PartNumber": 1}],
                    "duration_ms": 2000,
                    "size_bytes": 777,
                },
                format="json",
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        sync_json.assert_called_once_with(
            self.recitation_asset.id,
            quality_id=self.recitation_asset.recitation_qualities.get(is_default=True).id,
        )

    def test_abort_upload_should_return_aborted_payload(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        with patch(
            "apps.content.api.portal.recitation_tracks_upload.AssetRecitationAudioTracksDirectUploadService.abort_upload",
            return_value={"aborted": True},
        ) as abort_upload:
            # Act
            response = self.client.post(
                "/portal/recitation-tracks/uploads/abort/",
                {"key": self.upload_key, "upload_id": "upload-123"},
                format="json",
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            {"key": self.upload_key, "upload_id": "upload-123", "aborted": True},
            response.json(),
        )
        abort_upload.assert_called_once_with(
            key=self.upload_key,
            upload_id="upload-123",
        )

    def test_upload_endpoints_where_unauthenticated_should_return_401(self):
        # Act
        response = self.client.post(
            "/portal/recitation-tracks/uploads/sign-part/",
            {"key": "uploads/assets/1/recitations/002.mp3", "upload_id": "upload-123", "part_number": 1},
            format="json",
        )

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_error", response.json()["error_name"])

    def test_admin_uploads_start_view_should_still_work(self):
        # Arrange
        self.client.force_login(self.staff_user)

        with patch(
            "apps.content.admin.AssetRecitationAudioTracksDirectUploadService.start_upload",
            return_value={
                "key": "uploads/assets/1/recitations/002.mp3",
                "uploadId": "legacy-upload-1",
                "contentType": "audio/mpeg",
                "surahNumber": 2,
                "assetId": self.recitation_asset.id,
                "filename": "002.mp3",
            },
        ) as start_upload:
            # Act
            response = self.client.post(
                "/django-admin/content/asset/uploads/start/",
                data={"assetId": self.recitation_asset.id, "filename": "002.mp3"},
                format="json",
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("legacy-upload-1", response.json()["uploadId"])
        # The Django admin upload view has no quality picker; it omits quality_id and
        # the service falls back to the asset's default quality.
        start_upload.assert_called_once_with(asset_id=self.recitation_asset.id, filename="002.mp3")
