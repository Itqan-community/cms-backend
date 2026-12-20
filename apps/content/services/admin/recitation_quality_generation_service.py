"""
Lower-bitrate copies of uploaded recitation audio ("generated qualities").

When a publisher opts in, each uploaded surah track is transcoded on the transcode worker
into the chosen MP3 bitrates. Each bitrate is its own quality of the same recitation
(``RecitationQuality.generated_from`` = the uploaded quality), holding one generated track
per source track (``RecitationSurahTrack.generated_from``). A target at or above the
source's bitrate is skipped: copies are never upscaled.

Timings: re-encoding can shift the audio by the encoder's padding (tens of ms). The shift is
measured by decoding the start of both files and cross-correlating their loudness envelopes;
the source's timings are copied onto the generated track with that offset added, and copied
again whenever the source's timings change.
"""

from __future__ import annotations

from datetime import timedelta
import logging
import operator
from pathlib import Path
import shutil
import tempfile
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import get_language, gettext_lazy as _

from apps.content.models import Asset, RecitationQuality, RecitationSurahTrack
from apps.content.repositories.generation_state import INTERRUPTED_ERROR, generation_in_progress
from apps.content.repositories.recitation_generated_track import RecitationGeneratedTrackRepository, TimingsCopy
from apps.content.services.admin.audio_probe import _run, file_sha256, probe_audio
from apps.content.services.admin.recitation_waveform_peaks_service import (
    RecitationWaveformPeaksService,
    after_audio_fields_changed,
)
from apps.content.services.recitation_quality_resolution import refuse_generated_quality
from apps.core.mixins.constants import QURAN_SURAHS
from apps.core.ninja_utils.errors import ItqanError

logger = logging.getLogger(__name__)

GENERATED_BITRATE_CHOICES_KBPS: tuple[int, ...] = (192, 128, 96, 64, 48, 32)
DEFAULT_GENERATED_BITRATES_KBPS: tuple[int, ...] = (128, 64, 32)

FFMPEG_TRANSCODE_TIMEOUT_SECONDS = 1_200
OFFSET_ANALYSIS_SECONDS = 60
OFFSET_MAX_SHIFT_MS = 200
# Below this normalized correlation the two envelopes don't line up well enough to trust a shift.
OFFSET_MIN_CORRELATION = 0.5
_ENVELOPE_SAMPLE_RATE = 8_000
_ENVELOPE_SAMPLES_PER_MS = _ENVELOPE_SAMPLE_RATE // 1_000


def resolve_generation_bitrates(
    asset: Asset,
    quality: RecitationQuality,
    enabled: bool | None = None,
    bitrates_kbps: list[int] | None = None,
) -> list[int]:
    """The bitrates to generate for an upload into ``quality``: the request's choice, else the asset's default.

    Returns an empty list when generation is off. Raises ``invalid_bitrate`` for a bitrate we don't offer.
    """
    if quality.generated_from_id:
        return []
    if enabled is None:
        enabled = asset.generate_lower_qualities
    if not enabled:
        return []
    chosen = bitrates_kbps if bitrates_kbps is not None else asset.generated_bitrates_kbps
    return validate_bitrates(chosen or list(DEFAULT_GENERATED_BITRATES_KBPS))


def validate_bitrates(bitrates_kbps: list[int]) -> list[int]:
    """Deduplicate and sort (highest first); refuse any bitrate outside GENERATED_BITRATE_CHOICES_KBPS."""
    invalid = [b for b in bitrates_kbps if b not in GENERATED_BITRATE_CHOICES_KBPS]
    if invalid:
        raise ItqanError(
            error_name="invalid_bitrate",
            message=_("Unsupported bitrate(s): {invalid}. Choose from {choices} kbps.").format(
                invalid=", ".join(str(b) for b in invalid),
                choices=", ".join(str(b) for b in GENERATED_BITRATE_CHOICES_KBPS),
            ),
            status_code=400,
        )
    return sorted(set(bitrates_kbps), reverse=True)


