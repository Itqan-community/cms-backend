"""Public package API: language-aware requests, absolute download URLs, and
generating a version's file on its first download."""

from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetLanguage,
    AssetTemplateChoice,
    AssetVersion,
    AssetVersionChange,
    AssetVersionEntry,
    ChangeTypeChoice,
    StatusChoice,
    VersionStateChoice,
)
from apps.content.tests.publishing import publish
from apps.core.tests.base import BaseTestCase
from apps.package_manager.services import download_links
from apps.package_manager.services.download_links import download_token
from apps.publishers.models import Publisher
from apps.quran.models import Ayah, Surah
from apps.users.models import APIKey, User

R2_SETTINGS = {
    "CLOUDFLARE_R2_ENDPOINT": "https://acct.r2.cloudflarestorage.com",
    "CLOUDFLARE_R2_PUBLIC_BASE_URL": "https://storage.example.com",
}


class PackageApiTestCase(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher)
        surah = baker.make(Surah, id=1, name="الفاتحة", ayahs_count=2)
        self.ayah1 = baker.make(Ayah, id=1, surah=surah, number_in_surah=1, text="a1")
        self.ayah2 = baker.make(Ayah, id=2, surah=surah, number_in_surah=2, text="a2")
        self.asset = Asset.objects.create(
            status=StatusChoice.READY,
            name="Tafsir",
            slug="tafsir",
            publisher=self.publisher,
            category="text",
            template=AssetTemplateChoice.AYAH,
            license="CC0",
            file_size="1 MB",
            format="csv",
            description="desc",
            language="ar",
        )

    def _language(self, code: str, *, status: str = StatusChoice.READY) -> AssetLanguage:
        return AssetLanguage.objects.create(asset=self.asset, language=code, is_source=False, status=status)

    def _version(self, name: str, *, language: AssetLanguage | None = None, with_file: bool = True) -> AssetVersion:
        version = baker.make(
            AssetVersion,
            asset=self.asset,
            asset_language=language or self.asset.get_or_create_source_language(),
            name=name,
            state=VersionStateChoice.PUBLISHED,
        )
        # Published as committed, so the newest commit is what consumers get.
        publish(version)
        if with_file:
            version.file_url = SimpleUploadedFile(name=f"tafsir-{name}.csv", content=b"surah,ayah,text\n")
            version.save()
        return version

    def _pruned_version(self, name: str, *, language: AssetLanguage | None = None) -> AssetVersion:
        """A superseded commit: no file, no entries, only its stored changes
        on top of an earlier snapshot."""
        anchor = self._version("0.9", language=language, with_file=False)
        baker.make(AssetVersionEntry, version=anchor, ayah=self.ayah1, text="first", order=1)
        pruned = self._version(name, language=language, with_file=False)
        baker.make(
            AssetVersionChange,
            version=pruned,
            ayah=self.ayah2,
            change_type=ChangeTypeChoice.ADDED,
            new_text="second",
            order=2,
        )
        return pruned


