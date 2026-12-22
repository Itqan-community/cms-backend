from __future__ import annotations

from django.utils.translation import get_language

from apps.core.mixins.constants import QURAN_SURAHS


def localized_surah_name(surah_number: int) -> str:
    """The surah's name in the request's language (Al-Mulk / الملك), for user-facing messages."""
    surah = QURAN_SURAHS[surah_number]
    return surah["name"] if (get_language() or "").startswith("ar") else surah["name_en"]
