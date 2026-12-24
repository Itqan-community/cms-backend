from __future__ import annotations

from typing import Any

from django.db.models import Count, Q, QuerySet

from apps.content.models import (
    Asset,
    CategoryChoice,
    Qiraah,
    RecitationSurahTrack,
    Riwayah,
    StatusChoice,
    consumer_visible_q,
)


class GalleryRecitationFilterRepository:
    """Reads behind the gallery's recitation filter options."""

    def gallery_recitations(self, publisher_q: Q) -> QuerySet[Asset]:
        """The recitations the gallery list shows (same rules as ``assets/``)."""
        return (
            Asset.objects.filter(publisher_q, category=CategoryChoice.RECITATION, in_gallery=True)
            .exclude(status=StatusChoice.DRAFT)
            .filter(consumer_visible_q())
        )

    def riwayahs(self, recitations: QuerySet[Asset]) -> list[dict[str, Any]]:
        return list(
            Riwayah.objects.filter(assets__in=recitations)
            .annotate(count=Count("assets", distinct=True))
            .order_by("name", "id")
            .values("id", "name", "qiraah_id", "count")
        )

    def qiraahs(self, recitations: QuerySet[Asset]) -> list[dict[str, Any]]:
        return list(
            Qiraah.objects.filter(assets__in=recitations)
            .annotate(count=Count("assets", distinct=True))
            .order_by("name", "id")
            .values("id", "name", "count")
        )

    def bitrates(self, recitations: QuerySet[Asset]) -> list[dict[str, Any]]:
        """Bitrates of the tracks consumers are served (published, visible quality; B40), highest
        first, each with how many recitations have a track at it."""
        return list(
            RecitationSurahTrack.objects.filter(
                asset__in=recitations, is_published=True, quality__is_visible=True, bitrate_kbps__isnull=False
            )
            .values("bitrate_kbps")
            .annotate(count=Count("asset", distinct=True))
            .order_by("-bitrate_kbps")
            .values("bitrate_kbps", "count")
        )
