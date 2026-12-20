from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import shutil
import subprocess
import tempfile
from time import monotonic
from unittest.mock import patch

from django.db import connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from model_bakery import baker
from mutagen.mp3 import MP3
import pytest

from apps.content.models import Asset, CategoryChoice, Qiraah, RecitationQuality, RecitationSurahTrack, Reciter
from apps.content.services.recitation_range import RecitationRangeService
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.usage_tracking.models import (
    INSTALL_KINDS,
    LogFileImport,
    R2ObjectReadsHourly,
    TrafficChannel,
    TrafficDaily,
    TrafficEvent,
    TrafficHourly,
    TrafficKind,
    TrafficMonthlyUniques,
    TrafficPlatform,
    TrafficStatusClass,
    UniqueMeasure,
    UniqueScope,
)
from apps.usage_tracking.repositories.traffic import (
    _ROLLUP_DAY_LOCK_BASE,
    LOGPUSH_JOB,
    TrafficRepository,
    touched_hours,
)

H10 = datetime(2026, 10, 18, 10, tzinfo=UTC)
H11 = H10 + timedelta(hours=1)
WINDOW = timedelta(minutes=5)
FULL = TrafficStatusClass.FULL
PARTIAL = TrafficStatusClass.PARTIAL


def _event(ray: str, at: datetime, **overrides) -> TrafficEvent:
    values = {
        "ray_id": ray,
        "occurred_at": at,
        "kind": TrafficKind.AUDIO_SURAH,
        "asset_id": 13,
        "surah": 91,
        "country": "SA",
        "channel": TrafficChannel.APP_UNIDENTIFIED,
        "platform": TrafficPlatform.ANDROID,
        "status_class": FULL,
        "bytes": 100,
        "listener_id": "a" * 64,
        "ua_family": "dalvik",
        "path": "/media/uploads/assets/13/recitations/091.mp3",
    }
    values.update(overrides)
    return TrafficEvent(**values)


