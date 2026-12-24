from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import logging
from typing import TypedDict

from django.db import transaction
from django.utils.translation import get_language, gettext_lazy as _
from simple_history.utils import bulk_create_with_history, bulk_update_with_history

from apps.content.models import (
    Asset,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationWordTiming,
)
from apps.content.services.admin.recitation_track_timings_service import sentence_rows, word_rows
from apps.content.services.admin.timing_file_export import REVISION_SOURCE_FIELDS, upload_revision
from apps.content.services.admin.timing_file_format import (
    NUMBERING_BY_RIWAYAH,
    TimingFileMeta,
    check_against_recitation,
    is_manifest,
    manifest_hashes,
    read_meta,
    riwayah_code_of,
)
from apps.core.mixins.constants import QURAN_SURAHS
from apps.core.ninja_utils.errors import ItqanError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AyahRow:
    surah_number: int
    ayah_number: int
    start_ms: int
    end_ms: int
    confidence: float | None = None

    @property
    def ayah_key(self) -> str:
        return f"{self.surah_number}:{self.ayah_number}"

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)


@dataclass(frozen=True)
class WordRow:
    ayah_key: str
    order: int
    position: int | None
    text: str
    start_ms: int
    end_ms: int
    confidence: float | None
    repetition_type: str


@dataclass(frozen=True)
class SentenceRow:
    start_ayah: int
    end_ayah: int
    text: str
    start_ms: int
    end_ms: int
    confidence: float | None
    repetition_type: str


@dataclass(frozen=True)
class ParsedTimingFile:
    surah_number: int
    meta: TimingFileMeta
    ayahs: list[AyahRow]
    # None when the file has no usable rows for that level; the stored rows are then kept.
    words: list[WordRow] | None
    sentences: list[SentenceRow] | None
    # Finer rows left out because a time was missing, not a number, or negative.
    words_skipped: int = 0
    sentences_skipped: int = 0
    # A file Fanar exported: the track's timings revision it was built from (blank otherwise).
    revision: str = ""


# A word's text column holds one word; anything longer is cut.
WORD_TEXT_MAX = 100
# How far timings may run past the track's audio before the upload warns: a recording's last breath or an
# encoder's padding can put the last ayah's end a little past the measured length, which plays fine.
AUDIO_LENGTH_TOLERANCE_MS = 500


def _sec_to_ms(time_in_sec: float) -> int:
    return int(round(float(time_in_sec) * 1000))


def _time_ms(item: dict, key: str) -> int | None:
    """A row's time in ms, or None when it is missing, not a number, infinite or negative (unstorable)."""
    try:
        seconds = float(item[key])
        # Checked before rounding: a time just below zero would otherwise round to 0 ms.
        if not seconds >= 0:  # also refuses NaN
            return None
        return _sec_to_ms(seconds)
    except (KeyError, TypeError, ValueError, OverflowError):  # OverflowError: an infinite time
        return None


def _optional_float(value) -> float | None:
    return None if value is None else float(value)


def _repetition_type(item: dict) -> str:
    """The aligner's repetition label: "" for a plain word or sentence."""
    if not item.get("is_repetition"):
        return ""
    return str(item.get("repetition_type") or "repetition")[:20]


