from datetime import UTC, date, datetime

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from apps.core.tests.base import BaseTestCase
from apps.usage_tracking.models import TrafficDaily, TrafficHourly
from apps.usage_tracking.services.usage_apps import app_for_key, last_used_by_app
from apps.users.models import APIKey, User


def _traffic(model, app_id: int, **when) -> None:
    model.objects.create(
        app_id=app_id, kind="api_call", country="QA", channel="app_identified", platform="server", **when
    )


@override_settings(ENABLE_API_KEY_AUTH=True)
class ApiKeyLastUsedTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(email="user@example.com", password="pass123", name="User")
        self.authenticate_user(self.user)

    def _make_key(self, name: str):
        api_key, _raw = APIKey.objects.create_key(name=name, user=self.user)
        return api_key, app_for_key(api_key)

    def _list(self) -> dict[str, dict]:
        response = self.client.get("/cms-api/api-keys/")
        self.assertEqual(200, response.status_code, response.content)
        return {item["name"]: item for item in response.json()}

    def test_list_api_keys_where_key_has_hourly_traffic_should_return_latest_hour(self):
        # Arrange
        _key, app = self._make_key("hourly")
        _traffic(TrafficHourly, app.id, hour=datetime(2026, 12, 1, 8, tzinfo=UTC))
        _traffic(TrafficHourly, app.id, hour=datetime(2026, 12, 3, 14, tzinfo=UTC), endpoint="/x")

        # Act
        items = self._list()

        # Assert
        self.assertEqual("2026-12-03T14:00:00Z", items["hourly"]["last_used_at"])

    def test_list_api_keys_where_key_has_only_daily_traffic_should_return_midnight_utc(self):
        # Arrange
        _key, app = self._make_key("daily")
        _traffic(TrafficDaily, app.id, day=date(2026, 11, 20))
        _traffic(TrafficDaily, app.id, day=date(2026, 11, 25), endpoint="/x")

        # Act
        items = self._list()

        # Assert
        self.assertEqual("2026-11-25T00:00:00Z", items["daily"]["last_used_at"])

    def test_list_api_keys_where_hourly_is_newer_than_daily_should_return_the_hourly(self):
        # Arrange
        _key, app = self._make_key("both")
        _traffic(TrafficDaily, app.id, day=date(2026, 11, 25))
        _traffic(TrafficHourly, app.id, hour=datetime(2026, 12, 3, 14, tzinfo=UTC))

        # Act
        items = self._list()

        # Assert
        self.assertEqual("2026-12-03T14:00:00Z", items["both"]["last_used_at"])

    def test_list_api_keys_where_key_has_no_traffic_should_return_null(self):
        # Arrange
        self._make_key("idle")

        # Act
        items = self._list()

        # Assert
        self.assertIsNone(items["idle"]["last_used_at"])

    def test_list_api_keys_where_traffic_belongs_to_another_app_should_not_leak(self):
        # Arrange
        self._make_key("mine")
        _other_key, other_app = self._make_key("other")
        _traffic(TrafficHourly, other_app.id, hour=datetime(2026, 12, 3, 14, tzinfo=UTC))

        # Act
        items = self._list()

        # Assert
        self.assertIsNone(items["mine"]["last_used_at"])
        self.assertEqual("2026-12-03T14:00:00Z", items["other"]["last_used_at"])

    def test_list_api_keys_where_key_count_grows_should_keep_query_count_constant(self):
        # Arrange
        for i in range(2):
            _key, app = self._make_key(f"key-{i}")
            _traffic(TrafficHourly, app.id, hour=datetime(2026, 12, 3, 14, tzinfo=UTC))
        with CaptureQueriesContext(connection) as few:
            self._list()
        for i in range(2, 6):
            _key, app = self._make_key(f"key-{i}")
            _traffic(TrafficHourly, app.id, hour=datetime(2026, 12, 3, 14, tzinfo=UTC))

        # Act
        with CaptureQueriesContext(connection) as many:
            self._list()

        # Assert
        self.assertEqual(len(few), len(many))
        self.assertEqual(4, len(many))

    def test_get_api_key_where_single_key_should_return_slug_and_last_used(self):
        # Arrange
        api_key, app = self._make_key("single")
        _traffic(TrafficHourly, app.id, hour=datetime(2026, 12, 3, 14, tzinfo=UTC))

        # Act
        response = self.client.get(f"/cms-api/api-keys/{api_key.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(app.slug, response.json()["app_slug"])
        self.assertEqual("2026-12-03T14:00:00Z", response.json()["last_used_at"])

    def test_last_used_by_app_where_no_ids_should_make_no_query(self):
        # Arrange / Act
        with CaptureQueriesContext(connection) as queries:
            result = last_used_by_app([])

        # Assert
        self.assertEqual({}, result)
        self.assertEqual(0, len(queries))

    def test_last_used_by_app_where_many_apps_should_use_at_most_two_queries(self):
        # Arrange
        _k1, a1 = self._make_key("a1")
        _k2, a2 = self._make_key("a2")
        _traffic(TrafficHourly, a1.id, hour=datetime(2026, 12, 3, 14, tzinfo=UTC))
        _traffic(TrafficDaily, a2.id, day=date(2026, 11, 25))

        # Act
        with CaptureQueriesContext(connection) as queries:
            result = last_used_by_app([a1.id, a2.id])

        # Assert
        self.assertEqual(
            {a1.id: datetime(2026, 12, 3, 14, tzinfo=UTC), a2.id: datetime(2026, 11, 25, tzinfo=UTC)}, result
        )
        self.assertLessEqual(len(queries), 2)
