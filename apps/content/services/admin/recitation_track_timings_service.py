"""Read, save and review the ayah timings of one recitation track (the portal timing editor)."""

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import itertools
import logging

from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from simple_history.utils import bulk_create_with_history, bulk_update_with_history

from apps.content.models import (
    CategoryChoice,
    RecitationAyahTiming,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationWordTiming,
)
from apps.content.services.admin.recitation_audio_slicing_service import is_canonical_ayah_key
from apps.core.mixins.constants import QURAN_SURAHS
from apps.core.ninja_utils.errors import ItqanError
from apps.quran.models import Ayah

logger = logging.getLogger(__name__)

# A saved ayah may end slightly past the measured track length (MP3 duration estimates drift);
# such an end is stored as the track end, since the slicer refuses anything past it.
END_AFTER_TRACK_TOLERANCE_MS = 500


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
    confidence: float | None = None


WORD_FIELDS = ("ayah_key", "order", "position", "text", "start_ms", "end_ms", "confidence", "repetition_type")
SENTENCE_FIELDS = ("index", "start_ayah", "end_ayah", "text", "start_ms", "end_ms", "confidence", "repetition_type")


@dataclass
class TrackTimings:
    track_id: int
    asset_id: int
    quality_id: int
    surah_number: int
    duration_ms: int | None
    revision: str
    ayahs: list[TrackTimingAyah] = field(default_factory=list)
    # Levels the track has, coarsest first: "ayah", "sentence", "word".
    levels: list[str] = field(default_factory=list)
    words: list[dict] = field(default_factory=list)
    sentences: list[dict] = field(default_factory=list)


def ayah_number(ayah_key: str) -> int:
    """`"2:255"` → 255."""
    return int(ayah_key.split(":", 1)[1])


def reviewer_name(user) -> str | None:
    if user is None:
        return None
    return user.name or user.email


def timings_revision(rows, words: list[dict] = (), sentences: list[dict] = ()) -> str:
    """Fingerprint of a track's timings at every level (keys and times only; review changes keep it).

    `words` and `sentences` are the sorted dicts `word_rows` / `sentence_rows` return; a track
    without them fingerprints exactly as before they existed.
    """
    ordered = sorted(rows, key=lambda r: (ayah_number(r.ayah_key), r.ayah_key))
    payload = "".join(f"{r.ayah_key}:{r.start_ms}:{r.end_ms};" for r in ordered)
    payload += "".join(f"w:{w['ayah_key']}:{w['order']}:{w['start_ms']}:{w['end_ms']};" for w in words)
    payload += "".join(
        f"s:{s['index']}:{s['start_ayah']}:{s['end_ayah']}:{s['start_ms']}:{s['end_ms']};" for s in sentences
    )
    return hashlib.sha1(payload.encode(), usedforsecurity=False).hexdigest()


def word_rows(track: RecitationSurahTrack) -> list[dict]:
    """The track's word timings as dicts, by ayah number then recited order."""
    rows = list(RecitationWordTiming.objects.filter(track=track).values(*WORD_FIELDS))
    rows.sort(key=lambda w: (ayah_number(w["ayah_key"]), w["order"]))
    return rows


