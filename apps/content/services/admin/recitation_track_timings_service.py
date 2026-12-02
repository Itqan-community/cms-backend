"""Read, save and review the ayah timings of one recitation track (the portal timing editor)."""

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import logging

from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from apps.content.models import CategoryChoice, RecitationAyahTiming, RecitationSurahTrack
from apps.core.ninja_utils.errors import ItqanError
from apps.quran.models import Ayah

logger = logging.getLogger(__name__)


@dataclass
class TrackTimingAyah:
    ayah_key: str
    number: int
    text: str
    start_ms: int | None = None
    end_ms: int | None = None
    review_status: str | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None


@dataclass
class TrackTimings:
    track_id: int
    asset_id: int
    quality_id: int
    surah_number: int
    duration_ms: int | None
    revision: str
    ayahs: list[TrackTimingAyah] = field(default_factory=list)


def ayah_number(ayah_key: str) -> int:
    """`"2:255"` → 255."""
    return int(ayah_key.split(":", 1)[1])


def reviewer_name(user) -> str | None:
    if user is None:
        return None
    return user.name or user.email


def timings_revision(rows) -> str:
    """Fingerprint of a track's timings (keys and times only; review changes keep it)."""
    ordered = sorted(rows, key=lambda r: ayah_number(r.ayah_key))
    payload = "".join(f"{r.ayah_key}:{r.start_ms}:{r.end_ms};" for r in ordered)
    return hashlib.sha1(payload.encode(), usedforsecurity=False).hexdigest()


class RecitationTrackTimingsService:
    def get_track(self, track_id: int, publisher_q: Q, *, for_update: bool = False) -> RecitationSurahTrack:
        """Resolve a recitation track inside the caller's publisher scope, else 404."""
        queryset = RecitationSurahTrack.objects.filter(publisher_q).filter(asset__category=CategoryChoice.RECITATION)
        if for_update:
            queryset = queryset.select_for_update(of=("self",))
        track = queryset.filter(pk=track_id).first()
        if track is None:
            raise ItqanError(
                error_name="track_not_found",
                message=_("Recitation track with id {id} not found.").format(id=track_id),
                status_code=404,
            )
        return track

    def timing_rows(self, track: RecitationSurahTrack) -> list[RecitationAyahTiming]:
        return list(
            RecitationAyahTiming.objects.filter(track=track)
            .select_related("reviewed_by")
            .only(
                "id",
                "ayah_key",
                "start_ms",
                "end_ms",
                "review_status",
                "reviewed_at",
                "reviewed_by__name",
                "reviewed_by__email",
            )
        )

    def read(self, track: RecitationSurahTrack, rows: list[RecitationAyahTiming] | None = None) -> TrackTimings:
        """Every ayah of the track's surah with its text, timing (if any) and review state."""
        rows = self.timing_rows(track) if rows is None else rows
        by_number = {ayah_number(r.ayah_key): r for r in rows}
        texts = dict(
            Ayah.objects.filter(surah_id=track.surah_number)
            .order_by("number_in_surah")
            .values_list("number_in_surah", "text")
        )
        # Quran text missing (e.g. a bare dev database): still list the timed ayahs.
        numbers = sorted(set(texts) | set(by_number))
        ayahs = []
        for number in numbers:
            row = by_number.get(number)
            ayah = TrackTimingAyah(ayah_key=f"{track.surah_number}:{number}", number=number, text=texts.get(number, ""))
            if row is not None:
                ayah.start_ms = row.start_ms
                ayah.end_ms = row.end_ms
                ayah.review_status = row.review_status
                ayah.reviewed_by = reviewer_name(row.reviewed_by)
                ayah.reviewed_at = row.reviewed_at
            ayahs.append(ayah)
        return TrackTimings(
            track_id=track.id,
            asset_id=track.asset_id,
            quality_id=track.quality_id,
            surah_number=track.surah_number,
            duration_ms=track.duration_ms or None,
            revision=timings_revision(rows),
            ayahs=ayahs,
        )
