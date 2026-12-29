"""The public API needs an API key; the applications of api_key_grace may go without until the grace period ends."""

from datetime import UTC, date, datetime
from unittest.mock import patch

from django.test import override_settings
from model_bakery import baker

from apps.core.ninja_utils import api_key_grace
from apps.core.tests.base import BaseTestCase
from apps.users.models import APIKey, User
from config.developers_api import developers_api

BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"


def _at(*args: int):
    clock = patch.object(api_key_grace, datetime.__name__, wraps=datetime)
    mocked = clock.start()
    mocked.now.return_value = datetime(*args, tzinfo=UTC)
    return clock


@override_settings(ENABLE_API_KEY_AUTH=True, ENABLE_ANONYMOUS_TRAFFIC=False, API_KEY_GRACE_LAST_DAY=date(2027, 2, 28))
class ApiKeyRequiredTest(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._set_clock(2027, 1, 15)

    def _set_clock(self, *args: int) -> None:
        self.addCleanup(_at(*args).stop)

    def _assert_key_required(self, response) -> None:
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_required", response.json()["error_name"])

    def test_public_api_where_no_key_should_return_401_authentication_required(self):
        # Arrange
        clients = [
            BROWSER,
            "node",
            "curl/8.7.1",
            "Dart/3.13 (dart:io)",
            "okhttp/4.11.0",
            "okhttp/5.0.0",
            "quran-pm/0.10.0",
            "",
        ]

        for user_agent in clients:
            with self.subTest(user_agent=user_agent):
                # Act
                response = self.client.get("/recitations/", headers={"user-agent": user_agent})

                # Assert
                self._assert_key_required(response)

    def test_public_api_where_no_key_should_refuse_every_operation(self):
        # Arrange: every operation of the public API but the OAuth2 token ones
        operations = [
            (method, path)
            for path, methods in developers_api.get_openapi_schema()["paths"].items()
            for method in methods
            if path not in ("/token/", "/revoke/")
        ]
        self.assertGreater(len(operations), 20)

        for method, path in operations:
            with self.subTest(method=method, path=path):
                url = (
                    path.replace("{ayah_key}", "2:255").replace("{surah_number}", "1").replace("{", "").replace("}", "")
                )
                url = url.replace("asset_version_id", "1").replace("asset_id", "1")

                # Act
                response = getattr(self.client, method)(url)

                # Assert
                self._assert_key_required(response)

    def test_public_api_where_valid_key_should_return_200(self):
        # Arrange
        _, raw_key = APIKey.objects.create_key(name="App", user=baker.make(User))

        # Act
        response = self.client.get("/recitations/", headers={"x-api-key": raw_key})

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_public_api_where_known_user_agent_in_grace_period_should_return_200(self):
        # Arrange: as listed in the 2026-12-28 report, and a later version of an application's own agent
        user_agents = [
            "okhttp/4.12.0",
            "iqra-build",
            "OpenTarteelTV/1.0.0",
            "OpenTarteelTV/1.2.0",
            "AlKhayrHub-MushafAudit/1.0",
            "ayat-watch/0.1",
            "mp3quran-ingest/0.1 (Taybah local ingest, ADR 0061)",
        ]

        for user_agent in user_agents:
            with self.subTest(user_agent=user_agent):
                # Act
                response = self.client.get("/recitations/", headers={"user-agent": user_agent})

                # Assert
                self.assertEqual(200, response.status_code, response.content)

    def test_public_api_where_known_client_name_in_grace_period_should_return_200(self):
        for client_name in ["ameen-android", "open-tarteel-tv", "open-tarteel", "dhikr"]:
            with self.subTest(client_name=client_name):
                # Act
                response = self.client.get(
                    "/recitations/", headers={"user-agent": "node", "x-client-name": client_name}
                )

                # Assert
                self.assertEqual(200, response.status_code, response.content)

    def test_public_api_where_known_app_sends_invalid_key_should_return_401_invalid_api_key(self):
        # Act
        response = self.client.get("/recitations/", headers={"user-agent": "okhttp/4.12.0", "x-api-key": "bogus.key"})

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("invalid_api_key", response.json()["error_name"])

    def test_public_api_where_last_moment_of_grace_period_should_return_200(self):
        # Arrange
        self._set_clock(2027, 2, 28, 23, 59, 59)

        # Act
        response = self.client.get("/recitations/", headers={"user-agent": "okhttp/4.12.0"})

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_public_api_where_grace_period_is_over_should_return_401_authentication_required(self):
        # Arrange
        self._set_clock(2027, 3, 1)

        for headers in ({"user-agent": "okhttp/4.12.0"}, {"x-client-name": "ameen-android"}):
            with self.subTest(headers=headers):
                # Act
                response = self.client.get("/recitations/", headers=headers)

                # Assert
                self._assert_key_required(response)

    def test_public_list_where_grace_period_app_should_not_be_stored_by_shared_caches(self):
        # Act: a copy at the CDN would answer callers who must send a key
        response = self.client.get("/recitations/", headers={"user-agent": "okhttp/4.12.0"})

        # Assert
        self.assertEqual("private, max-age=60", response["Cache-Control"])

    def test_other_apis_where_no_key_should_stay_open(self):
        # Arrange: the publishers' sites and the web app have their own access rules
        for path in ("/tenant/recitations/", "/cms-api/assets/"):
            with self.subTest(path=path):
                # Act
                response = self.client.get(path, headers={"user-agent": BROWSER})

                # Assert
                self.assertEqual(200, response.status_code, response.content)
