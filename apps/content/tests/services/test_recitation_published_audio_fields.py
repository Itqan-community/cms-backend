"""Published rows carry the measured audio fields of their file (B43 on B40)."""

from unittest.mock import patch

from django.core.files.base import ContentFile

from apps.content.models import RecitationSurahTrack
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.services.admin.audio_probe import AudioProbe
from apps.content.services.recitation_version import RecitationVersionService
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.tests.base import BaseTestCase


class GeneratedQualityAudioFieldsTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()

    def test_publish_should_carry_the_files_measured_audio_fields_to_the_published_rows(self):
        # Arrange
        draft = self.make_track(1)
        RecitationSurahTrack.objects.filter(pk=draft.pk).update(
            bitrate_kbps=128, sha256="ab" * 32, sample_rate_hz=44_100, channels=2
        )

        # Act
        self.create_and_publish()

        # Assert
        row = RecitationSurahTrack.objects.get(quality=self.quality, is_published=True)
        self.assertEqual((128, "ab" * 32, 44_100, 2), (row.bitrate_kbps, row.sha256, row.sample_rate_hz, row.channels))

    def test_save_audio_fields_should_update_every_row_serving_the_same_file(self):
        # Arrange
        draft = self.make_track(1)
        self.create_and_publish()
        published = RecitationSurahTrack.objects.get(quality=self.quality, is_published=True)
        other = RecitationSurahTrack.objects.create(
            asset=self.asset, quality=self.quality, surah_number=2, audio_file=ContentFile(b"x", name="002.mp3")
        )

        # Act
        changed = RecitationTrackRepository().save_audio_fields(
            draft.audio_file.name,
            AudioProbe(bitrate_kbps=96, sample_rate_hz=48_000, channels=1, duration_ms=1000),
            "cd" * 32,
        )

        # Assert
        self.assertTrue(changed)
        published.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((96, "cd" * 32), (published.bitrate_kbps, published.sha256))
        self.assertIsNone(other.bitrate_kbps)

    def test_track_ids_missing_audio_fields_should_list_each_file_once(self):
        # Arrange: the draft and the published row of surah 1 share a file.
        draft = self.make_track(1)
        self.create_and_publish()
        other = self.make_track(2)

        # Act
        ids = RecitationTrackRepository().get_track_ids_missing_audio_fields()

        # Assert
        self.assertEqual([draft.id, other.id], [i for i in ids if i in {draft.id, other.id}])
        published = RecitationSurahTrack.objects.get(quality=self.quality, is_published=True, surah_number=1)
        self.assertNotIn(published.id, ids)

    def test_measuring_a_file_after_a_restore_moved_the_track_should_not_label_the_restored_file(self):
        # Arrange: the peaks job downloaded file A, then a restore pointed the draft at file B.
        draft = self.make_track(1)
        old_name = draft.audio_file.name
        self.replace_audio(draft, b"restored-audio")

        # Act
        RecitationTrackRepository().save_audio_fields(
            old_name, AudioProbe(bitrate_kbps=96, sample_rate_hz=48_000, channels=1, duration_ms=1000), "cd" * 32
        )

        # Assert
        draft.refresh_from_db()
        self.assertEqual((None, ""), (draft.bitrate_kbps, draft.sha256))

    def test_restore_should_give_the_draft_the_restored_files_measurements_or_clear_them(self):
        # Arrange: 1.0 has file A (measured); the draft then moves to file B (measured too).
        draft = self.make_track(1)
        RecitationSurahTrack.objects.filter(pk=draft.pk).update(bitrate_kbps=128, sha256="ab" * 32)
        first = self.create_and_publish()
        self.replace_audio(draft, b"other-audio")
        RecitationSurahTrack.objects.filter(pk=draft.pk).update(bitrate_kbps=64, sha256="cd" * 32)

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            RecitationVersionService().restore(first, user=self.user)

        # Assert: back on file A, with A's measurements (the published row still has them).
        draft.refresh_from_db()
        self.assertEqual((128, "ab" * 32), (draft.bitrate_kbps, draft.sha256))

    def test_publish_where_no_row_kept_the_files_measurements_should_queue_measuring_it(self):
        # Arrange: a version holds a file no row has measurements for any more.
        self.make_track(1)
        version = RecitationVersionService().create(self.quality, user=self.user)
        RecitationVersionService().approve(version, user=self.user)

        # Act
        with (
            patch("apps.content.tasks.compute_track_waveform_peaks_task.delay") as measure,
            patch("apps.content.tasks.slice_recitation_track_task.delay"),
            patch("apps.content.tasks.sync_recitations_json_task.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            RecitationVersionService().publish(version, user=self.user)

        # Assert
        published = RecitationSurahTrack.objects.get(quality=self.quality, is_published=True)
        measure.assert_called_once_with(published.id, audio_fields_only=True)

    def test_publish_where_the_files_measurements_are_known_should_not_measure_again(self):
        # Arrange
        draft = self.make_track(1)
        RecitationSurahTrack.objects.filter(pk=draft.pk).update(bitrate_kbps=128, sha256="ab" * 32)
        version = RecitationVersionService().create(self.quality, user=self.user)
        RecitationVersionService().approve(version, user=self.user)

        # Act
        with (
            patch("apps.content.tasks.compute_track_waveform_peaks_task.delay") as measure,
            patch("apps.content.tasks.slice_recitation_track_task.delay"),
            patch("apps.content.tasks.sync_recitations_json_task.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            RecitationVersionService().publish(version, user=self.user)

        # Assert
        measure.assert_not_called()
