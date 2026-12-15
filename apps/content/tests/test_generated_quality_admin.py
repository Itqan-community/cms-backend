"""Generation lineage and job state can't be edited in the Django admin (B43)."""

from django.contrib.admin.sites import site
from django.test import RequestFactory

from apps.content.models import RecitationQuality, RecitationSurahTrack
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
