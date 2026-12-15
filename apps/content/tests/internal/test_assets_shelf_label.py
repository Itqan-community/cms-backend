"""Gallery: community shelf packages carry their shelf so the gallery can label them."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from apps.core.tests.base import BaseTestCase
from apps.package_manager.models import Shelf
from apps.package_manager.services.shelf import ShelfService
from apps.package_manager.tests.shelf_helpers import make_package
from apps.publishers.models import Publisher


class GalleryShelfLabelTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Community Center")
        self.shelf = Shelf.objects.create(publisher=self.publisher, owner="community", slug="tafsirs", name="Tafsirs")

    def test_list_assets_where_asset_on_shelf_should_return_shelf_and_null_for_official(self):
        # Arrange
        make_package(self.publisher, "community-mushaf", shelf=self.shelf)
        make_package(self.publisher, "official-mushaf")

        # Act
        response = self.client.get("/cms-api/assets/?ordering=name")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        shelves = {item["name"]: item["shelf"] for item in response.json()["results"]}
        self.assertEqual(
            {
                "Community-Mushaf": {"address": "community/tafsirs", "name": "Tafsirs"},
                "Official-Mushaf": None,
            },
            shelves,
        )

    def test_list_assets_where_more_shelf_assets_should_not_add_queries(self):
        # Arrange
        make_package(self.publisher, "community-1", shelf=self.shelf)
        with CaptureQueriesContext(connection) as few:
            self.client.get("/cms-api/assets/")
        other = Shelf.objects.create(publisher=self.publisher, owner="community", slug="other", name="Other")
        make_package(self.publisher, "community-2", shelf=other)
        make_package(self.publisher, "community-3", shelf=self.shelf)

        # Act
        with CaptureQueriesContext(connection) as many:
            response = self.client.get("/cms-api/assets/")

        # Assert
        self.assertEqual(3, response.json()["count"])
        self.assertEqual(len(few), len(many))

    def test_detail_assets_where_asset_on_shelf_should_return_shelf(self):
        # Arrange
        asset = make_package(self.publisher, "community-mushaf", shelf=self.shelf)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({"address": "community/tafsirs", "name": "Tafsirs"}, response.json()["shelf"])

    def test_detail_assets_where_asset_on_shelf_should_return_package_with_its_shelf(self):
        # Arrange
        asset = make_package(self.publisher, "community-mushaf", shelf=self.shelf)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(
            {"slug": "community-mushaf", "languages": [{"language": "ar", "is_source": True}]}, body["package"]
        )
        self.assertEqual("community/tafsirs", body["shelf"]["address"])

    def test_detail_assets_where_official_asset_should_return_package_without_shelf(self):
        # Arrange
        asset = make_package(self.publisher, "official-mushaf")

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(
            {"slug": "official-mushaf", "languages": [{"language": "ar", "is_source": True}]}, body["package"]
        )
        self.assertIsNone(body["shelf"])

    def test_detail_assets_where_shelf_suspended_should_return_null_package(self):
        # Arrange
        asset = make_package(self.publisher, "community-mushaf", shelf=self.shelf)
        ShelfService().suspend(self.shelf, reason="Altered text")

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIsNone(response.json()["package"])

    def test_detail_assets_where_shelf_marked_suspended_with_asset_still_ready_should_return_null_package(self):
        # Arrange
        asset = make_package(self.publisher, "community-mushaf", shelf=self.shelf)
        Shelf.objects.filter(pk=self.shelf.pk).update(suspended_at=timezone.now())

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIsNone(response.json()["package"])

    def test_detail_assets_where_asset_on_shelf_should_run_as_many_queries_as_official(self):
        # Arrange
        official = make_package(self.publisher, "official-mushaf")
        community = make_package(self.publisher, "community-mushaf", shelf=self.shelf)
        with CaptureQueriesContext(connection) as official_queries:
            self.client.get(f"/cms-api/assets/{official.id}/")

        # Act
        with CaptureQueriesContext(connection) as community_queries:
            response = self.client.get(f"/cms-api/assets/{community.id}/")

        # Assert
        self.assertIsNotNone(response.json()["package"])
        self.assertEqual(len(official_queries), len(community_queries))
