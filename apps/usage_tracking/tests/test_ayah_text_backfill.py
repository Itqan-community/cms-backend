from datetime import UTC, date, datetime
import io
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import override_settings
from model_bakery import baker

from apps.content.models import Asset, CategoryChoice
from apps.core.tests.base import BaseTestCase
from apps.usage_tracking.models import LogFileImport, TrafficEvent, TrafficHourly, TrafficKind
from apps.usage_tracking.repositories.traffic import TrafficRepository
from apps.usage_tracking.services import ayah_text_backfill
from apps.usage_tracking.services.ayah_text_backfill import backfill_ayah_text
from apps.usage_tracking.services.logpush_import import build_events
from apps.usage_tracking.services.logpush_parser import AYAH_TEXT_ENDPOINT, parse_line
from apps.usage_tracking.services.r2_logs_client import R2LogsClient
from apps.usage_tracking.tests.test_logpush_import import _SETTINGS, PREFIX, _ayah_line, _line

KEY = f"{PREFIX}20261018/a.log.gz"


@override_settings(**_SETTINGS)
class AyahTextBackfillTests(BaseTestCase):
    """Re-reads imported Logpush files and splits old asset-less ayah text events per asset (QUESTIONS.md 119)."""

    def setUp(self):
        super().setUp()
        self.tafsir = baker.make(Asset, category=CategoryChoice.MUSHAF, slug="tafsir-a")
        self.translation = baker.make(Asset, category=CategoryChoice.MUSHAF, slug="tr-b")
        self.lines = {KEY: [_ayah_line("a1", "tafsir-a,tr-b"), _line("f1")]}
        LogFileImport.objects.create(key=KEY, rows=2, rolled_up=True)
        # What the import stored before #626: the ayah text call as one event with no asset.
        old = build_events([parse_line(_ayah_line("a1", "tafsir-a,tr-b")), parse_line(_line("f1"))])
        old[0].asset_id = None
        old = [old[0], old[-1]]
        TrafficEvent.objects.bulk_create(old)
        hour = datetime(2026, 10, 18, 10, tzinfo=UTC)
        TrafficRepository().rebuild_hours([hour], ayah_text_backfill._play_window())
        self.hour = hour

    def _client(self) -> MagicMock:
        client = MagicMock(spec=R2LogsClient)
        client.iter_lines.side_effect = lambda key: iter(self.lines[key])
        return client

    def _run(self, *, apply: bool, since: date = date(2026, 10, 18)):
        with patch.object(ayah_text_backfill, ayah_text_backfill._build_client.__name__, return_value=self._client()):
            return backfill_ayah_text(since, date(2026, 10, 18), apply=apply)

    def _api_call_assets(self) -> list[tuple[str, int | None]]:
        events = TrafficEvent.objects.filter(endpoint=AYAH_TEXT_ENDPOINT).order_by("ray_id")
        return list(events.values_list("ray_id", "asset_id"))

    def test_backfill_ayah_text_where_apply_should_split_old_calls_per_asset_and_rebuild_rollups(self):
        # Act
        result = self._run(apply=True)

        # Assert
        self.assertEqual((1, 0, 1, 2), (result.files, result.missing_files, result.calls, result.events))
        self.assertEqual([("a1", self.tafsir.id), ("a1:1", self.translation.id)], self._api_call_assets())
        hourly = TrafficHourly.objects.filter(hour=self.hour, kind=TrafficKind.API_CALL)
        self.assertEqual({self.tafsir.id, self.translation.id}, set(hourly.values_list("asset_id", flat=True)))
        self.assertTrue(TrafficEvent.objects.filter(ray_id="f1").exists())  # other traffic untouched

    def test_backfill_ayah_text_where_dry_run_should_count_but_change_nothing(self):
        # Act
        result = self._run(apply=False)

        # Assert
        self.assertEqual((1, 2), (result.calls, result.events))
        self.assertEqual([("a1", None)], self._api_call_assets())

    def test_backfill_ayah_text_where_run_twice_should_not_double_count(self):
        # Arrange
        self._run(apply=True)

        # Act
        self._run(apply=True)

        # Assert
        self.assertEqual([("a1", self.tafsir.id), ("a1:1", self.translation.id)], self._api_call_assets())
        hourly = TrafficHourly.objects.filter(hour=self.hour, kind=TrafficKind.API_CALL)
        self.assertEqual(2, sum(hourly.values_list("requests", flat=True)))

    def test_backfill_ayah_text_where_file_is_gone_should_count_it_missing_and_go_on(self):
        # Arrange
        self.lines = {}

        # Act
        result = self._run(apply=True)

        # Assert
        self.assertEqual((1, 1, 0), (result.files, result.missing_files, result.calls))
        self.assertEqual([("a1", None)], self._api_call_assets())

    def test_backfill_ayah_text_where_day_outside_range_should_skip_its_files(self):
        # Act
        result = self._run(apply=True, since=date(2026, 10, 19))

        # Assert
        self.assertEqual(0, result.files)

    def test_backfill_ayah_text_where_import_is_running_should_return_none(self):
        # Arrange: another job holds the lock (advisory locks are re-entrant in one session, so patch)
        with patch.object(TrafficRepository, TrafficRepository.try_lock.__name__, return_value=False):
            # Act
            result = self._run(apply=True)

        # Assert
        self.assertIsNone(result)
        self.assertEqual([("a1", None)], self._api_call_assets())

    def test_backfill_ayah_text_usage_command_where_dry_run_should_report_and_change_nothing(self):
        # Arrange
        out = io.StringIO()

        # Act
        with patch.object(ayah_text_backfill, ayah_text_backfill._build_client.__name__, return_value=self._client()):
            call_command("backfill_ayah_text_usage", "--since", "2026-10-18", "--until", "2026-10-18", stdout=out)

        # Assert
        self.assertIn("Would rebuild 1 ayah text call(s) as 2 event(s) from 1 file(s)", out.getvalue())
        self.assertEqual([("a1", None)], self._api_call_assets())