def _parse_words(
    surah_number: int, ayah_number: int, words: list[dict], *, known_positions: bool
) -> tuple[list[WordRow], int]:
    """Words of one ayah in recited order, and how many were skipped for unusable times.

    In a v1 file each entry is one written word, so its place in the text is counted, and a
    repeated word points at the earlier word it repeats. A v2 file's entries are spoken segments
    that may hold several written words ("array indexes are not Quran word positions"), so
    ``known_positions`` is off and ``position`` stays unknown, unless the word carries the
    ``fanar_position`` a Fanar export wrote for it, or the ``word_index`` some aligners (Rased)
    write. Either is only a fallback: on read a word is placed by its text first. A skipped word still takes its order and
    position, so the others keep theirs. The order is the word's place in the array, or the
    ``fanar_order`` a Fanar export wrote when every word has one, rising.
    """
    rows: list[WordRow] = []
    skipped = 0
    position = 0
    position_by_text: dict[str, int] = {}
    for order, word in zip(_word_orders(words), words, strict=True):
        text = str(word.get("word") or "")[:WORD_TEXT_MAX]
        repetition = _repetition_type(word)
        if not known_positions:
            word_position = _known_position(word.get("fanar_position")) or _known_position(word.get("word_index"))
        elif repetition:
            word_position = position_by_text.get(text)
        else:
            position += 1
            word_position = position
            position_by_text[text] = position
        start_ms, end_ms = _time_ms(word, "start"), _time_ms(word, "end")
        if start_ms is None or end_ms is None:
            skipped += 1
            continue
        rows.append(
            WordRow(
                ayah_key=f"{surah_number}:{ayah_number}",
                order=order,
                position=word_position,
                text=text,
                start_ms=start_ms,
                end_ms=end_ms,
                confidence=_optional_float(word.get("confidence")),
                repetition_type=repetition,
            )
        )
    return rows, skipped


def _surah_name(surah_number: int) -> str:
    """The surah's name in the request's language (Al-Mulk / الملك)."""
    surah = QURAN_SURAHS[surah_number]
    return surah["name"] if (get_language() or "").startswith("ar") else surah["name_en"]


def _word_orders(words: list[dict]) -> list[int]:
    """The orders of an ayah's words: their ``fanar_order`` when every one has a rising one."""
    stored = [_known_position(word.get("fanar_order")) if isinstance(word, dict) else None for word in words]
    if stored and all(stored) and all(a < b for a, b in zip(stored, stored[1:], strict=False)):
        return stored
    return list(range(1, len(words) + 1))