class PackageLanguageApiTests(PackageApiTestCase):
    def test_resolve_package_manifest_where_entries_name_two_languages_should_return_both(self):
        # Arrange
        source = self._version("2.0")
        azerbaijani = self._version("1.0", language=self._language("az"))

        # Act
        response = self.client.post(
            "/packages/resolve/manifest/",
            data={
                "assets": {
                    "tafsir": "^2.0.0",
                    "tafsir-az": {"asset": "tafsir", "language": "az", "version": "^1.0.0"},
                }
            },
            content_type="application/json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        by_name = {r["name"]: r for r in response.json()["results"]}
        self.assertEqual(source.pk, by_name["tafsir"]["asset_version_id"])
        self.assertEqual("ar", by_name["tafsir"]["language"])
        self.assertEqual(azerbaijani.pk, by_name["tafsir-az"]["asset_version_id"])
        self.assertEqual("az", by_name["tafsir-az"]["language"])
        self.assertEqual("tafsir", by_name["tafsir-az"]["slug"])

    def test_resolve_package_manifest_where_entry_object_omits_asset_should_use_entry_name(self):
        # Arrange
        version = self._version("1.0", language=self._language("az"))

        # Act
        response = self.client.post(
            "/packages/resolve/manifest/",
            data={"assets": {"tafsir": {"language": "az", "version": "1.0"}}},
            content_type="application/json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(version.pk, response.json()["results"][0]["asset_version_id"])

    def test_resolve_package_single_where_language_query_given_should_resolve_that_language(self):
        # Arrange
        self._version("2.0")
        azerbaijani = self._version("1.0", language=self._language("az"))

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=^1.0.0&language=az")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(azerbaijani.pk, response.json()["result"]["asset_version_id"])
        self.assertEqual("az", response.json()["result"]["language"])

    def test_resolve_package_single_where_language_is_draft_should_return_404(self):
        # Arrange
        self._version("1.0", language=self._language("az", status=StatusChoice.DRAFT))

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0&language=az")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("language_not_found", response.json()["error_name"])


class PackageAssetStatusApiTests(PackageApiTestCase):
    def test_resolve_package_single_where_asset_is_draft_should_return_404(self):
        # Arrange
        self._version("1.0")
        self.asset.status = StatusChoice.DRAFT
        self.asset.save()

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_resolve_package_manifest_where_asset_is_draft_should_return_404(self):
        # Arrange
        self._version("1.0")
        self.asset.status = StatusChoice.DRAFT
        self.asset.save()

        # Act
        response = self.client.post(
            "/packages/resolve/manifest/", data={"assets": {"tafsir": "1.0"}}, content_type="application/json"
        )

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_download_package_file_where_asset_is_draft_should_return_404(self):
        # Arrange
        version = self._version("1.0")
        self.asset.status = StatusChoice.DRAFT
        self.asset.save()

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("version_not_found", response.json()["error_name"])


class PackageDownloadUrlApiTests(PackageApiTestCase):
    def test_resolve_package_single_where_version_has_file_should_return_absolute_file_url(self):
        # Arrange
        version = self._version("1.0")

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(f"http://testserver{version.file_url.url}", response.json()["result"]["download_url"])

    def test_resolve_package_single_where_version_has_no_file_should_return_download_endpoint(self):
        # Arrange
        version = self._pruned_version("1.0")

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            f"http://testserver/packages/download/{version.pk}/tafsir-ar-1.0.csv/",
            response.json()["result"]["download_url"].partition("?")[0],
        )


class DownloadPackageFileTests(PackageApiTestCase):
    @override_settings(**R2_SETTINGS)
    def test_download_package_file_where_r2_and_open_access_should_redirect_to_the_cdn(self):
        # Arrange
        version = self._version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        self.assertEqual(f"https://storage.example.com/media/{version.file_url.name}", response["Location"])

    @override_settings(**R2_SETTINGS)
    def test_download_package_file_where_r2_and_restricted_should_keep_the_signed_url(self):
        # Arrange
        self.asset.is_open_access = False
        self.asset.save(update_fields=["is_open_access"])
        version = self._version("1.0")
        user = baker.make(User)
        request = baker.make(
            AssetAccessRequest, developer_user=user, asset=self.asset, status=AssetAccessRequest.StatusChoice.APPROVED
        )
        baker.make(AssetAccess, asset_access_request=request, user=user, asset=self.asset)
        _, raw_key = APIKey.objects.create_key(name="test-key", user=user)

        # Act
        response = self.client.get(
            f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/", headers={"x-api-key": raw_key}
        )

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        self.assertEqual(f"http://testserver{version.file_url.url}", response["Location"])

    @override_settings(**R2_SETTINGS)
    def test_resolve_where_r2_and_open_access_should_return_a_cdn_download_url(self):
        # Arrange
        version = self._version("1.0")

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            f"https://storage.example.com/media/{version.file_url.name}", response.json()["result"]["download_url"]
        )

    def test_download_package_file_where_version_has_file_should_redirect_to_it(self):
        # Arrange
        version = self._version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        self.assertEqual(f"http://testserver{version.file_url.url}", response["Location"])

    def test_download_package_file_where_version_has_no_file_should_generate_and_save_it(self):
        # Arrange
        version = self._pruned_version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        version.refresh_from_db()
        self.assertTrue(version.file_url)
        self.assertEqual(f"http://testserver{version.file_url.url}", response["Location"])
        with version.file_url.open("rb") as f:
            self.assertEqual(b"surah,ayah,text\r\n1,1,first\r\n1,2,second\r\n", f.read())
        self.assertEqual(len(b"surah,ayah,text\r\n1,1,first\r\n1,2,second\r\n"), version.size_bytes)

    def test_download_package_file_where_called_twice_should_generate_once(self):
        # Arrange
        version = self._pruned_version("1.0")
        self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")
        version.refresh_from_db()
        first_name = version.file_url.name

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        version.refresh_from_db()
        self.assertEqual(first_name, version.file_url.name)

    def test_download_package_file_where_version_has_no_content_should_return_404(self):
        # Arrange
        version = self._version("1.0", with_file=False)

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("version_not_found", response.json()["error_name"])

    def test_download_package_file_where_language_is_draft_should_return_404(self):
        # Arrange
        version = self._version("1.0", language=self._language("az", status=StatusChoice.DRAFT))

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-az-1.0.csv/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("version_not_found", response.json()["error_name"])

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_download_package_file_where_restricted_and_anonymous_should_return_401(self):
        # Arrange
        self.asset.is_open_access = False
        self.asset.save()
        version = self._pruned_version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_required", response.json()["error_name"])
        version.refresh_from_db()
        self.assertFalse(version.file_url)


