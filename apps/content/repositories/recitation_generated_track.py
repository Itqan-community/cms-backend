from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from django.core.files import File
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from simple_history.utils import bulk_create_with_history

from apps.content.models import (
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationWordTiming,
)
from apps.content.repositories.bulk_history import bulk_create_deletion_history
from apps.content.repositories.recitation_quality import GENERATED_QUALITY_STATE_FIELDS
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.repositories.storage_key_locks import lock_storage_keys
from apps.core.uploads import recitation_draft_audio_key

if TYPE_CHECKING:
    from apps.content.services.admin.audio_probe import AudioProbe


@dataclass
class TimingsCopy:
    """What copying timings onto a generated track left to do after commit."""

    track: RecitationSurahTrack
    stale_files: list[str]


def generated_filename(source: RecitationSurahTrack, bitrate_kbps: int) -> str:
    """``<source stem>_<bitrate>kbps.mp3``, the stem cut short to fit ``original_filename``."""
    suffix = f"_{bitrate_kbps}kbps.mp3"
    limit = RecitationSurahTrack._meta.get_field("original_filename").max_length
    stem = (source.original_filename or f"{source.surah_number:03}.mp3").rsplit(".", 1)[0]
    return stem[: limit - len(suffix)] + suffix


def _shift(value: int, offset_ms: int, limit: int | None) -> int:
    shifted = max(0, value + offset_ms)
    return min(shifted, limit) if limit else shifted


def _shift_ayah(start_ms: int, end_ms: int, offset_ms: int, limit: int | None) -> tuple[int, int]:
    """Shift an ayah like ``_shift``, without letting it collapse to nothing at either end of the copy.

    An ayah shorter than the shift at the very start or end would be clamped to zero length,
    and the slicer refuses a track with one. Such an ayah keeps its length against that end instead.
    """
    start, end = _shift(start_ms, offset_ms, limit), _shift(end_ms, offset_ms, limit)
    length = end_ms - start_ms
    if end > start or length <= 0:
        return start, end
    if limit and start >= limit:
        return max(0, limit - length), limit
    return 0, min(length, limit) if limit else length