def sentence_rows(track: RecitationSurahTrack) -> list[dict]:
    """The track's sentence (breath group) timings as dicts, by index."""
    return list(RecitationSentenceTiming.objects.filter(track=track).order_by("index").values(*SENTENCE_FIELDS))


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
        # Full rows (no .only()): history rows copy every field, and deferred ones would load one by one.
        return list(RecitationAyahTiming.objects.filter(track=track).select_related("reviewed_by"))

    def read(
        self,
        track: RecitationSurahTrack,
        rows: list[RecitationAyahTiming] | None = None,
        words: list[dict] | None = None,
        sentences: list[dict] | None = None,
    ) -> TrackTimings:
        """Every ayah of the track's surah with its text, timing (if any) and review state, plus
        the track's word and sentence timings."""
        rows = self.timing_rows(track) if rows is None else rows
        words = word_rows(track) if words is None else words
        sentences = sentence_rows(track) if sentences is None else sentences
        by_number = {ayah_number(r.ayah_key): r for r in rows}
        texts = dict(
            Ayah.objects.filter(surah_id=track.surah_number)
            .order_by("number_in_surah")
            .values_list("number_in_surah", "text")
        )
        # Quran text missing (e.g. a bare dev database): still list the timed ayahs.
        surah_ayahs = QURAN_SURAHS.get(track.surah_number, {}).get("ayahs_count", 0)
        numbers = sorted(set(range(1, surah_ayahs + 1)) | set(texts) | set(by_number))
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
                ayah.confidence = row.confidence
            ayahs.append(ayah)
        levels = [level for level, present in (("ayah", rows), ("sentence", sentences), ("word", words)) if present]
        return TrackTimings(
            track_id=track.id,
            asset_id=track.asset_id,
            quality_id=track.quality_id,
            surah_number=track.surah_number,
            duration_ms=track.duration_ms or None,
            revision=timings_revision(rows, words, sentences),
            ayahs=ayahs,
            levels=levels,
            words=words,
            sentences=sentences,
        )

    def save(
        self, track_id: int, publisher_q: Q, revision: str, ayahs: list[dict], user
    ) -> tuple[TrackTimings, list[str]]:
        """Upsert the listed ayahs' timings after a revision check and validation.

        Must run inside a transaction (the track row is locked so two saves serialize).
        Returns the fresh timings and the keys whose start/end changed. A changed approved
        timing goes back to unreviewed; a flagged one stays flagged until someone approves it.
        """
        track = self.get_track(track_id, publisher_q, for_update=True)
        rows = self.timing_rows(track)
        words, sentences = word_rows(track), sentence_rows(track)
        current = timings_revision(rows, words, sentences)
        if revision != current:
            raise ItqanError(
                error_name="timings_conflict",
                message=_("Someone else saved this surah's timings. Reload to see them."),
                status_code=409,
                extra={"revision": current},
            )

        if not track.duration_ms:
            # Ends can't be checked against the audio, and the slicer refuses such a track.
            raise ItqanError(
                error_name="track_duration_unknown",
                message=_("This track's length is unknown, so its timings can't be saved. Re-upload the audio file."),
                status_code=400,
            )
        ayahs = [self._clamp_to_track_end(track, item) for item in ayahs]
        self._validate(track, rows, ayahs)

        by_key = {row.ayah_key: row for row in rows}
        to_update, to_create, changed = [], [], []
        for item in ayahs:
            row = by_key.get(item["ayah_key"])
            if row is None:
                to_create.append(
                    RecitationAyahTiming(
                        track=track,
                        ayah_key=item["ayah_key"],
                        start_ms=item["start_ms"],
                        end_ms=item["end_ms"],
                        duration_ms=item["end_ms"] - item["start_ms"],
                    )
                )
                changed.append(item["ayah_key"])
                continue
            if (row.start_ms, row.end_ms) == (item["start_ms"], item["end_ms"]):
                continue
            row.start_ms, row.end_ms = item["start_ms"], item["end_ms"]
            row.duration_ms = row.end_ms - row.start_ms
            if row.review_status == RecitationAyahTiming.ReviewStatus.APPROVED:
                row.review_status = RecitationAyahTiming.ReviewStatus.UNREVIEWED
                row.reviewed_by = None
                row.reviewed_at = None
            row.updated_at = timezone.now()
            to_update.append(row)
            changed.append(row.ayah_key)

        if to_update:
            bulk_update_with_history(
                to_update,
                RecitationAyahTiming,
                ["start_ms", "end_ms", "duration_ms", "review_status", "reviewed_by", "reviewed_at", "updated_at"],
                default_user=user,
            )
        if to_create:
            bulk_create_with_history(to_create, RecitationAyahTiming, default_user=user)

        changed.sort(key=ayah_number)
        logger.info(f"Track timings saved [track_id={track.id}, changed={len(changed)}]")
        return self.read(track), changed

    @staticmethod
    def _clamp_to_track_end(track: RecitationSurahTrack, item: dict) -> dict:
        duration = track.duration_ms
        if duration < item["end_ms"] <= duration + END_AFTER_TRACK_TOLERANCE_MS:
            return {**item, "end_ms": duration}
        return item

    def _validate(self, track: RecitationSurahTrack, rows: list[RecitationAyahTiming], ayahs: list[dict]) -> None:
        surah_ayahs = QURAN_SURAHS.get(track.surah_number, {}).get("ayahs_count", 0)
        errors: list[dict] = []
        seen: set[str] = set()
        valid: dict[int, tuple[int, int]] = {}
        for item in ayahs:
            key = item["ayah_key"]
            # Canonical "{surah}:{ayah}" only: "2:01" or "2:٣" would be stored as a second row for that ayah.
            if not is_canonical_ayah_key(key, track.surah_number) or ayah_number(key) > surah_ayahs:
                errors.append({"ayah_key": key, "code": "ayah_not_in_surah"})
                continue
            number = ayah_number(key)
            if key in seen:
                errors.append({"ayah_key": key, "code": "duplicate_ayah"})
                continue
            seen.add(key)
            if item["start_ms"] >= item["end_ms"]:
                errors.append({"ayah_key": key, "code": "start_not_before_end"})
                continue
            if item["end_ms"] > track.duration_ms + END_AFTER_TRACK_TOLERANCE_MS:
                errors.append({"ayah_key": key, "code": "end_after_track"})
                continue
            valid[number] = (item["start_ms"], item["end_ms"])

        if not errors:
            merged = {ayah_number(row.ayah_key): (row.start_ms, row.end_ms) for row in rows}
            merged.update(valid)
            ordered = sorted(merged.items())
            for (prev_number, (_prev_start, prev_end)), (number, (start, _end)) in itertools.pairwise(ordered):
                if start < prev_end and (number in valid or prev_number in valid):
                    errors.append({"ayah_key": f"{track.surah_number}:{number}", "code": "overlap"})

        if errors:
            raise ItqanError(
                error_name="validation_error",
                message=_("Some ayah timings are not valid."),
                status_code=400,
                extra=errors,
            )

    def set_review(self, track_id: int, publisher_q: Q, ayah_keys: list[str], status: str, user) -> dict:
        """Approve, flag or un-review timed ayahs of one track. Review state is not published.

        Must run inside a transaction: the track row is locked like a save locks it, so a review
        and a save never interleave (a save writes the review status of the rows it changes).
        """
        track = self.get_track(track_id, publisher_q, for_update=True)
        rows = self.timing_rows(track)
        by_key = {row.ayah_key: row for row in rows}
        missing = [key for key in dict.fromkeys(ayah_keys) if key not in by_key]
        if missing:
            raise ItqanError(
                error_name="ayah_not_timed",
                message=_("Only timed ayahs of this track can be reviewed."),
                status_code=400,
                extra=missing,
            )

        unreviewed = status == RecitationAyahTiming.ReviewStatus.UNREVIEWED
        now = timezone.now()
        targets = [by_key[key] for key in dict.fromkeys(ayah_keys)]
        for row in targets:
            row.review_status = status
            row.reviewed_by = None if unreviewed else user
            row.reviewed_at = None if unreviewed else now
            row.updated_at = now
        bulk_update_with_history(
            targets,
            RecitationAyahTiming,
            ["review_status", "reviewed_by", "reviewed_at", "updated_at"],
            default_user=user,
        )
        logger.info(f"Track timings reviewed [track_id={track.id}, status={status}, count={len(targets)}]")
        targets.sort(key=lambda row: ayah_number(row.ayah_key))
        return {
            "ayahs": [
                {
                    "ayah_key": row.ayah_key,
                    "review_status": row.review_status,
                    "reviewed_by": reviewer_name(row.reviewed_by),
                    "reviewed_at": row.reviewed_at,
                }
                for row in targets
            ],
            "reviewed_count": sum(1 for row in rows if row.review_status == RecitationAyahTiming.ReviewStatus.APPROVED),
            "timed_count": len(rows),
        }
