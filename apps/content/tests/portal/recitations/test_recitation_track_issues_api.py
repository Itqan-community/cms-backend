from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import Asset, CategoryChoice, ContentIssueReport, StatusChoice
from apps.content.tests.portal.recitations.test_recitation_timings_api import TrackTimingsBaseTest
from apps.core.permissions import PermissionChoice
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import publisher_role
from apps.usage_tracking.models import UsageApp
from apps.users.models import User

Status = ContentIssueReport.StatusChoice


def issues_url(track_id: int) -> str:
    return f"/portal/recitation-tracks/{track_id}/issues/"


class TrackIssuesTest(TrackTimingsBaseTest):
    """``GET /portal/recitation-tracks/{id}/issues/``: the open reports on the track's surah, by ayah."""

    def setUp(self):
        super().setUp()
        self.reporter = User.objects.create_user(email="track-reporter@example.com", name="Reporter")

    def _report(self, context: dict | None, status: str = Status.PENDING, asset=None, **fields) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            asset=asset or self.asset,
            reporter=self.reporter,
            description="The ayah starts too late.",
            context=context,
            status=status,
            **fields,
        )

    def test_list_track_issues_where_surah_has_open_reports_should_group_them_by_ayah(self):
        # Arrange
        later = self._report({"surah": 2, "ayah": 3}, Status.UNDER_REVIEW)
        first = self._report({"surah": 2, "ayah": 1})
        second = self._report({"surah": 2, "ayah": 1})
        self._report({"surah": 2, "ayah": 2}, Status.RESOLVED)
        self._report({"surah": 2, "ayah": 2}, Status.DISMISSED)
        self._report({"surah": 3, "ayah": 1})  # another surah of the same recitation
        self._report(None)  # no location
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(issues_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(
            [("2:1", 1, [first.id, second.id]), ("2:3", 3, [later.id])],
            [(g["ayah_key"], g["ayah"], [i["id"] for i in g["issues"]]) for g in body],
        )
        self.assertEqual(
            {"id", "description", "status", "created_at", "source_app"},
            set(body[1]["issues"][0]),
        )
        self.assertEqual("under_review", body[1]["issues"][0]["status"])
        self.assertIsNone(body[1]["issues"][0]["source_app"])

    def test_list_track_issues_where_report_came_from_an_app_should_name_the_app(self):
        # Arrange
        app = baker.make(UsageApp, name="Tilawah", slug="tilawah")
        self._report({"surah": 2, "ayah": 2}, source_app=app)
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(issues_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({"name": "Tilawah", "slug": "tilawah"}, response.json()[0]["issues"][0]["source_app"])

    def test_list_track_issues_where_report_is_on_another_recitation_should_leave_it_out(self):
        # Arrange
        other = baker.make(
            Asset,
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=self.asset.reciter,
            qiraah=self.asset.qiraah,
            riwayah=self.asset.riwayah,
            name="Other recitation",
        )
        self._report({"surah": 2, "ayah": 1}, asset=other)
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(issues_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], response.json())

    def test_list_track_issues_where_track_of_other_publisher_should_404(self):
        # Arrange
        self._report({"surah": 2, "ayah": 1})
        outsider = User.objects.create_user(email="issues-outsider@example.com", name="Outsider")
        baker.make(
            PublisherMember,
            publisher=baker.make(Publisher, name="Other"),
            user=outsider,
            group=baker.make("auth.Group", name="Other issue readers"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.authenticate_user(outsider)
        self.give_permission(outsider, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(issues_url(self.track.id))

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("track_not_found", response.json()["error_name"])

    def test_list_track_issues_where_user_lacks_read_recitation_should_403(self):
        # Arrange
        reader = User.objects.create_user(email="issues-member@example.com", name="Member", is_staff=True)
        self.authenticate_user(reader)

        # Act
        response = self.client.get(issues_url(self.track.id))

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])

    def test_list_track_issues_where_many_reports_should_use_a_fixed_number_of_queries(self):
        # Arrange
        app = baker.make(UsageApp, name="App", slug="app")
        self._report({"surah": 2, "ayah": 1}, source_app=app)
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        with CaptureQueriesContext(connection) as one:
            self.client.get(issues_url(self.track.id))
        for ayah in (2, 3, 4, 5):
            self._report({"surah": 2, "ayah": ayah}, source_app=baker.make(UsageApp, slug=f"app-{ayah}"))
            self._report({"surah": 2, "ayah": ayah})

        # Act
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(issues_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(5, len(response.json()))
        self.assertEqual(len(one.captured_queries), len(many.captured_queries))

    def _member(self, *permissions: PermissionChoice) -> User:
        member = User.objects.create_user(email=f"track-member-{len(permissions)}@example.com", name="Member")
        group = publisher_role(
            self.publisher,
            member.email,
            PermissionChoice.PORTAL_ACCESS,
            PermissionChoice.PORTAL_READ_RECITATION,
            *permissions,
        )
        PublisherMember.objects.create(
            user=member, publisher=self.publisher, group=group, status=PublisherMember.StatusChoice.ACTIVE
        )
        return member

    def test_list_track_issues_where_member_lacks_view_issue_reports_should_return_no_issues(self):
        # Arrange
        self._report({"surah": 2, "ayah": 1})
        self.authenticate_user(self._member(), HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get(issues_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], response.json())

    def test_list_track_issues_where_member_can_view_issue_reports_should_return_them(self):
        # Arrange
        report = self._report({"surah": 2, "ayah": 1})
        member = self._member(PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS)
        self.authenticate_user(member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get(issues_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([report.id], [i["id"] for i in response.json()[0]["issues"]])
