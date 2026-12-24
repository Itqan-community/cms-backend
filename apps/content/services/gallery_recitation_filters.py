from __future__ import annotations

from typing import Any

from django.db.models import Q

from apps.content.repositories.gallery_recitation_filters import GalleryRecitationFilterRepository


class GalleryRecitationFilterService:
    """The riwayahs, qiraahs and track bitrates the gallery's recitations use, each with how
    many recitations it would list, for the gallery's recitation filter group."""

    def __init__(self, repo: GalleryRecitationFilterRepository | None = None) -> None:
        self.repo = repo or GalleryRecitationFilterRepository()

    def options(self, publisher_q: Q) -> dict[str, list[dict[str, Any]]]:
        recitations = self.repo.gallery_recitations(publisher_q)
        return {
            "riwayahs": self.repo.riwayahs(recitations),
            "qiraahs": self.repo.qiraahs(recitations),
            "bitrates": [
                {"kbps": row["bitrate_kbps"], "count": row["count"]} for row in self.repo.bitrates(recitations)
            ],
        }