class TestStoreAndRebuild(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.repo = TrafficRepository()

    def _store(self, *events: TrafficEvent, key: str = "http/production/20261018/a.log.gz") -> None:
        self.repo.store_file(key, list(events))

    def test_store_file_where_same_ray_stored_twice_should_keep_one_event(self):
        # Arrange
        self._store(_event("r1", H10), key="k1")

        # Act
        self._store(_event("r1", H10), key="k2")

        # Assert
        assert TrafficEvent.objects.count() == 1
        assert self.repo.imported_keys(["k1", "k2", "k3"]) == {"k1", "k2"}

    def test_store_file_where_error_given_should_record_file_without_rows(self):
        # Act
        self.repo.store_file("bad.log.gz", [], error="EOFError")

        # Assert
        assert LogFileImport.objects.get(key="bad.log.gz").error == "EOFError"

    def test_store_file_where_key_already_stored_should_keep_the_first_record(self):
        # Arrange (another import run stored the same file first)
        self.repo.store_file("k1", [_event("r1", H10)], hours=[H10])

        # Act
        self.repo.store_file("k1", [_event("r1", H10)], hours=[H10])

        # Assert
        assert LogFileImport.objects.filter(key="k1").count() == 1
        assert TrafficEvent.objects.count() == 1

    def test_rebuild_hour_where_200_and_206_pair_should_count_one_play(self):
        # Arrange
        self._store(
            _event("r1", H10 + timedelta(seconds=1)), _event("r2", H10 + timedelta(seconds=2), status_class=PARTIAL)
        )

        # Act
        self.repo.rebuild_hour(H10, WINDOW)

        # Assert
        rows = TrafficHourly.objects.filter(hour=H10)
        assert sum(r.requests for r in rows) == 2
        assert sum(r.sessions for r in rows) == 1
        assert sum(r.bytes for r in rows) == 200

    def test_rebuild_hour_where_gap_over_window_should_count_two_plays(self):
        # Arrange
        self._store(_event("r1", H10), _event("r2", H10 + timedelta(minutes=7)))

        # Act
        self.repo.rebuild_hour(H10, WINDOW)

        # Assert
        assert TrafficHourly.objects.get(hour=H10).sessions == 2

    def test_rebuild_hour_where_play_continues_from_previous_hour_should_not_recount(self):
        # Arrange
        self._store(_event("r1", H11 - timedelta(minutes=2)), _event("r2", H11 + timedelta(minutes=1)))

        # Act
        self.repo.rebuild_hour(H10, WINDOW)
        self.repo.rebuild_hour(H11, WINDOW)

        # Assert
        assert TrafficHourly.objects.get(hour=H10).sessions == 1
        assert TrafficHourly.objects.get(hour=H11).sessions == 0

    def test_rebuild_hour_where_bot_or_error_should_not_count(self):
        # Arrange
        self._store(
            _event("bot", H10, is_bot=True),
            _event("404", H10, listener_id="b" * 64, status_class=TrafficStatusClass.CLIENT_ERROR),
        )

        # Act
        self.repo.rebuild_hour(H10, WINDOW)

        # Assert
        assert not TrafficHourly.objects.filter(hour=H10).exists()

    def test_rebuild_hour_where_api_calls_should_count_each_call_as_session(self):
        # Arrange
        api = {
            "kind": TrafficKind.API_CALL,
            "surah": None,
            "path": "/recitations/13/",
            "endpoint": "/recitations/{asset_id}/",
        }
        self._store(_event("a1", H10, **api), _event("a2", H10 + timedelta(seconds=5), **api))

        # Act
        self.repo.rebuild_hour(H10, WINDOW)

        # Assert
        row = TrafficHourly.objects.get(hour=H10)
        assert (row.requests, row.sessions, row.endpoint) == (2, 2, "/recitations/{asset_id}/")

    def test_rebuild_hour_where_install_repeats_same_day_should_count_once(self):
        # Arrange
        cli = {
            "kind": TrafficKind.CLI_INSTALL,
            "surah": None,
            "asset_version_id": 7,
            "install_id": "i" * 64,
            "channel": TrafficChannel.CLI,
            "platform": TrafficPlatform.DESKTOP,
        }
        self._store(_event("c1", H10, **cli), _event("c2", H11, **cli))

        # Act
        self.repo.rebuild_hour(H10, WINDOW)
        self.repo.rebuild_hour(H11, WINDOW)

        # Assert
        assert TrafficHourly.objects.get(hour=H10).sessions == 1
        assert TrafficHourly.objects.get(hour=H11).sessions == 0

    def test_rebuild_hour_where_update_repeats_same_day_should_count_once_as_update(self):
        # Arrange
        cli = {
            "kind": TrafficKind.CLI_UPDATE,
            "surah": None,
            "asset_version_id": 8,
            "install_id": "i" * 64,
            "channel": TrafficChannel.CLI,
            "platform": TrafficPlatform.DESKTOP,
        }
        self._store(_event("u1", H10, **cli), _event("u2", H10 + timedelta(minutes=20), **cli))

        # Act
        self.repo.rebuild_hour(H10, WINDOW)

        # Assert
        row = TrafficHourly.objects.get(hour=H10)
        assert (row.kind, row.requests, row.sessions) == (TrafficKind.CLI_UPDATE, 2, 1)

    def test_rebuild_hour_where_run_twice_should_replace_not_add(self):
        # Arrange
        self._store(_event("r1", H10))
        self.repo.rebuild_hour(H10, WINDOW)
        self._store(_event("r2", H10 + timedelta(minutes=30)), key="k2")

        # Act
        self.repo.rebuild_hour(H10, WINDOW)

        # Assert
        row = TrafficHourly.objects.get(hour=H10)
        assert (row.requests, row.sessions) == (2, 2)

    def test_rebuild_hour_where_hours_rebuilt_should_keep_daily_as_sum(self):
        # Arrange
        self._store(_event("r1", H10), _event("r2", H11 + timedelta(minutes=30)))

        # Act
        self.repo.rebuild_hour(H10, WINDOW)
        self.repo.rebuild_hour(H11, WINDOW)

        # Assert
        daily = TrafficDaily.objects.get(day=date(2026, 10, 18))
        assert (daily.requests, daily.sessions, daily.bytes) == (2, 2, 200)

    def test_rebuild_hours_where_hours_share_a_day_should_rebuild_the_day_once_under_its_lock(self):
        # Arrange
        self._store(_event("r1", H10), _event("r2", H11 + timedelta(minutes=30)), _event("r3", H10 + timedelta(days=1)))

        # Act
        with (
            patch.object(
                TrafficRepository,
                TrafficRepository._rebuild_day.__name__,
                autospec=True,
                side_effect=TrafficRepository._rebuild_day,
            ) as rebuild_day,
            CaptureQueriesContext(connection) as queries,
        ):
            rebuilt = self.repo.rebuild_hours([H11, H10, H10, H10 + timedelta(days=1)], WINDOW)

        # Assert
        assert rebuilt == [H10, H11, H10 + timedelta(days=1)]
        assert [call.args[1] for call in rebuild_day.call_args_list] == [date(2026, 10, 18), date(2026, 10, 19)]
        locks = [query["sql"] for query in queries.captured_queries if "pg_advisory_xact_lock" in query["sql"]]
        assert locks == [
            f"SELECT pg_advisory_xact_lock({_ROLLUP_DAY_LOCK_BASE + date(2026, 10, 18).toordinal()})",
            f"SELECT pg_advisory_xact_lock({_ROLLUP_DAY_LOCK_BASE + date(2026, 10, 19).toordinal()})",
        ]
        daily = TrafficDaily.objects.get(day=date(2026, 10, 18))
        assert (daily.requests, daily.sessions) == (2, 2)

    def test_rebuild_hours_where_deadline_passed_should_stop_before_the_next_day(self):
        # Arrange
        self._store(_event("r1", H10))

        # Act
        rebuilt = self.repo.rebuild_hours([H10], WINDOW, deadline=monotonic() - 1)

        # Assert
        assert rebuilt == []
        assert not TrafficHourly.objects.exists()


class TestMonthlyUniques(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.repo = TrafficRepository()
        self.publisher = baker.make(Publisher, name="Pub")
        self.asset = baker.make(Asset, publisher=self.publisher, name="A", category=CategoryChoice.MUSHAF)

    def test_rebuild_month_uniques_where_listeners_repeat_should_count_distinct_per_scope(self):
        # Arrange
        self.repo.store_file(
            "k",
            [
                _event("r1", H10, asset_id=self.asset.id),
                _event("r2", H10 + timedelta(days=3), asset_id=self.asset.id),
                _event("r3", H10, asset_id=self.asset.id, listener_id="b" * 64),
            ],
        )

        # Act
        self.repo.rebuild_month_uniques(date(2026, 10, 1))

        # Assert
        counts = {
            (row.scope, row.scope_id): row.count
            for row in TrafficMonthlyUniques.objects.filter(measure=UniqueMeasure.LISTENERS)
        }
        assert counts == {
            (UniqueScope.ALL, 0): 2,
            (UniqueScope.ASSET, self.asset.id): 2,
            (UniqueScope.PUBLISHER, self.publisher.id): 2,
        }

    def test_rebuild_month_uniques_where_two_apps_send_the_same_end_user_id_should_count_two(self):
        # Arrange: end-user ids are each app's own, so "u1" in two apps is two people.
        api_call = {"kind": TrafficKind.API_CALL, "asset_id": self.asset.id, "end_user_id": "u" * 64}
        self.repo.store_file(
            "k",
            [
                _event("r1", H10, app_id=1, **api_call),
                _event("r2", H11, app_id=1, **api_call),
                _event("r3", H10, app_id=2, **api_call),
                _event("r4", H10, app_id=None, **api_call),
            ],
        )

        # Act
        self.repo.rebuild_month_uniques(date(2026, 10, 1))

        # Assert
        counts = {
            (row.scope, row.scope_id): row.count
            for row in TrafficMonthlyUniques.objects.filter(measure=UniqueMeasure.END_USERS)
        }
        assert counts == {
            (UniqueScope.ALL, 0): 3,
            (UniqueScope.ASSET, self.asset.id): 3,
            (UniqueScope.PUBLISHER, self.publisher.id): 3,
            (UniqueScope.APP, 1): 1,
            (UniqueScope.APP, 2): 1,
        }

    def test_rebuild_month_uniques_where_measures_given_should_replace_only_theirs(self):
        # Arrange
        self.repo.store_file("k", [_event("r1", H10, asset_id=self.asset.id)])
        month = date(2026, 10, 1)
        TrafficMonthlyUniques.objects.bulk_create(
            TrafficMonthlyUniques(month=month, scope=UniqueScope.ALL, scope_id=0, measure=measure, count=500)
            for measure in UniqueMeasure.values
        )

        # Act
        self.repo.rebuild_month_uniques(month, measures=(UniqueMeasure.LISTENERS, UniqueMeasure.END_USERS))

        # Assert
        rows = TrafficMonthlyUniques.objects.filter(scope=UniqueScope.ALL)
        assert dict(rows.values_list("measure", "count")) == {
            UniqueMeasure.LISTENERS: 1,
            UniqueMeasure.DOWNLOADERS: 500,
            UniqueMeasure.INSTALLS: 500,
        }

    def test_rebuild_month_uniques_where_no_measures_given_should_replace_all(self):
        # Arrange
        self.repo.store_file("k", [_event("r1", H10, asset_id=self.asset.id)])
        month = date(2026, 10, 1)
        TrafficMonthlyUniques.objects.create(
            month=month, scope=UniqueScope.ALL, scope_id=0, measure=UniqueMeasure.INSTALLS, count=500
        )

        # Act
        self.repo.rebuild_month_uniques(month)

        # Assert
        assert set(TrafficMonthlyUniques.objects.values_list("measure", flat=True)) == {UniqueMeasure.LISTENERS}


class TestMaintenanceHelpers(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.repo = TrafficRepository()

    def test_purge_events_before_where_old_events_should_delete_only_those(self):
        # Arrange
        self.repo.store_file("k", [_event("old", H10), _event("new", H11)])

        # Act
        deleted = self.repo.purge_events_before(H10 + timedelta(minutes=30))

        # Assert
        assert deleted == 1
        assert list(TrafficEvent.objects.values_list("ray_id", flat=True)) == ["new"]

    def test_edge_requests_by_object_where_file_events_should_count_per_path(self):
        # Arrange
        self.repo.store_file("k", [_event("r1", H10), _event("r2", H10, status_class=PARTIAL), _event("r3", H11)])

        # Act
        counts = self.repo.edge_requests_by_object(H10)

        # Assert
        assert counts == {"/media/uploads/assets/13/recitations/091.mp3": 2}

    def test_replace_r2_reads_where_called_twice_should_replace_and_advance_watermark(self):
        # Arrange
        row = {"hour": H10, "object_key": "media/x.mp3", "asset_id": 13, "reads": 5, "edge_requests": 4}
        self.repo.replace_r2_reads(H10, [R2ObjectReadsHourly(**row)])

        # Act
        self.repo.replace_r2_reads(H10, [R2ObjectReadsHourly(**{**row, "reads": 6})])

        # Assert
        assert R2ObjectReadsHourly.objects.get().reads == 6
        assert self.repo.get_watermark("r2_reconciliation") == H11

    def test_replace_r2_reads_where_overlapping_run_wrote_hour_after_delete_should_upsert(self):
        # Arrange - another run's row for the hour, which this run's delete does not see
        row = {"hour": H10, "object_key": "media/x.mp3", "asset_id": 13, "reads": 5, "edge_requests": 4}
        R2ObjectReadsHourly.objects.create(**row)

        # Act
        with patch.object(QuerySet, QuerySet.delete.__name__, return_value=(0, {})):
            self.repo.replace_r2_reads(H10, [R2ObjectReadsHourly(**{**row, "reads": 6})])

        # Assert
        assert R2ObjectReadsHourly.objects.get().reads == 6

    def test_record_run_and_lock_where_used_should_store_state_and_release(self):
        # Act
        acquired = self.repo.try_lock(LOGPUSH_JOB)
        self.repo.unlock(LOGPUSH_JOB)
        self.repo.set_watermark(LOGPUSH_JOB, H10)
        self.repo.record_run(LOGPUSH_JOB, H11, "boom")

        # Assert
        assert acquired is True
        assert self.repo.get_watermark(LOGPUSH_JOB) == H10


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", *args], check=True, capture_output=True)


def _quality(asset: Asset, name: str) -> RecitationQuality:
    return RecitationQuality.objects.create(asset=asset, name=name, slug=name)


def _surah_track(
    quality: RecitationQuality,
    *,
    size: int,
    duration_ms: int = 60_000,
    bitrate_kbps: int | None = None,
    sample_rate_hz: int | None = None,
    is_published: bool = True,
) -> RecitationSurahTrack:
    return RecitationSurahTrack.objects.create(
        asset=quality.asset,
        quality=quality,
        surah_number=91,
        audio_file=f"uploads/assets/{quality.asset_id}/recitations/{quality.id}/091-{int(is_published)}.mp3",
        size_bytes=size,
        duration_ms=duration_ms,
        bitrate_kbps=bitrate_kbps,
        sample_rate_hz=sample_rate_hz,
        is_published=is_published,
    )


def _clip_event(ray: str, quality: RecitationQuality, size: int) -> TrafficEvent:
    return _event(
        ray,
        H10,
        kind=TrafficKind.AUDIO_AYAH,
        asset_id=quality.asset_id,
        bytes=size,
        path=f"/media/uploads/assets/{quality.asset_id}/recitations/{quality.id}/091/range_001_005_b2_0a1b2c.mp3",
    )


class TestRangeClipListening(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.repo = TrafficRepository()
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter),
            qiraah=baker.make(Qiraah),
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)

    def _rebuild(self, *events: TrafficEvent) -> None:
        self.repo.store_file("http/production/20261018/a.log.gz", list(events))
        self.repo.rebuild_hour(H10, WINDOW)

    def test_rebuild_hour_where_range_clip_is_played_should_count_listening_from_its_track(self):
        # Arrange
        _surah_track(self.quality, size=960_000)  # 16 bytes per ms

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 10
        assert TrafficDaily.objects.get(day=H10.date()).listened_seconds == 10

    def test_rebuild_hour_where_clip_quality_differs_should_use_that_qualitys_track(self):
        # Arrange
        low = _quality(self.asset, "64kbps")
        _surah_track(self.quality, size=960_000)
        _surah_track(low, size=480_000)

        # Act
        self._rebuild(
            _clip_event("r1", self.quality, 160_000),
            _event(
                "r2",
                H10,
                country="EG",
                kind=TrafficKind.AUDIO_AYAH,
                asset_id=self.asset.id,
                bytes=160_000,
                path=f"/media/uploads/assets/{self.asset.id}/recitations/{low.id}/091/range_001_005_b2_0a1b2c.mp3",
            ),
        )

        # Assert
        assert dict(TrafficHourly.objects.values_list("country", "listened_seconds")) == {"SA": 10, "EG": 20}

    def test_rebuild_hour_where_clip_has_draft_and_published_tracks_should_use_the_published_one(self):
        # Arrange
        _surah_track(self.quality, size=960_000)
        _surah_track(self.quality, size=480_000, is_published=False)  # newer than the published row

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 10

    def test_rebuild_hour_where_clip_has_only_a_draft_track_should_use_it(self):
        # Arrange
        _surah_track(self.quality, size=960_000, is_published=False)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 10

    def test_rebuild_hour_where_clip_has_no_track_should_count_the_play_with_zero_seconds(self):
        # Arrange
        _surah_track(_quality(self.asset, "64kbps"), size=960_000)  # another quality's track
        _surah_track(self.quality, size=0)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        row = TrafficHourly.objects.get(hour=H10)
        assert (row.requests, row.bytes, row.sessions, row.listened_seconds) == (1, 160_000, 1, 0)

    def test_rebuild_hour_where_clip_track_size_includes_a_cover_image_should_use_the_bitrate(self):
        # Arrange
        _surah_track(self.quality, size=960_000 + 1_300_000, bitrate_kbps=128)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 10

    def test_rebuild_hour_where_clip_track_bitrate_is_not_standard_should_use_the_nearest_standard_rate(self):
        # Arrange (the encoder turns a 136 kbps average source into a 128 kbps clip)
        _surah_track(self.quality, size=1_020_000, bitrate_kbps=136)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 10

    def test_rebuild_hour_where_clip_track_bitrate_is_just_below_a_standard_rate_should_use_that_rate(self):
        # Arrange (100 s at 128 kbps; at 127 it would be 101 s)
        _surah_track(self.quality, size=1_020_000, bitrate_kbps=127)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 1_600_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 100

    def test_rebuild_hour_where_clip_track_has_a_low_sample_rate_should_use_its_low_bitrate(self):
        # Arrange (60 s at 16 kbps; the lowest rate at 44.1 kHz, 32 kbps, would make it 30 s)
        _surah_track(self.quality, size=120_000, bitrate_kbps=16, sample_rate_hz=22_050)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 120_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 60

    def test_rebuild_hour_where_clip_track_bitrate_is_zero_should_use_duration_and_size(self):
        # Arrange
        _surah_track(self.quality, size=480_000, bitrate_kbps=0)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 20

    def test_rebuild_hour_where_clip_track_has_no_bitrate_should_use_duration_and_size(self):
        # Arrange
        _surah_track(self.quality, size=480_000, bitrate_kbps=None)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 20

    def test_rebuild_hour_where_clip_track_has_a_bitrate_but_no_size_or_duration_should_count_listening(self):
        # Arrange
        _surah_track(self.quality, size=0, duration_ms=0, bitrate_kbps=128)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 10

    def test_rebuild_hour_where_published_clip_track_is_unusable_and_draft_usable_should_count_zero_seconds(self):
        # Arrange
        _surah_track(self.quality, size=0)
        _surah_track(self.quality, size=960_000, bitrate_kbps=128, is_published=False)

        # Act
        self._rebuild(_clip_event("r1", self.quality, 160_000))

        # Assert
        assert TrafficHourly.objects.get(hour=H10).listened_seconds == 0

    def test_rebuild_hour_where_hour_has_clips_should_add_one_track_query(self):
        # Arrange
        low = _quality(self.asset, "64kbps")
        track = _surah_track(self.quality, size=960_000)
        _surah_track(low, size=480_000)
        self._rebuild(_event("r1", H10, asset_id=self.asset.id, path=f"/media/{track.audio_file.name}"))
        with CaptureQueriesContext(connection) as without_clips:
            self.repo.rebuild_hour(H10, WINDOW)
        self.repo.store_file("b", [_clip_event("r2", self.quality, 100), _clip_event("r3", low, 100)])

        # Act
        with CaptureQueriesContext(connection) as with_clips:
            self.repo.rebuild_hour(H10, WINDOW)

        # Assert
        def track_queries(context: CaptureQueriesContext) -> int:
            return sum(RecitationSurahTrack._meta.db_table in query["sql"] for query in context.captured_queries)

        assert track_queries(without_clips) == 2  # the stored track and ayah file lookups
        assert track_queries(with_clips) == 3
        assert len(with_clips) == len(without_clips) + 1


class TestApplyAddedEvents(BaseTestCase):
    """Late events update the rollups of their own (kind, asset) pairs and nothing else."""

    BYTES_PER_SECOND = 16_000

    def setUp(self):
        super().setUp()
        self.repo = TrafficRepository()
        self.asset = baker.make(
            Asset, category=CategoryChoice.RECITATION, reciter=baker.make(Reciter), qiraah=baker.make(Qiraah)
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.track = _surah_track(self.quality, size=60 * self.BYTES_PER_SECOND)

    def _play(self, ray: str, at: datetime, *, seconds: int = 10, **overrides) -> TrafficEvent:
        values = {
            "asset_id": self.asset.id,
            "path": f"/media/{self.track.audio_file.name}",
            "bytes": seconds * self.BYTES_PER_SECOND,
        }
        return _event(ray, at, **{**values, **overrides})

    def _call(self, ray: str, at: datetime, **overrides) -> TrafficEvent:
        """An API call without an asset, as list and publisher-site calls are stored."""
        values = {
            "kind": TrafficKind.API_CALL,
            "asset_id": None,
            "surah": None,
            "path": "/recitations",
            "endpoint": "/recitations/",
        }
        return _event(ray, at, **{**values, **overrides})

    def _count(self, *events: TrafficEvent) -> None:
        """Store events and roll their hours up, as the hourly import did."""
        TrafficEvent.objects.bulk_create(events)
        self.repo.rebuild_hours(touched_hours(events, WINDOW), WINDOW)

    def _add(self, *events: TrafficEvent) -> None:
        TrafficEvent.objects.bulk_create(events)
        self.repo.apply_added_events(list(events), WINDOW)

    def _rows(self) -> list[dict]:
        """Every rollup row without its primary key, in a stable order."""
        rows = [
            {name: value for name, value in row.items() if name != "id"}
            for model in (TrafficHourly, TrafficDaily)
            for row in model.objects.values()
        ]
        return sorted(rows, key=repr)

    def _assert_same_as_full_rebuild(self) -> None:
        rows = self._rows()
        assert rows
        self.repo.rebuild_hours(self.repo.event_hours_since(H10 - timedelta(days=1)), WINDOW)
        assert rows == self._rows()

    def test_apply_added_events_where_tracks_still_exist_should_match_full_rebuild(self):
        # Arrange
        self._count(
            self._play("r1", H10),
            self._play("r2", H11, country="EG"),
            self._call("c1", H10),
            _event("i1", H11, kind=TrafficKind.CLI_INSTALL, surah=None, asset_version_id=7, install_id="i" * 64),
        )

        # Act
        self._add(
            self._play("r3", H10 + timedelta(minutes=2), seconds=20),
            self._play("r4", H11 + timedelta(minutes=30), country="EG", language="ar"),
            self._call("c2", H10),
        )

        # Assert
        self._assert_same_as_full_rebuild()

    def test_apply_added_events_where_an_install_is_added_should_refuse_and_change_nothing(self):
        # Arrange
        self._count(self._play("r1", H10))
        before = self._rows()

        for kind in INSTALL_KINDS:
            with self.subTest(kind=kind):
                # Act
                with pytest.raises(ValueError, match=kind):
                    self._add(self._play(f"play-{kind}", H10), _event(f"install-{kind}", H10, kind=kind))

                # Assert
                assert self._rows() == before

    def test_apply_added_events_where_old_track_was_deleted_should_keep_its_listening_seconds(self):
        # Arrange (the stored play's track is gone, so today's tracks would give it 0 seconds)
        self._count(self._play("r1", H10, path="/media/uploads/assets/13/recitations/old.mp3"))
        TrafficHourly.objects.update(listened_seconds=999)
        TrafficDaily.objects.update(listened_seconds=999)

        # Act
        self._add(self._play("r2", H10 + timedelta(minutes=30), country="EG", seconds=10))

        # Assert
        assert dict(TrafficHourly.objects.values_list("country", "listened_seconds")) == {"SA": 999, "EG": 10}
        assert dict(TrafficDaily.objects.values_list("country", "listened_seconds")) == {"SA": 999, "EG": 10}

    def test_apply_added_events_where_key_has_stored_seconds_should_add_only_the_added_ones(self):
        # Arrange
        self._count(self._play("r1", H10))
        TrafficHourly.objects.update(listened_seconds=999)

        # Act
        self._add(self._play("r2", H10 + timedelta(minutes=1), seconds=20))

        # Assert
        assert TrafficHourly.objects.get().listened_seconds == 1019
        assert TrafficDaily.objects.get().listened_seconds == 1019

    def test_apply_added_events_where_stored_key_has_no_events_left_should_keep_its_seconds(self):
        # Arrange
        self._count(self._play("r1", H10))
        TrafficEvent.objects.all().delete()

        # Act
        self._add(self._play("r2", H10, country="EG", seconds=20))

        # Assert
        assert dict(TrafficHourly.objects.values_list("country", "listened_seconds")) == {"SA": 10, "EG": 20}
        assert dict(TrafficDaily.objects.values_list("country", "listened_seconds")) == {"SA": 10, "EG": 20}

    def test_apply_added_events_where_request_joins_a_counted_play_should_not_add_a_play(self):
        # Arrange
        self._count(self._play("r1", H10))

        # Act
        self._add(self._play("r2", H10 + timedelta(minutes=2), status_class=PARTIAL))

        # Assert
        for row in (TrafficHourly.objects.get(), TrafficDaily.objects.get()):
            assert (row.requests, row.sessions, row.listened_seconds) == (2, 1, 20)

    def test_apply_added_events_where_other_assets_and_kinds_should_be_untouched(self):
        # Arrange: (audio, 13) and (api_call, asset) are not added pairs, though each half is added
        self._count(
            _event("other-asset", H10),
            self._call("other-kind", H10, asset_id=self.asset.id),
            self._call("other-call", H10, asset_id=14),
        )
        before = [list(model.objects.order_by("id").values()) for model in (TrafficHourly, TrafficDaily)]

        # Act
        self._add(self._play("r1", H10), self._call("c1", H10, asset_id=13), self._call("c2", H10))

        # Assert
        ids = [[row["id"] for row in rows] for rows in before]
        after = [
            list(model.objects.filter(id__in=model_ids).order_by("id").values())
            for model, model_ids in zip((TrafficHourly, TrafficDaily), ids, strict=True)
        ]
        assert after == before
        assert (TrafficHourly.objects.count(), TrafficDaily.objects.count()) == (6, 6)

    def test_apply_added_events_where_calls_have_no_asset_should_update_their_rows(self):
        # Arrange
        self._count(self._call("c1", H10), self._call("c2", H10, asset_id=13))
        with_asset = TrafficHourly.objects.get(asset_id=13)

        # Act
        self._add(self._call("c3", H10))

        # Assert
        for model in (TrafficHourly, TrafficDaily):
            row = model.objects.get(asset_id=None)
            assert (row.requests, row.sessions, row.bytes) == (2, 2, 200)
        assert TrafficHourly.objects.get(asset_id=13).id == with_asset.id

    def test_apply_added_events_where_pair_was_absent_should_create_its_rows(self):
        # Act
        self._add(self._play("r1", H10))

        # Assert
        for row in (TrafficHourly.objects.get(hour=H10), TrafficDaily.objects.get(day=H10.date())):
            assert (row.asset_id, row.requests, row.sessions, row.listened_seconds) == (self.asset.id, 1, 1, 10)

    def test_apply_added_events_where_events_span_two_days_should_lock_each_day_before_reading_it(self):
        # Arrange
        next_day = H10 + timedelta(days=1)
        self._count(self._play("r1", H10), self._play("r2", next_day))
        added = [self._play("r3", next_day + timedelta(minutes=30)), self._play("r4", H10 + timedelta(minutes=30))]
        TrafficEvent.objects.bulk_create(added)

        # Act
        with CaptureQueriesContext(connection) as queries:
            self.repo.apply_added_events(added, WINDOW)

        # Assert
        assert dict(TrafficDaily.objects.values_list("day", "sessions")) == {H10.date(): 2, next_day.date(): 2}
        statements = [query["sql"] for query in queries.captured_queries]
        locks = [index for index, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql]
        assert [statements[index] for index in locks] == [
            f"SELECT pg_advisory_xact_lock({_ROLLUP_DAY_LOCK_BASE + day.toordinal()})"
            for day in (H10.date(), next_day.date())
        ]
        first_lock, second_lock = locks
        # Nothing but the savepoint runs before the first lock, and each day's hour is only read after its own.
        assert [sql for sql in statements[:first_lock] if not sql.startswith("SAVEPOINT")] == []
        for hour, lock in ((H10, first_lock), (next_day, second_lock)):
            uses = [index for index, sql in enumerate(statements) if f"{hour:%Y-%m-%dT%H}:00" in sql]
            assert uses
            assert min(uses) > lock
        self._assert_same_as_full_rebuild()

    def test_apply_added_events_where_event_joins_a_play_of_the_next_hour_should_move_the_play(self):
        # Arrange (the play was counted on the next day's first hour)
        midnight = datetime(2026, 10, 19, tzinfo=UTC)
        self._count(self._play("r1", midnight + timedelta(minutes=1)))

        # Act
        self._add(self._play("r2", midnight - timedelta(minutes=2)))

        # Assert
        assert dict(TrafficHourly.objects.values_list("hour", "sessions")) == {
            midnight - timedelta(hours=1): 1,
            midnight: 0,
        }
        assert dict(TrafficDaily.objects.values_list("day", "sessions")) == {
            date(2026, 10, 18): 1,
            date(2026, 10, 19): 0,
        }
        assert set(TrafficHourly.objects.values_list("listened_seconds", flat=True)) == {10}

    def test_apply_added_events_where_range_clip_is_added_should_count_its_listening(self):
        # Act
        self._add(_clip_event("r1", self.quality, 10 * self.BYTES_PER_SECOND))

        # Assert
        assert TrafficHourly.objects.get().listened_seconds == 10
        assert TrafficDaily.objects.get().listened_seconds == 10

    def test_apply_added_events_where_called_twice_for_an_hour_should_match_one_call(self):
        # Arrange
        def added() -> tuple[TrafficEvent, TrafficEvent]:
            return self._play("r2", H10 + timedelta(minutes=2)), self._play("r3", H10 + timedelta(minutes=30))

        self._count(self._play("r1", H10))
        for event in added():
            self._add(event)
        twice = self._rows()
        TrafficEvent.objects.all().delete()
        TrafficHourly.objects.all().delete()
        TrafficDaily.objects.all().delete()

        # Act
        self._count(self._play("r1", H10))
        self._add(*added())

        # Assert
        assert [row["listened_seconds"] for row in twice] == [30, 30]
        assert twice == self._rows()

    def test_apply_added_events_where_bot_or_error_should_change_no_totals(self):
        # Arrange
        self._count(self._play("r1", H10))
        before = self._rows()

        # Act
        self._add(
            self._play("bot", H10 + timedelta(minutes=30), is_bot=True),
            self._play("404", H10 + timedelta(minutes=30), status_class=TrafficStatusClass.CLIENT_ERROR),
            self._call("bot-call", H10, is_bot=True),
        )

        # Assert
        assert self._rows() == before

    def test_apply_added_events_where_nothing_added_should_run_no_query(self):
        # Act / Assert
        with self.assertNumQueries(0):
            self.repo.apply_added_events([], WINDOW)

    def test_apply_added_events_where_more_pairs_added_should_run_the_same_number_of_queries(self):
        # Arrange: every pair already has rollup rows, so all of them are updated
        def events(suffix: str, at: datetime, pairs: int) -> list[TrafficEvent]:
            assets = [self.asset.id, *range(100_001, 100_000 + pairs)]
            return [self._play(f"r{suffix}{at.hour}-{asset}", at, asset_id=asset) for asset in assets] + [
                self._call(f"c{suffix}{at.hour}-{asset}", at, asset_id=asset if asset != self.asset.id else None)
                for asset in assets
            ]

        self._count(*events("old", H10, 1), *events("old", H11, 150))
        few, many = events("new", H10, 1), events("new", H11, 150)
        TrafficEvent.objects.bulk_create([*few, *many])

        # Act
        with CaptureQueriesContext(connection) as few_pairs:
            self.repo.apply_added_events(few, WINDOW)
        with CaptureQueriesContext(connection) as many_pairs:
            self.repo.apply_added_events(many, WINDOW)

        # Assert
        assert set(TrafficHourly.objects.values_list("requests", flat=True)) == {2}
        assert TrafficHourly.objects.filter(hour=H11).count() == 300
        # Per hour: 3 event counts, stored rows, added listening and its 2 track lookups, upsert.
        # Per day: savepoint and its release, lock, sum of the hours, upsert.
        assert len(few_pairs) == 8 + 5
        assert len(many_pairs) == len(few_pairs)


# (sample rate, bitrate asked for, bitrate the encoder gives the clip)
_ENCODED_KBPS = [
    (11_025, 8, 8),
    (11_025, 136, 64),
    (16_000, 24, 24),
    (24_000, 136, 128),
    (24_000, 144, 144),
    (32_000, 16, 32),
    (44_100, 16, 32),
    (44_100, 144, 128),
]


class TestRangeClipRate:
    """The assumption behind a clip's listening time. No database, so it runs wherever ffmpeg does."""

    @pytest.mark.parametrize(("sample_rate_hz", "bitrate_kbps", "encoded_kbps"), [*_ENCODED_KBPS, (None, 16, 32)])
    def test_clip_rate_where_sample_rate_varies_should_use_the_bitrate_the_encoder_picks(
        self, sample_rate_hz, bitrate_kbps, encoded_kbps
    ):
        assert TrafficRepository._clip_rate(bitrate_kbps, sample_rate_hz, 0, 0) == 8 / encoded_kbps

    @pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
    @pytest.mark.parametrize(("sample_rate_hz", "bitrate_kbps", "encoded_kbps"), _ENCODED_KBPS)
    def test_encoder_where_sample_rate_varies_should_pick_the_expected_bitrate(
        self, sample_rate_hz, bitrate_kbps, encoded_kbps
    ):
        # Arrange
        with tempfile.TemporaryDirectory() as folder:
            source, clip = Path(folder, "source.wav"), Path(folder, "clip.mp3")
            _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-ar", str(sample_rate_hz), str(source))
            params = {"bitrate": bitrate_kbps * 1000, "sample_rate": sample_rate_hz, "channels": 1}

            # Act
            RecitationRangeService()._run_ffmpeg_cut(source, clip, 1_000, 4_000, params)

            # Assert
            info = MP3(clip).info
            assert (info.sample_rate, round(info.bitrate / 1000)) == (sample_rate_hz, encoded_kbps)

    @pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
    @pytest.mark.parametrize("has_cover", [False, True], ids=["plain", "cover"])
    def test_listened_seconds_where_real_clip_length_should_match_within_two_percent(self, has_cover):
        # Arrange
        with tempfile.TemporaryDirectory() as folder:
            source, clip = Path(folder, "source.mp3"), Path(folder, "clip.mp3")
            _ffmpeg(
                # fmt: off
                "-f", "lavfi", "-i", "sine=frequency=440:duration=60", "-ar", "44100", "-ac", "2",
                "-c:a", "libmp3lame", "-b:a", "128k", str(source),
                # fmt: on
            )
            if has_cover:
                cover, plain = Path(folder, "cover.jpg"), source.rename(Path(folder, "plain.mp3"))
                noise = "nullsrc=s=600x600,geq=random(1)*255:128:128"
                _ffmpeg("-f", "lavfi", "-i", noise, "-frames:v", "1", str(cover))
                _ffmpeg("-i", str(plain), "-i", str(cover), "-map", "0", "-map", "1", "-c", "copy", str(source))
                assert source.stat().st_size > plain.stat().st_size + cover.stat().st_size
            service = RecitationRangeService()
            params = service._probe_audio_params(source)

            # Act
            service._run_ffmpeg_cut(source, clip, 10_000, 25_000, params)
            rate = TrafficRepository._clip_rate(params["bitrate"] // 1000, 44_100, 60_000, source.stat().st_size)
            estimated_ms = clip.stat().st_size * rate

        # Assert
        assert estimated_ms == pytest.approx(15_000, rel=0.02)
