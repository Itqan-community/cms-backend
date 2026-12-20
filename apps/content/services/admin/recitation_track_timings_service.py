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
    RecitationTimingSource,
    RecitationWordTiming,
)
from apps.content.services.admin.recitation_audio_slicing_service import (
    END_AFTER_TRACK_TOLERANCE_MS,
    is_canonical_ayah_key,
)
from apps.core.mixins.constants import QURAN_SURAHS
from apps.core.ninja_utils.errors import ItqanError
from apps.quran.models import Ayah

logger = logging.getLogger(__name__)

# A saved ayah may end slightly past the measured track length (MP3 duration estimates drift), up to
# END_AFTER_TRACK_TOLERANCE_MS (shared with the slicer); such an end is stored as the track end.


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
    """Fingerprint of a track's timings at every level (keys, times and sentence text; review
    changes keep it).

    `words` and `sentences` are the sorted dicts `word_rows` / `sentence_rows` return; a track
    without them fingerprints exactly as before they existed.
    """
    ordered = sorted(rows, key=lambda r: (ayah_number(r.ayah_key), r.ayah_key))
    payload = "".join(f"{r.ayah_key}:{r.start_ms}:{r.end_ms};" for r in ordered)
    payload += "".join(f"w:{w['ayah_key']}:{w['order']}:{w['start_ms']}:{w['end_ms']};" for w in words)
    # Sentence text is editable, so it counts; its length goes first so no text can fake a boundary.
    payload += "".join(
        f"s:{s['index']}:{s['start_ayah']}:{s['end_ayah']}:{s['start_ms']}:{s['end_ms']}:{len(s['text'])}:{s['text']};"
        for s in sentences
    )
    return hashlib.sha1(payload.encode(), usedforsecurity=False).hexdigest()


def word_rows(track: RecitationSurahTrack) -> list[dict]:
    """The track's word timings as dicts, by ayah number then recited order."""
    rows = list(RecitationWordTiming.objects.filter(track=track).values(*WORD_FIELDS))
    rows.sort(key=lambda w: (ayah_number(w["ayah_key"]), w["order"]))
    return rows


def sentence_identity(row: dict) -> tuple:
    """What makes a sent sentence the same as a stored one: ayahs, times and text."""
    return (row["start_ayah"], row["end_ayah"], row["start_ms"], row["end_ms"], row.get("text", ""))


def match_sentences(current: list[dict], sentences: list[dict]) -> list[tuple[dict, dict | None]]:
    """Pair each sent sentence with the stored one it repeats unchanged, one to one.

    A stored sentence answers for one sent copy only, so a second copy counts as new (and
    then overlaps its twin). Unmatched (new or edited) sentences are paired with None.
    """
    pool: dict[tuple, list[dict]] = {}
    for row in current:
        pool.setdefault(sentence_identity(row), []).append(row)
    pairs = []
    for item in sentences:
        bucket = pool.get(sentence_identity(item))
        pairs.append((item, bucket.pop(0) if bucket else None))
    return pairs


def sentence_rows(track: RecitationSurahTrack) -> list[dict]:
    """The track's sentence (breath group) timings as dicts, by index."""
    return list(RecitationSentenceTiming.objects.filter(track=track).order_by("index").values(*SENTENCE_FIELDS))