def refuse_upscales(bitrates_kbps: list[int], track_bitrates_kbps: list[int | None]) -> None:
    """Refuse a bitrate at or above every track's bitrate: no track could be copied at it.

    An unmeasured track (null) might be higher, so while any is unmeasured every bitrate is
    allowed (the job probes the file and skips an upscale). A bitrate between two tracks'
    bitrates stays allowed: the lower track is skipped for it (``skipped_upscale``)."""
    measured = [b for b in track_bitrates_kbps if b]
    if not measured or len(measured) < len(track_bitrates_kbps):
        return
    highest = max(measured)
    too_high = [b for b in bitrates_kbps if b >= highest]
    if too_high:
        raise ItqanError(
            error_name="invalid_bitrate",
            message=_("Bitrate(s) {invalid} kbps are not lower than the uploaded audio ({source} kbps).").format(
                invalid=", ".join(str(b) for b in too_high), source=highest
            ),
            status_code=400,
        )


def surah_display_name(surah_number: int) -> str:
    """The surah's name in the active language ("Al-Mulk" / "الملك"), as format_issue_context does."""
    meta = QURAN_SURAHS.get(surah_number)
    if meta is None:
        return str(surah_number)
    return meta["name"] if (get_language() or "").startswith("ar") else meta["name_en"]


def generation_error_message(error_name: str, surah_number: int) -> str:
    """The stored generation error code as a message naming the surah, in the active language; "" for none."""
    if not error_name:
        return ""
    surah = surah_display_name(surah_number)
    messages = {
        "source_audio_missing": _("The audio file of {surah} is missing from storage, so no copies were made."),
        "transcode_failed": _("ffmpeg could not process the audio file of {surah}."),
        "ffmpeg_unavailable": _("ffmpeg is not installed on the server, so the copies of {surah} could not be made."),
        "storage_error": _("The copies of {surah} could not be saved. Try again."),
        "queue_unavailable": _("The copies of {surah} could not be queued. Try again."),
        INTERRUPTED_ERROR: _("Making the copies of {surah} was interrupted. Try again."),
    }
    return str(messages.get(error_name, _("Making the copies of {surah} failed."))).format(surah=surah)


def dispatch_generation(track_id: int) -> None:
    """Queue the generation job of one track.

    When the queue can't take it, a track still waiting for that job is marked failed
    ("queue_unavailable"), so the portal offers a retry instead of showing it pending forever.
    """
    from apps.content.tasks import generate_track_qualities_task

    try:
        generate_track_qualities_task.delay(track_id)
    except Exception:
        logger.exception(f"Failed to queue generate_track_qualities_task [track_id={track_id}]")
        RecitationGeneratedTrackRepository().fail_pending_generation(track_id, "queue_unavailable")


# A job still pending this long after its request (or last re-queue) while the transcode queue
# is empty lost its message: the process that committed the request died before queuing it.
LOST_PENDING_AFTER = timedelta(minutes=15)


def transcode_queue_waiting() -> int | None:
    """Messages waiting in the transcode queue; None when the broker can't tell."""
    from celery import current_app

    try:
        with current_app.connection_for_read() as conn:
            return conn.default_channel.queue_declare(
                queue=settings.RECITATION_TRANSCODE_QUEUE, passive=True
            ).message_count
    except Exception:
        logger.warning("Could not read the transcode queue length", exc_info=True)
        return None


def requeue_lost_generation_jobs() -> int:
    """Queue again the jobs whose message was lost; return how many.

    Only when the transcode queue is empty, so a job merely waiting its turn isn't sent twice.
    A message the worker already took but hasn't started can still be duplicated: jobs claim
    their track (pending -> running), so the second one does nothing.
    """
    if transcode_queue_waiting() != 0:
        return 0
    track_ids = RecitationGeneratedTrackRepository().take_lost_pending(timezone.now() - LOST_PENDING_AFTER)
    for track_id in track_ids:
        dispatch_generation(track_id)
    if track_ids:
        logger.warning(f"Re-queued lost generation jobs [track_ids={track_ids}]")
    return len(track_ids)


