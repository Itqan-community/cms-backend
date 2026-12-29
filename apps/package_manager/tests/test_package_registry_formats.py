"""Public package API: serving a text version in another file format (`format`)."""

import json
import os
import sqlite3
import tempfile
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import (
    AssetAccess,
    AssetAccessRequest,
    AssetVersion,
    CategoryChoice,
    StatusChoice,
    VersionStateChoice,
)
from apps.content.tests.publishing import publish
from apps.core.tests.base import BaseTestCase
from apps.package_manager.models import PackageExport
from apps.package_manager.services import package_formats
from apps.package_manager.services.package_formats import csv_to_json, csv_to_sqlite
from apps.package_manager.tests.test_package_registry_file_generation import R2_SETTINGS, PackageApiTestCase
from apps.users.models import APIKey, User

CSV = b"surah,ayah,text\r\n1,1,first\r\n1,2,second\r\n"


def _sqlite_rows(content: bytes) -> tuple[list[tuple], list[tuple]]:
    """(column name and type per column, rows) of the ``entries`` table."""
    fd, path = tempfile.mkstemp(suffix=".sqlite")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        db = sqlite3.connect(path)
        try:
            columns = [(row[1], row[2]) for row in db.execute("PRAGMA table_info(entries)")]
            rows = list(db.execute("SELECT * FROM entries ORDER BY rowid"))
        finally:
            db.close()
        return columns, rows
    finally:
        os.unlink(path)


class PackageFormatConverterTests(BaseTestCase):
    def test_csv_to_json_where_ayah_csv_should_key_rows_by_header_with_integer_units(self):
        # Arrange
        content = "surah,ayah,question,answer\n1,1,س,ج\n1,2,,\n".encode()

        # Act
        result = json.loads(csv_to_json(content))

        # Assert
        self.assertEqual(
            [
                {"surah": 1, "ayah": 1, "question": "س", "answer": "ج"},
                {"surah": 1, "ayah": 2, "question": "", "answer": ""},
            ],
            result,
        )

    def test_csv_to_json_where_text_has_commas_and_newlines_should_keep_them(self):
        # Arrange
        content = b'surah,text\n1,"a, b\nc"\n'

        # Act
        result = json.loads(csv_to_json(content))

        # Assert
        self.assertEqual([{"surah": 1, "text": "a, b\nc"}], result)

    def test_csv_to_sqlite_where_ayah_csv_should_store_one_row_per_unit(self):
        # Arrange
        content = "surah,ayah,text\n1,1,أ\n1,2,\n".encode()

        # Act
        columns, rows = _sqlite_rows(csv_to_sqlite(content))

        # Assert
        self.assertEqual([("surah", "INTEGER"), ("ayah", "INTEGER"), ("text", "TEXT")], columns)
        self.assertEqual([(1, 1, "أ"), (1, 2, "")], rows)

    def test_csv_to_sqlite_where_group_template_should_type_range_columns_as_integers(self):
        # Arrange
        content = b"from_surah,from_ayah,to_surah,to_ayah,text\n1,1,1,3,x\n"

        # Act
        columns, rows = _sqlite_rows(csv_to_sqlite(content))

        # Assert
        self.assertEqual(["INTEGER"] * 4 + ["TEXT"], [kind for _name, kind in columns])
        self.assertEqual([(1, 1, 1, 3, "x")], rows)


