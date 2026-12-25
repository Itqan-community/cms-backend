from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import logging
import re
from tempfile import TemporaryFile
import time
from typing import Any
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.content.repositories.recitation_quality import RecitationQualityRepository
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.repositories.recitation_version import RecitationVersionRepository
from apps.content.repositories.storage_key_locks import lock_storage_keys
from apps.content.services.mp3_length_header import (
    AUDIO_HEAD_BYTES,
    MIN_AUDIO_BYTES,
    LengthHeader,
    id3v2_size,
    length_header,
)
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import resolve_quality_for_asset
from apps.content.surah_names import localized_surah_name
from apps.content.tasks import compute_track_waveform_peaks_task
from apps.core.ninja_utils.errors import ItqanError
from apps.core.uploads import draft_state_digest, recitation_draft_audio_key
from apps.mixins.recitations_helpers import extract_surah_number_from_mp3_filename, get_mp3_duration_ms

# Where publishers get Raqim, which adds the missing length header without re-encoding (see _check_length_header).
MP3_LENGTH_HEADER_FIX_URL = "https://github.com/ashamsITQAN/raqim/releases/latest"

logger = logging.getLogger(__name__)

# How long one stuck-upload cleanup run may abort uploads: under the task's 60 s soft time limit.
CLEANUP_BUDGET_SECONDS = 40
# The cleanup's storage calls: two attempts of at most 3 s to connect and 5 s to read each (about 16 s).
CLEANUP_STORAGE_CONFIG = {"connect_timeout": 3, "read_timeout": 5, "retries": {"max_attempts": 2, "mode": "standard"}}
CLEANUP_CALL_MAX_SECONDS = 16


@dataclass(frozen=True)
class RecitationUploadKeyParts:
    asset_id: int
    quality_id: int
    surah_number: int
    token: str
    replaces_track_id: int | None = None  # the draft track a replacement upload deletes at finish
    replaces_state: str | None = None  # the digest of that track's audio and timings name at start


