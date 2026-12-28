from datetime import UTC, datetime, timedelta
import gzip
import json
from unittest.mock import MagicMock, patch

from botocore.exceptions import ReadTimeoutError
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from model_bakery import baker
import pytest

from apps.content.models import Asset, AssetVersion, CategoryChoice
from apps.core.tests.base import BaseTestCase
from apps.usage_tracking.models import (
    LogFileImport,
    TrafficChannel,
    TrafficEvent,
    TrafficHourly,
    TrafficKind,
    TrafficPlatform,
)
from apps.usage_tracking.repositories.traffic import LOGPUSH_JOB, TrafficRepository
from apps.usage_tracking.services import logpush_import
from apps.usage_tracking.services.logpush_import import build_events, import_logpush, touched_hours
from apps.usage_tracking.services.logpush_parser import parse_line
from apps.usage_tracking.services.r2_logs_client import R2LogsClient

NOW = datetime(2026, 10, 18, 12, 10, tzinfo=UTC)
PREFIX = "http/production/"


def _line(ray: str, at: str = "2026-10-18T10:05:00Z", **overrides) -> bytes:
    record = {
        "RayID": ray,
        "EdgeStartTimestamp": at,
        "ClientRequestURI": "/media/uploads/assets/13/recitations/091.mp3",
        "EdgeResponseStatus": 200,
        "EdgeResponseBytes": 100,
        "CacheCacheStatus": "dynamic",
        "ClientIP": "203.0.113.7",
        "ClientCountry": "sa",
        "ClientRequestUserAgent": "Dalvik/2.1.0 (Linux; U; Android 14)",
        "RequestHeaders": {},
    }
    record.update(overrides)
    return json.dumps(record).encode() + b"\n"


_SETTINGS = {
    "ENABLE_USAGE_LOGPUSH_IMPORT": True,
    "USAGE_LOGS_PREFIX": PREFIX,
    "USAGE_LOGS_ACCESS_KEY_ID": "id",
    "USAGE_LOGS_SECRET_ACCESS_KEY": "secret",
    "CLOUDFLARE_R2_ENDPOINT": "https://example.r2.cloudflarestorage.com",
    "USAGE_IDENTITY_KEY": "identity",
    "ASSET_DOWNLOAD_PLAY_WINDOW_MINUTES": 5,
    "USAGE_LOGPUSH_MAX_FILES_PER_RUN": 500,
}


@override_settings(USAGE_IDENTITY_KEY="identity")
class TestBuildEvents(BaseTestCase):
    def test_build_events_where_android_audio_should_classify_and_hash(self):
        # Act
        [event] = build_events([parse_line(_line("r1"))])

        # Assert
        assert (event.kind, event.channel, event.platform, event.ua_family) == (
            TrafficKind.AUDIO_SURAH,
            TrafficChannel.APP_UNIDENTIFIED,
            TrafficPlatform.ANDROID,
            "dalvik",
        )
        assert len(event.listener_id) == 64
        assert "203.0.113.7" not in event.listener_id

    def test_build_events_where_version_file_should_resolve_asset_language(self):
        # Arrange
        asset = baker.make(Asset, category=CategoryChoice.MUSHAF)
        version = baker.make(AssetVersion, asset=asset)
        uri = f"/media/uploads/assets/{asset.id}/versions/{version.id}/file.zip"

        # Act
        [event] = build_events([parse_line(_line("v1", ClientRequestURI=uri))])

        # Assert
        assert (event.kind, event.asset_id, event.asset_version_id) == (TrafficKind.VERSION_FILE, asset.id, version.id)
        assert event.language == version.asset_language.language

    def test_build_events_where_resolve_slug_should_resolve_asset(self):
        # Arrange
        asset = baker.make(Asset, category=CategoryChoice.MUSHAF, slug="hafs-mushaf")

        # Act
        [event] = build_events([parse_line(_line("s1", ClientRequestURI="/packages/resolve/hafs-mushaf/"))])

        # Assert
        assert event.asset_id == asset.id

    def test_build_events_where_cli_install_header_should_hash_install_and_mark_cli(self):
        # Act
        [event] = build_events([parse_line(_line("c1", RequestHeaders={"x-itqan-install-id": "u"}))])

        # Assert
        assert (event.channel, len(event.install_id)) == (TrafficChannel.CLI, 64)

    def test_touched_hours_where_event_near_hour_end_should_include_next_hour(self):
        # Arrange
        events = build_events([parse_line(_line("r1", at="2026-10-18T10:57:00Z"))])

        # Act
        hours = touched_hours(events, timedelta(minutes=5))

        # Assert
        assert hours == {datetime(2026, 10, 18, 10, tzinfo=UTC), datetime(2026, 10, 18, 11, tzinfo=UTC)}

    def test_build_events_where_slug_known_should_attribute_app(self):
        # Arrange
        from apps.usage_tracking.services.usage_apps import app_for_key
        from apps.users.models import APIKey, User

        user = User.objects.create_user(email="dev3@example.com", name="Dev")
        api_key, _ = APIKey.objects.create_key(name="Tagged App", user=user)
        app = app_for_key(api_key)
        uri = f"/media/uploads/assets/13/recitations/091.mp3?c={app.slug}"

        # Act
        [known, unknown] = build_events(
            [parse_line(_line("k1", ClientRequestURI=uri)), parse_line(_line("u1", ClientRequestURI=uri + "x"))]
        )

        # Assert
        assert (known.app_id, known.channel) == (app.id, TrafficChannel.APP_IDENTIFIED)
        assert (unknown.app_id, unknown.channel) == (None, TrafficChannel.APP_UNIDENTIFIED)