def _known_position(value) -> int | None:
    """A word's ``fanar_position`` or ``word_index``, when it is a whole number from 1."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else None


def _parse_sentences(groups: list[dict]) -> tuple[list[SentenceRow], int]:
    """Breath groups as sentences, in time order, and how many were skipped (no ayah numbers,
    or a missing, non-numeric or negative time). A group may span ayahs: min to max."""
    rows: list[SentenceRow] = []
    skipped = 0
    for group in groups:
        ayah_numbers = [int(n) for n in group.get("ayah_numbers") or []]
        start_ms, end_ms = _time_ms(group, "start_time"), _time_ms(group, "end_time")
        if not ayah_numbers or start_ms is None or end_ms is None:
            skipped += 1
            continue
        rows.append(
            SentenceRow(
                start_ayah=min(ayah_numbers),
                end_ayah=max(ayah_numbers),
                text=str(group.get("text") or ""),
                start_ms=start_ms,
                end_ms=end_ms,
                confidence=_optional_float(group.get("similarity")),
                repetition_type=_repetition_type(group),
            )
        )
    return sorted(rows, key=lambda row: (row.start_ms, row.end_ms)), skipped


def _load_json(data: bytes) -> dict:
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(_("Timing JSON must be an object"))
    return payload


def _parse_json_bytes(data: bytes) -> ParsedTimingFile:
    return _parse_payload(_load_json(data))


def _parse_payload(payload: dict) -> ParsedTimingFile:
    """
    Parse an uploaded timing JSON: Munajjam's alignment format (v2, or the older v1), or just its ayahs.
    Expected schema (times in seconds from the start of the audio file):
      {
        "surah_number": 1..114,        # v1 files call it "surah_id"
        "format_version": 2?, "riwayah"?, "ayah_numbering_system"?, "time_unit"?, "time_origin"?,
        "audio_sha256"?, "audio_file"?, "reciter_code"?, "made_by"?, "method"?,   # see timing_file_format
        "ayahs": [
          {"ayah_number": int, "start": float_seconds, "end": float_seconds,
           "similarity": 0..1?,                                   # optional
           "words": [{"word", "start", "end", "confidence"?, "is_repetition"?, "repetition_type"?}]?},
          ...
        ],
        "breath_groups": [{"start_time", "end_time", "text", "ayah_numbers": [int],
                           "similarity"?, "is_repetition"?, "repetition_type"?}]?   # optional
      }
    Words and breath groups (sentences) are kept as they are, even an odd one (end before start):
    the timing editor points them out for review.
    """
    meta = read_meta(payload)
    surah_number = meta.surah_number
    ayahs = payload.get("ayahs") or []
    rows: list[AyahRow] = []
    words: list[WordRow] | None = None
    words_skipped = 0

    for item in ayahs:
        ayah_number = int(item["ayah_number"])
        start_ms = _sec_to_ms(item["start"])
        end_ms = _sec_to_ms(item["end"])
        if end_ms < start_ms:
            raise ValueError(_("Invalid timing for ayah {ayah_number}: end < start").format(ayah_number=ayah_number))
        rows.append(
            AyahRow(
                surah_number=surah_number,
                ayah_number=ayah_number,
                start_ms=start_ms,
                end_ms=end_ms,
                confidence=_optional_float(item.get("similarity")),
            )
        )
        # The ayahs' "words" arrays together make up the file's word level for the track.
        if isinstance(item.get("words"), list):
            ayah_words, skipped = _parse_words(
                surah_number, ayah_number, item["words"], known_positions=meta.format_version < 2
            )
            words = words if words is not None else []
            words.extend(ayah_words)
            words_skipped += skipped

    groups = payload.get("breath_groups")
    sentences, sentences_skipped = _parse_sentences(groups) if isinstance(groups, list) else (None, 0)
    # A level with no usable rows (empty, or every row unusable) is treated as absent: the stored
    # rows (no history) are kept rather than wiped by a file with nothing to put in their place.
    if words == []:
        words = None
    if sentences == []:
        sentences = None
    return ParsedTimingFile(
        surah_number=surah_number,
        meta=meta,
        ayahs=rows,
        words=words,
        sentences=sentences,
        words_skipped=words_skipped,
        sentences_skipped=sentences_skipped,
        revision=str(payload.get("fanar_revision") or "")[:64],
    )


class ResultDict(TypedDict):
    created_total: int
    updated_total: int
    skipped_total: int
    words_total: int
    sentences_total: int
    words_skipped: int
    sentences_skipped: int
    missing_tracks: list[int]
    file_errors: list[str]
    warnings: list[str]


def bulk_upload_recitation_ayah_timestamps(asset_id: int, files: Iterable, quality_id: int | None = None) -> ResultDict:
    """
    Import ayah timings JSON files for one quality (variant) of a given asset.
    - files: iterable of UploadedFile objects (each file for a surah)
    - quality_id: the variant these timings belong to; defaults to the asset's default quality
    Behavior:
    - Create new timings when missing
    - Update existing timings only when values differ
    - Skip when identical
    All changes are executed within a single atomic transaction.
    Returns a stats dict with counts and details.
    """
    asset = Asset.objects.select_related("riwayah").get(pk=asset_id)

    if quality_id is not None:
        quality = RecitationQuality.objects.filter(pk=quality_id, asset_id=asset_id).first()
    else:
        quality = RecitationQuality.objects.filter(asset_id=asset_id, is_default=True).first()

    if not quality:
        raise ItqanError(
            error_name="quality_not_found",
            message=_("Quality {quality_id} not found for asset {asset_id}.").format(
                quality_id=quality_id, asset_id=asset_id
            ),
            status_code=404,
        )

    logger.info(f"Ayah timestamps upload started [asset_id={asset_id}, quality_id={quality.pk}]")

    created_total = 0
    updated_total = 0
    skipped_total = 0
    words_total = 0
    sentences_total = 0
    words_skipped = 0
    sentences_skipped = 0
    missing_tracks: list[int] = []
    file_errors: list[str] = []
    warnings: list[str] = []
    recitation_riwayah = riwayah_code_of(asset.riwayah)
    parsed_files = _read_files(files, recitation_riwayah, file_errors)

    try:
        with transaction.atomic():
            # Tracks of this quality only. Scoping by asset would collapse the per-surah map
            # across variants and write the timings to an arbitrary one -- echo/delay variants
            # have genuinely different offsets. Locked (in id order, so two uploads can't
            # deadlock) like the timing editor's save, so an upload and a save can't interleave.
            tracks = (
                # The quality's draft (B40): timings reach apps only through a published version.
                RecitationSurahTrack.objects.filter(asset=asset, quality=quality, is_published=False)
                .select_for_update(of=("self",))
                .order_by("id")
                .only("id", "surah_number", "duration_ms", "audio_file")
            )
            track_by_surah = {t.surah_number: t for t in tracks}
            sources: list[RecitationTimingSource] = []
            for parsed in parsed_files:
                surah_number, rows = parsed.surah_number, parsed.ayahs
                track = track_by_surah.get(surah_number)
                if not track:
                    missing_tracks.append(surah_number)
                    continue

                # Whole rows: bulk_update_with_history copies every field into the history rows, and a deferred
                # field would cost one query per row and field (about 9,000 for a recitation's 6,236 ayahs).
                existing = {t.ayah_key: t for t in RecitationAyahTiming.objects.filter(track=track)}
                # A file downloaded from Fanar replaces the timings it was built from, not ones
                # saved since: as in the editor, a stale revision is refused (and nothing is kept).
                current_words = current_sentences = current = None
                if parsed.revision:
                    current_words, current_sentences = word_rows(track), sentence_rows(track)
                    source = RecitationTimingSource.objects.filter(track=track).values(*REVISION_SOURCE_FIELDS).first()
                    current = upload_revision(
                        [(t.ayah_key, t.start_ms, t.end_ms, t.confidence) for t in existing.values()],
                        current_words,
                        current_sentences,
                        source,
                        track.audio_file.name or "",
                    )
                if parsed.revision and parsed.revision != current:
                    raise ValueError(
                        _(
                            "The timings of {surah} changed after this file was downloaded. "
                            "Download them again and redo your changes."
                        ).format(surah=_surah_name(surah_number))
                    )

                to_create: list[RecitationAyahTiming] = []
                to_update: list[RecitationAyahTiming] = []
                times_changed = False

                for row in rows:
                    obj: RecitationAyahTiming | None = existing.get(row.ayah_key)
                    if not obj:
                        to_create.append(
                            RecitationAyahTiming(
                                track=track,
                                ayah_key=row.ayah_key,
                                start_ms=row.start_ms,
                                end_ms=row.end_ms,
                                duration_ms=row.duration_ms,
                                confidence=row.confidence,
                            )
                        )
                        continue

                    moved = obj.start_ms != row.start_ms or obj.end_ms != row.end_ms
                    changed = moved or obj.duration_ms != row.duration_ms or obj.confidence != row.confidence
                    if changed:
                        times_changed = times_changed or moved
                        obj.start_ms = row.start_ms
                        obj.end_ms = row.end_ms
                        obj.duration_ms = row.duration_ms
                        obj.confidence = row.confidence
                        # As in an editor save: an approval was given to times that are gone.
                        if moved and obj.review_status == RecitationAyahTiming.ReviewStatus.APPROVED:
                            obj.review_status = RecitationAyahTiming.ReviewStatus.UNREVIEWED
                            obj.reviewed_by = None
                            obj.reviewed_at = None
                        to_update.append(obj)
                    else:
                        skipped_total += 1

                if to_create:
                    bulk_create_with_history(to_create, RecitationAyahTiming, batch_size=2000)
                if to_update:
                    bulk_update_with_history(
                        to_update,
                        RecitationAyahTiming,
                        fields=[
                            "start_ms",
                            "end_ms",
                            "duration_ms",
                            "confidence",
                            "review_status",
                            "reviewed_by",
                            "reviewed_at",
                        ],
                        batch_size=2000,
                    )

                created_total += len(to_create)
                updated_total += len(to_update)
                # A new ayah row changes the ayah layout just as a moved one does.
                times_changed = times_changed or bool(to_create)
                # Moved ayahs drop the finer levels a file leaves out. A Fanar download that left
                # them out (a coarser level) would delete rows the editor never meant to touch.
                if parsed.revision and times_changed:
                    left_out = (parsed.words is None and bool(current_words)) or (
                        parsed.sentences is None and bool(current_sentences)
                    )
                    if left_out:
                        raise ValueError(
                            _(
                                "This file moves ayahs of {surah} but leaves out its word or sentence "
                                "timings, which would be deleted. Download the word level and edit that."
                            ).format(surah=_surah_name(surah_number))
                        )
                words_total += _replace_finer_timings(track, parsed, times_changed, words=True)
                sentences_total += _replace_finer_timings(track, parsed, times_changed, words=False)
                words_skipped += parsed.words_skipped
                sentences_skipped += parsed.sentences_skipped
                sources.append(_timing_source(track, parsed.meta, recitation_riwayah))
                warning = _audio_length_warning(track, rows)
                if warning:
                    warnings.append(warning)

            _replace_timing_sources(sources)

    except Exception as e:
        logger.error(f"Bulk timestamp upload failed for asset {asset_id}: {e}")
        file_errors.append(str(e))
        # The whole upload rolled back: nothing counted above was kept.
        created_total = updated_total = skipped_total = 0
        words_total = sentences_total = words_skipped = sentences_skipped = 0
        warnings = []

    logger.info(
        f"Ayah timestamps upload complete [asset_id={asset_id}, created={created_total}, updated={updated_total}, skipped={skipped_total}, missing_tracks={len(missing_tracks)}, errors={len(file_errors)}]"
    )
    return {
        "created_total": created_total,
        "updated_total": updated_total,
        "skipped_total": skipped_total,
        "words_total": words_total,
        "sentences_total": sentences_total,
        "words_skipped": words_skipped,
        "sentences_skipped": sentences_skipped,
        "missing_tracks": sorted(set(missing_tracks)),
        "file_errors": file_errors,
        "warnings": warnings,
    }


def _read_files(files: Iterable, recitation_riwayah: str, file_errors: list[str]) -> list[ParsedTimingFile]:
    """Parse and check every uploaded file before anything is written.

    A file that can't be read, or whose metadata doesn't fit the recitation, is reported in
    ``file_errors`` and left out. A batch manifest (``khatmah_manifest.json``) is not a surah
    file: its metadata is checked like one, and each surah file must carry the ``audio_sha256``
    the manifest lists for it.
    """
    parsed_files: list[tuple[str, ParsedTimingFile]] = []
    manifests: list[tuple[str, dict[int, str]]] = []
    for f in files:
        try:
            payload = _load_json(f.read())
            if is_manifest(payload):
                check_against_recitation(read_meta(payload, require_surah=False), recitation_riwayah)
                manifests.append((f.name, manifest_hashes(payload)))
                continue
            parsed = _parse_payload(payload)
            check_against_recitation(parsed.meta, recitation_riwayah)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            # A malformed file is the uploader's mistake, and file_errors already tells
            # them about it. Keep it out of the error log (Sentry 157183160).
            logger.warning(f"Rejected timestamp file {f.name}: {e}")
            file_errors.append(f"{f.name}: {e}")
            continue
        except Exception as e:
            logger.exception(f"Failed to parse timestamp file {f.name}: {e}")
            file_errors.append(f"{f.name}: {e}")
            continue
        parsed_files.append((f.name, parsed))

    accepted: list[ParsedTimingFile] = []
    first_file_of_surah: dict[int, str] = {}
    for name, parsed in parsed_files:
        # Two files for one surah would both write its timings (and its one source row): refuse the second.
        earlier = first_file_of_surah.get(parsed.surah_number)
        if earlier is not None:
            file_errors.append(
                f"{name}: "
                + str(_("surah {surah} is also in {other}").format(surah=parsed.surah_number, other=earlier))
            )
            continue
        mismatch = next(
            (
                manifest_name
                for manifest_name, hashes in manifests
                if hashes.get(parsed.surah_number, parsed.meta.audio_sha256) != parsed.meta.audio_sha256
            ),
            None,
        )
        if mismatch:
            file_errors.append(f"{name}: " + str(_("audio_sha256 does not match {manifest}").format(manifest=mismatch)))
            continue
        first_file_of_surah[parsed.surah_number] = name
        accepted.append(parsed)
    return accepted


def _timing_source(
    track: RecitationSurahTrack, meta: TimingFileMeta, recitation_riwayah: str
) -> RecitationTimingSource:
    """The track's timing provenance from its file. A v1 file without metadata is in the recitation's riwayah."""
    riwayah = meta.riwayah or recitation_riwayah
    return RecitationTimingSource(
        track=track,
        format_version=meta.format_version,
        audio_sha256=meta.audio_sha256,
        audio_file=meta.audio_file,
        reciter_code=meta.reciter_code,
        riwayah=riwayah,
        ayah_numbering_system=meta.ayah_numbering_system or NUMBERING_BY_RIWAYAH.get(riwayah, ""),
        made_by=meta.made_by,
        method=meta.method,
        alignment_engine=meta.alignment_engine,
    )


def _replace_timing_sources(sources: list[RecitationTimingSource]) -> None:
    """Each uploaded track's provenance replaces the one it had (two statements for any number of tracks)."""
    if not sources:
        return
    RecitationTimingSource.objects.filter(track__in=[source.track for source in sources]).delete()
    RecitationTimingSource.objects.bulk_create(sources, batch_size=500)


