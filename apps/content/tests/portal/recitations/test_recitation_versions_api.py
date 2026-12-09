from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import AssetVersion, RecitationAyahTiming, RecitationSurahTrack
from apps.content.services.recitation_version import RecitationVersionService, freeze_audio_names
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.users.models import User


class RecitationVersionsApiTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.base = f"/portal/recitations/{self.asset.slug}/qualities/{self.quality.slug}/versions/"

    def _publish_two(self):
        t1 = self.make_track(1)
        v1 = RecitationVersionService().publish(self.quality, user=self.user, summary_en="one")
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)
        v2 = RecitationVersionService().publish(self.quality, user=self.user, summary_en="two")
        return v1, v2

    def test_list_versions_where_two_versions_should_return_newest_first_with_delete_rule(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_READ_RECITATION)
        v1, v2 = self._publish_two()

        # Act
        response = self.client.get(self.base)

        # Assert
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([v["name"] for v in body], ["1.1", "1.0"])
        self.assertEqual(body[0]["summary_en"], "two")
        self.assertEqual(body[0]["tracks_count"], 1)
        self.assertEqual(body[0]["created_by"], "Versioner")
        self.assertIsNone(body[0]["delete_blocked_reason"])
        self.assertEqual(body[1]["delete_blocked_reason"], "version_not_latest")
        self.assertEqual(body[1]["unfrozen_count"], 1)

    def test_list_versions_where_many_versions_should_use_a_fixed_number_of_queries(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_READ_RECITATION)
        self._publish_two()
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.base)
        track = RecitationSurahTrack.objects.get(quality=self.quality)
        for end in (1600, 1700, 1800):
            RecitationAyahTiming.objects.filter(track=track, ayah_key="1:2").update(end_ms=end)
            RecitationVersionService().publish(self.quality, user=self.user)

        # Act
        with CaptureQueriesContext(connection) as many:
            self.client.get(self.base)

        # Assert
        self.assertEqual(len(few), len(many))

    def test_list_versions_where_quality_unknown_should_return_quality_not_found(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/nope/versions/")

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_name"], "quality_not_found")

    def test_list_versions_where_other_publisher_member_should_return_recitation_not_found(self):
        # Arrange
        member = User.objects.create_user(email="other-member@example.com", name="Other", is_staff=False)
        baker.make(
            PublisherMember,
            publisher=baker.make(Publisher, name="Other Publisher"),
            user=member,
            group=baker.make("auth.Group", name="Other group"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.authenticate_user(member)
        self.give_permission(member, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(self.base)

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_name"], "recitation_not_found")

    def test_pending_changes_where_surah_added_should_list_it(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_READ_RECITATION)
        self.make_track(1)
        RecitationVersionService().publish(self.quality, user=self.user)
        self.make_track(2)

        # Act
        response = self.client.get(f"{self.base}pending/")

        # Assert
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["latest_version"], "1.0")
        self.assertEqual(body["next_minor"], "1.1")
        self.assertEqual(body["next_major"], "2.0")
        self.assertEqual(
            body["changes"],
            [{"surah_number": 2, "change": "added", "audio_changed": True, "timings_changed": True}],
        )

    def test_publish_version_where_changes_should_create_it(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        self.make_track(1)

        # Act
        response = self.client.post(
            self.base, {"summary_en": "First", "summary_ar": "الأول", "bump": "minor"}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["name"], "1.0")
        self.assertEqual(AssetVersion.objects.get(recitation_quality=self.quality).summary_ar, "الأول")

    def test_publish_version_where_no_changes_should_return_no_changes(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(self.base, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error_name"], "no_changes")

    def test_publish_version_where_only_read_permission_should_return_403(self):
        # Arrange
        member = User.objects.create_user(email="reader@example.com", name="Reader", is_staff=True)
        self.authenticate_user(member)
        self.give_permission(member, PermissionChoice.PORTAL_READ_RECITATION)
        self.make_track(1)

        # Act
        response = self.client.post(self.base, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error_name"], "permission_denied")

    def test_version_changes_where_second_version_should_list_changed_surah(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_READ_RECITATION)
        _, v2 = self._publish_two()

        # Act
        response = self.client.get(f"{self.base}{v2.id}/changes/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [{"surah_number": 1, "change": "modified", "audio_changed": False, "timings_changed": True}],
        )

    def test_update_version_where_summary_given_should_save_it(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        _, v2 = self._publish_two()

        # Act
        response = self.client.patch(f"{self.base}{v2.id}/", {"summary_ar": "ثاني"}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        v2.refresh_from_db()
        self.assertEqual(v2.summary_ar, "ثاني")
        self.assertEqual(v2.summary_en, "two")

    def test_delete_version_where_not_newest_should_return_version_not_latest(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_DELETE_RECITATION)
        v1, _ = self._publish_two()

        # Act
        response = self.client.delete(f"{self.base}{v1.id}/")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error_name"], "version_not_latest")

    def test_delete_version_where_newest_should_return_204(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_DELETE_RECITATION)
        _, v2 = self._publish_two()

        # Act
        response = self.client.delete(f"{self.base}{v2.id}/")

        # Assert
        self.assertEqual(response.status_code, 204)
        self.assertFalse(AssetVersion.objects.filter(pk=v2.pk).exists())

    def test_version_endpoints_where_version_of_another_quality_should_return_version_not_found(self):
        # Arrange
        from apps.content.models import RecitationQuality

        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_DELETE_RECITATION)
        echo = RecitationQuality.objects.create(asset=self.asset, name="Echo", name_en="Echo")
        self.make_track(1, quality=echo)
        echo_version = RecitationVersionService().publish(echo, user=self.user)

        # Act
        response = self.client.delete(f"{self.base}{echo_version.id}/")

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_name"], "version_not_found")

    def test_restore_version_where_older_version_should_publish_restored_copy(self):
        # Arrange
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        v1, _ = self._publish_two()
        freeze_audio_names(RecitationVersionService().repo.unfrozen_audio_names())

        # Act
        response = self.client.post(f"{self.base}{v1.id}/restore/", {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["name"], "1.2")
        self.assertEqual(RecitationAyahTiming.objects.get(ayah_key="1:2").end_ms, 2000)

    def test_restore_version_where_audio_lost_should_name_the_surah_in_the_request_language(self):
        # Arrange
        self.authenticate_user(self.user, language="ar")
        self.give_permission(self.user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        track = self.make_track(67, audio=b"original")
        v1 = RecitationVersionService().publish(self.quality, user=self.user)
        self.replace_audio(track, b"replaced")
        RecitationVersionService().publish(self.quality, user=self.user)

        # Act
        response = self.client.post(f"{self.base}{v1.id}/restore/", {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertEqual(body["error_name"], "version_audio_unavailable")
        self.assertIn("الملك", body["message"])
        self.assertNotIn("67", body["message"])