class RecitationGeneratedTrackRepository:
    def __init__(self) -> None:
        self.model = RecitationSurahTrack

    # Status and audio-field writes are queryset updates (as save_waveform_peaks): save() would
    # re-derive duration from the audio file, and a history row per status flip is noise.
    def set_generation_status(
        self, track_id: int, status: str, error: str = "", *, audio_name: str | None = None
    ) -> bool:
        """Store the job's outcome. With ``audio_name`` (the file the job read), only while the track
        still points at that file and the job still holds it (``running``): a job for audio that was
        replaced meanwhile must not overwrite the state of the job queued for the new audio."""
        qs = self.model.objects.filter(pk=track_id)
        if audio_name is not None:
            qs = qs.filter(audio_file=audio_name, generation_status=RecitationSurahTrack.GenerationStatus.RUNNING)
        return bool(qs.update(generation_status=status, generation_error=error, updated_at=timezone.now()))

    def take_lost_pending(self, cutoff) -> list[int]:
        """Draft tracks pending since before ``cutoff``, marked as re-queued now (so the next
        check waits again before sending another message)."""
        with transaction.atomic():
            ids = list(
                self.model.objects.filter(
                    is_published=False,
                    generation_status=RecitationSurahTrack.GenerationStatus.PENDING,
                    updated_at__lt=cutoff,
                )
                .select_for_update(skip_locked=True)
                .order_by("id")
                .values_list("id", flat=True)
            )
            self.model.objects.filter(pk__in=ids).update(updated_at=timezone.now())
        return ids

    def release_generation(self, track_id: int, *, audio_name: str | None) -> None:
        """Put a job that will be retried back to pending (running -> pending): a retry waiting in
        a long transcode queue must not look interrupted, and the retry claims it again. Only
        while the track still holds the file the job claimed, so the job of a replacement file
        is left alone."""
        qs = self.model.objects.filter(pk=track_id, generation_status=RecitationSurahTrack.GenerationStatus.RUNNING)
        if audio_name is not None:
            qs = qs.filter(audio_file=audio_name)
        qs.update(generation_status=RecitationSurahTrack.GenerationStatus.PENDING, updated_at=timezone.now())

    def claim_generation(self, track_id: int, audio_name: str) -> bool:
        """Take a pending job (pending -> running) for the track's current file; False when another
        job took it, it was cancelled, or the track's file changed (a duplicate or stale message)."""
        return bool(
            self.model.objects.filter(
                pk=track_id,
                is_published=False,
                audio_file=audio_name,
                generation_status=RecitationSurahTrack.GenerationStatus.PENDING,
            ).update(generation_status=RecitationSurahTrack.GenerationStatus.RUNNING, updated_at=timezone.now())
        )

    def fail_pending_generation(self, track_id: int, error: str, *, audio_name: str | None = None) -> None:
        """Mark the track failed with ``error`` if it is still waiting for its job (a job that started
        wins). With ``audio_name``, only while the track still points at that file."""
        qs = self.model.objects.filter(pk=track_id, generation_status=RecitationSurahTrack.GenerationStatus.PENDING)
        if audio_name is not None:
            qs = qs.filter(audio_file=audio_name)
        qs.update(
            generation_status=RecitationSurahTrack.GenerationStatus.FAILED,
            generation_error=error,
            updated_at=timezone.now(),
        )

    def requested_bitrates_in_flight(self, track_ids: list[int]) -> dict[int, list[int]]:
        """The bitrates asked for by those of ``track_ids`` whose copy job is pending or running."""
        return dict(
            self.model.objects.filter(
                pk__in=track_ids,
                generation_status__in=[
                    RecitationSurahTrack.GenerationStatus.PENDING,
                    RecitationSurahTrack.GenerationStatus.RUNNING,
                ],
            ).values_list("id", "generation_bitrates_kbps")
        )

    def request_generation(self, track_ids: list[int], bitrates_kbps: list[int]) -> int:
        """Mark source tracks as waiting for the generation job with these bitrates."""
        return self.model.objects.filter(pk__in=track_ids, generated_from__isnull=True).update(
            generation_status=RecitationSurahTrack.GenerationStatus.PENDING,
            generation_bitrates_kbps=bitrates_kbps,
            generation_error="",
            updated_at=timezone.now(),
        )

    def save_audio_fields(self, audio_name: str, probe: AudioProbe, sha256: str) -> bool:
        return RecitationTrackRepository().save_audio_fields(audio_name, probe, sha256)

    def get_or_create_generated_quality(
        self, source: RecitationQuality, bitrate_kbps: int, names: tuple[str, str]
    ) -> RecitationQuality:
        """The quality generated from ``source`` at ``bitrate_kbps``, created with the source's state if missing.

        Call inside a transaction: the source quality stays locked until commit, the lock a
        visibility change of the source takes too, so a copy is never created from a stale
        visibility nor missed by the change's propagation.
        """
        existing = RecitationQuality.objects.filter(generated_from=source, generated_bitrate_kbps=bitrate_kbps).first()
        if existing is not None:
            return existing
        source = RecitationQuality.objects.select_for_update().get(pk=source.pk)
        name_ar, name_en = names
        try:
            with transaction.atomic():
                return RecitationQuality.objects.create(
                    asset_id=source.asset_id,
                    name=name_ar,
                    name_ar=name_ar,
                    name_en=name_en,
                    generated_from=source,
                    generated_bitrate_kbps=bitrate_kbps,
                    **{field: getattr(source, field) for field in GENERATED_QUALITY_STATE_FIELDS},
                )
        except IntegrityError:
            # Two jobs of the same source quality raced to create it.
            return RecitationQuality.objects.get(generated_from=source, generated_bitrate_kbps=bitrate_kbps)

    def store_generated_track(
        self,
        *,
        source_id: int,
        bitrate_kbps: int,
        file_path: Path,
        probe: AudioProbe,
        sha256: str,
        offset_ms: int,
        quality_names: tuple[str, str],
        source_audio_name: str | None = None,
        stored_files: list[str] | None = None,
    ) -> TimingsCopy | None:
        """Store one transcoded copy as (or over) the draft generated track of ``source_id`` at ``bitrate_kbps``.

        Call inside ``transaction.atomic()``. ``source_id`` is a draft (B40) track: the copy is
        a draft too, published with its source quality's version. Returns None when the source
        was deleted meanwhile, or no longer points at ``source_audio_name`` (the file that was
        transcoded; a restore can change it): nothing is stored. Like an upload, the copy gets a new storage
        key, so a file a published row or a version still serves is never overwritten; the
        key's lock is held until the row points at it.
        """
        # The source quality first, then the track: creating a version locks them in that order.
        quality_id = (
            RecitationSurahTrack.objects.filter(pk=source_id, is_published=False)
            .values_list("quality_id", flat=True)
            .first()
        )
        if quality_id is None:
            return None
        list(RecitationQuality.objects.select_for_update().filter(pk=quality_id).values_list("pk", flat=True))
        source = (
            RecitationSurahTrack.objects.select_for_update(of=("self",))
            .select_related("quality")
            .filter(pk=source_id, is_published=False)
            .first()
        )
        if source is None or (source_audio_name is not None and source.audio_file.name != source_audio_name):
            return None
        quality = self.get_or_create_generated_quality(source.quality, bitrate_kbps, quality_names)
        key = recitation_draft_audio_key(source.asset_id, quality.id, source.surah_number)
        lock_storage_keys([key])

        existing = (
            RecitationSurahTrack.objects.select_for_update().filter(
                quality=quality, surah_number=source.surah_number, is_published=False
            )
        ).first()
        storage = RecitationSurahTrack._meta.get_field("audio_file").storage
        with open(file_path, "rb") as fh:
            name = storage.save(key, File(fh, name=key))
        if stored_files is not None:
            # The caller's to clean up if the transaction rolls back after this point.
            stored_files.append(name)

        values = {
            "audio_file": name,
            "original_filename": generated_filename(source, bitrate_kbps),
            "duration_ms": probe.duration_ms or source.duration_ms,
            "size_bytes": file_path.stat().st_size,
            "upload_finished_at": timezone.now(),
            "generated_from_id": source.id,
            "timing_offset_ms": offset_ms,
            "bitrate_kbps": probe.bitrate_kbps or bitrate_kbps,
            "sample_rate_hz": probe.sample_rate_hz,
            "channels": probe.channels,
            "sha256": sha256,
        }
        stale_files: list[str] = []
        if existing is not None:
            previous = existing.audio_file.name
            for field, value in values.items():
                setattr(existing, field, value)
            existing.save()
            track = existing
            if previous and previous != name:
                stale_files.append(previous)
        else:
            track = RecitationSurahTrack.objects.create(
                asset_id=source.asset_id, quality=quality, surah_number=source.surah_number, **values
            )

        copy = self.copy_timings(source, track)
        copy.stale_files.extend(stale_files)
        return copy

    def copy_timings(self, source: RecitationSurahTrack, generated: RecitationSurahTrack) -> TimingsCopy:
        """Replace ``generated``'s ayah, word and sentence timings with the source's, shifted by its offset.

        Both are draft rows (B40), which are never sliced. Times are clamped to [0, duration].
        Sliced files of the old ayah timings, if any, are returned for removal after commit.
        """
        offset = generated.timing_offset_ms
        limit = generated.duration_ms or None

        for finer in (RecitationWordTiming, RecitationSentenceTiming, RecitationTimingSource):
            finer.objects.filter(track_id=generated.id)._raw_delete(finer.objects.db)
        old_ayahs = list(RecitationAyahTiming.objects.filter(track_id=generated.id).order_by("id"))
        if old_ayahs:
            bulk_create_deletion_history(RecitationAyahTiming, old_ayahs)
            RecitationAyahTiming.objects.filter(track_id=generated.id)._raw_delete(RecitationAyahTiming.objects.db)
        stale_files = [t.audio_file.name for t in old_ayahs if t.audio_file]

        ayahs = []
        for t in RecitationAyahTiming.objects.filter(track_id=source.id).order_by("id"):
            start, end = _shift_ayah(t.start_ms, t.end_ms, offset, limit)
            ayahs.append(
                RecitationAyahTiming(
                    track_id=generated.id,
                    ayah_key=t.ayah_key,
                    start_ms=start,
                    end_ms=end,
                    duration_ms=max(0, end - start),
                    review_status=t.review_status,
                    reviewed_by_id=t.reviewed_by_id,
                    reviewed_at=t.reviewed_at,
                    confidence=t.confidence,
                )
            )
        bulk_create_with_history(ayahs, RecitationAyahTiming, batch_size=1000)

        RecitationWordTiming.objects.bulk_create(
            RecitationWordTiming(
                track_id=generated.id,
                ayah_key=w.ayah_key,
                order=w.order,
                position=w.position,
                text=w.text,
                start_ms=_shift(w.start_ms, offset, limit),
                end_ms=_shift(w.end_ms, offset, limit),
                confidence=w.confidence,
                repetition_type=w.repetition_type,
            )
            for w in RecitationWordTiming.objects.filter(track_id=source.id).order_by("id")
        )
        RecitationSentenceTiming.objects.bulk_create(
            RecitationSentenceTiming(
                track_id=generated.id,
                index=s.index,
                start_ayah=s.start_ayah,
                end_ayah=s.end_ayah,
                text=s.text,
                start_ms=_shift(s.start_ms, offset, limit),
                end_ms=_shift(s.end_ms, offset, limit),
                confidence=s.confidence,
                repetition_type=s.repetition_type,
            )
            for s in RecitationSentenceTiming.objects.filter(track_id=source.id).order_by("id")
        )
        timing_source = RecitationTimingSource.objects.filter(track_id=source.id).first()
        if timing_source is not None:
            timing_source.pk = None
            timing_source.id = None
            timing_source.track_id = generated.id
            timing_source._state.adding = True
            timing_source.save()

        # What was copied, so freezing a version can tell a timing sync that never ran.
        from apps.content.repositories.recitation_version import RecitationVersionRepository

        fingerprint = RecitationVersionRepository().timing_fingerprints([source.id])[source.id]
        self.model.objects.filter(pk=generated.id).update(copied_timings_fingerprint=fingerprint or "")
        return TimingsCopy(track=generated, stale_files=stale_files)

    def copies_with_stale_timings(
        self, source_fingerprints: dict[int, str | None]
    ) -> list[tuple[RecitationSurahTrack, RecitationSurahTrack]]:
        """(source, copy) draft pairs whose copy doesn't hold the source's current timings
        (``source_fingerprints``: source track id -> its timing fingerprint). Copies are row-locked."""
        if not source_fingerprints:
            return []
        copies = list(
            RecitationSurahTrack.objects.filter(generated_from_id__in=source_fingerprints, is_published=False)
            .select_for_update(of=("self",))
            .order_by("id")
        )
        stale = [c for c in copies if c.copied_timings_fingerprint != (source_fingerprints[c.generated_from_id] or "")]
        if not stale:
            return []
        sources = RecitationSurahTrack.objects.in_bulk({c.generated_from_id for c in stale})
        return [(sources[c.generated_from_id], c) for c in stale]

    def generated_tracks_of(self, source_ids: list[int], lock: bool = False) -> list[RecitationSurahTrack]:
        qs = RecitationSurahTrack.objects.filter(generated_from_id__in=source_ids).select_related("quality")
        if lock:
            qs = qs.select_for_update(of=("self",))
        return list(qs.order_by("id"))

    def source_ids_with_copies(self, *, track_ids: list[int] | None = None, quality_id: int | None = None) -> list[int]:
        """Source track ids (of these tracks, or of this quality) that have generated copies."""
        q = Q()
        if track_ids is not None:
            q &= Q(generated_from_id__in=track_ids)
        if quality_id is not None:
            q &= Q(generated_from__quality_id=quality_id)
        return sorted(
            set(
                RecitationSurahTrack.objects.filter(q, generated_from__isnull=False).values_list(
                    "generated_from_id", flat=True
                )
            )
        )
