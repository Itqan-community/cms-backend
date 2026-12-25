from datetime import datetime, timedelta

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from apps.content.models import (
    PUBLISHED_VERSION_CATEGORIES,
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetLanguage,
    AssetTemplateChoice,
    AssetVersion,
    CategoryChoice,
    LicenseChoice,
    Qiraah,
    RecitationQuality,
    Reciter,
    StatusChoice,
    VersionStateChoice,
)
from apps.content.repositories.asset_content import AssetContentRepository
from apps.content.repositories.recitation_version import RecitationVersionRepository
from apps.content.services.developer_access import DeveloperAccessService
from apps.core.tests.base import BaseTestCase
from apps.package_manager.models import Shelf
from apps.publishers.models import Publisher
from apps.users.models import User

URL = "/cms-api/developers/access/"
Status = AssetAccessRequest.StatusChoice


class DeveloperAccessListTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Test Publisher")
        self.user = baker.make(User, email="dev@example.com")
        self.other = baker.make(User, email="other@example.com")

    def _asset(self, category=CategoryChoice.RECITATION, **kwargs) -> Asset:
        if category == CategoryChoice.RECITATION:
            kwargs.setdefault("reciter", baker.make(Reciter))
            kwargs.setdefault("qiraah", baker.make(Qiraah))
        if category == CategoryChoice.TEXT:
            kwargs.setdefault("template", AssetTemplateChoice.AYAH)
        return baker.make(
            Asset,
            publisher=self.publisher,
            category=category,
            status=StatusChoice.READY,
            license=LicenseChoice.CC_BY_SA,
            language="ar",
            **kwargs,
        )

    def _request(self, user=None, asset=None, status=Status.PENDING, **kwargs) -> AssetAccessRequest:
        return baker.make(
            AssetAccessRequest,
            developer_user=user or self.user,
            asset=asset or self._asset(),
            status=status,
            developer_access_reason="Research",
            intended_use=AssetAccessRequest.IntendedUseChoice.NON_COMMERCIAL,
            **kwargs,
        )

    def _grant(self, access_request: AssetAccessRequest, granted_at=None) -> AssetAccess:
        grant = baker.make(
            AssetAccess,
            asset_access_request=access_request,
            user=access_request.developer_user,
            asset=access_request.asset,
            effective_license=LicenseChoice.CC_BY_SA,
        )
        if granted_at:
            AssetAccess.objects.filter(pk=grant.pk).update(granted_at=granted_at)
            grant.refresh_from_db()
        return grant

    def _publish(self, asset: Asset, published_at, name="1.0") -> AssetVersion:
        """Publish a version of ``asset`` at ``published_at`` the way the portal does."""
        with freeze_time(published_at):
            if asset.category == CategoryChoice.RECITATION:
                quality = RecitationQuality.objects.get(asset=asset, is_default=True)
                version = AssetVersion.objects.create(
                    asset=asset, recitation_quality=quality, name=name, state=VersionStateChoice.PUBLISHED
                )
                RecitationVersionRepository().set_published_version(quality, version, reason="")
                # The JSON export apps download, as the sync writes it: named after the quality, never published.
                AssetVersion.objects.get_or_create(
                    asset=asset, name=quality.slug, defaults={"file_url": "versions/export.json"}
                )
                return version
            version = baker.make(
                AssetVersion,
                asset=asset,
                asset_language=asset.get_or_create_source_language(),
                state=VersionStateChoice.PUBLISHED,
                name=name,
                file_url="versions/export.csv",
            )
            if asset.category in PUBLISHED_VERSION_CATEGORIES:
                AssetContentRepository().set_published_version(version.asset_language, version)
            return version

    def test_list_developer_access_where_user_has_requests_should_return_only_own_newest_first(self):
        # Arrange
        older = self._request()
        newer = self._request()
        AssetAccessRequest.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=2))
        foreign = self._request(user=self.other)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual([newer.id, older.id], [row["id"] for row in body["results"]])
        self.assertNotIn(foreign.id, [row["id"] for row in body["results"]])
        self.assertEqual(2, body["count"])
        row = body["results"][0]
        self.assertEqual("Research", row["purpose"])
        self.assertEqual("Test Publisher", row["asset"]["publisher_name"])
        self.assertIsNone(row["asset"]["thumbnail_url"])
        self.assertIsNone(row["access"])
        self.assertIsNone(row["latest_version"])
        self.assertFalse(row["updated_since_grant"])

    def test_list_developer_access_where_rejected_should_include_rejection_reason(self):
        # Arrange
        rejected_at = timezone.now()
        self._request(status=Status.REJECTED, rejection_reason="Commercial use is not allowed", rejected_at=rejected_at)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        row = response.json()["results"][0]
        self.assertEqual("rejected", row["status"])
        self.assertEqual("Commercial use is not allowed", row["rejection_reason"])
        self.assertIsNotNone(row["decided_at"])

    def test_list_developer_access_where_approved_should_not_include_rejection_reason(self):
        # Arrange
        access_request = self._request(
            status=Status.APPROVED, rejection_reason="stale text", approved_at=timezone.now()
        )
        self._grant(access_request)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        row = response.json()["results"][0]
        self.assertIsNone(row["rejection_reason"])
        self.assertIsNotNone(row["decided_at"])
        self.assertTrue(row["access"]["is_active"])
        self.assertFalse(row["access"]["is_expired"])
        self.assertEqual(LicenseChoice.CC_BY_SA, row["access"]["effective_license"])

    def test_list_developer_access_where_new_version_published_after_grant_should_flag_updated_since_grant(self):
        # Arrange
        granted_at = timezone.now() - timedelta(days=10)
        newer_asset = self._asset(category=CategoryChoice.MUSHAF)
        older_asset = self._asset(category=CategoryChoice.MUSHAF)
        newer_request = self._request(asset=newer_asset, status=Status.APPROVED, approved_at=granted_at)
        older_request = self._request(asset=older_asset, status=Status.APPROVED, approved_at=granted_at)
        self._grant(newer_request, granted_at)
        self._grant(older_request, granted_at)
        self._publish(newer_asset, granted_at + timedelta(days=1), name="2.0")
        self._publish(older_asset, granted_at - timedelta(days=1), name="2.0")

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        rows = {row["id"]: row for row in response.json()["results"]}
        self.assertTrue(rows[newer_request.id]["updated_since_grant"])
        self.assertEqual("2.0", rows[newer_request.id]["latest_version"]["name"])
        self.assertFalse(rows[older_request.id]["updated_since_grant"])

    def test_list_developer_access_where_status_filter_pending_should_return_pending_only(self):
        # Arrange
        pending = self._request(status=Status.PENDING)
        self._request(status=Status.REJECTED)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL, {"status": "pending"})

        # Assert
        body = response.json()
        self.assertEqual([pending.id], [row["id"] for row in body["results"]])
        self.assertEqual(1, body["count"])

    def test_list_developer_access_where_no_requests_should_return_empty_page(self):
        # Arrange
        self._request(user=self.other)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        self.assertEqual(200, response.status_code)
        self.assertEqual({"results": [], "count": 0}, response.json())

    def test_list_developer_access_where_anonymous_should_return_401(self):
        # Arrange
        self.authenticate_user(None)

        # Act
        response = self.client.get(URL)

        # Assert
        self.assertEqual(401, response.status_code)

    def test_list_developer_access_where_rows_grow_should_keep_query_count_constant(self):
        # Arrange
        categories = [CategoryChoice.RECITATION, CategoryChoice.MUSHAF, CategoryChoice.TEXT, CategoryChoice.FONT]

        def make_rows(count: int) -> None:
            for i in range(count):
                asset = self._asset(category=categories[i % len(categories)])
                access_request = self._request(asset=asset, status=Status.APPROVED, approved_at=timezone.now())
                self._grant(access_request)
                self._publish(asset, timezone.now())

        self.authenticate_user(self.user)
        make_rows(3)
        with CaptureQueriesContext(connection) as small:
            small_response = self.client.get(URL)
        make_rows(7)

        # Act
        with CaptureQueriesContext(connection) as large:
            large_response = self.client.get(URL)

        # Assert
        self.assertEqual(3, small_response.json()["count"])
        self.assertEqual(10, large_response.json()["count"])
        self.assertEqual(len(small), len(large))

    def test_list_developer_access_where_recitation_quality_published_after_grant_should_flag_updated_since_grant(
        self,
    ):
        # Arrange
        granted_at = timezone.now() - timedelta(days=10)
        asset = self._asset(category=CategoryChoice.RECITATION)
        access_request = self._request(asset=asset, status=Status.APPROVED, approved_at=granted_at)
        self._grant(access_request, granted_at)
        self._publish(asset, granted_at - timedelta(days=1), name="1.0")
        published_at = granted_at + timedelta(days=2)
        self._publish(asset, published_at, name="1.1")

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        row = response.json()["results"][0]
        self.assertTrue(row["updated_since_grant"])
        self.assertEqual("1.1", row["latest_version"]["name"])
        self.assertAlmostEqual(
            published_at,
            datetime.fromisoformat(row["latest_version"]["published_at"]),
            delta=timedelta(milliseconds=1),
        )

    def test_list_developer_access_where_newest_wins_version_never_published_should_date_it_by_creation(self):
        # Arrange
        granted_at = timezone.now() - timedelta(days=10)
        asset = self._asset(category=CategoryChoice.PROGRAM)
        access_request = self._request(asset=asset, status=Status.APPROVED, approved_at=granted_at)
        self._grant(access_request, granted_at)
        created_at = granted_at + timedelta(days=3)
        self._publish(asset, created_at, name="2.0")

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        row = response.json()["results"][0]
        self.assertTrue(row["updated_since_grant"])
        self.assertEqual("2.0", row["latest_version"]["name"])
        self.assertAlmostEqual(
            created_at, datetime.fromisoformat(row["latest_version"]["published_at"]), delta=timedelta(milliseconds=1)
        )

    def test_list_developer_access_where_asset_not_ready_should_not_show_latest_version(self):
        # Arrange
        granted_at = timezone.now() - timedelta(days=10)
        asset = self._asset(category=CategoryChoice.MUSHAF)
        access_request = self._request(asset=asset, status=Status.APPROVED, approved_at=granted_at)
        self._grant(access_request, granted_at)
        self._publish(asset, granted_at + timedelta(days=1))
        Asset.objects.filter(pk=asset.pk).update(status=StatusChoice.DRAFT)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        row = response.json()["results"][0]
        self.assertIsNone(row["latest_version"])
        self.assertFalse(row["updated_since_grant"])

    def test_list_developer_access_where_default_language_hidden_should_not_show_latest_version(self):
        # Arrange
        granted_at = timezone.now() - timedelta(days=10)
        asset = self._asset(category=CategoryChoice.TEXT)
        access_request = self._request(asset=asset, status=Status.APPROVED, approved_at=granted_at)
        self._grant(access_request, granted_at)
        version = self._publish(asset, granted_at + timedelta(days=1))
        AssetLanguage.objects.filter(pk=version.asset_language_id).update(status=StatusChoice.DRAFT)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        row = response.json()["results"][0]
        self.assertIsNone(row["latest_version"])
        self.assertFalse(row["updated_since_grant"])

    def test_latest_versions_where_categories_mixed_should_return_served_version_per_asset(self):
        # Arrange
        now = timezone.now()
        mushaf, text, program, recitation = (
            self._asset(category=c)
            for c in (CategoryChoice.MUSHAF, CategoryChoice.TEXT, CategoryChoice.PROGRAM, CategoryChoice.RECITATION)
        )
        expected = {}
        for asset in (mushaf, text):
            expected[asset.id] = self._publish(asset, now - timedelta(days=3), name="1.0")
            baker.make(  # committed later, never published: not served
                AssetVersion,
                asset=asset,
                asset_language=asset.get_or_create_source_language(),
                state=VersionStateChoice.PUBLISHED,
                name="2.0",
            )
        self._publish(program, now - timedelta(days=3), name="1.0")
        expected[program.id] = self._publish(program, now - timedelta(days=1), name="2.0")
        self._publish(recitation, now - timedelta(days=3), name="1.0")
        expected[recitation.id] = self._publish(recitation, now - timedelta(days=1), name="1.1")
        unserved = self._asset(category=CategoryChoice.MUSHAF)

        # Act
        result = DeveloperAccessService().latest_versions([*expected, unserved.id])

        # Assert
        self.assertEqual(
            {asset_id: version.id for asset_id, version in expected.items()},
            {asset_id: served.version_id for asset_id, served in result.items()},
        )
        for asset_id in (mushaf.id, text.id, program.id):
            self.assertEqual(Asset.objects.get(pk=asset_id).get_published_version().id, result[asset_id].version_id)

    @override_settings(CLOUDFLARE_R2_PUBLIC_BASE_URL="https://storage.example.test")
    def test_list_developer_access_where_open_asset_has_thumbnail_should_use_cdn_url(self):
        # Arrange
        asset = self._asset(is_open_access=True, thumbnail_url="asset_thumbnails/thumb.png")
        self._request(asset=asset)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        thumbnail = response.json()["results"][0]["asset"]["thumbnail_url"]
        self.assertTrue(thumbnail.startswith("https://storage.example.test/media/"), thumbnail)

    def test_list_developer_access_where_asset_is_installable_should_return_its_quran_pm_name(self):
        # Arrange
        shelf = Shelf.objects.create(publisher=self.publisher, owner="tafsir-house", slug="main", name="Main")
        suspended = Shelf.objects.create(
            publisher=self.publisher, owner="old-house", slug="main", name="Old", suspended_at=timezone.now()
        )
        official = self._asset(category=CategoryChoice.MUSHAF, slug="hafs-mushaf")
        community = self._asset(category=CategoryChoice.MUSHAF, slug="warsh-mushaf", shelf=shelf)
        on_suspended = self._asset(category=CategoryChoice.MUSHAF, slug="qalun-mushaf", shelf=suspended)
        unpublished = self._asset(category=CategoryChoice.MUSHAF, slug="draft-mushaf")
        recitation = self._asset(category=CategoryChoice.RECITATION)
        not_semver = self._asset(category=CategoryChoice.MUSHAF, slug="named-mushaf")
        for asset in (official, community, on_suspended, recitation):
            self._publish(asset, timezone.now() - timedelta(days=1))
        self._publish(not_semver, timezone.now() - timedelta(days=1), name="release")
        for asset in (official, community, on_suspended, unpublished, recitation, not_semver):
            self._request(asset=asset, status=Status.APPROVED)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        names = {row["asset"]["id"]: row["install_name"] for row in response.json()["results"]}
        self.assertEqual(
            {
                official.pk: "hafs-mushaf",
                community.pk: "tafsir-house/main/warsh-mushaf",
                on_suspended.pk: None,
                unpublished.pk: None,
                recitation.pk: None,
                not_semver.pk: None,  # quran-pm installs SemVer-named versions only
            },
            names,
        )
