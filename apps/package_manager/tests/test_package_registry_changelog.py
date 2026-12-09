"""POST /packages/changelog/: the release notes an update pull request shows."""

from datetime import timedelta

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from apps.content.models import Asset, AssetVersion, CategoryChoice, StatusChoice, VersionStateChoice
from apps.content.tests.publishing import publish
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher


@override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True, FRONTEND_BASE_URL="https://cms.example")
class PackageChangelogTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()  # the public package API is throttled per client
        self.publisher = baker.make(Publisher, name="P")
        self.asset = self._mushaf("m1")
        self._clock = timezone.now() - timedelta(days=10)

    def _mushaf(self, slug: str, *, open_access: bool = True) -> Asset:
        return baker.make(
            Asset,
            category=CategoryChoice.MUSHAF,
            publisher=self.publisher,
            status=StatusChoice.READY,
            is_open_access=open_access,
            language="ar",
            slug=slug,
            name=slug.upper(),
        )

    def _commit(
        self, name: str, *, asset: Asset | None = None, en: str = "", ar: str = "", published: bool = True
    ) -> AssetVersion:
        """A committed mushaf version, newer than the previous one, published as an upload
        with "publish now" is (unless ``published`` is False)."""
        asset = asset or self.asset
        self._clock += timedelta(hours=1)
        version = baker.make(
            AssetVersion,
            asset=asset,
            asset_language=asset.get_or_create_source_language(),
            name=name,
            summary_en=en,
            summary_ar=ar,
            state=VersionStateChoice.PUBLISHED,
            file_url=ContentFile(b"x", name=f"{name}.pdf"),
        )
        AssetVersion.objects.filter(pk=version.pk).update(created_at=self._clock)
        version.refresh_from_db()
        return publish(version) if published else version

    def _changelog(self, *entries: dict):
        return self.client.post(
            "/packages/changelog/", data={"entries": list(entries)}, content_type="application/json"
        )

    def test_package_changelog_where_versions_skipped_should_list_each_in_range_newest_first(self):
        # Arrange
        self._commit("1.0.0", en="first")
        self._commit("1.1.0", en="Fixed page 5", ar="تصحيح الصفحة 5")
        self._commit("1.2.0-beta.1", en="beta")
        self._commit("1.2.0", en="New fonts", ar="خطوط جديدة")
        self._commit("1.3.0", en="too new")

        # Act
        response = self._changelog({"name": "mushaf", "slug": "m1", "from_version": "1.0.0", "to_version": "1.2.0"})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        result = response.json()["results"][0]
        self.assertEqual("mushaf", result["name"])
        self.assertEqual("m1", result["slug"])
        self.assertEqual("ar", result["language"])
        self.assertEqual(f"https://cms.example/gallery/asset/{self.asset.pk}", result["url"])
        self.assertEqual(["1.2.0", "1.1.0"], [v["version"] for v in result["versions"]])
        self.assertEqual(
            {"version": "1.1.0", "summary_en": "Fixed page 5", "summary_ar": "تصحيح الصفحة 5", "withdrawn": False},
            {k: v for k, v in result["versions"][1].items() if k != "created_at"},
        )

    def test_package_changelog_where_no_from_version_should_list_only_the_target(self):
        # Arrange
        self._commit("1.0.0", en="first")
        self._commit("1.1.0", en="second")

        # Act
        response = self._changelog({"slug": "m1", "to_version": "1.1.0"})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        result = response.json()["results"][0]
        self.assertEqual("m1", result["name"])
        self.assertEqual(["1.1.0"], [v["version"] for v in result["versions"]])

    def test_package_changelog_where_target_is_prerelease_should_list_it(self):
        # Arrange
        self._commit("1.0.0")
        self._commit("1.1.0-rc.1", en="candidate")

        # Act
        response = self._changelog({"slug": "m1", "from_version": "1.0.0", "to_version": "1.1.0-rc.1"})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["1.1.0-rc.1"], [v["version"] for v in response.json()["results"][0]["versions"]])

    def test_package_changelog_where_publisher_rolled_back_should_flag_withdrawn_and_skip_unpublished(self):
        # Arrange
        first = self._commit("1.0.0")
        self._commit("1.1.0", en="withdrawn one")
        self._commit("1.2.0", en="current")
        self._commit("1.3.0", en="never published", published=False)
        publish(first)  # the publisher rolls back past 1.1.0 and 1.2.0

        # Act
        response = self._changelog({"slug": "m1", "from_version": "1.0.0", "to_version": "1.3.0"})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        versions = response.json()["results"][0]["versions"]
        self.assertEqual([("1.2.0", True), ("1.1.0", True)], [(v["version"], v["withdrawn"]) for v in versions])

    def test_package_changelog_where_asset_gated_and_anonymous_should_return_401(self):
        # Arrange
        gated = self._mushaf("gated", open_access=False)
        self._commit("1.0.0", asset=gated)

        # Act
        response = self._changelog({"slug": "gated", "to_version": "1.0.0"})

        # Assert
        self.assertEqual(401, response.status_code)
        self.assertEqual("authentication_required", response.json()["error_name"])

    def test_package_changelog_where_slug_unknown_should_return_404(self):
        # Arrange
        self._commit("1.0.0")

        # Act
        response = self._changelog({"slug": "m1", "to_version": "1.0.0"}, {"slug": "nope", "to_version": "1.0.0"})

        # Assert
        self.assertEqual(404, response.status_code)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_package_changelog_where_language_unknown_should_return_404(self):
        # Arrange
        self._commit("1.0.0")

        # Act
        response = self._changelog({"slug": "m1", "language": "fr", "to_version": "1.0.0"})

        # Assert
        self.assertEqual(404, response.status_code)
        self.assertEqual("language_not_found", response.json()["error_name"])

    def test_package_changelog_where_version_not_semver_should_return_400(self):
        # Arrange
        self._commit("1.0.0")

        # Act
        response = self._changelog({"slug": "m1", "from_version": "latest", "to_version": "1.0.0"})

        # Assert
        self.assertEqual(400, response.status_code)
        self.assertEqual("invalid_version", response.json()["error_name"])

    def test_package_changelog_where_more_versions_should_not_run_more_queries(self):
        # Arrange
        self._commit("1.0.0")
        self._commit("1.1.0")
        entry = {"slug": "m1", "from_version": "1.0.0", "to_version": "9.0.0"}
        with CaptureQueriesContext(connection) as few:
            self._changelog(entry)
        for minor in range(2, 12):
            self._commit(f"1.{minor}.0", en=f"notes {minor}")
        cache.clear()

        # Act
        with CaptureQueriesContext(connection) as many:
            response = self._changelog(entry)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(11, len(response.json()["results"][0]["versions"]))
        self.assertEqual(len(few), len(many))

    def test_package_changelog_where_from_version_empty_should_return_400(self):
        # Arrange
        self._commit("1.0.0")

        # Act
        response = self._changelog({"slug": "m1", "from_version": "", "to_version": "1.0.0"})

        # Assert
        self.assertEqual(400, response.status_code)
        self.assertEqual("invalid_version", response.json()["error_name"])
