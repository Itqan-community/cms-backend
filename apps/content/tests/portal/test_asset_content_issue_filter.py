from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetTemplateChoice,
    AssetVersionEntry,
    CategoryChoice,
    ContentIssueReport,
    MushafLayout,
    StatusChoice,
)
from apps.content.tests.quran_data import QuranDataMixin
from apps.content.unit_keys import encode_group_key
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import PublisherMember
from apps.publishers.tests.group_helpers import publisher_role
from apps.quran.models import Word
from apps.users.models import User

Status = ContentIssueReport.StatusChoice


class EntriesWithOpenIssuesTests(QuranDataMixin, BaseTestCase):
    """``GET .../versions/{id}/entries/?with_open_issues=true``: only the rows open issues land on."""

    def setUp(self):
        super().setUp()
        self.bake_quran()
        self.reporter = User.objects.create_user(email="filter-reporter@example.com", name="Reporter")
        self.user = User.objects.create_user(email="filter-editor@example.com", name="Editor", is_staff=True)
        for permission in (
            PermissionChoice.PORTAL_EDIT_TEXT_ASSET_CONTENT,
            PermissionChoice.PORTAL_READ_TEXT_ASSET,
            PermissionChoice.PORTAL_ACCESS_ALL_LANGUAGES,
        ):
            self.give_permission(self.user, permission)
        self.authenticate_user(self.user)

    def _asset(self, template: AssetTemplateChoice, layout: MushafLayout | None = None) -> Asset:
        asset = baker.make(
            Asset,
            category=CategoryChoice.TEXT,
            status=StatusChoice.READY,
            template=template,
            mushaf_layout=layout,
            language="ar",
        )
        asset.get_or_create_source_language()
        return asset

    def _draft(self, asset: Asset) -> int:
        response = self.client.post(
            f"/portal/content/text-assets/{asset.slug}/draft/", data={"language": "ar"}, content_type="application/json"
        )
        self.assertEqual(200, response.status_code, response.content)
        return response.json()["id"]

    def _report(self, asset: Asset, context: dict, status: str = Status.PENDING) -> None:
        ContentIssueReport.objects.create(
            asset=asset, reporter=self.reporter, description="Wrong text here.", context=context, status=status
        )

    def _entries(self, asset: Asset, version_id: int, query: str = "with_open_issues=true"):
        return self.client.get(f"/portal/content/text-assets/{asset.slug}/versions/{version_id}/entries/?{query}")

    def test_list_entries_where_with_open_issues_on_ayah_asset_should_keep_only_reported_ayahs(self):
        # Arrange
        asset = self._asset(AssetTemplateChoice.AYAH)
        self._report(asset, {"surah": 1, "ayah": 2})
        self._report(asset, {"surah": 2, "ayah": 1}, Status.RESOLVED)
        version_id = self._draft(asset)

        # Act
        response = self._entries(asset, version_id)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual((1, [self.ayah2.id]), (body["count"], [row["unit_id"] for row in body["results"]]))

    def test_list_entries_where_with_open_issues_off_should_keep_every_row(self):
        # Arrange
        asset = self._asset(AssetTemplateChoice.AYAH)
        self._report(asset, {"surah": 1, "ayah": 2})
        version_id = self._draft(asset)

        # Act
        response = self._entries(asset, version_id, "with_open_issues=false")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(3, response.json()["count"])

    def test_list_entries_where_with_open_issues_and_no_issues_should_return_no_rows(self):
        # Arrange
        asset = self._asset(AssetTemplateChoice.AYAH)
        version_id = self._draft(asset)

        # Act
        response = self._entries(asset, version_id)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({"results": [], "count": 0}, response.json())

    def _member(self, asset: Asset, *permissions: PermissionChoice) -> User:
        member = User.objects.create_user(email=f"filter-member-{len(permissions)}@example.com", name="Member")
        group = publisher_role(
            asset.publisher,
            member.email,
            PermissionChoice.PORTAL_ACCESS,
            PermissionChoice.PORTAL_READ_TEXT_ASSET,
            PermissionChoice.PORTAL_ACCESS_ALL_LANGUAGES,
            *permissions,
        )
        PublisherMember.objects.create(
            user=member, publisher=asset.publisher, group=group, status=PublisherMember.StatusChoice.ACTIVE
        )
        return member

    def test_list_entries_where_with_open_issues_and_member_lacks_view_issue_reports_should_return_no_rows(self):
        # Arrange
        asset = self._asset(AssetTemplateChoice.AYAH)
        self._report(asset, {"surah": 1, "ayah": 2})
        version_id = self._draft(asset)
        self.authenticate_user(self._member(asset), HTTP_X_TENANT=str(asset.publisher_id))

        # Act
        response = self._entries(asset, version_id)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({"results": [], "count": 0}, response.json())

    def test_list_entries_where_with_open_issues_and_member_can_view_issue_reports_should_keep_reported_rows(self):
        # Arrange
        asset = self._asset(AssetTemplateChoice.AYAH)
        self._report(asset, {"surah": 1, "ayah": 2})
        version_id = self._draft(asset)
        member = self._member(asset, PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS)
        self.authenticate_user(member, HTTP_X_TENANT=str(asset.publisher_id))

        # Act
        response = self._entries(asset, version_id)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual((1, [self.ayah2.id]), (body["count"], [row["unit_id"] for row in body["results"]]))

    def test_list_entries_where_with_open_issues_on_word_asset_ayah_report_should_keep_every_word_of_it(self):
        # Arrange: a report naming only the ayah lands on all of its words, and on no other ayah's
        baker.make(Word, id=3, surah=self.surah1, ayah=self.ayah2, position_in_ayah=1, text="w3")
        asset = self._asset(AssetTemplateChoice.WORD)
        self._report(asset, {"surah": 1, "ayah": 1})
        version_id = self._draft(asset)

        # Act
        response = self._entries(asset, version_id)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([self.word1.id, self.word2.id], [row["unit_id"] for row in response.json()["results"]])

    def test_list_entries_where_with_open_issues_on_page_asset_should_keep_only_reported_pages(self):
        # Arrange
        layout = baker.make(MushafLayout, name="Three pages", page_count=3)
        asset = self._asset(AssetTemplateChoice.PAGE, layout)
        self._report(asset, {"page": 2})
        version_id = self._draft(asset)

        # Act
        response = self._entries(asset, version_id)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([2], [row["unit_id"] for row in response.json()["results"]])

    def test_list_entries_where_with_open_issues_on_group_asset_should_keep_ranges_holding_a_reported_ayah(self):
        # Arrange: ranges 1–2 and 3–3; the issue at 2:1 (ayah 3) lands only in the second
        asset = self._asset(AssetTemplateChoice.AYAH_GROUP)
        version_id = self._draft(asset)
        column = asset.ensure_text_columns()[0]
        for start, end in ((1, 2), (3, 3)):
            AssetVersionEntry.objects.create(
                version_id=version_id,
                column=column,
                text=f"{start}-{end}",
                order=start,
                from_ayah_id=start,
                to_ayah_id=end,
            )
        self._report(asset, {"surah": 2, "ayah": 1})

        # Act
        response = self._entries(asset, version_id)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([encode_group_key(3, 3)], [row["unit_id"] for row in response.json()["results"]])

    def test_list_entries_where_with_open_issues_should_add_a_constant_number_of_queries(self):
        # Arrange
        asset = self._asset(AssetTemplateChoice.AYAH)
        version_id = self._draft(asset)
        self._report(asset, {"surah": 1, "ayah": 1})
        with CaptureQueriesContext(connection) as one:
            self._entries(asset, version_id)
        for ayah in (2, 2, 1):
            self._report(asset, {"surah": 1, "ayah": ayah})

        # Act
        with CaptureQueriesContext(connection) as many:
            response = self._entries(asset, version_id)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(len(one), len(many))