class PackageFormatApiTests(PackageApiTestCase):
    def _csv_version(self, name: str) -> AssetVersion:
        version = self._version(name, with_file=False)
        version.file_url = SimpleUploadedFile(name=f"tafsir-{name}.csv", content=CSV)
        version.save()
        return version

    def test_list_packages_where_asset_is_a_mushaf_should_offer_no_formats(self):
        # Arrange
        mushaf = baker.make(
            "content.Asset",
            status=StatusChoice.READY,
            slug="mushaf",
            category=CategoryChoice.MUSHAF,
            publisher=self.publisher,
            in_cli=True,
        )
        version = baker.make(AssetVersion, asset=mushaf, name="1.0", state=VersionStateChoice.PUBLISHED)
        version.file_url = SimpleUploadedFile(name="mushaf.zip", content=b"zip")
        version.save()
        publish(version)
        self._csv_version("1.0")

        # Act
        response = self.client.get("/packages/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        formats = {item["slug"]: item["formats"] for item in response.json()["results"]}
        self.assertEqual({"mushaf": [], "tafsir": ["csv", "json", "sqlite"]}, formats)

    def test_resolve_package_single_where_format_has_no_export_yet_should_return_download_endpoint(self):
        # Arrange
        version = self._csv_version("1.0")

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0&format=json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        result = response.json()["result"]
        self.assertEqual("json", result["format"])
        self.assertEqual(
            f"http://testserver/packages/download/{version.pk}/tafsir-ar-1.0.json/?format=json",
            result["download_url"].partition("&token=")[0],
        )

    def test_resolve_package_single_where_format_omitted_should_return_null_format(self):
        # Arrange
        version = self._csv_version("1.0")

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        result = response.json()["result"]
        self.assertIsNone(result["format"])
        self.assertEqual(f"http://testserver{version.file_url.url}", result["download_url"])

    def test_resolve_package_single_where_format_is_the_stored_csv_should_return_the_stored_file(self):
        # Arrange
        version = self._csv_version("1.0")

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0&format=CSV")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        result = response.json()["result"]
        self.assertEqual("csv", result["format"])
        self.assertEqual(f"http://testserver{version.file_url.url}", result["download_url"])
        self.assertFalse(PackageExport.objects.exists())

    def test_resolve_package_single_where_format_not_offered_should_return_400(self):
        # Arrange
        self._csv_version("1.0")

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0&format=xlsx")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("format_not_available", response.json()["error_name"])

    def test_download_package_file_where_format_json_should_convert_store_and_redirect(self):
        # Arrange
        version = self._csv_version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.json/?format=json")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        export = PackageExport.objects.get(version=version, format="json")
        self.assertEqual(f"http://testserver{export.file.url}", response["Location"])
        self.assertTrue(export.file.name.startswith(f"uploads/assets/{self.asset.pk}/versions/{version.pk}/"))
        with export.file.open("rb") as handle:
            content = handle.read()
        self.assertEqual(
            [{"surah": 1, "ayah": 1, "text": "first"}, {"surah": 1, "ayah": 2, "text": "second"}], json.loads(content)
        )
        self.assertEqual(len(content), export.size_bytes)

    def test_download_package_file_where_format_sqlite_should_serve_a_database(self):
        # Arrange
        version = self._csv_version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.sqlite/?format=sqlite")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        export = PackageExport.objects.get(version=version, format="sqlite")
        with export.file.open("rb") as handle:
            _columns, rows = _sqlite_rows(handle.read())
        self.assertEqual([(1, 1, "first"), (1, 2, "second")], rows)

    def test_download_package_file_where_called_twice_should_convert_once(self):
        # Arrange
        version = self._csv_version("1.0")
        url = f"/packages/download/{version.pk}/tafsir-ar-1.0.json/?format=json"
        self.client.get(url)

        # Act
        with patch.object(package_formats, package_formats.csv_to_json.__name__) as convert:
            response = self.client.get(url)

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        convert.assert_not_called()
        self.assertEqual(1, PackageExport.objects.filter(version=version).count())

    def test_download_package_file_where_format_not_offered_should_return_400(self):
        # Arrange
        version = self._csv_version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.xml/?format=xml")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("format_not_available", response.json()["error_name"])

    def test_download_package_file_where_version_was_pruned_should_convert_its_rebuilt_content(self):
        # Arrange
        version = self._pruned_version("1.0")

        # Act
        response = self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.json/?format=json")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        export = PackageExport.objects.get(version=version, format="json")
        with export.file.open("rb") as handle:
            self.assertEqual(
                [{"surah": 1, "ayah": 1, "text": "first"}, {"surah": 1, "ayah": 2, "text": "second"}],
                json.loads(handle.read()),
            )

    def test_resolve_package_manifest_where_export_is_stored_should_return_its_file_url(self):
        # Arrange
        version = self._csv_version("1.0")
        self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.json/?format=json")
        export = PackageExport.objects.get(version=version, format="json")

        # Act
        response = self.client.post(
            "/packages/resolve/manifest/",
            data={
                "assets": {
                    "tafsir": {"version": "1.0", "format": "json"},
                    "tafsir-csv": {"asset": "tafsir", "version": "1.0"},
                }
            },
            content_type="application/json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        by_name = {item["name"]: item for item in response.json()["results"]}
        self.assertEqual("json", by_name["tafsir"]["format"])
        self.assertEqual(f"http://testserver{export.file.url}", by_name["tafsir"]["download_url"])
        self.assertIsNone(by_name["tafsir-csv"]["format"])
        self.assertEqual(f"http://testserver{version.file_url.url}", by_name["tafsir-csv"]["download_url"])

    def test_resolve_package_manifest_where_no_entry_has_a_format_should_not_query_exports(self):
        # Arrange
        self._csv_version("1.0")

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                "/packages/resolve/manifest/", data={"assets": {"tafsir": "1.0"}}, content_type="application/json"
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertFalse([q for q in queries.captured_queries if PackageExport._meta.db_table in q["sql"]])

    @override_settings(**R2_SETTINGS)
    def test_resolve_where_r2_and_open_access_should_return_a_cdn_export_url(self):
        # Arrange
        version = self._csv_version("1.0")
        self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.json/?format=json")
        export = PackageExport.objects.get(version=version, format="json")

        # Act
        response = self.client.get("/packages/resolve/tafsir/?version=1.0&format=json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            f"https://storage.example.com/media/{export.file.name}", response.json()["result"]["download_url"]
        )

    @override_settings(**R2_SETTINGS)
    def test_download_package_file_where_r2_and_restricted_should_redirect_to_the_signed_export_url(self):
        # Arrange
        self.asset.is_open_access = False
        self.asset.save(update_fields=["is_open_access"])
        version = self._csv_version("1.0")
        user = baker.make(User)
        request = baker.make(
            AssetAccessRequest, developer_user=user, asset=self.asset, status=AssetAccessRequest.StatusChoice.APPROVED
        )
        baker.make(AssetAccess, asset_access_request=request, user=user, asset=self.asset)
        _, raw_key = APIKey.objects.create_key(name="test-key", user=user)

        # Act
        response = self.client.get(
            f"/packages/download/{version.pk}/tafsir-ar-1.0.json/?format=json", headers={"x-api-key": raw_key}
        )

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        export = PackageExport.objects.get(version=version, format="json")
        self.assertEqual(f"http://testserver{export.file.url}", response["Location"])

    def test_delete_version_where_export_exists_should_delete_the_export_and_its_file(self):
        # Arrange
        version = self._csv_version("1.0")
        self.client.get(f"/packages/download/{version.pk}/tafsir-ar-1.0.json/?format=json")
        export = PackageExport.objects.get(version=version, format="json")
        storage, name = export.file.storage, export.file.name

        # Act
        version.delete()

        # Assert
        self.assertFalse(PackageExport.objects.exists())
        self.assertFalse(storage.exists(name))
