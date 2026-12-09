import importlib

from django.apps import apps as django_apps

from apps.content.models import AssetVersion, RecitationAyahTiming, RecitationQuality, RecitationTimingSnapshot
from apps.content.services.recitation_version import RecitationVersionService
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.tests.base import BaseTestCase

# The module name starts with a digit, so a plain `from ... import` is illegal.
migration = importlib.import_module("apps.content.migrations.0025_initial_recitation_versions")


class InitialRecitationVersionsMigrationTests(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()

    def test_create_initial_versions_where_qualities_have_tracks_should_create_1_0_matching_live(self):
        # Arrange
        echo = RecitationQuality.objects.create(asset=self.asset, name="Echo", name_en="Echo")
        self.make_track(1)
        self.make_track(2)
        self.make_track(1, quality=echo)
        empty = RecitationQuality.objects.create(asset=self.asset, name="Empty", name_en="Empty")
        RecitationAyahTiming.objects.filter(track__quality=self.quality, ayah_key="1:1").update(confidence=0.5)

        # Act
        migration.create_initial_versions(django_apps, None)

        # Assert
        version = AssetVersion.objects.get(recitation_quality=self.quality)
        self.assertEqual(version.name, "1.0")
        self.assertEqual(version.summary_en, "Initial version")
        self.assertEqual(version.summary_ar, "الإصدار الأول")
        self.assertEqual(version.recitation_tracks.count(), 2)
        self.assertFalse(version.recitation_tracks.filter(audio_frozen=True).exists())
        self.assertEqual(AssetVersion.objects.filter(recitation_quality=echo).count(), 1)
        self.assertFalse(AssetVersion.objects.filter(recitation_quality=empty).exists())
        # one snapshot per distinct timing content (surah 1 differs by a confidence)
        self.assertEqual(RecitationTimingSnapshot.objects.count(), 3)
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