@override_settings(USAGE_IDENTITY_KEY="identity")
class TestBuildPublisherSiteEvents(BaseTestCase):
    def test_build_events_where_tenant_call_should_use_publisher_site_channel(self):
        # Arrange
        line = _line("t1", ClientRequestURI="/tenant/recitations/", ClientRequestUserAgent="node")

        # Act
        [event] = build_events([parse_line(line)])

        # Assert
        assert (event.kind, event.channel, event.endpoint) == (
            TrafficKind.API_CALL,
            TrafficChannel.PUBLISHER_SITE,
            "/tenant/recitations/",
        )


def _ayah_line(ray: str, slugs: str, **overrides) -> bytes:
    return _line(
        ray,
        ClientRequestURI=f"/ayahs/2:255/?assets={slugs}",
        ClientRequestUserAgent="python-requests/2.32",
        EdgeResponseBytes=1001,
        **overrides,
    )


@override_settings(USAGE_IDENTITY_KEY="identity")
class TestBuildAyahTextEvents(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.tafsir = baker.make(Asset, category=CategoryChoice.MUSHAF, slug="tafsir-a")
        self.translation = baker.make(Asset, category=CategoryChoice.MUSHAF, slug="tr-b")

    def test_build_events_where_ayah_text_call_succeeds_should_record_one_api_call_per_asset(self):
        # Act
        events = build_events([parse_line(_ayah_line("a1", "tafsir-a,tr-b,gone"))])

        # Assert
        assert [(e.ray_id, e.kind, e.asset_id) for e in events] == [
            ("a1", TrafficKind.API_CALL, self.tafsir.id),
            ("a1:1", TrafficKind.API_CALL, self.translation.id),
            ("a1:2", TrafficKind.API_CALL, None),
        ]
        assert [e.bytes for e in events] == [335, 333, 333]
        assert len({(e.listener_id, e.channel, e.endpoint, e.country) for e in events}) == 1

    def test_build_events_where_ayah_text_call_fails_should_record_one_event_without_asset(self):
        # Act
        events = build_events([parse_line(_ayah_line("a2", "tafsir-a,tr-b", EdgeResponseStatus=403))])

        # Assert
        assert [(e.ray_id, e.asset_id, e.bytes) for e in events] == [("a2", None, 1001)]

    def test_build_events_where_ayah_text_assets_decode_to_nul_should_record_one_event_without_asset(self):
        # Act: a NUL reaching `slug__in` would raise and keep the whole file pending.
        events = build_events([parse_line(_ayah_line("a4", "tafsir-a,%00"))])

        # Assert
        assert [(e.ray_id, e.asset_id, e.bytes) for e in events] == [("a4", None, 1001)]

    def test_build_events_where_ayah_text_call_has_api_key_should_attribute_app_to_each_asset(self):
        # Arrange
        from apps.usage_tracking.services.usage_apps import app_for_key
        from apps.users.models import APIKey, User

        user = User.objects.create_user(email="dev-ayah@example.com", name="Dev")
        api_key, _ = APIKey.objects.create_key(name="Ayah App", user=user)
        app = app_for_key(api_key)

        # Act
        events = build_events(
            [parse_line(_ayah_line("a3", "tafsir-a,tr-b", ResponseHeaders={"x-itqan-app": app.slug}))]
        )

        # Assert
        assert {(e.app_id, e.channel) for e in events} == {(app.id, TrafficChannel.APP_IDENTIFIED)}

    def test_build_events_where_many_ayah_text_calls_should_resolve_slugs_in_constant_queries(self):
        # Arrange
        one = [parse_line(_ayah_line("q1", "tafsir-a"))]
        many = [parse_line(_ayah_line(f"q{i}", "tafsir-a,tr-b,x,y")) for i in range(2, 30)]

        # Act
        with CaptureQueriesContext(connection) as single:
            build_events(one)
        with CaptureQueriesContext(connection) as batch:
            build_events(many)

        # Assert
        assert len(batch) == len(single)


@override_settings(**_SETTINGS)
class TestImportLogpush(BaseTestCase):
    def _patch_client(self, files: dict[str, bytes]):
        client = MagicMock(spec=R2LogsClient)
        client.list_day_prefixes.return_value = sorted({key[: len(PREFIX) + 9] for key in files})
        client.list_keys.side_effect = lambda prefix: sorted(k for k in files if k.startswith(prefix))

        def iter_lines(key: str):
            yield from gzip.decompress(files[key]).splitlines(keepends=True)

        client.iter_lines.side_effect = iter_lines
        return patch.object(logpush_import, logpush_import._build_client.__name__, return_value=client)

    def test_import_logpush_where_disabled_should_do_nothing(self):
        # Arrange
        with self.settings(ENABLE_USAGE_LOGPUSH_IMPORT=False):
            # Act
            result = import_logpush(NOW)

        # Assert
        assert result.files_imported == 0
        assert not LogFileImport.objects.exists()

    def test_import_logpush_where_new_files_should_store_events_and_rebuild_hours(self):
        # Arrange
        files = {
            f"{PREFIX}20261018/a.log.gz": gzip.compress(
                _line("r1") + b"garbage\n" + _line("r2", ClientRequestURI="/.env")
            )
        }

        # Act
        with self._patch_client(files):
            result = import_logpush(NOW)

        # Assert
        assert (result.files_imported, result.events, result.skipped_lines, result.error) == (1, 1, 2, "")
        assert TrafficHourly.objects.get(hour=datetime(2026, 10, 18, 10, tzinfo=UTC)).sessions == 1
        assert TrafficRepository().get_watermark(LOGPUSH_JOB) == datetime(2026, 10, 18, tzinfo=UTC)

    def test_import_logpush_where_rerun_should_skip_imported_files(self):
        # Arrange
        files = {f"{PREFIX}20261018/a.log.gz": gzip.compress(_line("r1"))}
        with self._patch_client(files):
            import_logpush(NOW)

            # Act
            result = import_logpush(NOW)

        # Assert
        assert result.files_imported == 0
        assert TrafficEvent.objects.count() == 1

    def test_import_logpush_where_file_corrupt_should_record_error_and_continue(self):
        # Arrange
        files = {
            f"{PREFIX}20261018/a.log.gz": gzip.compress(_line("r1"))[:20],
            f"{PREFIX}20261018/b.log.gz": gzip.compress(_line("r2")),
        }

        # Act
        with self._patch_client(files):
            result = import_logpush(NOW)

        # Assert
        assert result.files_imported == 2
        assert LogFileImport.objects.get(key=f"{PREFIX}20261018/a.log.gz").error != ""
        assert list(TrafficEvent.objects.values_list("ray_id", flat=True)) == ["r2"]

    def test_import_logpush_where_batch_limit_reached_should_keep_watermark_at_pending_day(self):
        # Arrange
        files = {
            f"{PREFIX}20261017/a.log.gz": gzip.compress(_line("r1", at="2026-10-17T10:00:00Z")),
            f"{PREFIX}20261018/b.log.gz": gzip.compress(_line("r2")),
        }

        # Act
        with self.settings(USAGE_LOGPUSH_MAX_FILES_PER_RUN=1), self._patch_client(files):
            result = import_logpush(NOW)

        # Assert
        assert result.files_imported == 1
        assert TrafficRepository().get_watermark(LOGPUSH_JOB) == datetime(2026, 10, 18, tzinfo=UTC)

    def test_import_logpush_where_lock_held_should_skip(self):
        # Arrange
        with (
            patch.object(TrafficRepository, TrafficRepository.try_lock.__name__, return_value=False),
            self._patch_client({}) as build_client,
        ):
            # Act
            result = import_logpush(NOW)

        # Assert
        assert result.files_imported == 0
        build_client.assert_not_called()

    def test_import_logpush_where_record_run_fails_should_still_unlock(self):
        # Arrange
        with (
            patch.object(TrafficRepository, TrafficRepository.record_run.__name__, side_effect=RuntimeError("db")),
            patch.object(TrafficRepository, TrafficRepository.unlock.__name__) as unlock,
            self._patch_client({}),
            pytest.raises(RuntimeError),
        ):
            # Act
            import_logpush(NOW)

        # Assert
        unlock.assert_called_once()

    def test_import_logpush_where_rollup_fails_mid_run_should_rebuild_on_next_run(self):
        # Arrange
        from apps.usage_tracking.models import LogFileImport

        files = {f"{PREFIX}20261018/a.log.gz": gzip.compress(_line("r1"))}
        # The catch-up rollup before importing finds nothing; the rollup after the file is stored fails.
        with (
            self._patch_client(files),
            patch.object(
                TrafficRepository, TrafficRepository.rebuild_hours.__name__, side_effect=[[], RuntimeError("db")]
            ),
        ):
            first = import_logpush(NOW)
        stored_unrolled = list(LogFileImport.objects.values_list("rolled_up", flat=True))

        # Act
        with self._patch_client(files):
            import_logpush(NOW)

        # Assert
        assert "RuntimeError" in first.error
        assert (first.files_imported, stored_unrolled) == (1, [False])
        assert TrafficHourly.objects.get(hour=datetime(2026, 10, 18, 10, tzinfo=UTC)).sessions == 1

    def test_import_logpush_where_time_budget_spent_should_leave_files_for_next_run(self):
        # Arrange
        files = {
            f"{PREFIX}20261017/a.log.gz": gzip.compress(_line("r1", at="2026-10-17T10:00:00Z")),
            f"{PREFIX}20261018/b.log.gz": gzip.compress(_line("r2")),
        }

        # Act
        with self._patch_client(files):
            stopped = import_logpush(NOW, time_budget_seconds=0)
            resumed = import_logpush(NOW)

        # Assert
        assert (stopped.files_imported, stopped.error) == (0, "")
        assert resumed.files_imported == 2
        assert TrafficHourly.objects.get(hour=datetime(2026, 10, 18, 10, tzinfo=UTC)).sessions == 1

    def test_import_logpush_where_rollup_stopped_by_budget_should_keep_files_pending(self):
        # Arrange
        files = {f"{PREFIX}20261018/a.log.gz": gzip.compress(_line("r1"))}
        with (
            self._patch_client(files),
            patch.object(TrafficRepository, TrafficRepository.rebuild_hours.__name__, return_value=[]),
        ):
            first = import_logpush(NOW)

        # Act
        with self._patch_client(files):
            second = import_logpush(NOW)

        # Assert
        assert (first.files_imported, first.error) == (1, "")
        assert second.files_imported == 0
        assert LogFileImport.objects.get().rolled_up
        assert TrafficHourly.objects.get(hour=datetime(2026, 10, 18, 10, tzinfo=UTC)).sessions == 1

    def test_import_logpush_where_read_times_out_should_leave_file_pending(self):
        # Arrange
        files = {f"{PREFIX}20261018/a.log.gz": gzip.compress(_line("r1"))}
        with self._patch_client(files) as build_client:
            build_client.return_value.iter_lines.side_effect = ReadTimeoutError(endpoint_url="https://r2")

            # Act
            result = import_logpush(NOW)

        # Assert
        assert "ReadTimeoutError" in result.error
        assert not LogFileImport.objects.exists()

    def test_import_logpush_where_stray_folder_exists_should_ignore_it(self):
        # Arrange
        files = {f"{PREFIX}20261018/a.log.gz": gzip.compress(_line("r1"))}
        with self._patch_client(files) as build_client:
            build_client.return_value.list_day_prefixes.return_value = [f"{PREFIX}20261018/", f"{PREFIX}test/"]

            # Act
            result = import_logpush(NOW)

        # Assert
        assert (result.files_imported, result.error) == (1, "")

    def test_import_logpush_where_ayah_text_call_imported_should_count_one_api_call_per_asset(self):
        # Arrange
        tafsir = baker.make(Asset, category=CategoryChoice.MUSHAF, slug="tafsir-a")
        translation = baker.make(Asset, category=CategoryChoice.MUSHAF, slug="tr-b")
        files = {f"{PREFIX}20261018/a.log.gz": gzip.compress(_ayah_line("a1", "tafsir-a,tr-b"))}

        # Act
        with self._patch_client(files):
            result = import_logpush(NOW)

        # Assert
        assert (result.files_imported, result.events, result.error) == (1, 2, "")
        hour = datetime(2026, 10, 18, 10, tzinfo=UTC)
        rows = TrafficHourly.objects.filter(hour=hour, kind=TrafficKind.API_CALL)
        assert sorted(rows.values_list("asset_id", "sessions", "bytes")) == sorted(
            [(tafsir.id, 1, 501), (translation.id, 1, 500)]
        )


@override_settings(**_SETTINGS)
class TestTrackListUsageCount(BaseTestCase):
    """The track list is counted once per request as one API call on its asset, whether
    Cloudflare, Django's response cache or the database served it (QUESTIONS.md 49)."""

    def test_import_logpush_where_track_list_served_from_each_cache_layer_should_count_one_api_call_each(self):
        # Arrange: a CDN hit, a Django cache hit/miss (both "dynamic" at the edge), and a 304 revalidation
        uri = "/recitations/42/?page=1"
        lines = (
            _line("hit", ClientRequestURI=uri, CacheCacheStatus="hit")
            + _line("miss", ClientRequestURI=uri, CacheCacheStatus="miss")
            + _line("dyn", ClientRequestURI=uri, CacheCacheStatus="dynamic")
            + _line("rev", ClientRequestURI=uri, CacheCacheStatus="revalidated", EdgeResponseStatus=304)
        )
        files = {f"{PREFIX}20261018/a.log.gz": gzip.compress(lines)}
        client = MagicMock(spec=R2LogsClient)
        client.list_day_prefixes.return_value = [f"{PREFIX}20261018/"]
        client.list_keys.side_effect = lambda prefix: sorted(k for k in files if k.startswith(prefix))
        client.iter_lines.side_effect = lambda key: iter(gzip.decompress(files[key]).splitlines(keepends=True))

        # Act
        with patch.object(logpush_import, logpush_import._build_client.__name__, return_value=client):
            result = import_logpush(NOW)

        # Assert: one event name for every layer, and each request counted exactly once
        assert (result.events, result.error) == (4, "")
        events = TrafficEvent.objects.all()
        assert {(e.kind, e.endpoint, e.asset_id) for e in events} == {
            (TrafficKind.API_CALL, "/recitations/{asset_id}/", 42)
        }
        hourly = TrafficHourly.objects.filter(kind=TrafficKind.API_CALL, asset_id=42)
        assert sum(row.sessions for row in hourly) == 4
        assert sum(row.requests for row in hourly) == 4
