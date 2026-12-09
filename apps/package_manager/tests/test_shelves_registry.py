"""Shelves in the package registry: community packages install only through their shelf."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from apps.core.tests.base import BaseTestCase
from apps.package_manager.models import Shelf
from apps.package_manager.services.shelf import ShelfService
from apps.package_manager.tests.shelf_helpers import make_package
from apps.publishers.models import Publisher


class ShelfRegistryTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Community Center")
        self.shelf = Shelf.objects.create(publisher=self.publisher, owner="community", slug="tafsirs", name="Tafsirs")
        self.official = make_package(self.publisher, "official-mushaf")
        self.community = make_package(self.publisher, "community-mushaf", shelf=self.shelf)

    def test_list_packages_where_no_shelf_given_should_list_only_official_packages(self):
        # Arrange (setUp)

        # Act
        response = self.client.get("/packages/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["official-mushaf"], [item["slug"] for item in response.json()["results"]])
        self.assertIsNone(response.json()["results"][0]["shelf"])

    def test_list_packages_where_shelf_given_should_list_its_packages_labelled(self):
        # Arrange (setUp)

        # Act
        response = self.client.get("/packages/?shelf=community/tafsirs")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        results = response.json()["results"]
        self.assertEqual(["community-mushaf"], [item["slug"] for item in results])
        self.assertEqual("community/tafsirs", results[0]["shelf"])

    def test_list_packages_where_shelf_unknown_should_return_404(self):
        # Arrange (setUp)

        # Act
        response = self.client.get("/packages/?shelf=community/nothing")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("shelf_not_found", response.json()["error_name"])

    def test_list_packages_where_shelf_suspended_should_return_410_with_reason(self):
        # Arrange
        Shelf.objects.filter(pk=self.shelf.pk).update(suspended_at=timezone.now(), suspension_reason="Altered text")

        # Act
        response = self.client.get("/packages/?shelf=community/tafsirs")

        # Assert
        self.assertEqual(410, response.status_code, response.content)
        self.assertEqual("shelf_suspended", response.json()["error_name"])
        self.assertIn("Altered text", response.json()["message"])

    def test_resolve_manifest_where_shelf_matches_should_resolve_and_echo_shelf(self):
        # Arrange
        body = {
            "assets": {
                "official-mushaf": "^1.0.0",
                "community-mushaf": {"version": "^1.0.0", "shelf": "community/tafsirs"},
            }
        }

        # Act
        response = self.client.post("/packages/resolve/manifest/", data=body, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        shelves = {item["slug"]: item["shelf"] for item in response.json()["results"]}
        self.assertEqual({"official-mushaf": None, "community-mushaf": "community/tafsirs"}, shelves)

    def test_resolve_manifest_where_community_package_named_without_shelf_should_return_404(self):
        # Arrange
        body = {"assets": {"community-mushaf": "^1.0.0"}}

        # Act
        response = self.client.post("/packages/resolve/manifest/", data=body, format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])
        self.assertIn("community/tafsirs/community-mushaf", response.json()["message"])

    def test_resolve_manifest_where_official_package_named_with_shelf_should_return_404(self):
        # Arrange
        body = {"assets": {"official-mushaf": {"version": "^1.0.0", "shelf": "community/tafsirs"}}}

        # Act
        response = self.client.post("/packages/resolve/manifest/", data=body, format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_resolve_manifest_where_package_on_other_shelf_should_return_404(self):
        # Arrange
        Shelf.objects.create(publisher=self.publisher, owner="community", slug="other", name="Other")
        body = {"assets": {"community-mushaf": {"version": "^1.0.0", "shelf": "community/other"}}}

        # Act
        response = self.client.post("/packages/resolve/manifest/", data=body, format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])
        self.assertIn("community/tafsirs", response.json()["message"])

    def test_resolve_manifest_where_shelf_unknown_should_return_shelf_not_found(self):
        # Arrange
        body = {"assets": {"missing": {"version": "^1.0.0", "shelf": "nobody/nothing"}}}

        # Act
        response = self.client.post("/packages/resolve/manifest/", data=body, format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("shelf_not_found", response.json()["error_name"])

    def test_resolve_manifest_where_shelf_suspended_should_return_410(self):
        # Arrange
        ShelfService().suspend(self.shelf, reason="Under review")
        body = {"assets": {"community-mushaf": {"version": "1.0.0", "shelf": "community/tafsirs"}}}

        # Act
        response = self.client.post("/packages/resolve/manifest/", data=body, format="json")

        # Assert
        self.assertEqual(410, response.status_code, response.content)
        self.assertEqual("shelf_suspended", response.json()["error_name"])
        self.assertIn("Under review", response.json()["message"])

    def test_resolve_single_where_shelf_query_matches_should_resolve(self):
        # Arrange (setUp)

        # Act
        response = self.client.get("/packages/resolve/community-mushaf/?version=^1.0.0&shelf=community/tafsirs")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("community/tafsirs", response.json()["result"]["shelf"])

    def test_resolve_single_where_community_package_without_shelf_should_return_404(self):
        # Arrange (setUp)

        # Act
        response = self.client.get("/packages/resolve/community-mushaf/?version=^1.0.0")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_changelog_where_community_package_without_shelf_should_return_404(self):
        # Arrange
        body = {"entries": [{"slug": "community-mushaf", "to_version": "1.0.0"}]}

        # Act
        response = self.client.post("/packages/changelog/", data=body, format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_changelog_where_shelf_matches_should_list_versions(self):
        # Arrange
        body = {"entries": [{"slug": "community-mushaf", "to_version": "1.0.0", "shelf": "community/tafsirs"}]}

        # Act
        response = self.client.post("/packages/changelog/", data=body, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["1.0.0"], [v["version"] for v in response.json()["results"][0]["versions"]])

    def test_resolve_manifest_where_official_entries_should_run_no_extra_queries_for_shelves(self):
        # Arrange
        body = {"assets": {"official-mushaf": "^1.0.0"}}
        with CaptureQueriesContext(connection) as without_shelf:
            self.client.post("/packages/resolve/manifest/", data=body, format="json")
        shelf_body = {"assets": {"community-mushaf": {"version": "^1.0.0", "shelf": "community/tafsirs"}}}

        # Act
        with CaptureQueriesContext(connection) as with_shelf:
            response = self.client.post("/packages/resolve/manifest/", data=shelf_body, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(len(without_shelf), len(with_shelf))


class PublicShelvesApiTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Community Center")
        self.shelf = Shelf.objects.create(
            publisher=self.publisher, owner="community", slug="tafsirs", name="Tafsirs", description="Our tafsirs"
        )
        make_package(self.publisher, "community-mushaf", shelf=self.shelf)

    def test_list_shelves_where_one_suspended_should_list_only_active_with_counts(self):
        # Arrange
        Shelf.objects.create(
            publisher=self.publisher, owner="community", slug="gone", name="Gone", suspended_at=timezone.now()
        )

        # Act
        response = self.client.get("/packages/shelves/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            [
                {
                    "address": "community/tafsirs",
                    "owner": "community",
                    "slug": "tafsirs",
                    "name": "Tafsirs",
                    "description": "Our tafsirs",
                    "publisher_name": "Community Center",
                    "package_count": 1,
                }
            ],
            response.json()["results"],
        )

    def test_get_shelf_where_exists_should_return_it(self):
        # Arrange (setUp)

        # Act
        response = self.client.get("/packages/shelves/community/tafsirs/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("community/tafsirs", response.json()["address"])

    def test_get_shelf_where_missing_should_return_404(self):
        # Arrange (setUp)

        # Act
        response = self.client.get("/packages/shelves/community/missing/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("shelf_not_found", response.json()["error_name"])

    def test_get_shelf_where_suspended_should_return_410(self):
        # Arrange
        Shelf.objects.filter(pk=self.shelf.pk).update(suspended_at=timezone.now(), suspension_reason="Reported")

        # Act
        response = self.client.get("/packages/shelves/community/tafsirs/")

        # Assert
        self.assertEqual(410, response.status_code, response.content)
        self.assertEqual("shelf_suspended", response.json()["error_name"])
