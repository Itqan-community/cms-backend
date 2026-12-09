"""Gallery: community shelf packages carry their shelf so the gallery can label them."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.core.tests.base import BaseTestCase
from apps.package_manager.models import Shelf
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