@override_settings(ENABLE_API_KEY_AUTH=True, ENABLE_ANONYMOUS_TRAFFIC=False)
class SignedDownloadLinkTests(PackageApiTestCase):
    """`quran-pm` fetches `download_url` without its API key, so the link itself has to be enough."""

    def _assert_key_required(self, response) -> None:
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_required", response.json()["error_name"])

    def test_download_package_file_where_link_comes_from_resolve_should_work_without_the_key(self):
        # Arrange
        self._pruned_version("1.0")
        _, raw_key = APIKey.objects.create_key(name="CLI", user=baker.make(User))
        for query in ("version=1.0", "version=1.0&format=json"):
            with self.subTest(query=query):
                resolved = self.client.get(f"/packages/resolve/tafsir/?{query}", headers={"x-api-key": raw_key})
                url = resolved.json()["result"]["download_url"]

                # Act
                response = self.client.get(url)

                # Assert
                self.assertEqual(302, response.status_code, response.content)

    def test_download_package_file_where_no_key_and_no_token_should_return_401(self):
        # Arrange
        version = self._version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/")

        # Assert
        self._assert_key_required(response)

    def test_download_package_file_where_token_is_for_another_version_or_forged_should_return_401(self):
        # Arrange
        version = self._version("1.0")

        for token in (download_token(version.pk + 1), "forged"):
            with self.subTest(token=token):
                # Act
                response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/?token={token}")

                # Assert
                self._assert_key_required(response)

    def test_download_package_file_where_token_expired_should_return_401(self):
        # Arrange
        version = self._version("1.0")
        token = download_token(version.pk)

        # Act
        with patch.object(download_links, "LINK_MAX_AGE_SECONDS", -1):
            response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/?token={token}")

        # Assert
        self._assert_key_required(response)

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_download_package_file_where_token_valid_but_asset_restricted_should_return_401(self):
        # Arrange: the token stands for the key requirement, not for an access grant
        version = self._version("1.0")
        self.asset.is_open_access = False
        self.asset.save()

        # Act
        response = self.client.get(
            f"/packages/download/{version.pk}/tafsir-ar-1.0.csv/?token={download_token(version.pk)}"
        )

        # Assert
        self._assert_key_required(response)

    def test_resolve_where_no_key_should_not_accept_a_download_token(self):
        # Arrange
        version = self._version("1.0")

        # Act
        response = self.client.get(f"/packages/resolve/tafsir/?version=1.0&token={download_token(version.pk)}")

        # Assert
        self._assert_key_required(response)
