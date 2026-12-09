from io import StringIO

from django.core.management import call_command

from apps.content.models import RecitationVersionTrack
from apps.content.services.recitation_version import RecitationVersionService
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.tests.base import BaseTestCase


class FreezeRecitationVersionsCommandTests(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()

    def test_freeze_recitation_versions_where_now_should_freeze_every_unfrozen_entry(self):
        # Arrange
        self.make_track(1, audio=b"a")
        self.make_track(2, audio=b"b")
        RecitationVersionService().publish(self.quality, user=self.user)
        out = StringIO()

        # Act
        call_command("freeze_recitation_versions", "--now", stdout=out)

        # Assert
        self.assertFalse(RecitationVersionTrack.objects.filter(audio_frozen=False).exists())
        self.assertIn("Froze 2", out.getvalue())
