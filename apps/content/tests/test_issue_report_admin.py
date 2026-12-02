from django.urls import reverse

from apps.content.models import Asset, CategoryChoice, ContentIssueReport, StatusChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.usage_tracking.models import UsageApp
from apps.users.models import User


class ContentIssueReportAdminTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.superuser = User.objects.create_superuser(email="admin@example.com", password="password123")
        asset = Asset.objects.create(
            name="Mushaf",
            publisher=Publisher.objects.create(name="Publisher"),
            status=StatusChoice.READY,
            category=CategoryChoice.MUSHAF,
        )
        self.app_report = ContentIssueReport.objects.create(
            source_app=UsageApp.objects.create(name="Quran Player", slug="quran-player"),
            contact_email="listener@example.com",
            asset=asset,
            description="A page is printed twice.",
        )

    def test_changelist_where_searching_an_app_users_address_should_list_the_app_report(self):
        # Arrange
        self.client.force_login(self.superuser)

        # Act
        response = self.client.get(reverse("admin:content_contentissuereport_changelist"), {"q": "listener@"})

        # Assert
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Quran Player")
        self.assertEqual(1, response.context["cl"].result_count)

    def test_change_view_where_report_came_from_an_app_should_open_without_a_reporter(self):
        # Arrange
        self.client.force_login(self.superuser)

        # Act
        response = self.client.get(reverse("admin:content_contentissuereport_change", args=[self.app_report.pk]))

        # Assert
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "listener@example.com")
