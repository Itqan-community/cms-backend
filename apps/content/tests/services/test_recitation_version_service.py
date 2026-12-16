from unittest import mock

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetVersion,
    AssetVersionChange,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSnapshot,
    RecitationTimingSource,
    RecitationWordTiming,
    Reciter,
    StatusChoice,
    StorageDeletion,
)
from apps.content.services.recitation_version import RecitationVersionService
from apps.core.ninja_utils.errors import ItqanError
from apps.core.tests.base import BaseTestCase
from apps.core.uploads import recitation_draft_audio_key
from apps.publishers.models import Publisher
from apps.users.models import User


class RecitationVersionTestMixin:
    def make_recitation(self) -> None:
        qiraah = baker.make(Qiraah, name="Versions Qiraah")
        self.asset = baker.make(
            Asset,
            publisher=baker.make(Publisher, name="Versions Publisher"),
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Versions Reciter", slug="versions-reciter"),
            qiraah=qiraah,
            name="Versions Recitation",
            slug="versions-recitation",
            is_open_access=True,
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.user = User.objects.create_user(email="versions@example.com", name="Versioner", is_staff=True)

    def make_track(
        self,
        surah_number: int,
        audio: bytes = b"audio",
        quality: RecitationQuality | None = None,
        published: bool = False,
    ):
        """A draft track (or a published one) with its own uploaded file and timings."""
        quality = quality or self.quality
        key = default_storage.save(
            recitation_draft_audio_key(self.asset.id, quality.id, surah_number), ContentFile(audio)
        )
        track = RecitationSurahTrack.objects.create(
            is_published=published,
            asset=self.asset,
            quality=quality,
            surah_number=surah_number,
            audio_file=key,
            size_bytes=len(audio),
            duration_ms=10_000,
            original_filename=f"{surah_number:03}.mp3",
            upload_finished_at=timezone.now(),
        )
        for ayah in (1, 2):
            RecitationAyahTiming.objects.create(
                track=track, ayah_key=f"{surah_number}:{ayah}", start_ms=(ayah - 1) * 1000, end_ms=ayah * 1000
            )
        RecitationWordTiming.objects.create(
            track=track, ayah_key=f"{surah_number}:1", order=1, position=1, text="w", start_ms=0, end_ms=500
        )
        RecitationSentenceTiming.objects.create(
            track=track, index=1, start_ayah=1, end_ayah=1, text="s", start_ms=0, end_ms=1000
        )
        RecitationTimingSource.objects.create(track=track, format_version=2, made_by="munajjam", method="tool")
        return track

    def replace_audio(self, track: RecitationSurahTrack, audio: bytes) -> str:
        """What a delete + re-upload does to a draft surah: a new file under a new key."""
        key = default_storage.save(
            recitation_draft_audio_key(self.asset.id, track.quality_id, track.surah_number), ContentFile(audio)
        )
        RecitationSurahTrack.objects.filter(pk=track.pk).update(audio_file=key, size_bytes=len(audio))
        return key

    def create_approved(self, quality: RecitationQuality | None = None, **kwargs) -> AssetVersion:
        service = RecitationVersionService()
        version = service.create(quality or self.quality, user=self.user, **kwargs)
        service.approve(version, user=self.user)
        return version

    def create_and_publish(self, quality: RecitationQuality | None = None, **kwargs) -> AssetVersion:
        version = self.create_approved(quality, **kwargs)
        with self.captureOnCommitCallbacks(execute=False):
            return RecitationVersionService().publish(version, user=self.user)


class RecitationVersionCreateTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.service = RecitationVersionService()

    def test_create_where_quality_has_no_versions_should_freeze_every_draft_surah_into_1_0_for_review(self):
        # Arrange
        self.make_track(1)
        self.make_track(2)

        # Act
        version = self.service.create(self.quality, user=self.user, summary_en="First", summary_ar="الأول")

        # Assert
        self.assertEqual(version.name, "1.0")
        self.assertEqual(version.recitation_quality_id, self.quality.id)
        self.assertEqual(version.summary_en, "First")
        self.assertEqual(version.created_by, self.user)
        self.assertIsNone(version.first_published_at)
        self.assertEqual(sorted(version.recitation_tracks.values_list("surah_number", flat=True)), [1, 2])
        self.assertEqual(
            sorted(AssetVersionChange.objects.filter(version=version).values_list("surah_id", "change_type")),
            [(1, "added"), (2, "added")],
        )
        self.quality.refresh_from_db()
        self.assertIsNone(self.quality.published_version_id)
        self.assertFalse(RecitationSurahTrack.objects.filter(is_published=True).exists())

    def test_create_where_nothing_changed_since_latest_should_raise_no_changes(self):
        # Arrange
        self.make_track(1)
        self.service.create(self.quality, user=self.user)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.create(self.quality, user=self.user)
        self.assertEqual(ctx.exception.error_name, "no_changes")

    def test_create_where_quality_has_no_draft_tracks_should_raise_no_changes(self):
        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.create(self.quality, user=self.user)
        self.assertEqual(ctx.exception.error_name, "no_changes")

    def test_pending_changes_where_timings_and_audio_and_surahs_changed_should_list_each_surah(self):
        # Arrange
        t1 = self.make_track(1)
        t2 = self.make_track(2)
        self.make_track(3)
        self.service.create(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=2500)
        self.replace_audio(t2, b"new audio")
        RecitationSurahTrack.objects.filter(quality=self.quality, surah_number=3).delete()
        self.make_track(4)

        # Act
        changes = self.service.pending_changes(self.quality)

        # Assert
        summary = [(c.surah_number, c.change, c.audio_changed, c.timings_changed) for c in changes]
        self.assertEqual(
            summary,
            [
                (1, "modified", False, True),
                (2, "modified", True, False),
                (3, "removed", True, True),
                (4, "added", True, True),
            ],
        )

    def test_pending_changes_where_only_review_state_changed_should_be_empty(self):
        # Arrange
        t1 = self.make_track(1)
        self.service.create(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1).update(review_status=RecitationAyahTiming.ReviewStatus.APPROVED)

        # Act
        changes = self.service.pending_changes(self.quality)

        # Assert
        self.assertEqual(changes, [])

    def test_create_where_one_surah_changed_should_reuse_the_others_snapshot_and_record_one_change(self):
        # Arrange
        t1 = self.make_track(1)
        self.make_track(2)
        v1 = self.service.create(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:1").update(start_ms=10)

        # Act
        v2 = self.service.create(self.quality, user=self.user)

        # Assert
        self.assertEqual(v2.name, "1.1")
        self.assertEqual(RecitationTimingSnapshot.objects.count(), 3)
        e1, e2 = v1.recitation_tracks.get(surah_number=2), v2.recitation_tracks.get(surah_number=2)
        self.assertEqual(e1.timings_id, e2.timings_id)
        self.assertEqual(list(AssetVersionChange.objects.filter(version=v2).values_list("surah_id", flat=True)), [1])

    def test_create_where_bump_is_major_should_issue_next_major(self):
        # Arrange
        t1 = self.make_track(1)
        self.service.create(self.quality, user=self.user)
        self.replace_audio(t1, b"other")

        # Act
        version = self.service.create(self.quality, user=self.user, bump="major")

        # Assert
        self.assertEqual(version.name, "2.0")

    def test_create_where_two_qualities_should_keep_separate_number_sequences(self):
        # Arrange
        echo = RecitationQuality.objects.create(asset=self.asset, name="Echo", name_en="Echo")
        self.make_track(1)
        self.make_track(1, quality=echo)
        self.service.create(self.quality, user=self.user)

        # Act
        version = self.service.create(echo, user=self.user)

        # Assert
        self.assertEqual(version.name, "1.0")


class RecitationVersionReviewTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.service = RecitationVersionService()
        self.make_track(1)
        self.make_track(2)
        self.version = self.service.create(self.quality, user=self.user)

    def test_approve_where_change_ids_given_should_approve_only_those(self):
        # Arrange
        first = AssetVersionChange.objects.get(version=self.version, surah_id=1)

        # Act
        approved = self.service.approve(self.version, user=self.user, change_ids=[first.id])

        # Assert
        self.assertEqual(approved, 1)
        changes = {c.surah_number: c for c in self.service.changes(self.version)}
        self.assertEqual(changes[1].review_state, "approved")
        self.assertEqual(changes[1].reviewed_by, self.user.name)
        self.assertIsNone(changes[2].review_state)
        self.assertEqual(self.service.review_counts([self.version.id]), {self.version.id: (2, 1)})

    def test_review_where_commented_without_text_should_raise_comment_required(self):
        # Arrange
        change = AssetVersionChange.objects.get(version=self.version, surah_id=1)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.review(self.version, change.id, state="commented", comment="  ", user=self.user)
        self.assertEqual(ctx.exception.error_name, "comment_required")

    def test_review_where_commented_after_approval_should_unapprove(self):
        # Arrange
        self.service.approve(self.version, user=self.user)
        change = AssetVersionChange.objects.get(version=self.version, surah_id=2)

        # Act
        result = self.service.review(self.version, change.id, state="commented", comment="Cut early", user=self.user)

        # Assert
        self.assertEqual((result.review_state, result.comment), ("commented", "Cut early"))
        self.assertEqual(self.service.review_counts([self.version.id]), {self.version.id: (2, 1)})


class RecitationVersionPublishTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.service = RecitationVersionService()

    def publish(self, version, **kwargs):
        with (
            mock.patch("apps.content.tasks.slice_recitation_track_task.delay") as slice_delay,
            mock.patch("apps.content.tasks.notify_asset_version_created.delay") as notify_delay,
            mock.patch("apps.content.tasks.delete_recitation_track_files_task.delay") as cleanup_delay,
            mock.patch("apps.content.tasks.sync_recitations_json_task.delay") as sync_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = self.service.publish(version, user=self.user, **kwargs)
        return result, {"slice": slice_delay, "notify": notify_delay, "cleanup": cleanup_delay, "sync": sync_delay}

    def published_rows(self):
        return {t.surah_number: t for t in RecitationSurahTrack.objects.filter(quality=self.quality, is_published=True)}

    def test_publish_where_changes_not_approved_should_raise_version_not_approved(self):
        # Arrange
        self.make_track(1)
        version = self.service.create(self.quality, user=self.user)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.publish(version, user=self.user)
        self.assertEqual(ctx.exception.error_name, "version_not_approved")
        self.assertEqual(self.published_rows(), {})

    def test_publish_where_first_version_approved_should_build_published_rows_from_the_draft(self):
        # Arrange
        draft = self.make_track(1)
        version = self.create_approved()

        # Act
        result, tasks = self.publish(version)

        # Assert
        self.quality.refresh_from_db()
        self.assertEqual(self.quality.published_version_id, version.id)
        self.assertIsNotNone(result.first_published_at)
        row = self.published_rows()[1]
        self.assertNotEqual(row.id, draft.id)
        self.assertEqual(row.audio_file.name, draft.audio_file.name)
        self.assertEqual(
            list(row.ayah_timings.order_by("ayah_key").values_list("ayah_key", "start_ms", "end_ms")),
            [("1:1", 0, 1000), ("1:2", 1000, 2000)],
        )
        self.assertEqual(row.word_timings.count(), 1)
        self.assertEqual(row.sentence_timings.count(), 1)
        self.assertEqual(row.timing_source.made_by, "munajjam")
        tasks["slice"].assert_called_once_with(row.id)
        tasks["sync"].assert_called_once_with(asset_id=self.asset.id, quality_id=self.quality.id)
        tasks["notify"].assert_not_called()

    def test_publish_where_draft_edited_after_version_should_serve_the_version_not_the_draft(self):
        # Arrange
        draft = self.make_track(1)
        version = self.create_approved()
        RecitationAyahTiming.objects.filter(track=draft, ayah_key="1:1").update(end_ms=900)

        # Act
        self.publish(version)

        # Assert
        row = self.published_rows()[1]
        self.assertEqual(row.ayah_timings.get(ayah_key="1:1").end_ms, 1000)

    def test_publish_where_next_version_changes_one_surah_should_keep_unchanged_rows_and_rebuild_changed(self):
        # Arrange
        self.make_track(1)
        t2 = self.make_track(2)
        self.make_track(3)
        self.publish(self.create_approved())
        before = self.published_rows()
        self.replace_audio(t2, b"new audio")
        RecitationSurahTrack.objects.filter(quality=self.quality, is_published=False, surah_number=3).delete()
        v2 = self.create_approved()

        # Act
        _, tasks = self.publish(v2)

        # Assert
        after = self.published_rows()
        self.assertEqual(sorted(after), [1, 2])
        self.assertEqual(after[1].id, before[1].id)
        self.assertNotEqual(after[2].id, before[2].id)
        self.assertEqual(after[2].audio_file.name, RecitationSurahTrack.objects.get(pk=t2.pk).audio_file.name)
        tasks["slice"].assert_called_once_with(after[2].id)
        tasks["notify"].assert_called_once_with(v2.id)
        cleaned = tasks["cleanup"].call_args.args[0]
        self.assertIn(before[2].audio_file.name, cleaned)
        self.assertIn(before[3].audio_file.name, cleaned)

    def test_publish_where_older_version_without_reason_should_raise_rollback_reason_required(self):
        # Arrange
        t1 = self.make_track(1)
        v1 = self.create_approved()
        self.publish(v1)
        self.replace_audio(t1, b"v2")
        self.publish(self.create_approved())

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.publish(v1, user=self.user)
        self.assertEqual(ctx.exception.error_name, "rollback_reason_required")

    def test_publish_where_older_version_with_reason_should_serve_it_and_withdraw_the_newer(self):
        # Arrange
        t1 = self.make_track(1)
        v1 = self.create_approved()
        self.publish(v1)
        v1_audio = self.published_rows()[1].audio_file.name
        self.replace_audio(t1, b"v2")
        v2 = self.create_approved()
        self.publish(v2)

        # Act
        self.publish(v1, reason="Bad cut in v2")

        # Assert
        self.quality.refresh_from_db()
        self.assertEqual(self.quality.published_version_id, v1.id)
        self.assertEqual(self.published_rows()[1].audio_file.name, v1_audio)
        v2.refresh_from_db()
        self.assertEqual(v2.withdrawal_reason, "Bad cut in v2")

    def test_approve_where_version_was_published_should_raise_version_already_published(self):
        # Arrange
        self.make_track(1)
        version = self.create_approved()
        self.publish(version)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.approve(version, user=self.user)
        self.assertEqual(ctx.exception.error_name, "version_already_published")


class RecitationVersionUnpublishTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.service = RecitationVersionService()

    def unpublish(self, reason="Wrong reciter"):
        with (
            mock.patch("apps.content.tasks.notify_asset_version_created.delay") as notify_delay,
            mock.patch("apps.content.tasks.delete_recitation_track_files_task.delay"),
            mock.patch("apps.content.tasks.sync_recitations_json_task.delay") as sync_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.unpublish(self.quality, user=self.user, reason=reason)
        return notify_delay, sync_delay

    def test_unpublish_where_published_should_serve_nothing_and_record_the_reason(self):
        # Arrange
        self.make_track(1)
        version = self.create_and_publish()

        # Act
        notify_delay, sync_delay = self.unpublish()

        # Assert
        self.quality.refresh_from_db()
        self.assertIsNone(self.quality.published_version_id)
        self.assertFalse(RecitationSurahTrack.objects.filter(quality=self.quality, is_published=True).exists())
        self.assertTrue(RecitationSurahTrack.objects.filter(quality=self.quality, is_published=False).exists())
        version.refresh_from_db()
        self.assertEqual(version.withdrawal_reason, "Wrong reciter")
        notify_delay.assert_not_called()
        sync_delay.assert_called_once_with(asset_id=self.asset.id, quality_id=self.quality.id)

    def test_unpublish_where_nothing_published_should_raise_not_published(self):
        # Arrange
        self.make_track(1)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.unpublish(self.quality, user=self.user, reason="x")
        self.assertEqual(ctx.exception.error_name, "not_published")

    def test_unpublish_where_reason_blank_should_raise_reason_required(self):
        # Arrange
        self.make_track(1)
        self.create_and_publish()

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.unpublish(self.quality, user=self.user, reason="  ")
        self.assertEqual(ctx.exception.error_name, "reason_required")

    def test_publish_where_quality_was_unpublished_should_serve_the_version_again_without_a_reason(self):
        # Arrange
        self.make_track(1)
        version = self.create_and_publish()
        self.unpublish()

        # Act
        with (
            mock.patch("apps.content.tasks.slice_recitation_track_task.delay"),
            self.captureOnCommitCallbacks(execute=False),
        ):
            self.service.publish(version, user=self.user)

        # Assert
        self.quality.refresh_from_db()
        self.assertEqual(self.quality.published_version_id, version.id)
        self.assertEqual(RecitationSurahTrack.objects.filter(quality=self.quality, is_published=True).count(), 1)
        version.refresh_from_db()
        self.assertEqual(version.withdrawal_reason, "")


class RecitationReplacedSliceRetentionTest(RecitationVersionTestMixin, BaseTestCase):
    """B40-245: slices of replaced published rows are kept 15 days, not deleted on publish."""

    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.service = RecitationVersionService()
        self.draft = self.make_track(1)
        self.create_and_publish()
        published = RecitationSurahTrack.objects.get(quality=self.quality, is_published=True)
        RecitationAyahTiming.objects.filter(track=published).update(audio_file="s/ayah_001_old.mp3")

    def test_publish_where_a_surah_changed_should_defer_its_old_slices(self):
        # Arrange
        self.replace_audio(self.draft, b"new audio")
        version = self.create_approved()

        # Act
        with (
            mock.patch("apps.content.tasks.delete_recitation_track_files_task.delay") as cleanup,
            mock.patch("apps.content.tasks.slice_recitation_track_task.delay"),
            mock.patch("apps.content.tasks.sync_recitations_json_task.delay"),
            mock.patch("apps.content.tasks.notify_asset_version_created.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.publish(version, user=self.user)

        # Assert
        self.assertTrue(StorageDeletion.objects.filter(name="s/ayah_001_old.mp3").exists())
        self.assertNotIn("s/ayah_001_old.mp3", [n for call in cleanup.call_args_list for n in call.args[0]])

    def test_unpublish_should_defer_the_withdrawn_slices(self):
        # Act
        with (
            mock.patch("apps.content.tasks.delete_recitation_track_files_task.delay") as cleanup,
            mock.patch("apps.content.tasks.sync_recitations_json_task.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.unpublish(self.quality, user=self.user, reason="Wrong reciter")

        # Assert
        self.assertTrue(StorageDeletion.objects.filter(name="s/ayah_001_old.mp3").exists())
        self.assertNotIn("s/ayah_001_old.mp3", [n for call in cleanup.call_args_list for n in call.args[0]])


class RecitationVersionDeleteRestoreTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.service = RecitationVersionService()

    def test_delete_where_version_is_not_the_newest_should_raise_version_not_latest(self):
        # Arrange
        t1 = self.make_track(1)
        v1 = self.service.create(self.quality, user=self.user)
        self.replace_audio(t1, b"x")
        self.service.create(self.quality, user=self.user)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.delete(v1)
        self.assertEqual(ctx.exception.error_name, "version_not_latest")

    def test_delete_where_version_was_published_should_raise_version_published(self):
        # Arrange
        self.make_track(1)
        version = self.create_and_publish()

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.delete(version)
        self.assertEqual(ctx.exception.error_name, "version_published")

    def test_delete_where_version_is_newest_and_unpublished_should_remove_it_and_unused_snapshots(self):
        # Arrange
        self.make_track(1)
        version = self.service.create(self.quality, user=self.user)

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self.service.delete(version)

        # Assert
        self.assertFalse(AssetVersion.objects.filter(pk=version.pk).exists())
        self.assertEqual(RecitationTimingSnapshot.objects.count(), 0)
        self.assertEqual(RecitationSurahTrack.objects.filter(quality=self.quality).count(), 1)

    def test_restore_where_draft_changed_should_load_the_version_into_the_draft_without_publishing(self):
        # Arrange
        t1 = self.make_track(1)
        self.make_track(2)
        v1 = self.create_and_publish()
        published_before = set(RecitationSurahTrack.objects.filter(is_published=True).values_list("id", flat=True))
        v1_audio = v1.recitation_tracks.get(surah_number=1).audio_name
        self.replace_audio(t1, b"new")
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:1").update(end_ms=700)
        RecitationSurahTrack.objects.filter(quality=self.quality, is_published=False, surah_number=2).delete()
        self.make_track(3)
        self.service.create(self.quality, user=self.user)

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self.service.restore(v1, user=self.user)

        # Assert
        self.assertEqual(self.service.pending_changes(self.quality)[0].surah_number, 1)  # differs from 1.1
        draft = {
            t.surah_number: t for t in RecitationSurahTrack.objects.filter(quality=self.quality, is_published=False)
        }
        self.assertEqual(sorted(draft), [1, 2])
        self.assertEqual(draft[1].audio_file.name, v1_audio)
        self.assertEqual(draft[1].ayah_timings.get(ayah_key="1:1").end_ms, 1000)
        self.assertEqual(
            set(RecitationSurahTrack.objects.filter(is_published=True).values_list("id", flat=True)), published_before
        )
        self.assertEqual(AssetVersion.objects.filter(recitation_quality=self.quality).count(), 2)

    def test_restore_where_version_was_deleted_meanwhile_should_raise_version_not_found(self):
        # Arrange
        t1 = self.make_track(1)
        self.service.create(self.quality, user=self.user)
        self.replace_audio(t1, b"x")
        stale = self.service.create(self.quality, user=self.user)
        with self.captureOnCommitCallbacks(execute=False):
            self.service.delete(AssetVersion.objects.get(pk=stale.pk))

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.restore(stale, user=self.user)
        self.assertEqual(ctx.exception.error_name, "version_not_found")
        self.assertEqual(AssetVersion.objects.filter(recitation_quality=self.quality).count(), 1)

    def test_restore_where_draft_has_unsaved_changes_should_save_them_as_a_version_first(self):
        # Arrange
        t1 = self.make_track(1)
        v1 = self.service.create(self.quality, user=self.user)
        self.replace_audio(t1, b"unsaved")

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self.service.restore(v1, user=self.user)

        # Assert
        names = list(AssetVersion.objects.filter(recitation_quality=self.quality).values_list("name", flat=True))
        self.assertEqual(sorted(names), ["1.0", "1.1"])
        saved = AssetVersion.objects.get(recitation_quality=self.quality, name="1.1")
        self.assertIn("1.0", saved.summary_en)

    def test_restore_where_review_times_unchanged_should_keep_approvals(self):
        # Arrange
        t1 = self.make_track(1)
        v1 = self.service.create(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:1").update(
            review_status=RecitationAyahTiming.ReviewStatus.APPROVED
        )
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(
            end_ms=1500, review_status=RecitationAyahTiming.ReviewStatus.APPROVED
        )
        self.service.create(self.quality, user=self.user)

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self.service.restore(v1, user=self.user)

        # Assert
        statuses = dict(RecitationAyahTiming.objects.filter(track=t1).values_list("ayah_key", "review_status"))
        self.assertEqual(statuses["1:1"], RecitationAyahTiming.ReviewStatus.APPROVED)
        self.assertEqual(statuses["1:2"], RecitationAyahTiming.ReviewStatus.UNREVIEWED)


class RecitationVersionExportRowTest(RecitationVersionTestMixin, BaseTestCase):
    def test_version_entries_should_never_be_served_as_the_gallery_download(self):
        # Arrange
        from apps.content.services.admin.asset_recitation_json_file_sync_service import (
            sync_asset_recitations_json_file,
        )

        self.make_recitation()
        self.make_track(1)
        self.create_and_publish()
        export, _ = sync_asset_recitations_json_file(self.asset.id, self.quality.id)

        # Act
        served = self.asset.get_published_version()

        # Assert
        self.assertEqual(served.pk, export.pk)

    def test_latest_version_ids_where_recitation_has_numbered_versions_should_return_the_export_row(self):
        # Arrange
        from apps.content.services.admin.asset_recitation_json_file_sync_service import (
            sync_asset_recitations_json_file,
        )
        from apps.usage_tracking.repositories.usage_reports import latest_version_ids

        self.make_recitation()
        self.make_track(1)
        self.create_and_publish()
        export, _ = sync_asset_recitations_json_file(self.asset.id, self.quality.id)

        # Act
        ids = latest_version_ids(self.asset.id, self.asset.category)

        # Assert
        self.assertEqual(ids, {export.pk})


class RecitationTimingFingerprintTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()

    def test_timing_fingerprints_where_text_holds_delimiters_should_not_collide_with_other_rows(self):
        # Arrange: two sentences vs one sentence whose text spells out the second row
        a = self.make_track(1)
        b = self.make_track(2)
        for track in (a, b):
            RecitationSentenceTiming.objects.filter(track=track).delete()
            RecitationAyahTiming.objects.filter(track=track).delete()
            RecitationWordTiming.objects.filter(track=track).delete()
            RecitationTimingSource.objects.filter(track=track).delete()
        RecitationSentenceTiming.objects.create(
            track=a, index=1, start_ayah=1, end_ayah=1, text="p", start_ms=0, end_ms=1
        )
        RecitationSentenceTiming.objects.create(
            track=a, index=2, start_ayah=1, end_ayah=1, text="q", start_ms=2, end_ms=3
        )
        RecitationSentenceTiming.objects.create(
            track=b, index=1, start_ayah=1, end_ayah=1, text="p|0|1||\n2|1|1|q", start_ms=2, end_ms=3
        )

        # Act
        fingerprints = RecitationVersionService().repo.timing_fingerprints([a.id, b.id])

        # Assert
        self.assertNotEqual(fingerprints[a.id], fingerprints[b.id])

    def test_timing_snapshot_data_where_ayah_key_is_not_numeric_should_not_raise(self):
        # Arrange
        track = self.make_track(1)
        RecitationAyahTiming.objects.create(track=track, ayah_key="1:x", start_ms=5000, end_ms=6000)

        # Act
        data = RecitationVersionService().repo.timing_snapshot_data([track.id])

        # Assert
        self.assertEqual([row[0] for row in data[track.id]["ayahs"]], ["1:1", "1:2", "1:x"])
