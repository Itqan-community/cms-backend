"""RecitationTrackRepository.get_draft_track_ids: the draft track a replacing upload removes at finish (C17)."""

from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    Qiraah,
    RecitationQuality,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher


class DraftTrackLookupTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.publisher = baker.make(Publisher)
        self.asset = baker.make(
            Asset,
            publisher=self.publisher,
            category=CategoryChoice.RECITATION,
            status=StatusChoice.READY,
            reciter=baker.make(Reciter),
            qiraah=(qiraah := baker.make(Qiraah)),
            riwayah=baker.make(Riwayah, qiraah=qiraah),
        )
        self.default_quality = self.asset.recitation_qualities.get(is_default=True)
        self.other_quality = baker.make(RecitationQuality, asset=self.asset, name="64k", slug="64k", is_default=False)
        self.repo = RecitationTrackRepository()

    def _track(self, quality: RecitationQuality, surah_number: int, **fields) -> RecitationSurahTrack:
        return baker.make(RecitationSurahTrack, asset=self.asset, quality=quality, surah_number=surah_number, **fields)

    def test_get_draft_track_ids_should_find_only_the_qualitys_draft_of_the_surah(self) -> None:
        # Arrange
        self._track(self.default_quality, 2)
        self._track(self.other_quality, 2, is_published=True)
        self._track(self.other_quality, 3)
        draft = self._track(self.other_quality, 2)

        # Act
        found = self.repo.get_draft_track_ids(asset_id=self.asset.id, surah_number=2, quality_id=self.other_quality.id)

        # Assert
        self.assertEqual([draft.id], found)

    def test_get_draft_track_ids_where_surah_has_only_a_published_track_should_be_empty(self) -> None:
        # Arrange
        self._track(self.default_quality, 2, is_published=True)

        # Act
        found = self.repo.get_draft_track_ids(
            asset_id=self.asset.id, quality_id=self.default_quality.id, surah_number=2
        )

        # Assert
        self.assertEqual([], found)
