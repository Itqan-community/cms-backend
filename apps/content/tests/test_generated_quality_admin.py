"""Generation lineage and job state can't be edited in the Django admin (B43)."""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.admin.sites import site
from django.test import RequestFactory

from apps.content.models import RecitationQuality, RecitationSurahTrack
from apps.content.tests.services.test_recitation_quality_service import make_recitation_asset
from apps.core.tests.base import BaseTestCase
from apps.users.models import User


class GeneratedQualityAdminTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.request = RequestFactory().get("/")
        self.request.user = User.objects.create_user(
            email="genq-admin@example.com", name="Admin", is_staff=True, is_superuser=True
        )

    def _form_fields(self, model) -> set[str]:
        return set(site._registry[model].get_form(self.request).base_fields)

    def test_quality_form_should_not_edit_generation_lineage(self):
        # Act
        fields = self._form_fields(RecitationQuality)

        # Assert
        self.assertTrue(fields)
        self.assertEqual(set(), fields & {"generated_from", "generated_bitrate_kbps"})

    def test_track_form_should_not_edit_generation_lineage_job_state_or_measurements(self):
        # Act
        fields = self._form_fields(RecitationSurahTrack)

        # Assert
        self.assertTrue(fields)
        self.assertEqual(
            set(),
            fields
            & {
                "generated_from",
                "timing_offset_ms",
                "generation_status",
                "generation_error",
                "generation_bitrates_kbps",
                "bitrate_kbps",
                "sha256",
                "sample_rate_hz",
                "channels",
            },
        )

    def _source_with_copy(self) -> tuple[RecitationQuality, RecitationQuality]:
        asset = make_recitation_asset("GenQ admin")
        source = RecitationQuality.objects.create(asset=asset, name="With echo", name_en="With echo")
        copy = RecitationQuality.objects.create(
            asset=asset, name="64 kbps", name_en="64 kbps", generated_from=source, generated_bitrate_kbps=64
        )
        return source, copy

    def test_generated_quality_form_should_not_edit_visibility_or_default(self):
        # Arrange
        _, copy = self._source_with_copy()

        # Act
        fields = set(site._registry[RecitationQuality].get_form(self.request, copy).base_fields)

        # Assert
        self.assertEqual(set(), fields & {"is_visible", "is_default"})

    def test_hiding_a_source_quality_should_hide_its_copies_and_clear_their_caches(self):
        # Arrange
        source, copy = self._source_with_copy()
        source.is_visible = False

        # Act
        with (
            patch("apps.content.services.recitation_quality.invalidate_recitation_quality_cache") as invalidate,
            self.captureOnCommitCallbacks(execute=True),
        ):
            site._registry[RecitationQuality].save_model(
                self.request, source, SimpleNamespace(changed_data=["is_visible"]), change=True
            )

        # Assert
        copy.refresh_from_db()
        self.assertFalse(copy.is_visible)
        self.assertEqual({source.pk, copy.pk}, {c.args[1].pk for c in invalidate.call_args_list})

    def test_generated_track_form_should_not_edit_its_audio_file(self):
        # Arrange
        source, copy_quality = self._source_with_copy()
        source_track = RecitationSurahTrack.objects.create(
            asset=source.asset, quality=source, surah_number=1, audio_file="uploads/001.mp3"
        )
        copy = RecitationSurahTrack.objects.create(
            asset=source.asset,
            quality=copy_quality,
            surah_number=1,
            audio_file="uploads/001-64.mp3",
            generated_from=source_track,
        )
        admin_ = site._registry[RecitationSurahTrack]

        # Act / Assert
        self.assertNotIn("audio_file", admin_.get_form(self.request, copy).base_fields)
        self.assertIn("audio_file", admin_.get_form(self.request, source_track).base_fields)
