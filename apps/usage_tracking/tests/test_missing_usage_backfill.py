from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
import io
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command
from django.db import connection, connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Model
from django.test import override_settings
from freezegun import freeze_time
from model_bakery import baker
import pytest

from apps.content.models import Asset, CategoryChoice, Qiraah, RecitationQuality, RecitationSurahTrack, Reciter
from apps.core.tests.base import BaseTestCase
from apps.usage_tracking.management.commands import backfill_missing_usage
from apps.usage_tracking.models import (
    LogFileImport,
    R2ObjectReadsHourly,
    TrafficDaily,
    TrafficEvent,
    TrafficHourly,
    TrafficKind,
    TrafficMonthlyUniques,
    TrafficStatusClass,
    UniqueMeasure,
    UniqueScope,
)
from apps.usage_tracking.repositories.traffic import (
    _LOCK_IDS,
    DJANGO_FOLDIN_JOB,
    LOGPUSH_JOB,
    MAINTENANCE_JOB,
    R2_RECONCILIATION_JOB,
    TrafficRepository,
    touched_hours,
)
from apps.usage_tracking.services import missing_usage_backfill, r2_reconciliation
from apps.usage_tracking.services.logpush_import import build_events
from apps.usage_tracking.services.logpush_parser import parse_line
from apps.usage_tracking.services.missing_usage_backfill import (
    BackfillError,
    DayResult,
    Totals,
    backfill_day,
    check_range,
    rebuild_uniques,
    total_problems,
    was_dropped,
)
from apps.usage_tracking.services.r2_logs_client import R2LogsClient
from apps.usage_tracking.services.r2_reads_client import R2ReadsClient
from apps.usage_tracking.services.r2_reconciliation import reconcile_r2_reads
from apps.usage_tracking.tests.test_logpush_import import _SETTINGS, PREFIX, _line

DAY = date(2026, 10, 19)
NEXT_DAY = date(2026, 10, 20)
WINDOW = timedelta(minutes=5)
BYTES_PER_SECOND = 16_000
BOT = "Googlebot/2.1 (+http://www.google.com/bot.html)"


def _at(day: date, clock: str) -> str:
    return f"{day}T{clock}:00Z"


def _key(day: date, name: str = "a") -> str:
    return f"{PREFIX}{day:%Y%m%d}/{name}.log.gz"


def _parsed(uri: str, **overrides):
    request = parse_line(_line("r1", ClientRequestURI=uri, **overrides))
    assert request is not None, uri
    return request


class TestWasDropped:
    """Which requests the import dropped before its new rules were deployed."""

    @pytest.mark.parametrize(
        "uri",
        [
            "/recitations/13",
            "/recitations/13?page_size=114",
            "/recitations/13/67/range",
            "/ayahs/2:255?assets=a,b",
            "/tenant/recitations/",
            "/tenant/recitation-tracks/13/",
            "/tenant/recitation-tracks/13",
            "/media/uploads/assets/11/recitations/106/001.mp3",
            "/media/uploads/assets/11/recitations/106/001-b84a69a2213b.mp3",
            "/media/uploads/assets/11/recitations/106/001-b84a69a2213b-r1170-8fced12b6331.mp3",
            "/media/uploads/assets/11/recitations/001-b84a69a2213b.mp3",
            "/media/uploads/assets/11/recitations/106/013/ayah_027_f4be841c9cf4.mp3",
            "/media/uploads/assets/11/recitations/106/001/range_001_007_b1_abc123.mp3",
            "/media/uploads/assets/11/recitations/106/001.mp3?download",
        ],
    )
    def test_was_dropped_where_old_rules_missed_the_request_should_be_true(self, uri):
        # Act / Assert
        assert was_dropped(_parsed(uri)) is True

    @pytest.mark.parametrize(
        "uri",
        [
            "/recitations/13/",
            "/recitations/13/?page_size=114",
            "/recitations/13/67/range/",
            "/ayahs/2:255/?assets=a,b",
            "/packages/download/7/file.zip/",
            "/media/uploads/assets/11/recitations/001.mp3",
            "/media/uploads/assets/11/recitations/001.mp3?download",
            "/media/uploads/assets/11/recitations/106/013/ayah_027.mp3",
            "/media/uploads/assets/11/recitations/106/013/ayah_027.mp3?download=1",
            "/media/uploads/assets/11/versions/7/file.zip",
            "/media/uploads/assets/11/versions/7/file.zip?download",
            "/media/uploads/assets/11/versions/tmp-1a2b/file.zip",
        ],
    )
    def test_was_dropped_where_old_rules_kept_the_request_should_be_false(self, uri):
        # Act / Assert
        assert was_dropped(_parsed(uri)) is False


class TestCheckRange:
    TODAY = date(2026, 12, 28)

    @pytest.mark.parametrize(
        ("since", "until", "message"),
        [
            (date(2026, 10, 20), date(2026, 10, 19), "after"),
            (date(2026, 12, 1), date(2026, 12, 28), "before today"),
            (date(2026, 12, 1), date(2026, 12, 29), "before today"),
            (date(2026, 9, 30), date(2026, 12, 27), "purged"),
        ],
    )
    @override_settings(USAGE_EVENT_RETENTION_MONTHS=2)
    def test_check_range_where_range_is_not_allowed_should_raise(self, since, until, message):
        # Act / Assert
        with pytest.raises(BackfillError, match=message):
            check_range(since, until, self.TODAY)

    @pytest.mark.parametrize("since", [date(2026, 10, 1), date(2026, 10, 19)])
    @override_settings(USAGE_EVENT_RETENTION_MONTHS=2)
    def test_check_range_where_first_month_is_the_oldest_kept_should_accept(self, since):
        # Act / Assert (no error; the first data starting inside the month does not matter)
        check_range(since, date(2026, 12, 27), self.TODAY)


def _counted(kind: str, at: datetime, bytes_: int = 100, **overrides) -> TrafficEvent:
    return TrafficEvent(kind=kind, occurred_at=at, bytes=bytes_, status_class=TrafficStatusClass.FULL, **overrides)


