from datetime import timedelta

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetTemplateChoice,
    AssetVersion,
    CategoryChoice,
    LicenseChoice,
    Qiraah,
    Reciter,
    StatusChoice,
    VersionStateChoice,
)
from apps.content.services.developer_access import DeveloperAccessService
from apps.core.tests.base import BaseTestCase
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

    def _version(self, asset: Asset, first_published_at, name="1.0") -> AssetVersion:
        return baker.make(
            AssetVersion,
            asset=asset,
            asset_language=asset.get_or_create_source_language(),
            state=VersionStateChoice.PUBLISHED,
            name=name,
            first_published_at=first_published_at,
            file_url="versions/export.json",
        )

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
        for asset, published_at in (
            (newer_asset, granted_at + timedelta(days=1)),
            (older_asset, granted_at - timedelta(days=1)),
        ):
            version = self._version(asset, published_at, name="2.0")
            rendition = version.asset_language
            rendition.published_version = version
            rendition.save()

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
                version = self._version(asset, timezone.now())
                if asset.category in (CategoryChoice.MUSHAF, CategoryChoice.TEXT, CategoryChoice.FONT):
                    version.asset_language.published_version = version
                    version.asset_language.save()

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

    def test_latest_versions_where_categories_mixed_should_mirror_get_published_version(self):
        # Arrange
        now = timezone.now()
        assets = [
            self._asset(category=c) for c in (CategoryChoice.RECITATION, CategoryChoice.MUSHAF, CategoryChoice.TEXT)
        ]
        for asset in assets:
            old = self._version(asset, now - timedelta(days=3), name="1.0")
            self._version(asset, now - timedelta(days=1), name="2.0")
            if asset.category != CategoryChoice.RECITATION:
                old.asset_language.published_version = old
                old.asset_language.save()
        unserved = self._asset(category=CategoryChoice.MUSHAF)

        # Act
        result = DeveloperAccessService().latest_versions([a.id for a in assets] + [unserved.id])

        # Assert
        for asset in assets:
            self.assertEqual(asset.get_published_version().id, result[asset.id].id)
        self.assertNotIn(unserved.id, result)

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
