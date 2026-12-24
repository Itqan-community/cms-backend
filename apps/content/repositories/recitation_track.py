from __future__ import annotations

from datetime import datetime

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.content.models import (
    AssetVersion,
    RecitationAyahTiming,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationVersionTrack,
    RecitationWordTiming,
)
from apps.content.repositories.bulk_history import bulk_create_deletion_history
from apps.content.repositories.storage_deletion import StorageDeletionRepository
from apps.content.repositories.storage_key_locks import lock_storage_keys
from apps.content.services.admin.audio_probe import AudioProbe


class RecitationTrackRepository:
    def __init__(self) -> None:
        self.model = RecitationSurahTrack

    def get_recitation_tracks_surah_numbers_by_quality_id(self, quality_id: int) -> set[int]:
        """
        Return the surah numbers already uploaded into the given quality's draft.

        Scoped to the quality rather than the asset: the same surah legitimately
        exists once per variant, so an asset-wide check would wrongly report a
        surah as already uploaded when only a *different* variant has it.
        """
        return set(
            self.model.objects.filter(quality_id=quality_id, is_published=False).values_list("surah_number", flat=True)
        )

    def get_recitation_tracks_by_ids(
        self, track_ids: list[int], publisher_q: Q | None = None, lock: bool = False
    ) -> list[RecitationSurahTrack]:
        """
        Return draft tracks whose IDs are in track_ids, optionally scoped by publisher membership via the
        parent asset. Published rows are never edited directly (B40): only publishing a version changes them.

        ``lock`` takes a row lock on the tracks (inside a transaction), so two deletes of the
        same tracks can't both write their history.
        """
        qs = self.model.objects.filter(id__in=track_ids, is_published=False).select_related("quality")
        if publisher_q is not None:
            qs = qs.filter(publisher_q)
        if lock:
            qs = qs.select_for_update(of=("self",))
        return list(qs)

    def get_uploaded_track_audio(self, asset_ids: list[int] | None = None) -> list[tuple[int, int, int, int, str]]:
        """(track id, asset id, quality id, surah number, audio file name) of every uploaded track with audio.

        Generated lower-bitrate copies are left out: ffmpeg writes them with a length header. Their published rows
        lose the link to the source track, so they are told by their quality.
        """
        tracks = RecitationSurahTrack.objects.filter(
            generated_from__isnull=True, quality__generated_from__isnull=True
        ).exclude(audio_file="")
        if asset_ids:
            tracks = tracks.filter(asset_id__in=asset_ids)
        return list(
            tracks.order_by("asset_id", "quality_id", "surah_number", "id").values_list(
                "id", "asset_id", "quality_id", "surah_number", "audio_file"
            )
        )

    def get_generated_tracks_of(self, source_ids: list[int], exclude_ids: list[int]) -> list[RecitationSurahTrack]:
        """The generated copies of ``source_ids`` (row-locked; call inside a transaction), minus ``exclude_ids``."""
        if not source_ids:
            return []
        return list(
            self.model.objects.filter(generated_from_id__in=source_ids)
            .exclude(id__in=exclude_ids)
            .select_related("quality")
            .select_for_update(of=("self",))
        )

    def create_recitation_track(
        self,
        asset_id: int,
        quality_id: int,
        surah_number: int,
        audio_file: str,
        original_filename: str | None = None,
        duration_ms: int = 0,
        size_bytes: int = 0,
        upload_finished_at: datetime | None = None,
        generation_bitrates_kbps: list[int] | None = None,
    ) -> RecitationSurahTrack:
        """Persist a new RecitationSurahTrack row and return it.

        ``generation_bitrates_kbps`` marks it as waiting for its lower-bitrate copies.
        """
        return self.model.objects.create(
            asset_id=asset_id,
            quality_id=quality_id,
            surah_number=surah_number,
            audio_file=audio_file,
            original_filename=original_filename,
            duration_ms=duration_ms,
            size_bytes=size_bytes,
            upload_finished_at=upload_finished_at,
            generation_bitrates_kbps=list(generation_bitrates_kbps or []),
            generation_status=(
                RecitationSurahTrack.GenerationStatus.PENDING
                if generation_bitrates_kbps
                else RecitationSurahTrack.GenerationStatus.NONE
            ),
        )

    def delete_recitation_tracks(self, tracks: list[RecitationSurahTrack], *, defer_slices: bool = False) -> list[str]:
        """
        Delete ``tracks`` with their ayah, word and sentence timings; return their storage names.

        ``defer_slices`` (published rows replaced or withdrawn): their ayah slices are not
        returned but kept for ``REPLACED_SLICE_RETENTION``, since apps may still hold their URLs.

        A full quality is 114 tracks and ~6,200 ayah timings. Deleting them through the ORM
        fires the per-row ``post_delete`` signals (one audit insert and one storage call each),
        which takes minutes. Rows are raw-deleted instead, the history tombstones are written
        in bulk, and the caller removes the returned files once the transaction commits.
        """
        track_ids = [track.id for track in tracks]
        if not track_ids:
            return []

        # No files and no history on these: a raw delete skips the per-row signals.
        for finer in (RecitationWordTiming, RecitationSentenceTiming, RecitationTimingSource):
            finer.objects.filter(track_id__in=track_ids)._raw_delete(finer.objects.db)

        timings = list(RecitationAyahTiming.objects.filter(track_id__in=track_ids).order_by("id"))
        bulk_create_deletion_history(RecitationAyahTiming, timings)
        bulk_create_deletion_history(self.model, tracks)
        RecitationAyahTiming.objects.filter(track_id__in=track_ids)._raw_delete(RecitationAyahTiming.objects.db)
        self.model.objects.filter(id__in=track_ids)._raw_delete(self.model.objects.db)

        slice_names = [timing.audio_file.name for timing in timings if timing.audio_file]
        if defer_slices:
            StorageDeletionRepository().defer(slice_names)
            slice_names = []
        file_names = slice_names
        for track in tracks:
            file_names.extend(f.name for f in (track.audio_file, track.waveform_peaks) if f)
        return file_names

    def get_file_names_in_use(self, names: list[str]) -> set[str]:
        """The subset of ``names`` that a track (draft or published), an ayah timing or a
        recitation version still stores (B40: they share audio files), or that an export
        row names again (a withdrawn JSON export written again)."""
        in_use = set(self.model.objects.filter(audio_file__in=names).values_list("audio_file", flat=True))
        in_use |= set(RecitationVersionTrack.objects.filter(audio_name__in=names).values_list("audio_name", flat=True))
        in_use |= set(self.model.objects.filter(waveform_peaks__in=names).values_list("waveform_peaks", flat=True))
        in_use |= set(RecitationAyahTiming.objects.filter(audio_file__in=names).values_list("audio_file", flat=True))
        in_use |= set(AssetVersion.objects.filter(file_url__in=names).values_list("file_url", flat=True))
        return in_use

    def save_waveform_peaks(self, track: RecitationSurahTrack, peaks: bytes) -> None:
        """Replace the track's stored waveform peaks with ``peaks``.

        Written with a queryset update rather than ``track.save()``: the model's save()
        re-derives duration from the audio file when it is 0, which would download the
        whole MP3 again just to store a side file.
        """
        field = track.waveform_peaks
        previous = field.name
        target = field.field.generate_filename(track, "waveform_peaks.bin")
        # The key is fixed per quality and surah: hold its lock until the row points at the
        # new file, so a cleanup of a deleted track's peaks can't remove it in between.
        with transaction.atomic():
            lock_storage_keys([target])
            name = field.storage.save(target, ContentFile(peaks))
            self.model.objects.filter(pk=track.pk).update(waveform_peaks=name, updated_at=timezone.now())
        track.waveform_peaks.name = name
        if previous and previous != name:
            field.storage.delete(previous)

    def get_draft_track_audio(self, *, asset_id: int, quality_id: int, surah_number: int) -> tuple[int, str] | None:
        """The (id, stored audio name) of the quality's draft track for ``surah_number``, if there is one."""
        return (
            self.model.objects.filter(
                asset_id=asset_id, quality_id=quality_id, surah_number=surah_number, is_published=False
            )
            .values_list("id", "audio_file")
            .first()
        )

    def lock_draft_track_audio(self, track_id: int, *, asset_id: int, quality_id: int, surah_number: int) -> str | None:
        """Row-lock draft track ``track_id`` if it is still that surah's draft; return its stored audio name.

        Call inside a transaction; None when the track is gone or no longer in that slot.
        """
        return (
            self.model.objects.select_for_update(of=("self",))
            .filter(
                pk=track_id, asset_id=asset_id, quality_id=quality_id, surah_number=surah_number, is_published=False
            )
            .values_list("audio_file", flat=True)
            .first()
        )

    def track_exists(self, *, asset_id: int, quality_id: int, surah_number: int) -> bool:
        """Whether the quality's draft already has a track for this surah."""
        return self.model.objects.filter(
            asset_id=asset_id, quality_id=quality_id, surah_number=surah_number, is_published=False
        ).exists()

    def get_track_ids_missing_audio_fields(self) -> list[int]:
        """One track id per audio file whose Marqoom audio fields (sha256, bitrate...) are not filled yet.

        Draft and published rows share files (B40) and measuring one row fills every row of its
        file, so each file is read once.
        """
        return sorted(
            self.model.objects.exclude(audio_file="")
            .filter(sha256="")
            .order_by("audio_file", "id")
            .distinct("audio_file")
            .values_list("id", flat=True)
        )

    def save_audio_fields(self, audio_name: str, probe: AudioProbe, sha256: str) -> bool:
        """Store the measured audio fields of the file ``audio_name`` on every row pointing at it
        (draft and published rows share files, B40); return whether any of them changed.

        Keyed by the file that was measured, not by a track: a restore can point the track at
        another file while it is being measured."""
        if not audio_name:
            return False
        values = {
            "bitrate_kbps": probe.bitrate_kbps,
            "sample_rate_hz": probe.sample_rate_hz,
            "channels": probe.channels,
            "sha256": sha256,
        }
        return bool(self.model.objects.filter(audio_file=audio_name).exclude(**values).update(**values))

    def get_track_ids_for_waveform_peaks(self, only_missing: bool = True) -> list[int]:
        """Draft track ids with an audio file (peaks are for the editor, which edits drafts),
        optionally only those whose peaks are not computed yet."""
        qs = self.model.objects.filter(is_published=False).exclude(audio_file="")
        if only_missing:
            qs = qs.filter(waveform_peaks="")
        return list(qs.order_by("id").values_list("id", flat=True))