def generated_quality_names(source: RecitationQuality, bitrate_kbps: int) -> tuple[str, str]:
    """(name_ar, name_en) of the quality generated from ``source`` at ``bitrate_kbps``."""
    if source.is_default:
        return f"{bitrate_kbps} كيلوبت/ث", f"{bitrate_kbps} kbps"
    limit = RecitationQuality._meta.get_field("name").max_length
    suffix_ar, suffix_en = f" · {bitrate_kbps} كيلوبت/ث", f" · {bitrate_kbps} kbps"
    name_ar = (source.name_ar or source.name)[: limit - len(suffix_ar)]
    name_en = (source.name_en or source.name)[: limit - len(suffix_en)]
    return f"{name_ar}{suffix_ar}", f"{name_en}{suffix_en}"


def best_envelope_shift(reference: list[float], other: list[float], max_shift: int) -> tuple[int, float]:
    """The shift (in envelope steps) that best lines ``other`` up with ``reference``, and its correlation.

    A positive shift means ``other`` lags: its sound comes ``shift`` steps later than in
    ``reference``. The correlation is normalized to [-1, 1]; 0 for silent input.
    """
    n = min(len(reference), len(other))
    if n <= 2 * max_shift:
        return 0, 0.0
    ref_mean = sum(reference[:n]) / n
    oth_mean = sum(other[:n]) / n
    ref = [v - ref_mean for v in reference[:n]]
    oth = [v - oth_mean for v in other[:n]]

    # Compare the same middle window of the reference against shifted windows of the other.
    window = ref[max_shift : n - max_shift]
    ref_energy = sum(map(operator.mul, window, window))
    if ref_energy <= 0:
        return 0, 0.0

    best_shift, best_score = 0, float("-inf")
    for shift in range(-max_shift, max_shift + 1):
        candidate = oth[max_shift + shift : n - max_shift + shift]
        energy = sum(map(operator.mul, candidate, candidate))
        if energy <= 0:
            continue
        score = sum(map(operator.mul, window, candidate)) / (ref_energy * energy) ** 0.5
        if score > best_score:
            best_shift, best_score = shift, score
    if best_score == float("-inf"):
        return 0, 0.0
    return best_shift, best_score


def transcode_mp3(source: Path, target: Path, bitrate_kbps: int) -> None:
    """Encode ``source`` to a constant-bitrate MP3 (LAME), keeping its tags, on one thread."""
    _run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-map",
            "0:a:0",
            "-map_metadata",
            "0",
            "-c:a",
            "libmp3lame",
            "-b:a",
            f"{bitrate_kbps}k",
            "-threads",
            "1",
            "-y",
            str(target),
        ],
        FFMPEG_TRANSCODE_TIMEOUT_SECONDS,
        f"ffmpeg transcode to {bitrate_kbps} kbps",
    )


def decode_envelope(path: Path, seconds: int = OFFSET_ANALYSIS_SECONDS) -> list[float]:
    """Mean absolute amplitude per millisecond of the first ``seconds`` of ``path`` (mono, 8 kHz)."""
    from array import array
    import sys

    with tempfile.TemporaryDirectory(prefix="genq-env-") as tmp:
        pcm_path = Path(tmp) / "env.pcm"
        _run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(path),
                "-t",
                str(seconds),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(_ENVELOPE_SAMPLE_RATE),
                "-f",
                "s16le",
                "-y",
                str(pcm_path),
            ],
            FFMPEG_TRANSCODE_TIMEOUT_SECONDS,
            f"ffmpeg envelope decode of {path.name}",
        )
        samples = array("h")
        data = pcm_path.read_bytes()
        samples.frombytes(data[: len(data) - len(data) % 2])
    if sys.byteorder == "big":
        samples.byteswap()
    step = _ENVELOPE_SAMPLES_PER_MS
    return [sum(map(abs, samples[i : i + step])) / step for i in range(0, len(samples) - step + 1, step)]


def measure_offset_ms(source: Path, copy: Path) -> int:
    """How many ms later the copy's audio starts than the source's (encoder padding); 0 when unclear."""
    shift, score = best_envelope_shift(decode_envelope(source), decode_envelope(copy), OFFSET_MAX_SHIFT_MS)
    if score < OFFSET_MIN_CORRELATION:
        logger.warning(f"Timing offset unclear, using 0 [correlation={score:.2f}]")
        return 0
    return shift


