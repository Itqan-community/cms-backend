from __future__ import annotations

from apps.content.models import Asset, AssetLanguage, RecitationSurahTrack
from apps.content.repositories.asset_columns import AssetColumnRepository
from apps.content.repositories.recitation_timing_levels import with_timing_level_flags
from apps.quran.models import Ayah


class AssetPreviewRepository:
    """Reads behind the gallery's recitation and font previews."""

    def first_default_tracks(self, asset: Asset, limit: int) -> list[RecitationSurahTrack]:
        """The first ``limit`` published tracks (by surah) of the asset's default quality,
        while that quality is visible to consumers, annotated with their timing level flags."""
        return list(
            with_timing_level_flags(
                RecitationSurahTrack.objects.filter(
                    asset=asset, quality__is_default=True, quality__is_visible=True, is_published=True
                )
            )
            .exclude(audio_file="")
            .order_by("surah_number")[:limit]
        )

    def surah_ayah_texts(self, surah: int) -> dict[int, str]:
        return dict(Ayah.objects.filter(surah_id=surah).values_list("number_in_surah", "text"))

    def consumer_rendition(self, asset: Asset, language: str) -> AssetLanguage | None:
        return AssetColumnRepository().consumer_rendition(asset, language)

    def surah_ayahs(self, surah: int) -> list[Ayah]:
        return list(Ayah.objects.filter(surah_id=surah).order_by("number_in_surah"))
