import json

from django.core.files.uploadedfile import SimpleUploadedFile
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetVersion,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.content.tests.served_tracks import serve_quality
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.users.models import User

URL = "/portal/timing/upload/"


def make_timing_file(surah_number: int, ayahs: list[dict] | None = None) -> SimpleUploadedFile:
    """Build a valid timing JSON file for the given surah."""
    if ayahs is None:
        ayahs = [
            {"ayah_number": 1, "start": 0.0, "end": 5.0},
            {"ayah_number": 2, "start": 5.0, "end": 10.0},
        ]
    payload = json.dumps({"surah_id": surah_number, "ayahs": ayahs}).encode("utf-8")
    return SimpleUploadedFile(
        name=f"{surah_number:03d}.json",
        content=payload,
        content_type="application/json",
    )


class TimingUploadBaseTest(BaseTestCase):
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

        self.publisher = baker.make(Publisher, name="Test Publisher")
        self.member_publisher = baker.make(Publisher, name="Timing Member Publisher")
        self.publisher_member = baker.make(
            PublisherMember,
            publisher=self.member_publisher,
            user=self.non_staff_user,
            group=baker.make("auth.Group", name="Timing uploader"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.reciter = baker.make(Reciter, name="Test Reciter", slug="test-reciter")
        self.qiraah = baker.make(Qiraah, name="Test Qiraah")
        self.riwayah = baker.make(Riwayah, name="Test Riwayah", qiraah=self.qiraah)

        self.asset = baker.make(
            Asset,
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=self.reciter,
            qiraah=self.qiraah,
            riwayah=self.riwayah,
            name="Test Recitation",
        )

        # Track for surah 1 so the service can match uploaded files
        self.track = baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=self.asset.recitation_qualities.get(is_default=True),
            surah_number=1,
        )

        # AssetVersion required by sync_asset_recitations_json_file
        self.asset_version = baker.make(
            AssetVersion,
            asset=self.asset,
            name="v1",
        )


class TimingUploadSuccessTest(TimingUploadBaseTest):
    def test_upload_timing_where_valid_files_should_return_200(self):
        # Arrange: a published quality, whose export is served.
        serve_quality(self.asset.recitation_qualities.get(is_default=True))
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        timing_file = make_timing_file(surah_number=1)

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [timing_file],
            },
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(self.asset.id, body["asset_id"])
        self.assertEqual(2, body["created_total"])
        self.assertEqual(0, body["updated_total"])
        self.assertEqual(0, body["skipped_total"])
        self.assertEqual(
            (0, 0, 0, 0),
            (body["words_total"], body["sentences_total"], body["words_skipped"], body["sentences_skipped"]),
        )
        self.assertEqual([], body["missing_tracks"])
        self.assertEqual([], body["file_errors"])
        self.assertIsNotNone(body["synced_file_url"])
        self.assertIsNotNone(body["synced_filename"])
        self.assertIn("recitations.json", body["synced_filename"])

        # Verify ayah timings were actually persisted
        self.assertEqual(2, RecitationAyahTiming.objects.filter(track=self.track).count())

    def test_upload_timing_where_existing_timings_should_update_and_skip(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        # Pre-create one timing (will be updated) and one that won't change (will be skipped)
        baker.make(
            RecitationAyahTiming,
            track=self.track,
            ayah_key="1:1",
            start_ms=0,
            end_ms=4000,  # differs from file (5000ms) -> will be updated
            duration_ms=4000,
        )
        baker.make(
            RecitationAyahTiming,
            track=self.track,
            ayah_key="1:2",
            start_ms=5000,
            end_ms=10000,  # same as file -> will be skipped
            duration_ms=5000,
        )
        timing_file = make_timing_file(surah_number=1)

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [timing_file],
            },
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(0, body["created_total"])
        self.assertEqual(1, body["updated_total"])
        self.assertEqual(1, body["skipped_total"])

    def test_upload_timing_where_missing_track_for_surah_should_report_in_missing_tracks(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        # File for surah 2, but no track exists for surah 2
        timing_file = make_timing_file(surah_number=2)

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [timing_file],
            },
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(0, body["created_total"])
        self.assertIn(2, body["missing_tracks"])

    def test_upload_timing_where_no_asset_version_should_create_asset_version(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        # Delete the AssetVersion so sync will create a new one
        self.asset_version.delete()
        timing_file = make_timing_file(surah_number=1)

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [timing_file],
            },
        )

        # Assert - versions are now named after the quality they export, so each
        # variant's timings get their own AssetVersion instead of overwriting one.
        self.assertEqual(200, response.status_code, response.content)
        default_quality = self.asset.recitation_qualities.get(is_default=True)
        self.assertIsNotNone(AssetVersion.objects.filter(asset_id=self.asset.id, name=default_quality.slug).first())

        # Verify the timing upload was also added
        self.assertEqual(2, RecitationAyahTiming.objects.filter(track=self.track).count())

    def test_upload_timing_where_file_is_format_v2_should_return_200(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        payload = {
            "format_version": 2,
            "surah_number": 1,
            "time_unit": "second",
            "time_origin": "start_of_audio_file",
            "ayahs": [{"ayah_number": 1, "start": 6.63, "end": 11.395, "words": []}],
            "breath_groups": [],
        }
        timing_file = SimpleUploadedFile("001.json", json.dumps(payload).encode(), content_type="application/json")

        # Act
        response = self.client.post(URL, data={"asset_id": self.asset.id, "files": [timing_file]})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual((1, [], []), (body["created_total"], body["file_errors"], body["warnings"]))
        timing = RecitationAyahTiming.objects.get(track=self.track, ayah_key="1:1")
        self.assertEqual((6_630, 11_395), (timing.start_ms, timing.end_ms))


class TimingUploadAuthTest(TimingUploadBaseTest):
    def test_upload_timing_where_unauthenticated_should_return_401(self):
        # Arrange
        timing_file = make_timing_file(surah_number=1)

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [timing_file],
            },
        )

        # Assert
        self.assertEqual(401, response.status_code, response.content)

    def test_upload_timing_where_user_lacks_permission_should_return_403(self):
        # Arrange
        self.authenticate_user(self.non_staff_user)
        timing_file = make_timing_file(surah_number=1)

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [timing_file],
            },
        )

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])

    def test_upload_timing_where_asset_belongs_to_another_publisher_should_return_404(self):
        # Arrange
        # The permission is global, but the user belongs only to member_publisher.
        self.authenticate_user(self.non_staff_user)
        self.give_permission(self.non_staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        timing_file = make_timing_file(surah_number=1)

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [timing_file],
            },
        )

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])
        self.assertFalse(RecitationAyahTiming.objects.filter(track=self.track).exists())


