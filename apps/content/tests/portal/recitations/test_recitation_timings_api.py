from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.quran.models import Ayah, Surah
from apps.users.models import User


class TrackTimingsBaseTest(BaseTestCase):
    """A recitation with one surah-2 track (5 ayahs in the Quran data, the first 3 timed)."""

    AYAH_TEXTS = [
        "الٓمٓ",
        "ذَٰلِكَ ٱلۡكِتَٰبُ",
        "ٱلَّذِينَ يُؤۡمِنُونَ",
        "وَٱلَّذِينَ يُؤۡمِنُونَ",
        "أُوْلَٰٓئِكَ عَلَىٰ هُدٗى",
    ]

    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create_user(email="staff@example.com", name="Staff User", is_staff=True)
        self.publisher = baker.make(Publisher, name="Timing Publisher")
        qiraah = baker.make(Qiraah, name="Q")
        self.asset = baker.make(
            Asset,
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="R", slug="r"),
            qiraah=qiraah,
            riwayah=baker.make(Riwayah, name="W", qiraah=qiraah),
            name="Recitation",
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.surah = baker.make(Surah, id=2, ayahs_count=len(self.AYAH_TEXTS), start_offset=7)
        for number, text in enumerate(self.AYAH_TEXTS, start=1):
            baker.make(
                Ayah, id=7 + number, surah=self.surah, number_in_surah=number, text=text, juz=1, hizb_quarter=1, page=2
            )
        self.track = baker.make(
            RecitationSurahTrack, asset=self.asset, quality=self.quality, surah_number=2, duration_ms=60_000
        )
        self.timings = {
            n: RecitationAyahTiming.objects.create(
                track=self.track, ayah_key=f"2:{n}", start_ms=(n - 1) * 10_000, end_ms=n * 10_000 - 500
            )
            for n in (1, 2, 3)
        }


class RecitationAyahTimingReviewFieldsTest(TrackTimingsBaseTest):
    def test_recitation_ayah_timing_where_created_should_default_to_unreviewed(self):
        # Arrange
        timing = self.timings[1]

        # Act
        timing.refresh_from_db()

        # Assert
        self.assertEqual("unreviewed", timing.review_status)
        self.assertIsNone(timing.reviewed_by)
        self.assertIsNone(timing.reviewed_at)


def timings_url(track_id: int) -> str:
    return f"/portal/recitation-tracks/{track_id}/timings/"


class GetTrackTimingsTest(TrackTimingsBaseTest):
    def test_get_track_timings_where_surah_has_untimed_ayahs_should_list_every_ayah_with_text(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(timings_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(self.track.id, body["track_id"])
        self.assertEqual(self.asset.id, body["asset_id"])
        self.assertEqual(self.quality.id, body["quality_id"])
        self.assertEqual(2, body["surah_number"])
        self.assertEqual(60_000, body["duration_ms"])
        self.assertEqual(5, len(body["ayahs"]))
        first, fourth = body["ayahs"][0], body["ayahs"][3]
        self.assertEqual(
            {"ayah_key": "2:1", "number": 1, "text": self.AYAH_TEXTS[0], "start_ms": 0, "end_ms": 9_500},
            {k: first[k] for k in ("ayah_key", "number", "text", "start_ms", "end_ms")},
        )
        self.assertEqual("unreviewed", first["review_status"])
        self.assertEqual("2:4", fourth["ayah_key"])
        self.assertEqual(self.AYAH_TEXTS[3], fourth["text"])
        self.assertIsNone(fourth["start_ms"])
        self.assertIsNone(fourth["review_status"])
        self.assertEqual(40, len(body["revision"]))

    def test_get_track_timings_where_track_of_other_publisher_should_404(self):
        # Arrange
        outsider = User.objects.create_user(email="outsider@example.com", name="Outsider")
        other_publisher = baker.make(Publisher, name="Other")
        baker.make(
            PublisherMember,
            publisher=other_publisher,
            user=outsider,
            group=baker.make("auth.Group", name="Other readers"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.authenticate_user(outsider)
        self.give_permission(outsider, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(timings_url(self.track.id))

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("track_not_found", response.json()["error_name"])

    def test_get_track_timings_where_reviewed_should_return_reviewer_name(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        reviewed_at = timezone.now()
        RecitationAyahTiming.objects.filter(pk=self.timings[2].pk).update(
            review_status="approved", reviewed_by=self.staff_user, reviewed_at=reviewed_at
        )

        # Act
        response = self.client.get(timings_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        second = response.json()["ayahs"][1]
        self.assertEqual("approved", second["review_status"])
        self.assertEqual("Staff User", second["reviewed_by"])
        self.assertIsNotNone(second["reviewed_at"])

    def test_get_track_timings_where_review_changes_should_keep_revision(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        before = self.client.get(timings_url(self.track.id)).json()["revision"]
        RecitationAyahTiming.objects.filter(pk=self.timings[1].pk).update(review_status="approved")

        # Act
        after = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Assert
        self.assertEqual(before, after)

    def test_get_track_timings_where_called_should_use_constant_queries(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        self.client.get(timings_url(self.track.id))  # warm auth/permission caches

        # Act / Assert
        with CaptureQueriesContext(connection) as small:
            self.client.get(timings_url(self.track.id))
        for n in (4, 5):
            RecitationAyahTiming.objects.create(
                track=self.track, ayah_key=f"2:{n}", start_ms=n * 10_000, end_ms=n * 10_000 + 5_000
            )
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(timings_url(self.track.id))
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(small.captured_queries), len(large.captured_queries))
        self.assertLessEqual(len(large.captured_queries), 8)
