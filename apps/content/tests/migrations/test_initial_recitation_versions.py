import importlib

from django.apps import apps as django_apps

from apps.content.models import (
    AssetVersion,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    RecitationTimingSnapshot,
)
from apps.content.services.recitation_version import RecitationVersionService
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.tests.base import BaseTestCase

# The module name starts with a digit, so a plain `from ... import` is illegal.
migration = importlib.import_module("apps.content.migrations.0025_initial_recitation_versions")


class InitialRecitationVersionsMigrationTests(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()

    def test_create_initial_versions_where_qualities_have_tracks_should_publish_1_0_and_keep_the_served_rows(self):
        # Arrange
        echo = RecitationQuality.objects.create(asset=self.asset, name="Echo", name_en="Echo")
        t1 = self.make_track(1)
        self.make_track(2)
        self.make_track(1, quality=echo)
        empty = RecitationQuality.objects.create(asset=self.asset, name="Empty", name_en="Empty")
        RecitationAyahTiming.objects.filter(track__quality=self.quality, ayah_key="1:1").update(
            confidence=0.5, audio_file="uploads/slice.mp3", review_status=RecitationAyahTiming.ReviewStatus.APPROVED
        )
        RecitationSurahTrack.objects.filter(pk=t1.pk).update(waveform_peaks="uploads/peaks.bin")

        # Act
        migration.create_initial_versions(django_apps, None)

        # Assert
        version = AssetVersion.objects.get(recitation_quality=self.quality)
        self.assertEqual((version.name, version.summary_en, version.summary_ar), ("1.0", "Initial version", "الإصدار الأول"))
        self.assertIsNotNone(version.first_published_at)
        self.assertEqual(version.recitation_tracks.count(), 2)
        self.quality.refresh_from_db()
        self.assertEqual(self.quality.published_version_id, version.id)
        self.assertEqual(AssetVersion.objects.filter(recitation_quality=echo).count(), 1)
        self.assertFalse(AssetVersion.objects.filter(recitation_quality=empty).exists())
        self.assertEqual(RecitationTimingSnapshot.objects.count(), 3)
        # the existing rows are now the published ones: same ids, slices kept, peaks moved to the draft
        published = RecitationSurahTrack.objects.get(pk=t1.pk)
        self.assertTrue(published.is_published)
        self.assertEqual(published.waveform_peaks.name, "")
        self.assertEqual(published.ayah_timings.get(ayah_key="1:1").audio_file.name, "uploads/slice.mp3")
        draft = RecitationSurahTrack.objects.get(quality=self.quality, surah_number=1, is_published=False)
        self.assertEqual(draft.audio_file.name, published.audio_file.name)
        self.assertEqual(draft.waveform_peaks.name, "uploads/peaks.bin")
        draft_ayah = draft.ayah_timings.get(ayah_key="1:1")
        self.assertFalse(draft_ayah.audio_file)
        self.assertEqual(draft_ayah.review_status, RecitationAyahTiming.ReviewStatus.APPROVED)
        self.assertEqual((draft.word_timings.count(), draft.sentence_timings.count()), (1, 1))
        self.assertEqual(draft.timing_source.made_by, "munajjam")
        self.assertEqual(RecitationSurahTrack.objects.filter(is_published=False).count(), 3)
        service = RecitationVersionService()
        self.assertEqual(service.pending_changes(self.quality), [])
        self.assertEqual(service.pending_changes(echo), [])

    def test_create_initial_versions_where_run_twice_should_not_duplicate(self):
        # Arrange
        self.make_track(1)
        migration.create_initial_versions(django_apps, None)

        # Act
        migration.create_initial_versions(django_apps, None)

        # Assert
        self.assertEqual(AssetVersion.objects.filter(recitation_quality=self.quality).count(), 1)
        self.assertEqual(RecitationSurahTrack.objects.filter(quality=self.quality).count(), 2)

    def test_create_initial_versions_where_an_export_row_exists_should_keep_it_the_newest_for_old_processes(self):
        # Arrange: the per-quality JSON export row that the previous release serves newest-wins
        from model_bakery import baker

        from apps.content.models import VersionStateChoice

        self.make_track(1)
        export = baker.make(AssetVersion, asset=self.asset, name="default", state=VersionStateChoice.PUBLISHED)

        # Act
        migration.create_initial_versions(django_apps, None)

        # Assert: the previous release's query, which knows nothing of numbered versions
        newest = (
            AssetVersion.objects.filter(asset=self.asset, state=VersionStateChoice.PUBLISHED)
            .order_by("-created_at")
            .first()
        )
        self.assertEqual(newest.pk, export.pk)

    def test_remove_initial_versions_where_reversed_should_leave_only_the_published_rows(self):
        # Arrange
        from apps.content.models import RecitationVersionTrack

        self.make_track(1)
        self.make_track(2)
        migration.create_initial_versions(django_apps, None)

        # Act
        migration.remove_initial_versions(django_apps, None)

        # Assert
        self.assertFalse(AssetVersion.objects.filter(recitation_quality__isnull=False).exists())
        self.assertFalse(RecitationVersionTrack.objects.exists())
        self.assertFalse(RecitationTimingSnapshot.objects.exists())
        self.assertEqual(
            list(RecitationSurahTrack.objects.order_by("surah_number").values_list("surah_number", "is_published")),
            [(1, True), (2, True)],
        )
        self.quality.refresh_from_db()
        self.assertIsNone(self.quality.published_version_id)
        self.assertEqual(RecitationAyahTiming.objects.count(), 4)