def _seconds(ms: int) -> str:
    return f"{ms / 1000:.3f}"


def _audio_length_warning(track: RecitationSurahTrack, rows: list[AyahRow]) -> str | None:
    """A warning when the timings run more than ``AUDIO_LENGTH_TOLERANCE_MS`` past the track's audio, the sign of
    an MP3 without a length header.

    Such a file plays accurately where it is decoded whole (Munajjam aligns against WAV) but its
    length is misread elsewhere, so the timings drift in browsers. Not an error: the times are
    kept as uploaded.
    """
    last_end = max((row.end_ms for row in rows), default=0)
    if not track.duration_ms or last_end <= track.duration_ms + AUDIO_LENGTH_TOLERANCE_MS:
        return None
    return str(
        _(
            "Surah {surah}: the timings end at {end}s but the audio file is {duration}s long. The MP3 may "
            "lack a length header (Xing/Info): re-encode it or repair the header."
        ).format(surah=track.surah_number, end=_seconds(last_end), duration=_seconds(track.duration_ms))
    )


def _delete_all(model, track: RecitationSurahTrack) -> None:
    """Delete a track's word or sentence rows in one statement.

    Those tables keep no files and no history, so the per-row `post_delete` signals a normal
    delete sends (thousands of rows on a long surah) are skipped.
    """
    model.objects.filter(track=track)._raw_delete(model.objects.db)


