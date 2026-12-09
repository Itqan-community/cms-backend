import hashlib

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetVersion,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSnapshot,
    RecitationTimingSource,
    RecitationVersionTrack,
    RecitationWordTiming,
    Reciter,
    StatusChoice,
)
from apps.content.services.recitation_version import (
    RecitationVersionService,
    freeze_audio_names,
)
from apps.content.services.recitation_version_storage import frozen_audio_name
from apps.core.ninja_utils.errors import ItqanError
from apps.core.tests.base import BaseTestCase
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

    def make_track(self, surah_number: int, audio: bytes = b"audio", quality: RecitationQuality | None = None):
        quality = quality or self.quality
        key = f"uploads/assets/{self.asset.id}/recitations/{quality.id}/{surah_number:03}.mp3"
        if default_storage.exists(key):
            default_storage.delete(key)
        default_storage.save(key, ContentFile(audio))
        track = RecitationSurahTrack.objects.create(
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

    def replace_audio(self, track: RecitationSurahTrack, audio: bytes) -> None:
        """What a delete + re-upload does to the live file: same key, new bytes and upload time."""
        default_storage.delete(track.audio_file.name)
        default_storage.save(track.audio_file.name, ContentFile(audio))
        RecitationSurahTrack.objects.filter(pk=track.pk).update(
            size_bytes=len(audio), upload_finished_at=timezone.now()
        )


class RecitationVersionServiceTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.service = RecitationVersionService()

    def test_publish_where_quality_has_no_versions_should_create_1_0_with_every_surah(self):
        # Arrange
        self.make_track(1)
        self.make_track(2)

        # Act
        version = self.service.publish(self.quality, user=self.user, summary_en="First", summary_ar="الأول")

        # Assert
        self.assertEqual(version.name, "1.0")
        self.assertEqual(version.recitation_quality_id, self.quality.id)
        self.assertEqual(version.asset_id, self.asset.id)
        self.assertEqual(version.summary_en, "First")
        self.assertEqual(version.created_by, self.user)
        self.assertIsNotNone(version.first_published_at)
        entries = list(version.recitation_tracks.order_by("surah_number"))
        self.assertEqual([e.surah_number for e in entries], [1, 2])
        self.assertEqual(entries[0].timings.ayah_count, 2)
        self.assertEqual(entries[0].timings.word_count, 1)
        self.assertEqual(entries[0].timings.data["source"]["made_by"], "munajjam")

    def test_publish_where_nothing_changed_since_latest_should_raise_no_changes(self):
        # Arrange
        self.make_track(1)
        self.service.publish(self.quality, user=self.user)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.publish(self.quality, user=self.user)
        self.assertEqual(ctx.exception.error_name, "no_changes")

    def test_publish_where_quality_has_no_tracks_and_no_versions_should_raise_no_changes(self):
        # Arrange / Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.publish(self.quality, user=self.user)
        self.assertEqual(ctx.exception.error_name, "no_changes")

    def test_pending_changes_where_timings_and_audio_and_surahs_changed_should_list_each_surah(self):
        # Arrange
        t1 = self.make_track(1)
        t2 = self.make_track(2)
        t3 = self.make_track(3)
        self.service.publish(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)
        self.replace_audio(t2, b"new audio")
        t3.delete()
        self.make_track(4)

        # Act
        changes = {c.surah_number: c for c in self.service.pending_changes(self.quality)}

        # Assert
        self.assertEqual(set(changes), {1, 2, 3, 4})
        self.assertEqual(
            (changes[1].change, changes[1].audio_changed, changes[1].timings_changed), ("modified", False, True)
        )
        self.assertEqual(
            (changes[2].change, changes[2].audio_changed, changes[2].timings_changed), ("modified", True, False)
        )
        self.assertEqual(changes[3].change, "removed")
        self.assertEqual(changes[4].change, "added")

    def test_pending_changes_where_only_review_state_changed_should_be_empty(self):
        # Arrange
        t1 = self.make_track(1)
        self.service.publish(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1).update(review_status=RecitationAyahTiming.ReviewStatus.APPROVED)

        # Act
        changes = self.service.pending_changes(self.quality)

        # Assert
        self.assertEqual(changes, [])

    def test_publish_where_one_surah_changed_should_reuse_the_other_surahs_timing_snapshot_and_bump_minor(self):
        # Arrange
        t1 = self.make_track(1)
        self.make_track(2)
        v1 = self.service.publish(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)

        # Act
        v2 = self.service.publish(self.quality, user=self.user, summary_en="Fix 1:2")

        # Assert
        self.assertEqual(v2.name, "1.1")
        old = {e.surah_number: e for e in v1.recitation_tracks.all()}
        new = {e.surah_number: e for e in v2.recitation_tracks.all()}
        self.assertEqual(old[2].timings_id, new[2].timings_id)
        self.assertNotEqual(old[1].timings_id, new[1].timings_id)
        self.assertEqual(RecitationTimingSnapshot.objects.count(), 3)
        self.assertEqual([c.surah_number for c in self.service.changes(v2)], [1])

    def test_publish_where_bump_is_major_should_issue_next_major(self):
        # Arrange
        t1 = self.make_track(1)
        self.service.publish(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)

        # Act
        version = self.service.publish(self.quality, user=self.user, bump="major")

        # Assert
        self.assertEqual(version.name, "2.0")

    def test_publish_where_two_qualities_should_keep_separate_number_sequences(self):
        # Arrange
        echo = RecitationQuality.objects.create(asset=self.asset, name="Echo", name_en="Echo")
        self.make_track(1)
        self.make_track(1, quality=echo)
        self.service.publish(self.quality, user=self.user)

        # Act
        echo_version = self.service.publish(echo, user=self.user)

        # Assert
        self.assertEqual(echo_version.name, "1.0")

    def test_freeze_audio_names_where_two_surahs_share_bytes_should_store_one_copy_by_sha256(self):
        # Arrange
        self.make_track(1, audio=b"same bytes")
        self.make_track(2, audio=b"same bytes")
        version = self.service.publish(self.quality, user=self.user)

        # Act
        frozen = freeze_audio_names(self.service.repo.unfrozen_audio_names(version.id))

        # Assert
        sha = hashlib.sha256(b"same bytes").hexdigest()
        entries = list(version.recitation_tracks.all())
        self.assertEqual(frozen, 2)
        self.assertTrue(all(e.audio_frozen for e in entries))
        self.assertEqual({e.audio_name for e in entries}, {frozen_audio_name(self.asset.id, sha)})
        self.assertEqual({e.audio_sha256 for e in entries}, {sha})
        with default_storage.open(frozen_audio_name(self.asset.id, sha), "rb") as fh:
            self.assertEqual(fh.read(), b"same bytes")

    def test_freeze_audio_names_where_live_file_was_replaced_after_publish_should_leave_entry_unfrozen(self):
        # Arrange
        t1 = self.make_track(1, audio=b"old")
        version = self.service.publish(self.quality, user=self.user)
        self.replace_audio(t1, b"new")

        # Act
        freeze_audio_names(self.service.repo.unfrozen_audio_names(version.id))

        # Assert
        entry = version.recitation_tracks.get()
        self.assertFalse(entry.audio_frozen)

    def test_publish_where_audio_unchanged_should_reuse_previous_frozen_audio(self):
        # Arrange
        t1 = self.make_track(1, audio=b"one")
        v1 = self.service.publish(self.quality, user=self.user)
        freeze_audio_names(self.service.repo.unfrozen_audio_names(v1.id))
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)

        # Act
        v2 = self.service.publish(self.quality, user=self.user)

        # Assert
        entry = v2.recitation_tracks.get()
        self.assertTrue(entry.audio_frozen)
        self.assertEqual(entry.audio_name, v1.recitation_tracks.get().audio_name)

    def test_delete_where_version_is_not_the_newest_should_raise_version_not_latest(self):
        # Arrange
        t1 = self.make_track(1)
        v1 = self.service.publish(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)
        self.service.publish(self.quality, user=self.user)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.delete(v1)
        self.assertEqual(ctx.exception.error_name, "version_not_latest")

    def test_delete_where_version_is_newest_should_remove_it_and_unused_snapshots_and_keep_live_tracks(self):
        # Arrange
        t1 = self.make_track(1)
        self.service.publish(self.quality, user=self.user)
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)
        v2 = self.service.publish(self.quality, user=self.user)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            self.service.delete(v2)

        # Assert
        self.assertFalse(AssetVersion.objects.filter(pk=v2.pk).exists())
        self.assertEqual(RecitationTimingSnapshot.objects.count(), 1)
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=t1.pk).exists())

    def test_delete_where_frozen_audio_is_unused_afterwards_should_delete_the_file(self):
        # Arrange
        t1 = self.make_track(1, audio=b"v1 audio")
        v1 = self.service.publish(self.quality, user=self.user)
        freeze_audio_names(self.service.repo.unfrozen_audio_names(v1.id))
        self.replace_audio(t1, b"v2 audio")
        v2 = self.service.publish(self.quality, user=self.user)
        freeze_audio_names(self.service.repo.unfrozen_audio_names(v2.id))
        v2_name = v2.recitation_tracks.get().audio_name

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            self.service.delete(v2)

        # Assert
        self.assertFalse(default_storage.exists(v2_name))
        self.assertTrue(default_storage.exists(v1.recitation_tracks.get().audio_name))

    def test_restore_where_audio_and_timings_and_surahs_changed_should_bring_back_the_version_as_a_new_one(self):
        # Arrange
        t1 = self.make_track(1, audio=b"original")
        t2 = self.make_track(2)
        v1 = self.service.publish(self.quality, user=self.user)
        freeze_audio_names(self.service.repo.unfrozen_audio_names(v1.id))
        self.replace_audio(t1, b"replaced")
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)
        t2.delete()
        self.make_track(3)
        self.service.publish(self.quality, user=self.user)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            restored = self.service.restore(v1, user=self.user)

        # Assert
        self.assertEqual(restored.name, "1.2")
        self.assertIn("1.0", restored.summary_en)
        live = {t.surah_number: t for t in RecitationSurahTrack.objects.filter(quality=self.quality)}
        self.assertEqual(set(live), {1, 2})
        with default_storage.open(live[1].audio_file.name, "rb") as fh:
            self.assertEqual(fh.read(), b"original")
        self.assertEqual(live[1].size_bytes, len(b"original"))
        self.assertEqual(RecitationAyahTiming.objects.get(track=live[1], ayah_key="1:2").end_ms, 2000)
        self.assertEqual(RecitationWordTiming.objects.filter(track=live[2]).count(), 1)
        self.assertEqual(RecitationTimingSource.objects.get(track=live[2]).made_by, "munajjam")
        self.assertEqual(self.service.pending_changes(self.quality), [])

    def test_restore_where_live_has_unpublished_changes_should_publish_them_first(self):
        # Arrange
        t1 = self.make_track(1)
        v1 = self.service.publish(self.quality, user=self.user)
        freeze_audio_names(self.service.repo.unfrozen_audio_names(v1.id))
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(end_ms=1500)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            restored = self.service.restore(v1, user=self.user)

        # Assert
        names = list(AssetVersion.objects.filter(recitation_quality=self.quality).order_by("created_at", "id"))
        self.assertEqual([v.name for v in names], ["1.0", "1.1", "1.2"])
        self.assertIn("before restoring", names[1].summary_en)
        saved = names[1].recitation_tracks.get().timings.data["ayahs"][1]
        self.assertEqual(saved[2], 1500)
        self.assertEqual(restored.name, "1.2")
        self.assertEqual(RecitationAyahTiming.objects.get(track=t1, ayah_key="1:2").end_ms, 2000)

    def test_restore_where_version_audio_was_lost_should_raise_version_audio_unavailable(self):
        # Arrange
        t1 = self.make_track(1, audio=b"original")
        v1 = self.service.publish(self.quality, user=self.user)
        self.replace_audio(t1, b"replaced")  # before the freeze task ran
        self.service.publish(self.quality, user=self.user)

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.restore(v1, user=self.user)
        self.assertEqual(ctx.exception.error_name, "version_audio_unavailable")

    def test_restore_where_review_times_unchanged_should_keep_approvals(self):
        # Arrange
        t1 = self.make_track(1)
        v1 = self.service.publish(self.quality, user=self.user)
        freeze_audio_names(self.service.repo.unfrozen_audio_names(v1.id))
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:1").update(
            review_status=RecitationAyahTiming.ReviewStatus.APPROVED
        )
        RecitationAyahTiming.objects.filter(track=t1, ayah_key="1:2").update(
            end_ms=1500, review_status=RecitationAyahTiming.ReviewStatus.APPROVED
        )
        self.service.publish(self.quality, user=self.user)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            self.service.restore(v1, user=self.user)

        # Assert
        statuses = dict(RecitationAyahTiming.objects.filter(track=t1).values_list("ayah_key", "review_status"))
        self.assertEqual(statuses["1:1"], RecitationAyahTiming.ReviewStatus.APPROVED)
        self.assertEqual(statuses["1:2"], RecitationAyahTiming.ReviewStatus.UNREVIEWED)

    def test_version_entries_should_never_be_served_as_the_gallery_download(self):
        # Arrange
        from apps.content.services.admin.asset_recitation_json_file_sync_service import (
            sync_asset_recitations_json_file,
        )

        self.make_track(1)
        export, _ = sync_asset_recitations_json_file(self.asset.id, self.quality.id)
        self.service.publish(self.quality, user=self.user)

        # Act
        served = self.asset.get_published_version()

        # Assert
        self.assertEqual(served.pk, export.pk)
        self.assertEqual(RecitationVersionTrack.objects.count(), 1)

    def test_latest_version_ids_where_recitation_has_numbered_versions_should_return_the_export_row(self):
        # Arrange
        from apps.content.services.admin.asset_recitation_json_file_sync_service import (
            sync_asset_recitations_json_file,
        )
        from apps.usage_tracking.repositories.usage_reports import latest_version_ids

        self.make_track(1)
        export, _ = sync_asset_recitations_json_file(self.asset.id, self.quality.id)
        self.service.publish(self.quality, user=self.user)

        # Act
        ids = latest_version_ids(self.asset.id, self.asset.category)

        # Assert
        self.assertEqual(ids, {export.pk})


class TrackFileCleanupFreezesVersionsTest(RecitationVersionTestMixin, BaseTestCase):
    def test_delete_recitation_track_files_task_where_a_version_points_at_the_file_should_freeze_it_first(self):
        # Arrange
        from apps.content.services.recitation import RecitationService
        from apps.content.tasks import delete_recitation_track_files_task

        self.make_recitation()
        track = self.make_track(1, audio=b"keep me")
        version = RecitationVersionService().publish(self.quality, user=self.user)
        live_name = track.audio_file.name
        with self.captureOnCommitCallbacks(execute=False):
            RecitationService().delete_tracks([track.id])

        # Act
        delete_recitation_track_files_task([live_name])

        # Assert
        entry = version.recitation_tracks.get()
        self.assertTrue(entry.audio_frozen)
        self.assertFalse(default_storage.exists(live_name))
        with default_storage.open(entry.audio_name, "rb") as fh:
            self.assertEqual(fh.read(), b"keep me")
