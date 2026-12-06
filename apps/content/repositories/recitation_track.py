from __future__ import annotations

from datetime import datetime

from django.core.files.base import ContentFile
from django.db.models import Q
from django.utils import timezone

from apps.content.models import RecitationSurahTrack


class RecitationTrackRepository:
    def __init__(self) -> None:
        self.model = RecitationSurahTrack

    def get_recitation_tracks_surah_numbers_by_quality_id(self, quality_id: int) -> set[int]:
        """
        Return the surah numbers already uploaded into the given quality.

        Scoped to the quality rather than the asset: the same surah legitimately
        exists once per variant, so an asset-wide check would wrongly report a
        surah as already uploaded when only a *different* variant has it.
        """
        return set(self.model.objects.filter(quality_id=quality_id).values_list("surah_number", flat=True))

    def get_recitation_tracks_by_ids(
        self, track_ids: list[int], publisher_q: Q | None = None
    ) -> list[RecitationSurahTrack]:
        """Return tracks whose IDs are in track_ids, optionally scoped by publisher membership via the parent asset."""
        qs = self.model.objects.filter(id__in=track_ids)
        if publisher_q is not None:
            qs = qs.filter(publisher_q)
        return list(qs)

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
    ) -> RecitationSurahTrack:
        """Persist a new RecitationSurahTrack row and return it."""
        return self.model.objects.create(
            asset_id=asset_id,
            quality_id=quality_id,
            surah_number=surah_number,
            audio_file=audio_file,
            original_filename=original_filename,
            duration_ms=duration_ms,
            size_bytes=size_bytes,
            upload_finished_at=upload_finished_at,
        )

    def delete_recitation_tracks(self, tracks: list[RecitationSurahTrack]) -> None:
        """Delete tracks one by one (triggering model signals and mixins)."""
        for track in tracks:
            track.delete()

    def save_waveform_peaks(self, track: RecitationSurahTrack, peaks: bytes) -> None:
        """Replace the track's stored waveform peaks with ``peaks``.

        Written with a queryset update rather than ``track.save()``: the model's save()
        re-derives duration from the audio file when it is 0, which would download the
        whole MP3 again just to store a side file.
        """
        field = track.waveform_peaks
        previous = field.name
        name = field.storage.save(field.field.generate_filename(track, "waveform_peaks.bin"), ContentFile(peaks))
        self.model.objects.filter(pk=track.pk).update(waveform_peaks=name, updated_at=timezone.now())
        track.waveform_peaks.name = name
        if previous and previous != name:
            field.storage.delete(previous)

    def track_exists(self, *, asset_id: int, quality_id: int, surah_number: int) -> bool:
        return self.model.objects.filter(asset_id=asset_id, quality_id=quality_id, surah_number=surah_number).exists()

    def audio_file_in_use(self, name: str) -> bool:
        """Whether any track stores ``name`` as its audio file."""
        return self.model.objects.filter(audio_file=name).exists()

    def get_track_ids_for_waveform_peaks(self, only_missing: bool = True) -> list[int]:
        """Track ids with an audio file, optionally only those whose peaks are not computed yet."""
        qs = self.model.objects.exclude(audio_file="")
        if only_missing:
            qs = qs.filter(waveform_peaks="")
        return list(qs.order_by("id").values_list("id", flat=True))
