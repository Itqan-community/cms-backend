from unittest.mock import patch

from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.content.models import Asset, CategoryChoice, ContentIssueReport, Qiraah, Reciter, StatusChoice
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.usage_tracking.models import UsageApp
from apps.users.models import User

_NOTIFY = "apps.content.services.issue_report_notifications.IssueReportNotificationService.notify_status_changed"


def _issue_reader_role(name: str) -> Group:
    """A role that may read and answer the publisher's issue reports."""
    group = Group.objects.create(name=name)
    group.permissions.set(
        Permission.objects.filter(
            codename__in=[PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS, PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS]
        )
    )
    return group


class IssueReportPortalApiTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = Publisher.objects.create(name="Test Publisher")
        self.user = User.objects.create_user(email="reporter@example.com", password="password123")
        self.staff_user = User.objects.create_user(email="staff@example.com", password="password123", is_staff=True)

        self.reciter = Reciter.objects.create(name="Test Reciter")
        self.qiraah = Qiraah.objects.create(name="Test Qiraah")

        self.asset = Asset.objects.create(
            name="Test Asset",
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            file_size="10 MB",
            format="mp3",
            reciter=self.reciter,
            qiraah=self.qiraah,
        )

    def _create_report(self, description="Existing report description.", status="pending"):
        return ContentIssueReport.objects.create(
            reporter=self.user,
            asset=self.asset,
            description=description,
            status=status,
        )

    # --- Create ---

    def test_create_issue_report_with_correct_data_should_return_201(self):
        self.authenticate_user(self.staff_user)
        payload = {
            "asset_id": self.asset.id,
            "description": "API Test Issue Report",
            "context": {"surah": 1, "ayah": 1},
        }

        response = self.client.post("/portal/issue-reports/", payload, format="json")

        self.assertEqual(201, response.status_code)
        data = response.json()
        self.assertEqual("API Test Issue Report", data["description"])
        self.assertEqual(self.asset.id, data["asset_id"])

    def test_create_issue_report_with_invalid_asset_id_should_return_404(self):
        self.authenticate_user(self.staff_user)
        payload = {"asset_id": 9999, "description": "Report for nonexistent asset"}

        response = self.client.post("/portal/issue-reports/", payload, format="json")

        self.assertEqual(404, response.status_code)

    def test_create_issue_report_where_asset_belongs_to_another_publisher_should_return_404(self):
        # Arrange
        other_publisher = Publisher.objects.create(name="Other Publisher")
        other_asset = Asset.objects.create(
            name="Other Asset",
            publisher=other_publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            file_size="10 MB",
            format="mp3",
            reciter=self.reciter,
            qiraah=self.qiraah,
        )
        self.authenticate_user(self.staff_user, HTTP_X_TENANT=str(self.publisher.id))
        payload = {
            "asset_id": other_asset.id,
            "description": "Report on a foreign asset",
            "context": {"surah": 1, "ayah": 1},
        }

        # Act
        response = self.client.post("/portal/issue-reports/", payload, format="json")

        # Assert
        self.assertEqual(404, response.status_code)
        self.assertEqual("asset_not_found", response.json()["error_name"])
        self.assertFalse(ContentIssueReport.objects.filter(asset=other_asset).exists())

    def test_create_issue_report_where_asset_belongs_to_selected_publisher_should_return_201(self):
        # Arrange
        self.authenticate_user(self.staff_user, HTTP_X_TENANT=str(self.publisher.id))
        payload = {
            "asset_id": self.asset.id,
            "description": "Report on an own asset",
            "context": {"surah": 1, "ayah": 1},
        }

        # Act
        response = self.client.post("/portal/issue-reports/", payload, format="json")

        # Assert
        self.assertEqual(201, response.status_code)

    # --- List ---

    def test_list_issue_reports(self):
        self._create_report()
        self.authenticate_user(self.staff_user)

        response = self.client.get("/portal/issue-reports/")

        self.assertEqual(200, response.status_code)
        data = response.json()
        self.assertIn("results", data)
        self.assertEqual(1, len(data["results"]))
        self.assertEqual("Existing report description.", data["results"][0]["description"])

    def test_list_issue_reports_filter_by_status(self):
        self._create_report(status="pending")
        self._create_report(description="Resolved report description.", status="resolved")
        self.authenticate_user(self.staff_user)

        response = self.client.get("/portal/issue-reports/?status=pending")

        self.assertEqual(200, response.status_code)
        data = response.json()
        self.assertEqual(1, len(data["results"]))
        self.assertEqual("pending", data["results"][0]["status"])

    # --- Retrieve ---

    def test_get_issue_report_by_id(self):
        report = self._create_report()
        self.authenticate_user(self.staff_user)

        response = self.client.get(f"/portal/issue-reports/{report.id}/")

        self.assertEqual(200, response.status_code)
        data = response.json()
        self.assertEqual(report.id, data["id"])
        self.assertEqual(self.asset.id, data["asset_id"])

    def test_get_issue_report_not_found_returns_404(self):
        self.authenticate_user(self.staff_user)

        response = self.client.get("/portal/issue-reports/9999/")

        self.assertEqual(404, response.status_code)

    # --- Update ---

    def test_update_issue_report_description_by_staff(self):
        report = self._create_report()
        self.authenticate_user(self.staff_user)
        payload = {"description": "Staff updated description text."}

        response = self.client.patch(f"/portal/issue-reports/{report.id}/", payload, format="json")

        self.assertEqual(200, response.status_code)
        data = response.json()
        self.assertEqual("Staff updated description text.", data["description"])

    def test_update_issue_report_status_by_staff(self):
        report = self._create_report()
        self.authenticate_user(self.staff_user)
        payload = {"status": "resolved"}

        response = self.client.patch(f"/portal/issue-reports/{report.id}/", payload, format="json")

        self.assertEqual(200, response.status_code)
        self.assertEqual("resolved", response.json()["status"])

    def test_update_issue_report_not_found_returns_404(self):
        self.authenticate_user(self.staff_user)

        response = self.client.patch("/portal/issue-reports/9999/", {"status": "resolved"}, format="json")

        self.assertEqual(404, response.status_code)

    # --- Delete ---

    def test_delete_issue_report_by_staff(self):
        report = self._create_report()
        self.authenticate_user(self.staff_user)

        response = self.client.delete(f"/portal/issue-reports/{report.id}/")

        self.assertEqual(204, response.status_code)
        self.assertFalse(ContentIssueReport.objects.filter(id=report.id).exists())

    def test_delete_issue_report_not_found_returns_404(self):
        self.authenticate_user(self.staff_user)

        response = self.client.delete("/portal/issue-reports/9999/")

        self.assertEqual(404, response.status_code)

    def test_delete_resolved_report_by_staff_succeeds(self):
        """Staff can delete reports in any status"""
        report = self._create_report(status="resolved")
        self.authenticate_user(self.staff_user)

        response = self.client.delete(f"/portal/issue-reports/{report.id}/")

        self.assertEqual(204, response.status_code)

    # --- Notifications ---

    def test_patch_status_change_calls_notification_service(self):
        report = self._create_report()
        self.authenticate_user(self.staff_user)

        # The email is queued once the status change commits.
        with patch(_NOTIFY) as mock_notify, self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(f"/portal/issue-reports/{report.id}/", {"status": "resolved"}, format="json")

        self.assertEqual(200, response.status_code)
        mock_notify.assert_called_once_with(report.id, "pending", "resolved")

    def test_patch_description_only_does_not_call_notification_service(self):
        report = self._create_report()
        self.authenticate_user(self.staff_user)

        with patch(_NOTIFY) as mock_notify:
            response = self.client.patch(
                f"/portal/issue-reports/{report.id}/", {"description": "Updated description text."}, format="json"
            )

        self.assertEqual(200, response.status_code)
        mock_notify.assert_not_called()

    def test_patch_same_status_does_not_call_notification_service(self):
        report = self._create_report()  # default status: pending
        self.authenticate_user(self.staff_user)

        with patch(_NOTIFY) as mock_notify:
            response = self.client.patch(f"/portal/issue-reports/{report.id}/", {"status": "pending"}, format="json")

        self.assertEqual(200, response.status_code)
        mock_notify.assert_not_called()


class IssueReportPortalPublisherScopeTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = Publisher.objects.create(name="Own Publisher")
        self.other_publisher = Publisher.objects.create(name="Other Publisher")
        self.member = User.objects.create_user(email="member@example.com", password="password123")
        PublisherMember.objects.create(
            user=self.member,
            publisher=self.publisher,
            group=Group.objects.create(name="Own Publisher role"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.staff_user = User.objects.create_user(email="staff@example.com", password="password123", is_staff=True)
        reciter = Reciter.objects.create(name="Test Reciter")
        qiraah = Qiraah.objects.create(name="Test Qiraah")
        own_asset = self._asset(self.publisher, reciter, qiraah)
        other_asset = self._asset(self.other_publisher, reciter, qiraah)
        self.own_report = self._report(own_asset, "Report on our own asset.")
        self.other_report = self._report(other_asset, "Report on another publisher's asset.")

    def _asset(self, publisher: Publisher, reciter: Reciter, qiraah: Qiraah) -> Asset:
        return Asset.objects.create(
            name=f"{publisher.name} asset",
            publisher=publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            file_size="10 MB",
            format="mp3",
            reciter=reciter,
            qiraah=qiraah,
        )

    def _report(self, asset: Asset, description: str) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            reporter=self.member, asset=asset, description=description, status="pending"
        )

    def test_list_issue_reports_where_member_selects_own_publisher_should_exclude_other_publishers(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([self.own_report.id], [row["id"] for row in response.json()["results"]])

    def test_list_issue_reports_where_staff_without_tenant_should_return_every_publisher(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({self.own_report.id, self.other_report.id}, {row["id"] for row in response.json()["results"]})

    def test_get_issue_report_where_report_is_on_other_publisher_should_return_404(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.other_report.id}/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])

    def test_update_issue_report_where_report_is_on_other_publisher_should_return_404(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.patch(
            f"/portal/issue-reports/{self.other_report.id}/",
            {"description": "Edited across publishers."},
            format="json",
        )

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])
        self.other_report.refresh_from_db()
        self.assertEqual("Report on another publisher's asset.", self.other_report.description)

    def test_delete_issue_report_where_report_is_on_other_publisher_should_return_404(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.delete(f"/portal/issue-reports/{self.other_report.id}/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])
        self.assertTrue(ContentIssueReport.objects.filter(id=self.other_report.id).exists())

    def test_create_issue_report_where_no_tenant_should_allow_any_publishers_asset(self):
        # Arrange — gallery consumers report on any asset without X-Tenant
        self.authenticate_user(self.member)
        payload = {
            "asset_id": self.other_report.asset_id,
            "description": "Consumer report from the gallery.",
            "context": {"surah": 1, "ayah": 1},
        }

        # Act
        response = self.client.post("/portal/issue-reports/", payload, format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)

    def test_create_issue_report_where_staff_files_from_gallery_without_tenant_should_allow_any_publishers_asset(self):
        # Arrange — the gallery sends no X-Tenant, so staff can file against any publisher's asset there
        self.authenticate_user(self.staff_user)
        payload = {
            "asset_id": self.other_report.asset_id,
            "description": "Staff report from the gallery.",
            "context": {"surah": 1, "ayah": 1},
        }

        # Act
        response = self.client.post("/portal/issue-reports/", payload, format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        self.assertEqual(self.other_report.asset_id, response.json()["asset_id"])

    def test_list_issue_reports_where_member_lists_should_hide_reporter_email(self):
        # Arrange
        self.member.name = "Member Name"
        self.member.save(update_fields=["name"])
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        reporter = response.json()["results"][0]["reporter"]
        self.assertEqual({"id": self.member.id, "name": "Member Name", "email": None}, reporter)

    def test_get_issue_report_where_member_views_should_hide_reporter_email(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.own_report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIsNone(response.json()["reporter"]["email"])

    def test_get_issue_report_where_staff_views_should_show_reporter_email(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.own_report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("member@example.com", response.json()["reporter"]["email"])


class IssueReportAssetSearchTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = Publisher.objects.create(name="Own Publisher")
        self.other_publisher = Publisher.objects.create(name="Other Publisher")
        self.member = User.objects.create_user(email="member@example.com", password="password123")
        PublisherMember.objects.create(
            user=self.member,
            publisher=self.publisher,
            group=Group.objects.create(name="Own Publisher role"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        reciter = Reciter.objects.create(name="Test Reciter")
        qiraah = Qiraah.objects.create(name="Test Qiraah")
        self.own = self._asset("Own Warsh", self.publisher, reciter, qiraah)
        self.own_draft = self._asset("Own Draft", self.publisher, reciter, qiraah, status=StatusChoice.DRAFT)
        self.other = self._asset("Other Warsh", self.other_publisher, reciter, qiraah)

    @staticmethod
    def _asset(name, publisher, reciter, qiraah, status=StatusChoice.READY) -> Asset:
        return Asset.objects.create(
            name=name,
            publisher=publisher,
            status=status,
            category=CategoryChoice.RECITATION,
            file_size="10 MB",
            format="mp3",
            reciter=reciter,
            qiraah=qiraah,
        )

    def test_list_issue_report_assets_where_member_selects_publisher_should_return_only_its_assets(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get("/portal/issue-report-assets/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({self.own.id, self.own_draft.id}, {row["id"] for row in response.json()["results"]})

    def test_list_issue_report_assets_where_searching_should_filter_by_name_within_publisher(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get("/portal/issue-report-assets/?search=Warsh")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([self.own.id], [row["id"] for row in response.json()["results"]])

    def test_list_issue_report_assets_where_searching_in_arabic_ui_should_find_an_english_only_name(self):
        # Arrange: named in English only; an Arabic interface must still find it (QUESTIONS.md 129)
        Asset.objects.filter(pk=self.own.pk).update(name_ar=None, name_en="Warsh English Only")
        self.authenticate_user(self.member, language="ar", HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get("/portal/issue-report-assets/?search=English Only")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([self.own.id], [row["id"] for row in response.json()["results"]])

    def test_list_issue_report_assets_where_member_selects_foreign_publisher_should_return_nothing(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.other_publisher.id))

        # Act
        response = self.client.get("/portal/issue-report-assets/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], response.json()["results"])


class IssueReportPortalAppSourceTests(BaseTestCase):
    """Reports an app sent through the public API: no user, the app as the source, maybe a contact address."""

    def setUp(self):
        super().setUp()
        self.publisher = Publisher.objects.create(name="Own Publisher")
        self.member = User.objects.create_user(email="member@example.com", password="password123")
        PublisherMember.objects.create(
            user=self.member,
            publisher=self.publisher,
            group=_issue_reader_role("Own Publisher role"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.staff_user = User.objects.create_user(email="staff@example.com", password="password123", is_staff=True)
        asset = Asset.objects.create(
            name="Own asset",
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            file_size="10 MB",
            format="mp3",
            reciter=Reciter.objects.create(name="Test Reciter"),
            qiraah=Qiraah.objects.create(name="Test Qiraah"),
        )
        self.app_report = ContentIssueReport.objects.create(
            source_app=UsageApp.objects.create(name="Quran Player", slug="quran-player"),
            contact_email="listener@example.com",
            asset=asset,
            description="The ayah audio is cut short.",
            status="pending",
        )
        self.user_report = ContentIssueReport.objects.create(
            reporter=self.member, asset=asset, description="Report made on Fanar.", status="pending"
        )

    def test_get_issue_report_where_member_opens_an_app_report_should_name_the_app_and_hide_the_address(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.app_report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        data = response.json()
        self.assertIsNone(data["reporter"])
        self.assertEqual({"name": "Quran Player", "slug": "quran-player"}, data["source_app"])
        self.assertIsNone(data["contact_email"])
        self.assertTrue(data["can_reply_by_email"])

    def test_get_issue_report_where_staff_opens_an_app_report_should_show_the_contact_address(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.app_report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("listener@example.com", response.json()["contact_email"])

    def test_get_issue_report_where_app_user_left_no_address_should_say_replies_reach_no_one(self):
        # Arrange
        self.app_report.contact_email = ""
        self.app_report.save()
        self.authenticate_user(self.staff_user)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.app_report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertFalse(response.json()["can_reply_by_email"])

    def test_list_issue_reports_where_source_is_app_should_return_only_app_reports(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        apps_only = self.client.get("/portal/issue-reports/?source=app")
        fanar_only = self.client.get("/portal/issue-reports/?source=fanar")

        # Assert
        self.assertEqual(200, apps_only.status_code, apps_only.content)
        self.assertEqual([self.app_report.id], [row["id"] for row in apps_only.json()["results"]])
        self.assertEqual([self.user_report.id], [row["id"] for row in fanar_only.json()["results"]])

    def test_list_issue_reports_where_page_mixes_app_and_user_reports_should_not_add_queries_per_row(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))
        self.client.get("/portal/issue-reports/")  # warm per-process caches, which the first call fills
        with CaptureQueriesContext(connection) as two_rows:
            self.client.get("/portal/issue-reports/")
        for index in range(4):
            ContentIssueReport.objects.create(
                source_app=UsageApp.objects.create(name=f"App {index}", slug=f"app-{index}"),
                asset=self.app_report.asset,
                description="Another app report.",
                status="pending",
            )

        # Act
        with CaptureQueriesContext(connection) as six_rows:
            response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual(6, response.json()["count"])
        self.assertEqual(len(two_rows.captured_queries), len(six_rows.captured_queries))