class RecitationQualityGenerationService:
    """Make the lower-bitrate copies of one uploaded track and keep their timings in step."""

    def __init__(self, repository: RecitationGeneratedTrackRepository | None = None) -> None:
        self.repository = repository or RecitationGeneratedTrackRepository()

    def generate_for_track(self, track_id: int) -> dict[str, Any]:
        """Transcode the track into each requested bitrate below its own and store each copy.

        Marks the source ``running`` while working, then ``done`` (copies made), ``skipped``
        (every target was at or above the source bitrate) or ``failed`` with the reason
        (``unexpected_error`` for an exception that is not an ItqanError, re-raised).
        A storage error is re-raised for the task to retry, leaving the status as it is.
        """
        try:
            track = RecitationSurahTrack.objects.select_related("quality").get(pk=track_id)
        except RecitationSurahTrack.DoesNotExist as exc:
            raise ItqanError(
                error_name="track_not_found",
                message=_("Recitation track {track_id} not found.").format(track_id=track_id),
                status_code=404,
            ) from exc

        result: dict[str, Any] = {"track_id": track.id, "asset_id": track.asset_id, "generated": [], "skipped": []}
        # Copies are made from the draft upload (B40) and published with the source's version.
        if track.is_published or track.generated_from_id or track.quality.generated_from_id or not track.audio_file:
            return result
        bitrates = list(track.generation_bitrates_kbps or [])
        if not bitrates:
            return result

        # Claimed against the file being read: a duplicate message, or one for audio a restore
        # has replaced since, finds nothing to claim and does nothing.
        audio_name = track.audio_file.name
        if not self.repository.claim_generation(track.id, audio_name):
            logger.info(f"Generation job not pending for this file, skipping [track_id={track.id}]")
            return result
        temp_dir: Path | None = None
        try:
            temp_dir = Path(tempfile.mkdtemp(prefix="generated-qualities-"))
            source_path = temp_dir / "source.mp3"
            RecitationWaveformPeaksService._download_audio(track, source_path)
            source_probe = probe_audio(source_path)
            if self.repository.save_audio_fields(audio_name, source_probe, file_sha256(source_path)):
                after_audio_fields_changed(track)

            for bitrate in bitrates:
                if not source_probe.bitrate_kbps or bitrate >= source_probe.bitrate_kbps:
                    result["skipped"].append(bitrate)
                    continue
                copy_path = temp_dir / f"{bitrate}.mp3"
                transcode_mp3(source_path, copy_path, bitrate)
                copy_probe = probe_audio(copy_path)
                offset_ms = measure_offset_ms(source_path, copy_path)
                sha256 = file_sha256(copy_path)
                stored_files: list[str] = []
                try:
                    with transaction.atomic():
                        copy = self.repository.store_generated_track(
                            source_id=track.id,
                            bitrate_kbps=bitrate,
                            file_path=copy_path,
                            probe=copy_probe,
                            sha256=sha256,
                            offset_ms=offset_ms,
                            quality_names=generated_quality_names(track.quality, bitrate),
                            source_audio_name=audio_name,
                            stored_files=stored_files,
                        )
                        if copy is None:
                            logger.info(
                                f"Source track deleted or its audio replaced while generating, stopping "
                                f"[track_id={track.id}]"
                            )
                            return result
                        schedule_after_timings_copy(copy, peaks=True)
                except (ClientError, BotoCoreError, OSError) as exc:
                    _clean_up_after_rollback(stored_files)
                    logger.warning("Failed to store generated copy of track %s", track.id, exc_info=True)
                    raise ItqanError(
                        error_name="storage_error",
                        message=_("Failed to store a generated copy of track {track_id}.").format(track_id=track.id),
                        status_code=503,
                    ) from exc
                except BaseException:
                    _clean_up_after_rollback(stored_files)
                    raise
                result["generated"].append({"bitrate_kbps": bitrate, "track_id": copy.track.id, "offset_ms": offset_ms})
        except ItqanError as exc:
            if exc.error_name != "storage_error":
                self.mark_failed(track.id, exc.error_name, audio_name=audio_name)
            else:
                # For the task's retry: its release or failure applies only to the file claimed here.
                exc.extra = {**(exc.extra or {}), "audio_name": audio_name}
            raise
        except Exception:
            # Anything unforeseen (a full disk, a time limit): store it, or the track stays
            # "running" and no retry would take it.
            self.mark_failed(track.id, "unexpected_error", audio_name=audio_name)
            raise
        finally:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)

        status = (
            RecitationSurahTrack.GenerationStatus.DONE
            if result["generated"]
            else RecitationSurahTrack.GenerationStatus.SKIPPED
        )
        self.repository.set_generation_status(track.id, status, audio_name=audio_name)
        logger.info(
            f"Generated qualities [track_id={track.id}, asset_id={track.asset_id}, "
            f"generated={[g['bitrate_kbps'] for g in result['generated']]}, skipped={result['skipped']}]"
        )
        return result

    def request_for_tracks(
        self, track_ids: list[int], publisher_q: Q, bitrates_kbps: list[int] | None = None
    ) -> dict[str, int]:
        """Queue (again) the generation job for uploaded tracks: a retry after a failure, or existing tracks.

        Every id must name an uploaded (not generated) track in the caller's scope, or nothing is
        queued. ``bitrates_kbps`` None uses each recitation's default. Tracks whose job is already
        pending or running are left alone.
        """
        unique_ids = list(dict.fromkeys(track_ids))
        with transaction.atomic():
            tracks = list(
                RecitationSurahTrack.objects.filter(publisher_q, id__in=unique_ids, is_published=False)
                .filter(generated_from__isnull=True, quality__generated_from__isnull=True)
                .select_related("asset")
                .select_for_update(of=("self",))
            )
            if not unique_ids or len(tracks) != len(unique_ids):
                raise ItqanError(
                    error_name="track_not_found",
                    message=_("Some track IDs are invalid, generated copies, or do not exist."),
                    status_code=400,
                )
            by_bitrates: dict[tuple[int, ...], list[int]] = {}
            skipped = 0
            for track in tracks:
                if generation_in_progress(track.generation_status, track.updated_at):
                    skipped += 1
                    continue
                chosen = bitrates_kbps if bitrates_kbps is not None else track.asset.generated_bitrates_kbps
                bitrates = validate_bitrates(chosen or list(DEFAULT_GENERATED_BITRATES_KBPS))
                by_bitrates.setdefault(tuple(bitrates), []).append(track.id)
            queued_ids: list[int] = []
            for bitrates, ids in by_bitrates.items():
                self.repository.request_generation(ids, list(bitrates))
                queued_ids.extend(ids)
            for track_id in queued_ids:
                transaction.on_commit(lambda t=track_id: dispatch_generation(t), robust=True)
        return {"queued": len(queued_ids), "skipped_in_progress": skipped}

    def request_for_quality(
        self, asset_id: int, quality_slug: str, bitrates_kbps: list[int], dry_run: bool = False
    ) -> dict[str, Any]:
        """Queue the missing lower-bitrate copies of every uploaded track of one quality.

        Each track gets only the bitrates it has no copy of yet, minus those at or above its
        own bitrate when that is known (the job skips the rest after probing). Tracks whose job
        is pending or running are left alone, so running this twice queues nothing new.
        ``dry_run`` returns the same counts without queuing, for the portal's confirmation.
        """
        bitrates = validate_bitrates(bitrates_kbps)
        quality = RecitationQuality.objects.filter(asset_id=asset_id, slug=quality_slug).first()
        if quality is None:
            raise ItqanError(
                error_name="quality_not_found",
                message=_("Quality with slug {slug} not found.").format(slug=quality_slug),
                status_code=404,
            )
        refuse_generated_quality(quality)

        counts = {"queued": 0, "skipped_in_progress": 0, "skipped_existing": 0, "skipped_upscale": 0}
        with transaction.atomic():
            sources = RecitationSurahTrack.objects.filter(
                quality=quality, is_published=False, generated_from__isnull=True
            ).exclude(audio_file="")
            if not dry_run:
                sources = sources.select_for_update()
            rows = list(
                sources.order_by("surah_number").values_list("id", "bitrate_kbps", "generation_status", "updated_at")
            )
            existing = set(
                RecitationSurahTrack.objects.filter(
                    generated_from__quality=quality, quality__generated_bitrate_kbps__in=bitrates
                ).values_list("generated_from_id", "quality__generated_bitrate_kbps")
            )
            refuse_upscales(bitrates, [row[1] for row in rows])
            by_bitrates: dict[tuple[int, ...], list[int]] = {}
            for track_id, track_bitrate, status, updated_at in rows:
                if generation_in_progress(status, updated_at):
                    counts["skipped_in_progress"] += 1
                    continue
                missing = [b for b in bitrates if (track_id, b) not in existing]
                if not missing:
                    counts["skipped_existing"] += 1
                    continue
                wanted = [b for b in missing if not track_bitrate or b < track_bitrate]
                if not wanted:
                    counts["skipped_upscale"] += 1
                    continue
                by_bitrates.setdefault(tuple(wanted), []).append(track_id)
            queued_ids = [track_id for ids in by_bitrates.values() for track_id in ids]
            counts["queued"] = len(queued_ids)
            if not dry_run:
                for wanted, ids in by_bitrates.items():
                    self.repository.request_generation(ids, list(wanted))
                for track_id in queued_ids:
                    transaction.on_commit(lambda t=track_id: dispatch_generation(t), robust=True)
        return {**counts, "dry_run": dry_run}

    def mark_failed(self, track_id: int, error_name: str, *, audio_name: str | None = None) -> None:
        """Store the failure as its error code; the portal words it in the reader's language.
        With ``audio_name``, only while the job still holds that file (see set_generation_status)."""
        self.repository.set_generation_status(
            track_id, RecitationSurahTrack.GenerationStatus.FAILED, error_name[:500], audio_name=audio_name
        )

    def sync_timings(self, source_track_ids: list[int]) -> int:
        """Copy each source's current timings onto its generated tracks; return how many were updated."""
        updated = 0
        for source_id in source_track_ids:
            with transaction.atomic():
                source = (
                    RecitationSurahTrack.objects.select_for_update(of=("self",))
                    .filter(pk=source_id, is_published=False)
                    .first()
                )
                if source is None:
                    continue
                for generated in self.repository.generated_tracks_of([source_id], lock=True):
                    schedule_after_timings_copy(self.repository.copy_timings(source, generated), peaks=False)
                    updated += 1
        return updated


