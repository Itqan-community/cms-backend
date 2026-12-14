from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import AssetVersion, AssetVersionChange, RecitationAyahTiming, RecitationSurahTrack
from apps.content.services.recitation_version import RecitationVersionService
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

    def _two_versions(self):
        """1.0 published, 1.1 created (awaiting review)."""
        t1 = self.make_track(1)
        v1 = self.create_and_publish(summary_en="one")
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)
        v2 = RecitationVersionService().create(self.quality, user=self.user, summary_en="two")
        return v1, v2

    def _login(self, *permissions):
        self.authenticate_user(self.user)
        for permission in permissions:
            self.give_permission(self.user, permission)

    def test_list_versions_where_two_versions_should_return_newest_first_with_state_and_delete_rule(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_READ_RECITATION)
        self._two_versions()

        # Act
        response = self.client.get(self.base)

        # Assert
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([v["name"] for v in body], ["1.1", "1.0"])
        self.assertEqual(body[0]["summary_en"], "two")
        self.assertEqual(body[0]["tracks_count"], 1)
        self.assertEqual(body[0]["created_by"], "Versioner")
        self.assertEqual(
            (body[0]["status"], body[0]["changes_count"], body[0]["approved_count"]), ("awaiting_review", 1, 0)
        )
        self.assertIsNone(body[0]["delete_blocked_reason"])
        self.assertFalse(body[0]["is_published"])
        self.assertEqual((body[1]["status"], body[1]["is_published"]), ("published", True))
        self.assertEqual(body[1]["delete_blocked_reason"], "version_published")

    def test_list_versions_where_many_versions_should_use_a_fixed_number_of_queries(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_READ_RECITATION)
        self._two_versions()
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.base)
        track = RecitationSurahTrack.objects.get(quality=self.quality, is_published=False)
        for end in (1600, 1700, 1800):
            RecitationAyahTiming.objects.filter(track=track, ayah_key="1:2").update(end_ms=end)
            RecitationVersionService().create(self.quality, user=self.user)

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
        self._login(PermissionChoice.PORTAL_READ_RECITATION)
        self.make_track(1)
        self.create_and_publish()
        self.make_track(2)

        # Act
        response = self.client.get(f"{self.base}pending/")

        # Assert
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["latest_version"], body["published_version"]), ("1.0", "1.0"))
        self.assertEqual((body["next_minor"], body["next_major"]), ("1.1", "2.0"))
        self.assertEqual([(c["surah_number"], c["change"]) for c in body["changes"]], [(2, "added")])

    def test_create_version_where_draft_changed_should_create_it_awaiting_review(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_UPDATE_RECITATION)
        self.make_track(1)

        # Act
        response = self.client.post(
            self.base, {"summary_en": "First", "summary_ar": "الأول", "bump": "minor"}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual((body["name"], body["status"], body["changes_count"]), ("1.0", "awaiting_review", 1))
        self.assertEqual(AssetVersion.objects.get(recitation_quality=self.quality).summary_ar, "الأول")

    def test_create_version_where_no_changes_should_return_no_changes(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(self.base, {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error_name"], "no_changes")

    def test_create_version_where_only_read_permission_should_return_403(self):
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

    def test_version_changes_where_second_version_should_list_changed_surah_with_its_review(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_READ_RECITATION)
        _, v2 = self._two_versions()
        change = AssetVersionChange.objects.get(version=v2)

        # Act
        response = self.client.get(f"{self.base}{v2.id}/changes/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {
                    "surah_number": 1,
                    "change": "modified",
                    "audio_changed": False,
                    "timings_changed": True,
                    "change_id": change.id,
                    "review_state": None,
                    "comment": "",
                    "reviewed_by": None,
                    "reviewed_at": None,
                }
            ],
        )

    def test_approve_changes_where_reviewer_should_approve_all(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_READ_RECITATION, PermissionChoice.PORTAL_REVIEW_CONTENT)
        _, v2 = self._two_versions()

        # Act
        response = self.client.post(f"{self.base}{v2.id}/changes/approve/", {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"approved": 1})

    def test_approve_changes_where_no_review_permission_should_return_403(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_READ_RECITATION, PermissionChoice.PORTAL_UPDATE_RECITATION)
        _, v2 = self._two_versions()

        # Act
        response = self.client.post(f"{self.base}{v2.id}/changes/approve/", {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 403)

    def test_review_change_where_commented_should_save_the_comment(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_READ_RECITATION, PermissionChoice.PORTAL_REVIEW_CONTENT)
        _, v2 = self._two_versions()
        change = AssetVersionChange.objects.get(version=v2)

        # Act
        response = self.client.patch(
            f"{self.base}{v2.id}/changes/{change.id}/", {"state": "commented", "comment": "Too fast"}, format="json"
        )

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()["review_state"], response.json()["comment"]), ("commented", "Too fast"))

    def test_publish_version_where_not_approved_should_return_version_not_approved(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_PUBLISH_CONTENT)
        _, v2 = self._two_versions()

        # Act
        response = self.client.post(f"{self.base}{v2.id}/publish/", {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error_name"], "version_not_approved")

    def test_publish_version_where_approved_and_publisher_should_publish_it(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_PUBLISH_CONTENT)
        _, v2 = self._two_versions()
        RecitationVersionService().approve(v2, user=self.user)

        # Act
        with mock.patch("apps.content.tasks.slice_recitation_track_task.delay"):
            response = self.client.post(f"{self.base}{v2.id}/publish/", {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()["status"], response.json()["is_published"]), ("published", True))
        self.quality.refresh_from_db()
        self.assertEqual(self.quality.published_version_id, v2.id)

    def test_publish_version_where_only_update_permission_should_return_403(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_UPDATE_RECITATION, PermissionChoice.PORTAL_READ_RECITATION)
        _, v2 = self._two_versions()
        RecitationVersionService().approve(v2, user=self.user)

        # Act
        response = self.client.post(f"{self.base}{v2.id}/publish/", {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 403)

    def test_unpublish_where_publisher_should_stop_serving_the_quality(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_PUBLISH_CONTENT)
        self._two_versions()

        # Act
        response = self.client.post(f"{self.base}unpublish/", {"reason": "Wrong reciter"}, format="json")

        # Assert
        self.assertEqual(response.status_code, 204)
        self.quality.refresh_from_db()
        self.assertIsNone(self.quality.published_version_id)

    def test_list_versions_where_quality_was_unpublished_should_offer_publish_without_rollback(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_PUBLISH_CONTENT, PermissionChoice.PORTAL_READ_RECITATION)
        self._two_versions()
        self.client.post(f"{self.base}unpublish/", {"reason": "Wrong reciter"}, format="json")

        # Act
        response = self.client.get(self.base)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()["results"] if isinstance(response.json(), dict) else response.json()
        self.assertTrue(rows)
        self.assertFalse(any(row["publishing_rolls_back"] for row in rows))
        self.assertFalse(any(row["is_published"] for row in rows))

    def test_unpublish_where_only_update_permission_should_return_403(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_UPDATE_RECITATION, PermissionChoice.PORTAL_READ_RECITATION)
        self._two_versions()

        # Act
        response = self.client.post(f"{self.base}unpublish/", {"reason": "x"}, format="json")

        # Assert
        self.assertEqual(response.status_code, 403)

    def test_unpublish_where_nothing_published_should_return_not_published(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_PUBLISH_CONTENT)
        self.make_track(1)

        # Act
        response = self.client.post(f"{self.base}unpublish/", {"reason": "x"}, format="json")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error_name"], "not_published")

    def test_update_version_where_summary_given_should_save_it(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_UPDATE_RECITATION)
        _, v2 = self._two_versions()

        # Act
        response = self.client.patch(f"{self.base}{v2.id}/", {"summary_ar": "ثاني"}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        v2.refresh_from_db()
        self.assertEqual((v2.summary_ar, v2.summary_en), ("ثاني", "two"))

    def test_delete_version_where_published_should_return_version_published(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_DELETE_RECITATION)
        v1, _ = self._two_versions()

        # Act
        response = self.client.delete(f"{self.base}{v1.id}/")

        # Assert
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error_name"], "version_published")

    def test_delete_version_where_newest_unpublished_should_return_204(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_DELETE_RECITATION)
        _, v2 = self._two_versions()

        # Act
        response = self.client.delete(f"{self.base}{v2.id}/")

        # Assert
        self.assertEqual(response.status_code, 204)
        self.assertFalse(AssetVersion.objects.filter(pk=v2.pk).exists())

    def test_version_endpoints_where_version_of_another_quality_should_return_version_not_found(self):
        # Arrange
        from apps.content.models import RecitationQuality

        self._login(PermissionChoice.PORTAL_DELETE_RECITATION)
        echo = RecitationQuality.objects.create(asset=self.asset, name="Echo", name_en="Echo")
        self.make_track(1, quality=echo)
        echo_version = RecitationVersionService().create(echo, user=self.user)

        # Act
        response = self.client.delete(f"{self.base}{echo_version.id}/")

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_name"], "version_not_found")

    def test_restore_version_where_older_version_should_load_it_into_the_draft(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_UPDATE_RECITATION)
        v1, _ = self._two_versions()

        # Act
        response = self.client.post(f"{self.base}{v1.id}/restore/", {}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["latest_version"], body["published_version"]), ("1.1", "1.0"))
        self.assertEqual([c["surah_number"] for c in body["changes"]], [1])
        draft = RecitationAyahTiming.objects.get(track__is_published=False, ayah_key="1:2")
        self.assertEqual(draft.end_ms, 2000)


class RecitationPublishedStateApiTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_READ_RECITATION)

    def test_recitation_endpoints_where_nothing_published_should_say_not_published(self):
        # Arrange
        self.make_track(1)

        # Act
        detail = self.client.get(f"/portal/recitations/{self.asset.slug}/").json()
        listed = self.client.get("/portal/recitations/").json()["results"]
        qualities = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/").json()

        # Assert
        self.assertIsNone(detail["qualities"][0]["published_version"])
        self.assertFalse(next(r for r in listed if r["id"] == self.asset.id)["is_published"])
        self.assertIsNone(qualities[0]["published_version"])

    def test_recitation_endpoints_where_a_version_is_published_should_name_it(self):
        # Arrange
        self.make_track(1)
        self.create_and_publish()

        # Act
        detail = self.client.get(f"/portal/recitations/{self.asset.slug}/").json()
        listed = self.client.get("/portal/recitations/").json()["results"]
        qualities = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/").json()

        # Assert
        self.assertEqual(detail["qualities"][0]["published_version"], "1.0")
        self.assertTrue(next(r for r in listed if r["id"] == self.asset.id)["is_published"])
        self.assertEqual(qualities[0]["published_version"], "1.0")