class RecitationTrackTimingsService:
    def get_track(self, track_id: int, publisher_q: Q, *, for_update: bool = False) -> RecitationSurahTrack:
        """Resolve a draft recitation track inside the caller's publisher scope, else 404.

        The timing editor, review and approve-all edit the draft only (B40): published rows
        change only when a version is published.
        """
        queryset = RecitationSurahTrack.objects.filter(publisher_q).filter(
            asset__category=CategoryChoice.RECITATION, is_published=False
        )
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
        self,
        track_id: int,
        publisher_q: Q,
        revision: str,
        ayahs: list[dict],
        user,
        words: list[dict] | None = None,
        sentences: list[dict] | None = None,
    ) -> tuple[TrackTimings, list[str], list[str]]:
        """Save the listed ayahs' and words' timings, and (when given) the full sentence list,
        after a revision check and validation of every level.

        Must run inside a transaction (the track row is locked so two saves serialize).
        Returns the fresh timings, the ayah keys where anything changed (ayah, word or
        sentence), and the ayah keys whose own start/end changed (only those re-slice). A changed
        approved ayah goes back to unreviewed; a flagged one stays flagged until approved.
        """
        track = self.get_track(track_id, publisher_q, for_update=True)
        if track.generated_from_id:
            raise ItqanError(
                error_name="generated_quality_read_only",
                message=_("This track is a generated copy; its timings follow the source track. Edit those instead."),
                status_code=400,
            )
        rows = self.timing_rows(track)
        current_words, current_sentences = word_rows(track), sentence_rows(track)
        current = timings_revision(rows, current_words, current_sentences)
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
        words = [self._clamp_to_track_end(track, item) for item in words or []]
        if sentences is not None:
            # Matched before clamping: a stored sentence sent back unchanged is kept exactly as it is.
            sentences = sorted(
                (
                    (item if stored else self._clamp_to_track_end(track, item), stored)
                    for item, stored in match_sentences(current_sentences, sentences)
                ),
                key=lambda pair: (pair[0]["start_ms"], pair[0]["end_ms"]),
            )

        errors, ayah_times = self._validate(track, rows, ayahs)
        word_objects = (
            {(w.ayah_key, w.order): w for w in RecitationWordTiming.objects.filter(track=track)} if words else {}
        )
        errors += self._validate_words(track, word_objects, words, ayah_times)
        if sentences is not None:
            errors += self._validate_sentences(track, sentences)
        if errors:
            raise ItqanError(
                error_name="validation_error",
                message=_("Some ayah timings are not valid."),
                status_code=400,
                extra=errors,
            )

        ayahs_changed = self._save_ayahs(track, rows, ayahs, user)
        changed = set(ayahs_changed)
        changed |= self._save_words(word_objects, words)
        if sentences is not None:
            changed |= self._save_sentences(track, current_sentences, sentences)

        if changed:
            # As Munajjam's editor does: tool timings adjusted by hand are "tool+manual".
            RecitationTimingSource.objects.filter(track=track, method="tool").update(method="tool+manual")
        keys = sorted(changed, key=ayah_number)
        logger.info(f"Track timings saved [track_id={track.id}, changed={len(keys)}]")
        return self.read(track), keys, sorted(ayahs_changed, key=ayah_number)

    def _save_ayahs(
        self, track: RecitationSurahTrack, rows: list[RecitationAyahTiming], ayahs: list[dict], user
    ) -> list[str]:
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
        return changed

    @staticmethod
    def _save_words(word_objects: dict[tuple[str, int], RecitationWordTiming], words: list[dict]) -> set[str]:
        to_update = []
        for item in words:
            word = word_objects[(item["ayah_key"], item["order"])]
            if (word.start_ms, word.end_ms) == (item["start_ms"], item["end_ms"]):
                continue
            word.start_ms, word.end_ms = item["start_ms"], item["end_ms"]
            word.updated_at = timezone.now()
            to_update.append(word)
        if to_update:
            RecitationWordTiming.objects.bulk_update(to_update, ["start_ms", "end_ms", "updated_at"], batch_size=2000)
        return {word.ayah_key for word in to_update}

    @staticmethod
    def _save_sentences(
        track: RecitationSurahTrack, current: list[dict], sentences: list[tuple[dict, dict | None]]
    ) -> set[str]:
        """Replace the track's sentences with `sentences` ((sent, matched stored row) pairs, in
        time order) unless every stored sentence came back unchanged and nothing was added.

        An unchanged sentence keeps its own confidence and repetition label. An edited one keeps
        them only when exactly one stored sentence has its times (an edited text, say).
        Returns the ayah keys of every sentence added, removed or edited.
        """
        matched = [stored for _item, stored in sentences if stored is not None]
        if len(matched) == len(current) == len(sentences):
            return set()

        by_times: dict[tuple[int, int], list[dict]] = {}
        for row in current:
            by_times.setdefault((row["start_ms"], row["end_ms"]), []).append(row)
        # No files and no history on sentences: one statement instead of per-row delete signals.
        RecitationSentenceTiming.objects.filter(track=track)._raw_delete(RecitationSentenceTiming.objects.db)
        objects = []
        changed_rows: list[dict] = []
        for index, (item, stored) in enumerate(sentences, start=1):
            source = stored
            if source is None:
                changed_rows.append(item)
                candidates = by_times.get((item["start_ms"], item["end_ms"]), [])
                source = candidates[0] if len(candidates) == 1 else None
            objects.append(
                RecitationSentenceTiming(
                    track=track,
                    index=index,
                    start_ayah=item["start_ayah"],
                    end_ayah=item["end_ayah"],
                    text=item.get("text", ""),
                    start_ms=item["start_ms"],
                    end_ms=item["end_ms"],
                    confidence=source["confidence"] if source else None,
                    repetition_type=source["repetition_type"] if source else "",
                )
            )
        RecitationSentenceTiming.objects.bulk_create(objects, batch_size=2000)

        kept_ids = {id(row) for row in matched}
        changed_rows += [row for row in current if id(row) not in kept_ids]
        changed: set[str] = set()
        for row in changed_rows:
            changed.update(f"{track.surah_number}:{n}" for n in range(row["start_ayah"], row["end_ayah"] + 1))
        return changed

    @staticmethod
    def _clamp_to_track_end(track: RecitationSurahTrack, item: dict) -> dict:
        duration = track.duration_ms
        if duration < item["end_ms"] <= duration + END_AFTER_TRACK_TOLERANCE_MS:
            return {**item, "end_ms": duration}
        return item

    def _validate(
        self, track: RecitationSurahTrack, rows: list[RecitationAyahTiming], ayahs: list[dict]
    ) -> tuple[list[dict], dict[int, tuple[int, int]]]:
        """Ayah errors, and every ayah's (start, end) after this save (stored, then the valid changes)."""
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

        merged = {ayah_number(row.ayah_key): (row.start_ms, row.end_ms) for row in rows}
        merged.update(valid)
        # Every valid change against every other ayah (not only its neighbour: a long stored ayah
        # can cover several), even when another row failed; invalid proposals stay out of
        # `merged`. Two untouched ayahs are never compared: an old overlap doesn't block a save.
        # Touching ayahs (end == next start) are fine. A surah has at most 286 ayahs.
        overlapping: set[int] = set()
        for number in valid:
            start, end = merged[number]
            for other, (other_start, other_end) in merged.items():
                if other != number and start < other_end and other_start < end:
                    overlapping.add(max(number, other))
        errors += [{"ayah_key": f"{track.surah_number}:{number}", "code": "overlap"} for number in sorted(overlapping)]
        return errors, merged

    @staticmethod
    def _validate_words(
        track: RecitationSurahTrack,
        word_objects: dict[tuple[str, int], RecitationWordTiming],
        words: list[dict],
        ayah_times: dict[int, tuple[int, int]],
    ) -> list[dict]:
        """Changed words must exist, be well formed, inside the track and their ayah, and not
        overlap the word recited before or after them."""
        errors: list[dict] = []

        def error(item: dict, code: str) -> None:
            errors.append({"ayah_key": item["ayah_key"], "code": code, "level": "word", "order": item["order"]})

        valid: dict[tuple[str, int], tuple[int, int]] = {}
        seen: set[tuple[str, int]] = set()
        for item in words:
            key = (item["ayah_key"], item["order"])
            if key in seen:
                error(item, "duplicate_word")
                continue
            seen.add(key)
            if key not in word_objects:
                error(item, "word_not_found")
            elif item["start_ms"] >= item["end_ms"]:
                error(item, "word_start_not_before_end")
            elif item["end_ms"] > track.duration_ms + END_AFTER_TRACK_TOLERANCE_MS:
                error(item, "word_end_after_track")
            else:
                ayah = ayah_times.get(ayah_number(item["ayah_key"]))
                slack = END_AFTER_TRACK_TOLERANCE_MS
                if ayah and (item["start_ms"] < ayah[0] - slack or item["end_ms"] > ayah[1] + slack):
                    error(item, "word_outside_ayah")
                else:
                    valid[key] = (item["start_ms"], item["end_ms"])

        changed_ayahs = {ayah_key for ayah_key, _order in valid}
        merged: dict[str, list[tuple[int, int, int]]] = {}
        for (ayah_key, order), word in word_objects.items():
            if ayah_key in changed_ayahs:
                start, end = valid.get((ayah_key, order), (word.start_ms, word.end_ms))
                merged.setdefault(ayah_key, []).append((order, start, end))
        for ayah_key, ayah_words in merged.items():
            for (prev_order, _ps, prev_end), (order, start, _end) in itertools.pairwise(sorted(ayah_words)):
                if start < prev_end and ((ayah_key, order) in valid or (ayah_key, prev_order) in valid):
                    later = order if (ayah_key, order) in valid else prev_order
                    error({"ayah_key": ayah_key, "order": later}, "word_overlap")
        return errors

    @staticmethod
    def _validate_sentences(track: RecitationSurahTrack, sentences: list[tuple[dict, dict | None]]) -> list[dict]:
        """The full sentence list as (sent, matched stored row) pairs, in time order. A new or
        edited sentence must be well formed, inside the track and the surah, and not overlap its
        neighbours; a stored one sent back unchanged is not re-checked (an odd uploaded row is a
        hint, it must not block saving)."""
        surah_ayahs = QURAN_SURAHS.get(track.surah_number, {}).get("ayahs_count", 0)
        errors: list[dict] = []

        def error(index: int, item: dict, code: str) -> None:
            errors.append(
                {
                    "ayah_key": f"{track.surah_number}:{item['start_ayah']}",
                    "code": code,
                    "level": "sentence",
                    "index": index,
                }
            )

        for index, (item, stored) in enumerate(sentences, start=1):
            if stored is not None:
                continue
            if not 1 <= item["start_ayah"] <= item["end_ayah"] <= surah_ayahs:
                error(index, item, "sentence_ayahs_invalid")
            elif item["start_ms"] >= item["end_ms"]:
                error(index, item, "sentence_start_not_before_end")
            elif item["end_ms"] > track.duration_ms + END_AFTER_TRACK_TOLERANCE_MS:
                error(index, item, "sentence_end_after_track")

        for index, ((previous, previous_stored), (item, stored)) in enumerate(itertools.pairwise(sentences), start=2):
            if item["start_ms"] < previous["end_ms"] and (stored is None or previous_stored is None):
                error(index, item, "sentence_overlap")
        return errors

    def set_review(
        self, track_id: int, publisher_q: Q, ayah_keys: list[str], status: str, user, revision: str | None = None
    ) -> dict:
        """Approve, flag or un-review timed ayahs of one track. Review state is not published.

        Must run inside a transaction: the track row is locked like a save locks it, so a review
        and a save never interleave (a save writes the review status of the rows it changes).
        With `revision` (the one the reviewer read), the review is refused with 409 when the
        track's timings changed since: an approval must cover the times the reviewer saw. The
        check is track-wide, like a save's.
        """
        track = self.get_track(track_id, publisher_q, for_update=True)
        rows = self.timing_rows(track)
        if revision is not None:
            current = timings_revision(rows, word_rows(track), sentence_rows(track))
            if revision != current:
                raise ItqanError(
                    error_name="timings_conflict",
                    message=_("Someone else saved this surah's timings. Reload to see them."),
                    status_code=409,
                    extra={"revision": current},
                )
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
