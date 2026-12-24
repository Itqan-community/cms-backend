from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    Qiraah,
    RecitationQuality,
    RecitationSurahTrack,
    Riwayah,
    StatusChoice,
)
from apps.content.tests.publishing import make_visible
from apps.content.tests.served_tracks import ServeNewRecitationsMixin
from apps.core.tests.base import BaseTestCase

URL = "/cms-api/recitation-filters/"


class RecitationFiltersTest(ServeNewRecitationsMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.asim = baker.make(Qiraah, name="Asim")
        self.nafi = baker.make(Qiraah, name="Nafi")
        self.hafs = baker.make(Riwayah, name="Hafs", qiraah=self.asim)
        self.warsh = baker.make(Riwayah, name="Warsh", qiraah=self.nafi)

    def _recitation(self, riwayah: Riwayah | None, **fields) -> Asset:
        return make_visible(
            baker.make(
                Asset,
                category=CategoryChoice.RECITATION,
                reciter=baker.make("content.Reciter"),
                riwayah=riwayah,
                status=fields.pop("status", StatusChoice.READY),
                **fields,
            )
        )

    def test_recitation_filters_where_gallery_has_recitations_should_list_used_riwayahs_and_qiraahs_with_counts(self):
        # Arrange
        self._recitation(self.hafs)
        self._recitation(self.hafs)
        self._recitation(self.warsh)
        baker.make(Riwayah, name="Unused", qiraah=self.asim)

        # Act
        response = self.client.get(URL, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(
            [
                {"id": self.hafs.id, "name": "Hafs", "qiraah_id": self.asim.id, "count": 2},
                {"id": self.warsh.id, "name": "Warsh", "qiraah_id": self.nafi.id, "count": 1},
            ],
            body["riwayahs"],
        )
        self.assertEqual(
            [{"id": self.asim.id, "name": "Asim", "count": 2}, {"id": self.nafi.id, "name": "Nafi", "count": 1}],
            body["qiraahs"],
        )

    def _track(self, asset: Asset, kbps: int | None, *, visible: bool = True, published: bool = True) -> None:
        quality = (
            asset.recitation_qualities.get(is_default=True)
            if visible
            else baker.make(RecitationQuality, asset=asset, name="Hidden", is_visible=False)
        )
        baker.make(
            RecitationSurahTrack,
            asset=asset,
            quality=quality,
            surah_number=RecitationSurahTrack.objects.filter(asset=asset).count() + 1,
            bitrate_kbps=kbps,
            is_published=published,
        )

    def test_recitation_filters_should_list_every_served_bitrate_highest_first_with_counts(self):
        # Arrange
        first = self._recitation(self.hafs)
        self._track(first, 128)
        self._track(first, 192)
        second = self._recitation(self.warsh)
        self._track(second, 128)
        self._track(second, 320, visible=False)
        self._track(second, 256, published=False)
        self._track(second, None)

        # Act
        response = self.client.get(URL, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([{"kbps": 192, "count": 1}, {"kbps": 128, "count": 2}], response.json()["bitrates"])

    def test_recitation_filters_where_recitation_hidden_from_gallery_should_not_count_it(self):
        # Arrange
        self._recitation(self.hafs)
        self._recitation(self.warsh, in_gallery=False)
        drafted = self._recitation(self.warsh)
        Asset.objects.filter(pk=drafted.pk).update(status=StatusChoice.DRAFT)

        # Act
        response = self.client.get(URL, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([self.hafs.id], [row["id"] for row in response.json()["riwayahs"]])
        self.assertEqual([self.asim.id], [row["id"] for row in response.json()["qiraahs"]])

    def test_recitation_filters_where_many_recitations_should_use_a_fixed_number_of_queries(self):
        # Arrange
        self._recitation(self.hafs)
        with CaptureQueriesContext(connection) as single:
            self.client.get(URL, format="json")
        for _ in range(4):
            self._recitation(self.warsh)

        # Act
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(URL, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(len(single.captured_queries), len(many.captured_queries))