class TestTotalProblems:
    """The checks a day must pass before it is committed."""

    PLAY = (DAY, TrafficKind.AUDIO_SURAH)
    CALL = (DAY, TrafficKind.API_CALL)
    VIEW = (DAY, TrafficKind.VIEW)
    NOON = datetime(2026, 10, 19, 12, tzinfo=UTC)

    def _problems(self, before, after, *added: TrafficEvent) -> list[str]:
        return total_problems(before, after, list(added), WINDOW)

    @pytest.mark.parametrize("plays", [4, 5, 6])
    def test_total_problems_where_one_audio_request_is_added_should_allow_one_play_either_way(self, plays):
        # Act
        problems = self._problems(
            {self.PLAY: Totals(10, 1000, 5, 50), self.VIEW: Totals(1, 0, 1, 0)},
            {self.PLAY: Totals(11, 1100, plays, 55), self.VIEW: Totals(1, 0, 1, 0)},
            _counted(TrafficKind.AUDIO_SURAH, self.NOON),
        )

        # Assert
        assert problems == []

    @pytest.mark.parametrize(
        ("after", "word"),
        [
            (Totals(10, 1100, 5, 50), "requests"),
            (Totals(12, 1100, 5, 50), "requests"),
            (Totals(11, 1101, 5, 50), "bytes"),
            (Totals(11, 1100, 7, 50), "sessions"),
            (Totals(11, 1100, 3, 50), "sessions"),
            (Totals(11, 1100, 5, 49), "listened_seconds"),
        ],
    )
    def test_total_problems_where_audio_totals_are_off_should_name_the_metric(self, after, word):
        # Act
        [problem] = self._problems(
            {self.PLAY: Totals(10, 1000, 5, 50)}, {self.PLAY: after}, _counted(TrafficKind.AUDIO_SURAH, self.NOON)
        )

        # Assert
        assert word in problem
        assert str(DAY) in problem

    @pytest.mark.parametrize(("sessions", "count"), [(6, 0), (5, 1), (7, 1)])
    def test_total_problems_where_a_call_is_added_should_require_exactly_one_more_session(self, sessions, count):
        # Act
        problems = self._problems(
            {self.CALL: Totals(5, 500, 5, 0)},
            {self.CALL: Totals(6, 600, sessions, 0)},
            _counted(TrafficKind.API_CALL, self.NOON),
        )

        # Assert
        assert len(problems) == count

    @pytest.mark.parametrize("after", [Totals(2, 0, 1, 0), Totals(1, 1, 1, 0), Totals(1, 0, 2, 0), Totals(1, 0, 1, 1)])
    def test_total_problems_where_a_kind_without_added_events_changed_should_fail(self, after):
        # Act
        problems = self._problems(
            {self.VIEW: Totals(1, 0, 1, 0), self.CALL: Totals(5, 500, 5, 0)},
            {self.VIEW: after, self.CALL: Totals(6, 600, 6, 0)},
            _counted(TrafficKind.API_CALL, self.NOON),
        )

        # Assert
        assert len(problems) == 1

    def test_total_problems_where_a_kind_disappeared_should_fail(self):
        # Act
        problems = self._problems({self.VIEW: Totals(1, 0, 1, 0)}, {})

        # Assert
        assert len(problems) == 2

    def test_total_problems_where_only_a_bot_is_added_should_allow_no_change(self):
        # Arrange
        before = {self.PLAY: Totals(10, 1000, 5, 50)}
        bot = _counted(TrafficKind.AUDIO_SURAH, self.NOON, is_bot=True)

        # Act / Assert
        assert self._problems(before, before, bot) == []
        assert len(self._problems(before, {self.PLAY: Totals(10, 1000, 6, 50)}, bot)) == 1

    def test_total_problems_where_a_play_moves_over_midnight_should_allow_it_only_inside_the_window(self):
        # Arrange
        next_play = (NEXT_DAY, TrafficKind.AUDIO_SURAH)
        before = {next_play: Totals(1, 100, 1, 5)}
        after = {self.PLAY: Totals(1, 100, 1, 5), next_play: Totals(1, 100, 0, 5)}

        # Act
        near = self._problems(
            before, after, _counted(TrafficKind.AUDIO_SURAH, datetime(2026, 10, 19, 23, 58, tzinfo=UTC))
        )
        far = self._problems(before, after, _counted(TrafficKind.AUDIO_SURAH, self.NOON))

        # Assert
        assert near == []
        assert len(far) == 1