def _replace_finer_timings(
    track: RecitationSurahTrack, parsed: ParsedTimingFile, ayah_times_changed: bool, *, words: bool
) -> int:
    """Replace one finer level of a track (words, or sentences) from an uploaded file.

    A file carrying the level replaces it wholesale. A file without it leaves the stored rows
    alone, unless an ayah's times changed: then they no longer line up and are dropped.
    Returns how many rows were written.
    """
    model = RecitationWordTiming if words else RecitationSentenceTiming
    rows = parsed.words if words else parsed.sentences
    if rows is None:
        if ayah_times_changed:
            _delete_all(model, track)
        return 0

    _delete_all(model, track)
    if words:
        objects = [
            RecitationWordTiming(
                track=track,
                ayah_key=row.ayah_key,
                order=row.order,
                position=row.position,
                text=row.text,
                start_ms=row.start_ms,
                end_ms=row.end_ms,
                confidence=row.confidence,
                repetition_type=row.repetition_type,
            )
            for row in rows
        ]
    else:
        objects = [
            RecitationSentenceTiming(
                track=track,
                index=index,
                start_ayah=row.start_ayah,
                end_ayah=row.end_ayah,
                text=row.text,
                start_ms=row.start_ms,
                end_ms=row.end_ms,
                confidence=row.confidence,
                repetition_type=row.repetition_type,
            )
            for index, row in enumerate(rows, start=1)
        ]
    model.objects.bulk_create(objects, batch_size=2000)
    return len(objects)