class TimingUploadErrorTest(TimingUploadBaseTest):
    def test_upload_timing_where_asset_not_found_should_return_404(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        timing_file = make_timing_file(surah_number=1)

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": 99999,
                "files": [timing_file],
            },
        )

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_upload_timing_where_malformed_json_file_should_return_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        bad_file = SimpleUploadedFile(
            name="001.json",
            content=b"not valid json {{{{",
            content_type="application/json",
        )

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [bad_file],
            },
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("upload_failed", response.json()["error_name"])

    def test_upload_timing_where_one_file_is_bad_should_report_no_writes_and_save_nothing(self):
        # Arrange: a good file next to a bad one; the good one is written, then rolled back.
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        bad_file = SimpleUploadedFile(name="002.json", content=b"not valid json {{{{", content_type="application/json")

        # Act
        response = self.client.post(URL, data={"asset_id": self.asset.id, "files": [make_timing_file(1), bad_file]})

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        extra = response.json()["extra"]
        self.assertEqual(
            (0, 0, 0, 0),
            (extra["created_total"], extra["updated_total"], extra["words_total"], extra["sentences_total"]),
        )
        self.assertFalse(RecitationAyahTiming.objects.filter(track=self.track).exists())

    def test_upload_timing_where_end_before_start_should_return_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        timing_file = make_timing_file(
            surah_number=1,
            ayahs=[{"ayah_number": 1, "start": 10.0, "end": 5.0}],  # end < start
        )

        # Act
        response = self.client.post(
            URL,
            data={
                "asset_id": self.asset.id,
                "files": [timing_file],
            },
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("upload_failed", response.json()["error_name"])

    def test_upload_timing_where_time_unit_is_unsupported_should_return_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        payload = {"surah_number": 1, "time_unit": "millisecond", "ayahs": [{"ayah_number": 1, "start": 0, "end": 1}]}
        timing_file = SimpleUploadedFile("001.json", json.dumps(payload).encode(), content_type="application/json")

        # Act
        response = self.client.post(URL, data={"asset_id": self.asset.id, "files": [timing_file]})

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        body = response.json()
        self.assertEqual("upload_failed", body["error_name"])
        self.assertIn("time_unit", body["extra"]["file_errors"][0])
        self.assertFalse(RecitationAyahTiming.objects.filter(track=self.track).exists())


class TimingUploadFileCountTest(TimingUploadBaseTest):
    def test_upload_timing_where_more_files_than_khatmah_and_manifest_should_400_too_many_files(self):
        # Arrange: 114 surah files plus a manifest is the most one request takes
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        files = [make_timing_file(surah_number=n % 114 + 1) for n in range(116)]

        # Act
        response = self.client.post(URL, data={"asset_id": self.asset.id, "files": files})

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("too_many_files", response.json()["error_name"])