def _clean_up_after_rollback(stored_files: list[str]) -> None:
    """A copy's transaction rolled back after its file was stored: no row names that file now.
    The cleanup is reference-checked, so a file some row does name is kept."""
    from apps.content.tasks import delete_recitation_track_files_task

    if stored_files:
        try:
            delete_recitation_track_files_task.delay(sorted(stored_files))
        except Exception:
            logger.exception(f"Failed to queue the cleanup of rolled-back copies [files={stored_files}]")


def schedule_after_timings_copy(copy: TimingsCopy, *, peaks: bool) -> None:
    """After commit: hand replaced files to the reference-checked cleanup, compute the copy's waveform.

    Call inside the transaction that copied the timings. The copy is a draft (B40): nothing
    served changes, so there is no export to rebuild and no cache to clear until a publish.
    """
    from apps.content.tasks import compute_track_waveform_peaks_task, queue_recitation_track_files_cleanup

    track_id = copy.track.id
    queue_recitation_track_files_cleanup(copy.stale_files)
    if peaks:
        transaction.on_commit(lambda: compute_track_waveform_peaks_task.delay(track_id), robust=True)


def schedule_generated_timings_sync(*, track_ids: list[int] | None = None, quality_id: int | None = None) -> None:
    """After commit, copy the changed source timings onto their generated tracks (when any exist).

    Call inside the transaction that changed the timings of ``track_ids`` or of every track of ``quality_id``.
    """
    from apps.content.tasks import sync_generated_timings_task

    source_ids = RecitationGeneratedTrackRepository().source_ids_with_copies(track_ids=track_ids, quality_id=quality_id)
    if source_ids:
        transaction.on_commit(lambda: sync_generated_timings_task.delay(source_ids), robust=True)