@override_settings(**_SETTINGS, USAGE_EVENT_RETENTION_MONTHS=1200)
class BackfillTestCase(BaseTestCase):
    """Two imported days: what the old rules kept is stored and rolled up, the rest is only in the files."""

    def setUp(self):
        super().setUp()
        self.repo = TrafficRepository()
        self.asset = baker.make(
            Asset, category=CategoryChoice.RECITATION, reciter=baker.make(Reciter), qiraah=baker.make(Qiraah)
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        folder = f"uploads/assets/{self.asset.id}/recitations"
        self.flat_uri = f"/media/{folder}/091.mp3"
        self.quality_uri = f"/media/{folder}/{self.quality.id}/091.mp3"
        for name, published in ((f"{folder}/091.mp3", False), (f"{folder}/{self.quality.id}/091.mp3", True)):
            RecitationSurahTrack.objects.create(
                asset=self.asset,
                quality=self.quality,
                surah_number=91,
                audio_file=name,
                size_bytes=60 * BYTES_PER_SECOND,
                duration_ms=60_000,
                is_published=published,
            )
        self.files: dict[str, list[bytes]] = {}
        self.unreadable: set[str] = set()
        client = MagicMock(spec=R2LogsClient)
        client.iter_lines.side_effect = self._iter_lines
        build_client = patch.object(
            missing_usage_backfill, missing_usage_backfill._build_client.__name__, return_value=client
        )
        build_client.start()
        self.addCleanup(build_client.stop)
        # Waiting moves a fake clock, so a test never waits for real.
        self.clock = 0.0
        sleep = patch.object(missing_usage_backfill, missing_usage_backfill.sleep.__name__, side_effect=self._sleep)
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        clock = patch.object(
            missing_usage_backfill, missing_usage_backfill.monotonic.__name__, side_effect=lambda: self.clock
        )
        clock.start()
        self.addCleanup(clock.stop)
        # A test's transaction never ends, so neither would these locks: TestBackfillLocks takes the real ones.
        self.lock_patch = patch.object(
            TrafficRepository, TrafficRepository.try_transaction_locks.__name__, return_value=True
        )
        self.try_locks = self.lock_patch.start()
        self.addCleanup(self.lock_patch.stop)

    def _sleep(self, seconds: float) -> None:
        self.clock += seconds

    def _iter_lines(self, key: str) -> Iterator[bytes]:
        if key in self.unreadable:
            raise EOFError("Compressed file ended before the end-of-stream marker was reached")
        return iter(self.files[key])

    def _play(self, ray: str, at: str, uri: str, *, seconds: int = 10, **overrides) -> bytes:
        return _line(ray, at, ClientRequestURI=uri, EdgeResponseBytes=seconds * BYTES_PER_SECOND, **overrides)

    def _call(self, ray: str, at: str, uri: str = "/recitations/13", **overrides) -> bytes:
        return _line(ray, at, ClientRequestURI=uri, **overrides)

    def _import(self, key: str, *lines: bytes) -> None:
        """Record a file as the old import did: only the requests its rules kept are stored and rolled up."""
        self.files[key] = list(lines)
        kept = [request for line in lines if (request := parse_line(line)) and not was_dropped(request)]
        events = build_events(kept)
        self.repo.store_file(key, events)
        self.repo.rebuild_hours(touched_hours(events, WINDOW), WINDOW)

    def _import_two_days(self) -> None:
        self._import(
            _key(DAY),
            self._play("p1", _at(DAY, "10:00"), self.flat_uri),
            self._play("p2", _at(DAY, "10:02"), self.quality_uri, seconds=20),
            self._call("c1", _at(DAY, "10:05"), "/recitations/13/"),
            self._call("c2", _at(DAY, "10:06")),
            self._call("t1", _at(DAY, "11:00"), "/tenant/recitations/", ClientRequestUserAgent="node"),
        )
        self._import(
            _key(NEXT_DAY),
            self._play("p3", _at(NEXT_DAY, "10:00"), self.quality_uri),
            self._call("c3", _at(NEXT_DAY, "10:00"), "/recitations/13/"),
            self._call("c4", _at(NEXT_DAY, "10:01")),
        )

    def _apply(self, day: date = DAY) -> DayResult:
        return backfill_day(day, apply=True, workers=2)

    def _command(self, *args: str, since: date = DAY, until: date = DAY) -> str:
        self.out = io.StringIO()
        call_command("backfill_missing_usage", "--since", str(since), "--until", str(until), *args, stdout=self.out)
        return self.out.getvalue()

    def _rows(self, *models: type[Model]) -> list[dict]:
        """Whole rows of these tables (the rollups by default), without primary keys, in a stable order."""
        rows = [
            {name: value for name, value in row.items() if name != "id"}
            for model in models or (TrafficHourly, TrafficDaily)
            for row in model.objects.values()
        ]
        return sorted(rows, key=repr)

    def _everything(self) -> list[dict]:
        return self._rows(
            TrafficEvent, TrafficHourly, TrafficDaily, TrafficMonthlyUniques, LogFileImport, R2ObjectReadsHourly
        )

    def _rays(self) -> set[str]:
        return set(TrafficEvent.objects.values_list("ray_id", flat=True))

    def _assert_same_as_full_rebuild(self) -> None:
        rows = self._rows()
        assert rows
        self.repo.rebuild_hours(self.repo.event_hours_since(datetime(2026, 10, 1, tzinfo=UTC)), WINDOW)
        assert rows == self._rows()

    @contextmanager
    def _undone(self):
        """Run a block and undo everything it wrote."""
        block = transaction.atomic()
        block._from_testcase = True  # like the test's own transaction, it may hold durable ones
        with block:
            yield
            transaction.set_rollback(True)


class TestBackfillDay(BackfillTestCase):
    def test_backfill_day_where_calls_were_dropped_should_add_them_and_their_rollups(self):
        # Arrange
        self._import_two_days()

        # Act
        result = self._apply()

        # Assert
        assert self._rays() == {"p1", "p2", "c1", "c2", "t1", "c3"}
        assert (result.files, result.missing_files, result.found, result.stored, result.inserted) == (1, 0, 3, 0, 3)
        assert result.new_by_kind == {TrafficKind.API_CALL: 2, TrafficKind.AUDIO_SURAH: 1}
        assert (result.requests_before, result.requests_after) == (2, 5)
        calls = TrafficDaily.objects.filter(day=DAY, kind=TrafficKind.API_CALL)
        assert dict(calls.values_list("endpoint", "sessions")) == {
            "/recitations/{asset_id}/": 2,
            "/tenant/recitations/": 1,
        }
        self._assert_same_as_full_rebuild()

    def test_backfill_day_where_audio_was_dropped_should_add_plays_and_listening_time(self):
        # Arrange (the listening time stored for the counted play is not what today's tracks would give)
        self._import(
            _key(DAY),
            self._play("p1", _at(DAY, "10:00"), self.flat_uri),
            self._play("p2", _at(DAY, "10:30"), self.quality_uri, seconds=20),
        )
        TrafficHourly.objects.update(listened_seconds=999)
        TrafficDaily.objects.update(listened_seconds=999)

        # Act
        result = self._apply()

        # Assert
        for row in (TrafficHourly.objects.get(), TrafficDaily.objects.get()):
            assert (row.requests, row.sessions, row.listened_seconds) == (2, 2, 1019)
        assert result.play_changes == {DAY: 1}

    def test_backfill_day_where_request_joins_two_plays_should_apply_one_play_less(self):
        # Arrange
        self._import(
            _key(DAY),
            self._play("p1", _at(DAY, "10:00"), self.flat_uri),
            self._play("p2", _at(DAY, "10:04"), self.quality_uri),
            self._play("p3", _at(DAY, "10:08"), self.flat_uri),
        )
        assert TrafficDaily.objects.get().sessions == 2

        # Act
        result = self._apply()

        # Assert
        assert (TrafficDaily.objects.get().sessions, TrafficDaily.objects.get().requests) == (1, 3)
        assert result.play_changes == {DAY: -1}
        self._assert_same_as_full_rebuild()

    def test_backfill_day_where_run_twice_should_change_nothing(self):
        # Arrange
        self._import_two_days()
        self._apply()
        before = self._everything()

        # Act
        result = self._apply()

        # Assert
        assert (result.found, result.stored, result.inserted) == (3, 3, 0)
        assert self._everything() == before

    def test_backfill_day_where_stopped_after_first_day_should_resume_to_same_totals(self):
        # Arrange
        self._import_two_days()
        with self._undone():
            self._command("--apply", until=NEXT_DAY)
            clean = self._everything()

        # Act (killed inside the second day, after its events were inserted)
        real = TrafficRepository.apply_added_events
        calls = []

        def killed_on_second_day(repo, added, window):
            calls.append(added)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real(repo, added, window)

        with patch.object(TrafficRepository, real.__name__, autospec=True, side_effect=killed_on_second_day):
            with pytest.raises(KeyboardInterrupt):
                self._command("--apply", until=NEXT_DAY)
        assert self._rays() == {"p1", "p2", "c1", "c2", "t1", "c3"}
        assert not TrafficMonthlyUniques.objects.exists()
        self._command("--apply", until=NEXT_DAY)

        # Assert
        assert self._everything() == clean

    def test_backfill_day_where_file_holds_next_day_calls_should_rebuild_both_days(self):
        # Arrange (the last play of the day takes over one already counted after midnight)
        self._import_two_days()
        self._import(
            _key(DAY, "b"),
            self._play("p4", _at(DAY, "23:58"), self.quality_uri),
            self._play("p5", _at(NEXT_DAY, "00:01"), self.flat_uri),
            self._call("c5", _at(NEXT_DAY, "00:02")),
        )

        # Act
        result = self._apply()

        # Assert
        assert {"p4", "c5"} <= self._rays()
        assert "c4" not in self._rays()
        assert result.play_changes == {DAY: 1, NEXT_DAY: -1}
        assert (result.requests_before, result.requests_after) == (4, 9)
        self._assert_same_as_full_rebuild()

    def test_backfill_day_where_dry_run_should_write_nothing(self):
        # Arrange
        self._import_two_days()
        self._import(_key(DAY, "b"), self._call("c1b", _at(DAY, "10:06")))
        TrafficEvent.objects.bulk_create(build_events([parse_line(self._call("c1b", _at(DAY, "10:06")))]))
        before = self._everything()

        # Act
        result = backfill_day(DAY, apply=False, workers=2)

        # Assert
        self.try_locks.assert_not_called()
        assert (result.files, result.found, result.stored, result.inserted) == (2, 4, 1, 0)
        assert result.new_by_kind == {TrafficKind.API_CALL: 2, TrafficKind.AUDIO_SURAH: 1}
        assert self._everything() == before

    def test_backfill_day_where_file_is_unreadable_should_skip_the_day(self):
        # Arrange
        self._import_two_days()
        self._import(_key(DAY, "b"), self._call("c9", _at(DAY, "10:06")))
        self.unreadable = {_key(DAY)}
        before = self._everything()

        # Act
        result = self._apply()

        # Assert
        assert (result.files, result.missing_files, result.inserted) == (2, 1, 0)
        assert self._everything() == before
        assert [call.args[0] for call in self.sleep.call_args_list] == [1, 3]

    def test_backfill_day_where_a_file_reads_on_the_third_try_should_use_only_that_try(self):
        # Arrange (each failed try had already given its first request)
        self._import(_key(DAY), self._call("c1", _at(DAY, "10:00")), self._call("c2", _at(DAY, "10:00")))
        tries = []

        def cut_twice(key: str) -> Iterator[bytes]:
            tries.append(key)
            yield self.files[key][0]
            if len(tries) < 3:
                raise ConnectionResetError
            yield from self.files[key][1:]

        client = MagicMock(spec=R2LogsClient)
        client.iter_lines.side_effect = cut_twice

        # Act
        requests = missing_usage_backfill._dropped_requests(client, _key(DAY))

        # Assert
        assert [request.ray_id for request in requests] == ["c1", "c2"]
        assert len(tries) == 3

    def test_backfill_day_where_totals_do_not_add_up_should_roll_back(self):
        # Arrange
        self._import_two_days()
        before = self._everything()
        real = TrafficRepository._daily_rows

        # Act
        with (
            patch.object(TrafficRepository, real.__name__, autospec=True, side_effect=lambda *a: real(*a)[1:]),
            pytest.raises(BackfillError, match="requests"),
        ):
            self._apply()

        # Assert
        assert self._everything() == before

    def test_backfill_day_where_fewer_rows_are_inserted_should_roll_back(self):
        # Arrange
        self._import_two_days()
        before = self._everything()
        manager = TrafficEvent.objects
        real = manager.bulk_create

        # Act
        with (
            patch.object(manager, real.__name__, side_effect=lambda rows, **options: real(rows[1:], **options)),
            pytest.raises(BackfillError, match="2 of 3"),
        ):
            self._apply()

        # Assert
        assert self._everything() == before

    def test_backfill_day_where_stored_day_differs_from_its_hours_should_stop_before_changing(self):
        # Arrange
        self._import_two_days()
        TrafficDaily.objects.filter(day=DAY, kind=TrafficKind.API_CALL).update(bytes=1)
        before = self._everything()

        # Act
        with (
            patch.object(TrafficRepository, TrafficRepository.apply_added_events.__name__) as apply_added,
            pytest.raises(BackfillError, match="hourly"),
        ):
            self._apply()

        # Assert
        apply_added.assert_not_called()
        assert self._everything() == before

    def test_backfill_day_where_other_assets_have_rollups_should_leave_them_identical(self):
        # Arrange
        self._import_two_days()
        other = "/media/uploads/assets/99/recitations/091.mp3"
        self._import(
            _key(DAY, "b"),
            self._play("o1", _at(DAY, "10:01"), other),
            self._call("o2", _at(DAY, "10:01"), "/recitations/99/"),
        )
        rows = [model.objects.filter(asset_id=99).order_by("id") for model in (TrafficHourly, TrafficDaily)]
        before = [list(queryset.values()) for queryset in rows]
        assert [len(values) for values in before] == [2, 2]

        # Act
        self._apply()

        # Assert (primary keys included)
        assert [list(queryset.values()) for queryset in rows] == before

    def test_backfill_day_where_ray_id_is_in_two_files_should_count_it_once(self):
        # Arrange
        self._import(_key(DAY, "a"), self._call("c1", _at(DAY, "10:00")), self._call("c1", _at(DAY, "10:00")))
        self._import(_key(DAY, "b"), self._call("c1", _at(DAY, "10:00")), self._call("c2", _at(DAY, "10:00")))

        # Act
        result = self._apply()

        # Assert
        assert (result.found, result.inserted) == (2, 2)
        assert TrafficDaily.objects.get().requests == 2

    def test_backfill_day_where_requests_are_bots_or_errors_should_store_but_not_count_them(self):
        # Arrange
        self._import_two_days()
        self._import(
            _key(DAY, "b"),
            self._call("bot", _at(DAY, "12:00"), ClientRequestUserAgent=BOT),
            self._play("missing", _at(DAY, "12:00"), self.quality_uri, EdgeResponseStatus=404),
        )

        # Act
        result = self._apply()

        # Assert
        assert {"bot", "missing"} <= self._rays()
        assert (result.inserted, result.requests_after - result.requests_before) == (5, 3)
        self._assert_same_as_full_rebuild()

    def test_backfill_day_where_ayah_text_call_was_dropped_should_count_each_asset(self):
        # Arrange
        texts = [baker.make(Asset, category=CategoryChoice.MUSHAF, slug=slug) for slug in ("text-a", "text-b")]
        self._import(_key(DAY), self._call("a1", _at(DAY, "10:00"), "/ayahs/2:255?assets=text-a,text-b"))

        # Act
        self._apply()

        # Assert
        assert dict(TrafficDaily.objects.values_list("asset_id", "sessions")) == {text.id: 1 for text in texts}

    def test_backfill_day_where_import_keys_are_foreign_malformed_or_failed_should_not_read_them(self):
        # Arrange (reading any of these would raise KeyError: they are not in `self.files`)
        self._import_two_days()
        for key in (
            f"{PREFIX}00010101/demo.log.gz",
            f"{PREFIX}demo",
            "other/20261019/a.log.gz",
            _key(date(2026, 1, 1)),
        ):
            LogFileImport.objects.create(key=key, rows=0)
        LogFileImport.objects.create(key=_key(DAY, "bad"), rows=0, error="EOFError: truncated")

        # Act
        result = self._apply()

        # Assert
        assert (result.files, result.missing_files, result.errored_files, result.inserted) == (1, 0, 1, 3)


@override_settings(
    ENABLE_USAGE_R2_RECONCILIATION=True,
    CF_ACCOUNT_ID="acc",
    USAGE_ANALYTICS_API_TOKEN="token",
    CLOUDFLARE_R2_BUCKET="assets",
)
class TestBackfillEdgeRequests(BackfillTestCase):
    """The edge counts reconciliation stored before the dropped events were recovered."""

    H10 = datetime(2026, 10, 19, 10, tzinfo=UTC)
    H11 = H10 + timedelta(hours=1)

    def _reconcile(self) -> None:
        """Run the real reconciliation over the day; R2 reports 9 reads of both files in every hour."""
        client = MagicMock(spec=R2ReadsClient)
        client.fetch_reads.return_value = ({self.flat_uri[1:]: 9, self.quality_uri[1:]: 9}, False)
        with patch.object(r2_reconciliation, r2_reconciliation._build_client.__name__, return_value=client):
            assert reconcile_r2_reads(self.H10 + timedelta(hours=10)).error == ""

    def _edge(self, hour: datetime, uri: str) -> int:
        return R2ObjectReadsHourly.objects.get(hour=hour, object_key=uri[1:]).edge_requests

    def _import_plays(self) -> None:
        """Two counted plays of the old name; of the new name, three served, one failed and one by a bot."""
        self._import(
            _key(DAY),
            self._play("p1", _at(DAY, "10:00"), self.flat_uri),
            self._play("p2", _at(DAY, "11:00"), self.flat_uri),
            self._play("q1", _at(DAY, "10:10"), self.quality_uri),
            self._play("q2", _at(DAY, "10:20"), self.quality_uri, EdgeResponseStatus=206),
            self._play("q3", _at(DAY, "11:10"), self.quality_uri),
            self._play("q4", _at(DAY, "10:30"), self.quality_uri, EdgeResponseStatus=404),
            self._play("q5", _at(DAY, "10:40"), self.quality_uri, ClientRequestUserAgent=BOT),
        )

    def test_backfill_day_where_edge_counts_are_stale_should_store_what_reconciliation_would(self):
        # Arrange
        self._import_plays()
        self._reconcile()
        assert self._edge(self.H10, self.quality_uri) == 0

        # Act
        self._apply()

        # Assert (reconciliation counts bots, not errors)
        assert self._edge(self.H10, self.quality_uri) == 3
        assert self._edge(self.H11, self.quality_uri) == 1
        assert self._edge(self.H10, self.flat_uri) == 1
        refreshed = self._rows(R2ObjectReadsHourly)
        self._reconcile()
        assert self._rows(R2ObjectReadsHourly) == refreshed

    def test_backfill_day_where_rows_are_of_other_objects_or_hours_should_leave_them(self):
        # Arrange (a wrong count in each: any recount would change it)
        self._import_plays()
        self._reconcile()
        stale = R2ObjectReadsHourly.objects.filter(hour__in=[self.H10, self.H11], object_key=self.quality_uri[1:])
        others = R2ObjectReadsHourly.objects.exclude(pk__in=list(stale.values_list("pk", flat=True)))
        others.update(edge_requests=77)
        before = list(others.order_by("pk").values())

        # Act
        self._apply()

        # Assert
        assert len(before) > 40
        assert list(others.order_by("pk").values()) == before
        assert list(stale.order_by("hour").values_list("edge_requests", flat=True)) == [3, 1]

    def test_backfill_day_where_the_object_has_no_row_should_create_none(self):
        # Arrange
        self._import_plays()

        # Act
        result = self._apply()

        # Assert
        assert result.inserted == 5
        assert not R2ObjectReadsHourly.objects.exists()

    def test_backfill_day_where_dry_run_should_leave_edge_counts(self):
        # Arrange
        self._import_plays()
        self._reconcile()
        before = self._everything()

        # Act
        backfill_day(DAY, apply=False, workers=2)

        # Assert
        assert self._everything() == before

    def test_backfill_day_where_only_api_calls_are_added_should_not_count_file_requests(self):
        # Arrange
        self._import(_key(DAY), self._call("c1", _at(DAY, "10:00")))

        # Act
        with patch.object(
            TrafficRepository, TrafficRepository.edge_requests_by_hour_and_object.__name__
        ) as count_requests:
            self._apply()

        # Assert
        count_requests.assert_not_called()

    def test_backfill_day_where_the_object_key_is_at_the_length_limit_should_match_reconciliation(self):
        # Arrange (511 characters fit in an event's path with its slash, 512 do not)
        folder = f"/media/uploads/assets/{self.asset.id}/versions/7/"
        keys = [f"{folder}{'x' * (length - len(folder) + 1)}"[1:] for length in (511, 512, 600)]
        events = [
            build_events([_parsed(f"/{key}", RayID=f"long{index}", EdgeStartTimestamp=_at(DAY, "10:00"))])[0]
            for index, key in enumerate(keys)
        ]
        client = MagicMock(spec=R2ReadsClient)
        client.fetch_reads.return_value = (dict.fromkeys(keys[:2], 9), False)
        with patch.object(r2_reconciliation, r2_reconciliation._build_client.__name__, return_value=client):
            reconcile_r2_reads(self.H10 + timedelta(hours=10))
            TrafficEvent.objects.bulk_create(events)

            # Act
            self.repo.refresh_edge_requests(events)

            # Assert
            refreshed = self._rows(R2ObjectReadsHourly)
            reconcile_r2_reads(self.H10 + timedelta(hours=10))
        assert self._rows(R2ObjectReadsHourly) == refreshed


def _locks_held(database: BaseDatabaseWrapper) -> set[int]:
    """Ids of the job locks any connection holds in this database, as `database` sees them."""
    with database.cursor() as cursor:
        cursor.execute(
            "SELECT (classid::bigint << 32) | objid::bigint FROM pg_locks WHERE locktype = 'advisory' AND granted "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        )
        return {lock_id for (lock_id,) in cursor.fetchall()} & set(_LOCK_IDS.values())


def _session_lock(database: BaseDatabaseWrapper, job: str, *, release: bool = False) -> None:
    """Take or release a job's lock as the job itself does: for the session, not the transaction."""
    function = "pg_advisory_unlock" if release else "pg_try_advisory_lock"
    with database.cursor() as cursor:
        cursor.execute(f"SELECT {function}(%s)", [_LOCK_IDS[job]])  # noqa: S608 - one of two constants
        assert cursor.fetchone() == (True,)


class TestBackfillLocks(BackfillTestCase):
    """The real locks, with a second database connection as the other job."""

    WRITERS = (LOGPUSH_JOB, DJANGO_FOLDIN_JOB, MAINTENANCE_JOB, R2_RECONCILIATION_JOB)

    def setUp(self):
        super().setUp()
        self.lock_patch.stop()
        self._import_two_days()
        self.other = connection.copy()
        self.addCleanup(self.other.close)
        self.depth = len(connection.savepoint_ids)
        self.waits: list[tuple[int, set[int]]] = []  # open savepoints and held locks, at every wait
        self.release_at: tuple[float, str] | None = None
        self.roll_up_at: float | None = None

    def _add_pending_file(self) -> None:
        """A file the import stored without updating its rollups yet."""
        hour = datetime(2026, 12, 1, tzinfo=UTC)
        LogFileImport.objects.create(key=_key(hour.date()), rows=1, rolled_up=False, first_hour=hour, last_hour=hour)

    def _sleep(self, seconds: float) -> None:
        super()._sleep(seconds)
        self.waits.append((len(connection.savepoint_ids) - self.depth, _locks_held(self.other)))
        if self.release_at and self.clock >= self.release_at[0]:
            _session_lock(self.other, self.release_at[1], release=True)
            self.release_at = None
        if self.roll_up_at and self.clock >= self.roll_up_at:
            LogFileImport.objects.update(rolled_up=True)

    def _assert_gave_up(self, job: str) -> None:
        """It waited 30 minutes, with no transaction open and only the other job's lock held."""
        assert 1790 <= self.clock <= 1810
        assert len(self.waits) > 100
        assert all(wait == (0, {_LOCK_IDS[job]}) for wait in self.waits)
        assert _locks_held(self.other) == {_LOCK_IDS[job]}

    def test_backfill_day_where_another_connection_keeps_a_jobs_lock_should_give_up_after_30_minutes(self):
        for job in self.WRITERS:
            with self.subTest(job=job):
                # Arrange
                self.clock, self.waits = 0.0, []
                before = self._everything()
                _session_lock(self.other, job)

                # Act
                with pytest.raises(BackfillError, match="usage jobs were busy for 30 minutes"):
                    self._apply()

                # Assert
                self._assert_gave_up(job)
                assert self._everything() == before
                _session_lock(self.other, job, release=True)

    def test_backfill_day_where_our_own_connection_holds_a_jobs_lock_should_give_up(self):
        # Arrange (behind a pooler the job's session and our transaction can share a server connection)
        before = self._everything()
        _session_lock(connection, MAINTENANCE_JOB)
        self.addCleanup(_session_lock, connection, MAINTENANCE_JOB, release=True)

        # Act
        with pytest.raises(BackfillError, match="usage jobs were busy"):
            self._apply()

        # Assert
        self._assert_gave_up(MAINTENANCE_JOB)
        assert self._everything() == before

    def test_backfill_day_where_a_lock_is_taken_after_the_check_should_keep_none(self):
        # Arrange (the check sees no lock, then taking the last one fails)
        _session_lock(self.other, self.WRITERS[-1])

        # Act
        with (
            patch.object(TrafficRepository, TrafficRepository._any_lock_held.__name__, return_value=False),
            pytest.raises(BackfillError, match="usage jobs were busy"),
        ):
            self._apply()

        # Assert
        self._assert_gave_up(self.WRITERS[-1])

    def test_backfill_day_where_the_lock_is_freed_should_hold_every_lock_while_writing(self):
        # Arrange
        _session_lock(self.other, LOGPUSH_JOB)
        self.release_at = (60, LOGPUSH_JOB)
        held_while_writing = []
        real = TrafficRepository.apply_added_events

        def spy(repo, added, window):
            held_while_writing.append(_locks_held(self.other))
            real(repo, added, window)

        # Act
        with patch.object(TrafficRepository, real.__name__, autospec=True, side_effect=spy):
            result = self._apply()

        # Assert
        assert self.clock == 60
        assert result.inserted == 3
        assert held_while_writing == [{_LOCK_IDS[job] for job in self.WRITERS}]

    def test_backfill_day_where_rollups_stay_pending_should_give_up_after_30_minutes_and_say_so(self):
        # Arrange
        self._add_pending_file()
        before = self._everything()

        # Act
        with pytest.raises(BackfillError, match="1 imported file.* not in the rollups after 30 minutes"):
            self._apply()

        # Assert (no lock is kept while waiting, or the import could never finish them)
        assert 1790 <= self.clock <= 1810
        assert len(self.waits) > 100
        assert all(wait == (0, set()) for wait in self.waits)
        assert self._everything() == before

    def test_backfill_day_where_pending_rollups_are_finished_should_go_on(self):
        # Arrange
        self._add_pending_file()
        self.roll_up_at = 60

        # Act
        result = self._apply()

        # Assert
        assert self.clock == 60
        assert result.inserted == 3

    def test_backfill_day_where_a_lock_then_rollups_are_waited_for_should_share_one_limit(self):
        # Arrange
        self._add_pending_file()
        _session_lock(self.other, LOGPUSH_JOB)
        self.release_at = (1200, LOGPUSH_JOB)

        # Act (the error names what it waited for last)
        with pytest.raises(BackfillError, match="not in the rollups"):
            self._apply()

        # Assert
        assert 1790 <= self.clock <= 1810

    def test_rebuild_uniques_where_rollups_are_pending_should_not_wait(self):
        # Arrange
        self._add_pending_file()

        # Act
        rebuilt = rebuild_uniques([date(2026, 10, 1)])

        # Assert
        assert rebuilt == [date(2026, 10, 1)]
        assert self.waits == []

    def test_backfill_day_where_files_are_read_should_hold_no_lock(self):
        # Arrange
        held = []
        real = missing_usage_backfill._read_dropped_requests

        def spy(keys, workers):
            found = real(keys, workers)
            held.append((len(connection.savepoint_ids) - self.depth, _locks_held(self.other)))
            return found

        # Act
        with patch.object(missing_usage_backfill, real.__name__, side_effect=spy):
            self._apply()

        # Assert
        assert held == [(0, set())]

    def test_rebuild_uniques_where_maintenance_runs_should_wait_then_hold_its_lock_for_every_month(self):
        # Arrange
        _session_lock(self.other, MAINTENANCE_JOB)
        self.release_at = (10, MAINTENANCE_JOB)
        months = [date(2026, 10, 1), date(2026, 11, 1)]
        steps = []
        real = TrafficRepository.rebuild_month_uniques

        def spy(repo, month, **options):
            real(repo, month, **options)
            steps.append((month, len(connection.savepoint_ids) - self.depth, _locks_held(self.other)))

        # Act
        with patch.object(TrafficRepository, real.__name__, autospec=True, side_effect=spy):
            rebuilt = rebuild_uniques(months)

        # Assert
        assert rebuilt == months
        assert self.clock == 10
        assert steps == [(month, 1, {_LOCK_IDS[MAINTENANCE_JOB]}) for month in months]
        assert TrafficMonthlyUniques.objects.filter(month=months[0]).exists()

    def test_rebuild_uniques_where_a_month_fails_should_undo_the_months_before_it(self):
        # Arrange
        real = TrafficRepository.rebuild_month_uniques

        def fail_on_november(repo, month, **options):
            real(repo, month, **options)
            if month == date(2026, 11, 1):
                raise RuntimeError

        # Act
        with (
            patch.object(TrafficRepository, real.__name__, autospec=True, side_effect=fail_on_november),
            pytest.raises(RuntimeError),
        ):
            rebuild_uniques([date(2026, 10, 1), date(2026, 11, 1)])

        # Assert
        assert not TrafficMonthlyUniques.objects.exists()
        assert _locks_held(self.other) == set()


class TestBackfillLocksCommitted(BackfillTestCase):
    """Real commits: the default connection is replaced by one outside the test's transaction.

    That connection sees no test data and must write none.
    """

    def setUp(self):
        super().setUp()
        self.lock_patch.stop()
        self.other = connection.copy()
        self.addCleanup(self.other.close)
        original = connections["default"]
        committing = connection.copy()
        connections["default"] = committing
        self.addCleanup(committing.close)
        self.addCleanup(connections.__setitem__, "default", original)
        self.in_transaction: list[bool] = []

    def _sleep(self, seconds: float) -> None:
        super()._sleep(seconds)
        self.in_transaction.append(connection.in_atomic_block)

    def test_backfill_day_where_it_commits_should_release_its_locks(self):
        # Arrange
        held = []
        real = missing_usage_backfill._add

        def spy(*args):
            held.append(_locks_held(self.other))
            return real(*args)

        # Act (a leaked lock would make the second day wait)
        with patch.object(missing_usage_backfill, real.__name__, side_effect=spy):
            for day in (DAY, NEXT_DAY):
                self._apply(day)

        # Assert
        assert held == [{_LOCK_IDS[job] for job in TestBackfillLocks.WRITERS}] * 2
        assert _locks_held(self.other) == set()
        self.sleep.assert_not_called()

    def test_backfill_day_where_writing_fails_should_release_its_locks_and_not_retry(self):
        for error in (RuntimeError("broken"), BackfillError("does not add up")):
            with self.subTest(error=error):
                # Act
                with (
                    patch.object(
                        missing_usage_backfill, missing_usage_backfill._add.__name__, side_effect=error
                    ) as add,
                    pytest.raises(type(error), match=str(error)),
                ):
                    self._apply()

                # Assert
                add.assert_called_once()
                self.sleep.assert_not_called()
                assert _locks_held(self.other) == set()
                assert not connection.in_atomic_block

    def test_backfill_day_where_it_waits_should_have_no_transaction_open(self):
        # Arrange
        _session_lock(self.other, LOGPUSH_JOB)

        # Act
        with pytest.raises(BackfillError, match="usage jobs were busy"):
            self._apply()

        # Assert
        assert len(self.in_transaction) > 100
        assert not any(self.in_transaction)

    def test_backfill_day_where_called_inside_a_transaction_should_refuse(self):
        # Act / Assert (its locks would outlive it, and it would wait inside that transaction)
        with transaction.atomic(), pytest.raises(RuntimeError, match="durable"):
            self._apply()

    def test_try_transaction_locks_where_no_transaction_is_open_should_raise(self):
        # Act / Assert
        with pytest.raises(transaction.TransactionManagementError):
            self.repo.try_transaction_locks([LOGPUSH_JOB])
        assert _locks_held(self.other) == set()


class TestBackfillCommand(BackfillTestCase):
    def test_command_where_dry_run_should_report_and_write_nothing(self):
        # Arrange
        self._import_two_days()
        before = self._everything()

        # Act
        output = self._command(until=NEXT_DAY)

        # Assert
        assert "2026-10-19: 1 file(s), 0 unreadable" in output
        assert "3 found, 0 already stored, 3 would be inserted (api_call 2, audio_surah 1)" in output
        assert "2026-10-20: 1 file(s)" in output
        assert self._everything() == before

    def test_command_where_applied_should_report_counts_without_personal_data(self):
        # Arrange
        self._import(
            _key(DAY),
            self._play("p1", _at(DAY, "10:00"), self.flat_uri),
            self._play("p2", _at(DAY, "10:04"), self.quality_uri + "?c=secret-app"),
            self._play("p3", _at(DAY, "10:08"), self.flat_uri),
            self._call("c1", _at(DAY, "10:00"), RequestHeaders={"x-external-user-id": "user-77"}),
        )

        # Act
        output = self._command("--apply")

        # Assert
        assert "2 found, 0 already stored, 2 inserted (api_call 1, audio_surah 1)" in output
        assert "requests 2 -> 4" in output
        assert "plays 2026-10-19 -1" in output
        for secret in ("203.0.113.7", "user-77", "secret-app", "?"):
            assert secret not in output

    def test_command_where_file_is_unreadable_should_do_the_other_days_and_exit_nonzero(self):
        # Arrange
        self._import_two_days()
        self.unreadable = {_key(DAY)}

        # Act
        with pytest.raises(CommandError) as error:
            self._command("--apply", until=NEXT_DAY)

        # Assert
        assert str(error.value) == "Skipped, because files could not be read: 2026-10-19. Run those dates again."
        assert "2026-10-19: 1 file(s), 1 unreadable; day skipped" in self.out.getvalue()
        assert self._rays() == {"p1", "c1", "c3", "p3", "c4"}

    def test_command_where_a_day_fails_its_checks_should_stop_and_still_rebuild_months(self):
        # Arrange: the second day's stored totals are already inconsistent
        self._import_two_days()
        third = date(2026, 10, 21)
        self._import(_key(third), self._call("c6", _at(third, "10:00")))
        TrafficDaily.objects.filter(day=NEXT_DAY).update(requests=77)

        # Act
        with pytest.raises(CommandError, match="Stopped at 2026-10-20") as error:
            self._command("--apply", until=third)

        # Assert
        assert "To go on, start again from the last finished day: --since 2026-10-19." in str(error.value)
        assert self._rays() == {"p1", "p2", "c1", "c2", "t1", "c3"}
        listeners = TrafficMonthlyUniques.objects.get(measure=UniqueMeasure.LISTENERS, scope=UniqueScope.ALL)
        assert (listeners.month, listeners.count) == (date(2026, 10, 1), 1)

    def test_command_where_the_database_fails_should_not_print_row_values(self):
        # Arrange
        self._import_two_days()
        failure = RuntimeError("Failing row contains (secret)")

        # Act
        with (
            patch.object(TrafficRepository, TrafficRepository.apply_added_events.__name__, side_effect=failure),
            pytest.raises(CommandError, match="RuntimeError") as error,
        ):
            self._command("--apply")

        # Assert
        assert "secret" not in str(error.value) + self.out.getvalue()
        assert "No day was finished: start again with the same dates." in str(error.value)
        assert "c2" not in self._rays()

    def test_command_where_nothing_new_is_inserted_should_still_rebuild_only_the_two_measures(self):
        # Arrange: a run killed after its last day left the uniques stale
        self._import_two_days()
        self._apply()
        stale = [
            TrafficMonthlyUniques(month=month, scope=UniqueScope.ALL, scope_id=0, measure=measure, count=500)
            for month in (date(2026, 9, 1), date(2026, 10, 1))
            for measure in UniqueMeasure.values
        ]
        TrafficMonthlyUniques.objects.bulk_create(stale)

        # Act
        output = self._command("--apply")

        # Assert (no call carries an end-user id, so October has no such row)
        assert "0 inserted" in output
        rows = TrafficMonthlyUniques.objects.filter(scope=UniqueScope.ALL)
        assert dict(rows.filter(month=date(2026, 10, 1)).values_list("measure", "count")) == {
            UniqueMeasure.LISTENERS: 1,
            UniqueMeasure.DOWNLOADERS: 500,
            UniqueMeasure.INSTALLS: 500,
        }
        assert set(rows.filter(month=date(2026, 9, 1)).values_list("count", flat=True)) == {500}

    def test_command_where_requests_fall_in_the_next_month_should_rebuild_that_month_too(self):
        # Arrange
        last = date(2026, 10, 31)
        self._import(_key(last), self._play("p1", "2026-11-01T00:01:00Z", self.quality_uri))

        # Act
        self._command("--apply", since=last, until=last)

        # Assert
        months = TrafficMonthlyUniques.objects.filter(measure=UniqueMeasure.LISTENERS).values_list("month", flat=True)
        assert set(months) == {date(2026, 11, 1)}

    def test_command_where_gallery_downloads_were_recovered_should_name_the_stale_months(self):
        # Arrange
        self._import(_key(DAY), self._play("d1", _at(DAY, "10:00"), self.quality_uri + "?download"))

        # Act
        output = self._command("--apply")

        # Assert
        assert TrafficDaily.objects.get().kind == TrafficKind.GALLERY_DOWNLOAD
        assert "downloaders were not rebuilt for 2026-10" in output

    def test_command_where_the_import_could_not_read_files_should_list_them_and_succeed(self):
        # Arrange
        self._import_two_days()
        for name, day in (("x", DAY), ("y", DAY), ("z", NEXT_DAY)):
            LogFileImport.objects.create(key=_key(day, name), rows=0, error="EOFError: truncated")

        # Act
        output = self._command("--apply", until=NEXT_DAY)

        # Assert
        assert "Files the import itself could not read, left out: 2026-10-19 (2), 2026-10-20 (1)." in output
        assert {"c2", "c4"} <= self._rays()

    def test_command_where_workers_is_below_one_should_refuse(self):
        # Act / Assert
        for workers in ("0", "-1"):
            with pytest.raises(CommandError, match="--workers must be at least 1"):
                self._command("--workers", workers)

    def test_command_where_range_is_not_allowed_should_read_nothing(self):
        # Act / Assert
        with pytest.raises(CommandError, match="after"):
            self._command("--apply", since=NEXT_DAY, until=DAY)
        missing_usage_backfill._build_client.assert_not_called()


class TestBackfillUniquesByMonth(BackfillTestCase):
    """Uniques are finished month by month, so a stopped run only needs its last finished day again."""

    OCT_30, OCT_31, NOV_1, NOV_2 = (date(2026, 10, 30), date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2))
    OCTOBER, NOVEMBER = date(2026, 10, 1), date(2026, 11, 1)

    def setUp(self):
        super().setUp()
        for number, day in enumerate((self.OCT_30, self.OCT_31, self.NOV_1, self.NOV_2)):
            self._import(
                _key(day),
                self._play(f"kept{number}", _at(day, "09:00"), self.flat_uri),
                self._play(f"new{number}", _at(day, "10:00"), self.quality_uri, ClientIP=f"203.0.113.{number}"),
            )

    def _run(self, since: date) -> str:
        return self._command("--apply", since=since, until=self.NOV_2)

    def _clean_run(self) -> list[dict]:
        with self._undone():
            self._run(self.OCT_30)
            return self._everything()

    def _listeners(self) -> dict[date, int]:
        rows = TrafficMonthlyUniques.objects.filter(measure=UniqueMeasure.LISTENERS, scope=UniqueScope.ALL)
        return dict(rows.values_list("month", "count"))

    def _kill(self, name: str, when):
        """Interrupt the run at the first call of this command function for which `when` holds."""
        real = getattr(backfill_missing_usage, name)

        def run_or_die(first, **kwargs):
            if when(first):
                raise KeyboardInterrupt
            return real(first, **kwargs)

        return patch.object(backfill_missing_usage, name, side_effect=run_or_die)

    def test_command_where_a_month_ends_should_rebuild_it_after_the_first_day_of_the_next(self):
        # Arrange (November's first folder also holds a request of October's last minute)
        late = self._play("late", _at(self.OCT_31, "23:59"), self.quality_uri, ClientIP="203.0.113.99")
        self._import(_key(self.NOV_1, "b"), late)
        steps = []
        real_day, real_uniques = backfill_day, rebuild_uniques

        def day_spy(day, **kwargs):
            steps.append(day)
            return real_day(day, **kwargs)

        def uniques_spy(months):
            steps.append(sorted(months))
            return real_uniques(months)

        # Act
        with (
            patch.object(backfill_missing_usage, real_day.__name__, side_effect=day_spy),
            patch.object(backfill_missing_usage, real_uniques.__name__, side_effect=uniques_spy),
        ):
            self._run(self.OCT_30)

        # Assert
        assert steps == [self.OCT_30, self.OCT_31, self.NOV_1, [self.OCTOBER], self.NOV_2, [self.NOVEMBER]]
        assert self._listeners() == {self.OCTOBER: 4, self.NOVEMBER: 3}

    def test_command_where_killed_after_the_last_day_of_a_month_should_finish_from_that_day(self):
        # Arrange
        clean = self._clean_run()
        with self._kill(backfill_day.__name__, lambda day: day == self.NOV_1), pytest.raises(KeyboardInterrupt):
            self._run(self.OCT_30)
        assert "new1" in self._rays()
        assert "new2" not in self._rays()
        assert self._listeners() == {}

        # Act
        self._run(self.OCT_31)

        # Assert
        assert self._everything() == clean

    def test_command_where_killed_after_the_first_day_of_a_month_should_finish_from_that_day(self):
        # Arrange
        clean = self._clean_run()
        with self._kill(rebuild_uniques.__name__, lambda months: True), pytest.raises(KeyboardInterrupt):
            self._run(self.OCT_30)
        assert "new2" in self._rays()
        assert self._listeners() == {}

        # Act
        self._run(self.NOV_1)

        # Assert
        assert self._everything() == clean

    def test_command_where_the_first_day_of_a_month_is_skipped_should_still_finish_the_month_before(self):
        # Arrange: killed on the next day, whose own month and day before are both November
        self.unreadable = {_key(self.NOV_1)}
        with self._kill(backfill_day.__name__, lambda day: day == self.NOV_2), pytest.raises(KeyboardInterrupt):
            # Act
            self._run(self.OCT_30)

        # Assert
        assert self._listeners() == {self.OCTOBER: 3}

    def test_command_where_uniques_fail_should_stop_there_and_not_try_them_again(self):
        # Arrange
        failure = BackfillError("The usage jobs were busy")

        # Act
        with (
            patch.object(backfill_missing_usage, rebuild_uniques.__name__, side_effect=failure) as rebuild,
            pytest.raises(CommandError) as error,
        ):
            self._run(self.OCT_30)

        # Assert
        rebuild.assert_called_once()
        assert "new3" not in self._rays()
        assert str(error.value).splitlines() == [
            "Stopped: the monthly uniques were not rebuilt. The usage jobs were busy",
            "To go on, start again from the last finished day: --since 2026-11-01.",
        ]

    @override_settings(USAGE_EVENT_RETENTION_MONTHS=1)
    def test_command_where_the_month_before_the_range_was_purged_should_leave_its_uniques(self):
        # Arrange
        TrafficEvent.objects.filter(occurred_at__lt=datetime(2026, 11, 1, tzinfo=UTC)).delete()
        TrafficMonthlyUniques.objects.create(
            month=self.OCTOBER, scope=UniqueScope.ALL, scope_id=0, measure=UniqueMeasure.LISTENERS, count=500
        )

        # Act
        with freeze_time("2026-12-28"):
            output = self._run(self.NOV_1)

        # Assert
        assert self._listeners() == {self.OCTOBER: 500, self.NOVEMBER: 3}
        assert "2026-10" not in output