class AssetRecitationAudioTracksDirectUploadService:
    _MAX_BIGINT_ID = 2**63 - 1
    _DOWNLOAD_CHUNK_SIZE = 1024 * 1024
    # Name of the R2 object metadata entry holding the uploader's file name (sent as x-amz-meta-original-filename).
    ORIGINAL_FILENAME_METADATA_KEY = "original-filename"
    # S3 caps all user metadata at 2 KB; keep the encoded name well under that.
    _MAX_ENCODED_FILENAME_LEN = 1024
    _UPLOAD_KEY_RE = re.compile(
        r"^uploads/assets/(?P<asset_id>[1-9]\d{0,18})/recitations/"
        r"(?P<quality_id>[1-9]\d{0,18})/(?P<surah_number>\d{3})-(?P<token>[0-9a-f]{12})"
        r"(?:-r(?P<replaces_track_id>[1-9]\d{0,18})-(?P<replaces_state>[0-9a-f]{12}))?\.mp3$"
    )

    def _get_s3_client(self, **config: Any):
        """An R2 client; ``config`` adds botocore settings (timeouts, retries) for one caller only."""
        # Direct uploads go straight to R2; without an endpoint boto3 raises a bare
        # ValueError, which surfaced as an unexplained 500 in the portal.
        if not settings.CLOUDFLARE_R2_ENDPOINT:
            raise ItqanError(
                "upload_storage_unavailable",
                _("File storage is not set up on this server, so audio files cannot be uploaded."),
                status_code=503,
            )
        return boto3.client(
            "s3",
            endpoint_url=settings.CLOUDFLARE_R2_ENDPOINT,
            aws_access_key_id=settings.CLOUDFLARE_R2_ACCESS_KEY_ID,
            aws_secret_access_key=settings.CLOUDFLARE_R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, **config),
        )

    def _build_key(
        self,
        asset_id: int,
        quality_id: int,
        surah_number: int,
        token: str,
        replaces_track_id: int | None = None,
        replaces_state: str | None = None,
    ) -> str:
        """
        The storage key of one upload: ``.../recitations/{quality}/{surah:03}-{token}.mp3``.

        The quality segment keeps variants of the same surah apart, and the token (fresh per
        upload, see ``recitation_draft_audio_key``) means an upload never overwrites a file a
        published track or a recitation version still serves (B40). Older tracks keep their
        old keys (``{quality}/{surah:03}.mp3``, ``recitations/{surah:03}.mp3``); each row
        stores its full key, so the layouts coexist, and nothing writes to the old keys.
        A replacement upload's key ends ``-r{track id}-{audio}`` (see ``recitation_draft_audio_key``).
        """
        replaces = f"-r{replaces_track_id}-{replaces_state}" if replaces_track_id else ""
        return f"uploads/assets/{asset_id}/recitations/{quality_id}/{surah_number:03}-{token}{replaces}.mp3"

    @staticmethod
    def _draft_state(track_id: int, audio_name: str) -> str:
        """The digest of a draft track's audio and timings that a replacement key carries."""
        fingerprint = RecitationVersionRepository().timing_fingerprints([track_id]).get(track_id)
        return draft_state_digest(audio_name, fingerprint)

    def parse_key(self, key: str) -> RecitationUploadKeyParts | None:
        """Parse a canonical key, rejecting anything that does not round-trip through _build_key."""
        match = self._UPLOAD_KEY_RE.fullmatch(key)
        if match is None:
            return None

        parts = RecitationUploadKeyParts(
            asset_id=int(match.group("asset_id")),
            quality_id=int(match.group("quality_id")),
            surah_number=int(match.group("surah_number")),
            token=match.group("token"),
            replaces_track_id=int(match.group("replaces_track_id")) if match.group("replaces_track_id") else None,
            replaces_state=match.group("replaces_state"),
        )
        if max(parts.asset_id, parts.quality_id, parts.replaces_track_id or 0) > self._MAX_BIGINT_ID:
            return None

        expected_key = self._build_key(
            asset_id=parts.asset_id,
            quality_id=parts.quality_id,
            surah_number=parts.surah_number,
            token=parts.token,
            replaces_track_id=parts.replaces_track_id,
            replaces_state=parts.replaces_state,
        )
        if key != expected_key:
            return None
        return parts

    def authorize_upload_key(
        self,
        key: str,
        publisher_q: Q,
        expected_asset_id: int | None = None,
    ) -> RecitationUploadKeyParts:
        """Authorize a canonical multipart key against its asset and quality."""
        parts = self.parse_key(key)
        if parts is None or (expected_asset_id is not None and parts.asset_id != expected_asset_id):
            missing_asset_id = expected_asset_id or (parts.asset_id if parts is not None else 0)
            raise ItqanError(
                error_name="asset_not_found",
                message=_("Asset with id {id} not found.").format(id=missing_asset_id),
                status_code=404,
            )

        RecitationService().get_recitation_for_upload(parts.asset_id, publisher_q=publisher_q)
        resolve_quality_for_asset(parts.asset_id, parts.quality_id)
        return parts

    def _build_object_metadata(self, filename: str) -> dict[str, str]:
        """
        Archival metadata for the R2 object. The key stays `{surah:03}.mp3`; the uploader's
        file name rides along as metadata. S3 metadata must be ASCII, so the name is
        percent-encoded (UTF-8): decode with urllib.parse.unquote. Names that would not fit
        in the metadata size limit are skipped (the DB row still has the full name).
        """
        encoded = quote(filename, safe="")
        if not encoded or len(encoded) > self._MAX_ENCODED_FILENAME_LEN:
            logger.warning("Original filename not stored as R2 metadata (empty or too long once encoded)")
            return {}
        return {self.ORIGINAL_FILENAME_METADATA_KEY: encoded}

    def _to_r2_key(self, key: str) -> str:
        """R2 object keys must be prefixed with "media/" to work with our bucket configuration"""
        _MEDIA_PREFIX = "media/"
        return key if key.startswith(_MEDIA_PREFIX) else f"{_MEDIA_PREFIX}{key}"

    def _resolve_quality_id(self, asset_id: int, quality_id: int | None) -> int:
        """Resolve the quality an upload targets, falling back to the asset's default."""
        return resolve_quality_for_asset(asset_id, quality_id).id

    def start_upload(
        self, asset_id: int, filename: str, quality_id: int | None = None, replace: bool = False
    ) -> dict[str, Any]:
        s3 = self._get_s3_client()
        surah_number = extract_surah_number_from_mp3_filename(filename)
        resolved_quality_id = self._resolve_quality_id(asset_id, quality_id)

        # One draft track per surah: refuse before any bytes are written (the draft track has
        # to be deleted first, as before).
        # With ``replace`` the draft track stays until finish_upload swaps it, so a failed upload loses nothing.
        # The key names that track and the state of its audio and timings, so finish deletes it and nothing else:
        # not a draft saved in the meantime, nor this one once a restore or an edit has changed it.
        repo = RecitationTrackRepository()
        replaces_track_id = replaces_state = None
        if replace:
            draft = repo.get_draft_track_audio(
                asset_id=asset_id, quality_id=resolved_quality_id, surah_number=surah_number
            )
            if draft:
                replaces_track_id, replaces_state = draft[0], self._draft_state(*draft)
        elif repo.track_exists(asset_id=asset_id, quality_id=resolved_quality_id, surah_number=surah_number):
            raise _duplicate_track_error(surah_number, resolved_quality_id)

        # DB/storage name (no "media/" prefix), new for every upload.
        key = recitation_draft_audio_key(
            asset_id,
            resolved_quality_id,
            surah_number,
            replaces_track_id=replaces_track_id,
            replaces_state=replaces_state,
        )
        r2_key = self._to_r2_key(key)  # R2 object key with "media/" prefix

        try:
            response = s3.create_multipart_upload(
                Bucket=settings.CLOUDFLARE_R2_BUCKET,
                Key=r2_key,
                ContentType="audio/mpeg",
                Metadata=self._build_object_metadata(filename),
            )
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            logger.error(f"R2 create_multipart_upload failed [key={r2_key}, code={error_code}]: {exc}")
            raise ItqanError(
                error_name="storage_error",
                message=_("Failed to initiate upload (R2 error: {error_code}).").format(error_code=error_code),
                status_code=503,
            ) from exc
        upload_id = response["UploadId"]

        return {
            "key": key,
            "uploadId": upload_id,
            "contentType": "audio/mpeg",
            "surahNumber": surah_number,
            "assetId": asset_id,
            "qualityId": resolved_quality_id,
            "filename": filename,
            "replacesTrackId": replaces_track_id,
        }

    def sign_part(self, key: str, upload_id: str, part_number: int, expires_in: int = 3600) -> dict[str, Any]:
        s3 = self._get_s3_client()
        r2_key = self._to_r2_key(key)
        url = s3.generate_presigned_url(
            ClientMethod="upload_part",
            Params={
                "Bucket": settings.CLOUDFLARE_R2_BUCKET,
                "Key": r2_key,
                "UploadId": upload_id,
                "PartNumber": int(part_number),
            },
            ExpiresIn=expires_in,
            HttpMethod="PUT",
        )
        return {"url": url}

    def finish_upload(
        self,
        key: str,
        upload_id: str,
        parts: list[dict[str, Any]],
        asset_id: int,
        filename: str,
        duration_ms: int | None = None,
        size_bytes: int | None = None,
        quality_id: int | None = None,
        generation_bitrates_kbps: list[int] | None = None,
        allow_replace: bool = False,
    ) -> dict[str, Any]:
        """Complete the multipart upload and create the track.

        A replacement upload (its key names a track: see ``start_upload``) deletes that track, with its timings
        and generated copies, in the transaction that creates the new one, if it is still the surah's draft with
        the audio it had at start: if the new track cannot be saved, the old one stays. A draft saved since start,
        or this one after a restore gave it other audio, is never deleted: the new track then fails as a duplicate. Only a caller that checked the user may delete the named track
        passes ``allow_replace``; for any other caller a replacement key is refused before anything is stored.

        ``generation_bitrates_kbps`` (already resolved and validated by the caller) queues the
        job that makes lower-bitrate copies of the track; empty means none, and None (a
        caller with no choice of its own, such as the Django admin upload) means the
        recitation's default.
        """
        key_parts = self.parse_key(key)
        if key_parts and key_parts.replaces_track_id and not allow_replace:
            raise ItqanError(
                "replace_not_allowed",
                _("This upload was started as a replacement: finish it where it was started."),
                status_code=403,
            )
        if generation_bitrates_kbps is None:
            # Imported here: the generation service's imports lead back to this module via admin.
            from apps.content.models import Asset
            from apps.content.services.admin.recitation_quality_generation_service import resolve_generation_bitrates

            generation_bitrates_kbps = resolve_generation_bitrates(
                Asset.objects.get(pk=asset_id), resolve_quality_for_asset(asset_id, quality_id)
            )
        s3 = self._get_s3_client()
        completed: list[bool] = []  # set once this call has published the object
        try:
            # Hold the key's lock from publishing the object until the track row exists, so the
            # reference-checked file cleanup never sees the object with no row naming it.
            with transaction.atomic():
                lock_storage_keys([key])
                return self._finish_upload_locked(
                    s3,
                    completed,
                    key,
                    upload_id,
                    parts,
                    asset_id,
                    filename,
                    duration_ms,
                    size_bytes,
                    quality_id,
                    list(generation_bitrates_kbps or []),
                )
        except Exception:
            # Usually the transaction rolled back and no row names the object this call published (every upload
            # has its own key): delete it. An object a finish before this one published is left alone.
            if completed:
                self._delete_object_if_unreferenced(s3, key)
            raise

    def _delete_object_if_unreferenced(self, s3: Any, key: str) -> None:
        """Delete an upload's object unless a committed row names it, checked under the key's lock.

        A commit whose acknowledgment was lost raises like a rollback, but its track names the object; and
        if the database can't be asked, the object is kept: a stray file is cheaper than a track with no audio.
        """
        r2_key = self._to_r2_key(key)
        try:
            with transaction.atomic():
                lock_storage_keys([key])
                if RecitationTrackRepository().get_file_names_in_use([key]):
                    logger.warning(f"Kept uploaded object in R2 {r2_key}: a track names it")
                    return
                s3.delete_object(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=r2_key)
        except Exception as e:
            logger.warning(f"Failed to delete orphaned object in R2 {r2_key}: {e}")

    def _finish_upload_locked(
        self,
        s3: Any,
        completed: list[bool],
        key: str,
        upload_id: str,
        parts: list[dict[str, Any]],
        asset_id: int,
        filename: str,
        duration_ms: int | None,
        size_bytes: int | None,
        quality_id: int | None,
        generation_bitrates_kbps: list[int],
    ) -> dict[str, Any]:
        r2_key = self._to_r2_key(key)
        resolved_quality_id = self._resolve_quality_id(asset_id, quality_id)

        s3.complete_multipart_upload(
            Bucket=settings.CLOUDFLARE_R2_BUCKET,
            Key=r2_key,
            UploadId=upload_id,
            MultipartUpload={"Parts": [{"ETag": p["ETag"], "PartNumber": int(p["PartNumber"])} for p in parts]},
        )
        completed.append(True)
        # Before anything else touches the database: a refused file leaves the surah's draft track as it was.
        self._check_length_header(s3, r2_key, extract_surah_number_from_mp3_filename(filename))

        # Fall back to head_object if size_bytes not provided or 0
        if not size_bytes:
            try:
                logger.info("backend server are computing size_bytes instead of of parsing it directly from frontend!")
                head = s3.head_object(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=r2_key)
                size_bytes = int(head.get("ContentLength", 0))
            except Exception as e:
                # Not fatal: the stored upload is worth more than its size. Saving the track reads the size
                # from storage once more (RecitationSurahTrack.save) and keeps 0 only if that fails too.
                logger.warning(f"Failed to get size for uploaded object {r2_key}: {e}")
                size_bytes = 0

        # Fall back to mutagen if duration_ms not provided or 0
        if not duration_ms:
            try:
                logger.info("backend server are computing duration_ms instead of parsing it directly from frontend!")
                obj = s3.get_object(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=r2_key)
                with closing(obj["Body"]) as body, TemporaryFile(mode="w+b") as audio_file:
                    for chunk in body.iter_chunks(chunk_size=self._DOWNLOAD_CHUNK_SIZE):
                        audio_file.write(chunk)

                    audio_file.seek(0)
                    duration_ms = get_mp3_duration_ms(audio_file)
            except Exception as e:
                logger.warning(f"Failed to compute MP3 duration for {r2_key}: {e}")
                duration_ms = 0

        surah_number = extract_surah_number_from_mp3_filename(filename)

        repo = RecitationTrackRepository()
        replaced_track_ids: list[int] = []
        replaced_quality_ids: list[int] = []
        try:
            with transaction.atomic():
                key_parts = self.parse_key(key)
                replaces_track_id = key_parts.replaces_track_id if key_parts else None
                if replaces_track_id:
                    # The quality before the track, the order lower-bitrate generation locks them in.
                    RecitationQualityRepository().lock_quality(resolved_quality_id)
                    # Only the track named at start, while it is still this surah's draft with the audio and
                    # timings it had then (a restore can change either without changing its id).
                    audio_name = repo.lock_draft_track_audio(
                        replaces_track_id,
                        asset_id=asset_id,
                        quality_id=resolved_quality_id,
                        surah_number=surah_number,
                    )
                    if (
                        audio_name is not None
                        and self._draft_state(replaces_track_id, audio_name) == key_parts.replaces_state
                    ):
                        replaced_track_ids = [replaces_track_id]
                        # The draft's generated copies live in other qualities: their caches go stale too.
                        replaced_quality_ids = [q.id for q in RecitationService().delete_tracks(replaced_track_ids)]
                track = repo.create_recitation_track(
                    asset_id=asset_id,
                    quality_id=resolved_quality_id,
                    surah_number=surah_number,
                    audio_file=key,
                    original_filename=filename,
                    duration_ms=duration_ms,
                    size_bytes=size_bytes,
                    upload_finished_at=timezone.now(),
                    generation_bitrates_kbps=generation_bitrates_kbps,
                )
        except IntegrityError as exc:
            # Another upload for this surah won; finish_upload deletes this upload's object.
            raise _duplicate_track_error(surah_number, resolved_quality_id) from exc

        # robust: a worker-side failure (or, with eager Celery in development, a missing
        # ffmpeg) must never fail an upload that has already been stored.
        track_id = track.id
        transaction.on_commit(lambda: compute_track_waveform_peaks_task.delay(track_id), robust=True)
        if generation_bitrates_kbps:
            # Imported here: the generation service's imports lead back to this module via admin.
            from apps.content.services.admin.recitation_quality_generation_service import dispatch_generation

            transaction.on_commit(lambda: dispatch_generation(track_id), robust=True)

        logger.info(
            f"Multipart upload complete [asset_id={asset_id}, quality_id={resolved_quality_id}, "
            f"surah_number={surah_number}, track_id={track.id}, size_bytes={track.size_bytes}]"
        )
        return {
            "trackId": track.id,
            "assetId": track.asset_id,
            "qualityId": track.quality_id,
            "surahNumber": track.surah_number,
            "sizeBytes": track.size_bytes,
            "finishedAt": track.upload_finished_at.isoformat(),
            "key": key,
            "generationStatus": track.generation_status,
            "replacedTrackIds": replaced_track_ids,
            "replacedQualityIds": replaced_quality_ids,
        }

    def _read_range(self, s3: Any, r2_key: str, start: int, length: int) -> bytes:
        obj = s3.get_object(
            Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=r2_key, Range=f"bytes={start}-{start + length - 1}"
        )
        with closing(obj["Body"]) as body:
            return body.read()

    def read_length_header(self, s3: Any, r2_key: str) -> LengthHeader:
        """Whether the stored MP3 at ``r2_key`` starts with a length header, from one or two range reads."""
        head = self._read_range(s3, r2_key, 0, AUDIO_HEAD_BYTES)
        audio_start = id3v2_size(head)
        if audio_start and len(head) == AUDIO_HEAD_BYTES and len(head) - audio_start < MIN_AUDIO_BYTES:
            # A large tag (a cover picture) left too little audio in what was read, and the file goes on:
            # read from where the audio starts.
            head = self._read_range(s3, r2_key, audio_start, AUDIO_HEAD_BYTES)
        else:
            head = head[audio_start:]
        return length_header(head)

    def _check_length_header(self, s3: Any, r2_key: str, surah_number: int) -> None:
        """Refuse an MP3 whose first audio frame is no Xing/Info/VBRI length header (B44).

        Without it players reckon the length from the bitrate: for Sound Forge exports that is 0.23% short, and
        seeking, and so the ayah highlight, drifts from the audio. Reads only the start of the stored object (two
        small range reads at most). If storage can't be read the upload is kept: the check is worth less than the
        file. The caller deletes the refused object, and the surah's existing track is untouched.
        """
        try:
            status = self.read_length_header(s3, r2_key)
        except Exception as e:
            logger.warning(f"Could not check the MP3 length header of {r2_key}; keeping the upload: {e}")
            return
        if status == LengthHeader.MISSING:
            raise ItqanError(
                "mp3_length_header_missing",
                _(
                    "{surah}: this MP3 file has no length header (Xing/Info), so players show a wrong length and "
                    "the ayah timings drift from the audio. Add the header (Raqim does it without re-encoding) or "
                    "export the file again with it, then upload it again."
                ).format(surah=localized_surah_name(surah_number)),
                status_code=400,
                extra={"surah_number": surah_number, "fix_url": MP3_LENGTH_HEADER_FIX_URL},
            )

    def abort_upload(self, key: str, upload_id: str) -> dict[str, Any]:
        """Abort a multipart upload in R2; one that is already gone counts as aborted."""
        self._abort(self._get_s3_client(), key, upload_id)
        return {"aborted": True}

    def _abort(self, s3: Any, key: str, upload_id: str) -> bool:
        """Abort a multipart upload; False when it was already gone (completed, aborted or expired)."""
        r2_key = self._to_r2_key(key)

        try:
            s3.abort_multipart_upload(
                Bucket=settings.CLOUDFLARE_R2_BUCKET,
                Key=r2_key,
                UploadId=upload_id,
            )
        except Exception as e:
            error_code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
            if error_code not in ("NoSuchUpload", "NotFound"):
                raise
            logger.warning(f"Multipart upload abort skipped for {r2_key} (code={error_code}): {e}")
            return False
        return True

    def cleanup_stuck_uploads(
        self, older_than_hours: int = 2, budget_seconds: float = CLEANUP_BUDGET_SECONDS
    ) -> dict[str, Any]:
        """Abort the multipart uploads started more than ``older_than_hours`` ago.

        Stops after ``budget_seconds``, inside the task's 60 s soft time limit. Before, a long list ran into
        the soft limit, the broad ``except`` swallowed it and the loop went on until the worker killed the task,
        which Sentry reported as a timed-out cron check-in.

        ``complete`` is False when uploads may be left: the budget ran out, the listing was truncated (R2 lists
        at most 1000), or the listing or an abort failed. The task runs again soon when such a run made progress.
        """
        from datetime import timedelta

        # Bounded calls, so one slow request cannot carry the run past the task's soft time limit.
        s3 = self._get_s3_client(**CLEANUP_STORAGE_CONFIG)
        cutoff_time = timezone.now() - timedelta(hours=older_than_hours)
        deadline = time.monotonic() + budget_seconds

        aborted_count = 0
        complete = True
        out_of_time = False

        try:
            # List all incomplete multipart uploads under the prefix
            response = s3.list_multipart_uploads(
                Bucket=settings.CLOUDFLARE_R2_BUCKET,
                Prefix="media/uploads/assets/",
            )

            uploads = response.get("Uploads", [])
            if response.get("IsTruncated"):
                complete = False

            for upload in uploads:
                # No call starts unless its worst case still ends inside the budget.
                if time.monotonic() + CLEANUP_CALL_MAX_SECONDS >= deadline:
                    complete = False
                    out_of_time = True
                    break
                initiated = upload.get("Initiated")
                if not initiated:
                    continue

                initiated_time = timezone.make_aware(initiated) if initiated.tzinfo is None else initiated

                if initiated_time < cutoff_time:
                    key = upload.get("Key")
                    upload_id = upload.get("UploadId")

                    try:
                        # An upload already gone (completed or aborted since the listing) is not progress.
                        if self._abort(s3, key, upload_id):
                            aborted_count += 1
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception as e:
                        complete = False
                        logger.error(f"Failed to abort stuck upload {key}: {e}")

        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            complete = False
            logger.error(f"Stuck upload cleanup failed: {e}")

        if out_of_time:
            logger.warning(f"Stuck upload cleanup stopped at its time budget [aborted={aborted_count}]")
        return {
            "abortedUploads": aborted_count,
            "cutoffTime": cutoff_time.isoformat(),
            "complete": complete,
        }


def _duplicate_track_error(surah_number: int, quality_id: int) -> ItqanError:
    return ItqanError(
        error_name="duplicate_track",
        message=_("A track for surah {surah_number} already exists in quality {quality_id}.").format(
            surah_number=surah_number, quality_id=quality_id
        ),
        status_code=409,
    )
