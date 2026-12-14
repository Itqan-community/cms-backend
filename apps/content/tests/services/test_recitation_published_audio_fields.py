"""Published rows carry the measured audio fields of their file (B43 on B40)."""

from django.core.files.base import ContentFile

from apps.content.models import RecitationSurahTrack
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.services.admin.audio_probe import AudioProbe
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
            draft.id, AudioProbe(bitrate_kbps=96, sample_rate_hz=48_000, channels=1, duration_ms=1000), "cd" * 32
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
