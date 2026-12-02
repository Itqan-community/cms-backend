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
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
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
