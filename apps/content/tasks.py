"""
Celery tasks for async analytics processing
Handles usage event tracking and analytics computations
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, TypedDict

from celery import shared_task
from celery.exceptions import Retry
from django.db import transaction

if TYPE_CHECKING:
    from apps.content.models import UsageEvent

logger = logging.getLogger(__name__)


class EventData(TypedDict):
    developer_user_id: int
    usage_kind: UsageEvent.UsageKindChoice
    asset_id: int
    metadata: dict | None
    ip_address: str | None
    user_agent: str | None


@shared_task(bind=True, max_retries=3)
def create_usage_event_task(self, event_data):
    """
    Async task to create usage events without blocking API requests

    Args:
        event_data: Dictionary containing:
            - developer_user_id: User ID
            - usage_kind: Type of usage (view, file_download, api_access)
            - asset_id: Asset ID
            - metadata: Additional event metadata
            - ip_address: Client IP address
            - user_agent: Client user agent
    """
    logger.info(
        f"Task started [task=create_usage_event_task, task_id={self.request.id}, user_id={event_data.get('developer_user_id')}]"
    )
    try:
        from .models import Asset, UsageEvent

        required_fields = ["developer_user_id", "usage_kind", "asset_id"]
        for field in required_fields:
            if field not in event_data:
                logger.error(f"Missing required field '{field}' in usage event data")
                return False

        from apps.users.models import User

        try:
            user = User.objects.get(id=event_data["developer_user_id"])
        except User.DoesNotExist:
            logger.error(f"User {event_data['developer_user_id']} not found for usage event")
            return False

        asset_id = event_data["asset_id"]
        try:
            Asset.objects.get(id=asset_id)
        except Asset.DoesNotExist:
            logger.error(f"Asset {asset_id} not found for usage event")
            return False

        with transaction.atomic():
            usage_event = UsageEvent.objects.create(
                developer_user=user,
                usage_kind=event_data["usage_kind"],
                asset_id=asset_id,
                metadata=event_data.get("metadata", {}),
                ip_address=event_data.get("ip_address"),
                user_agent=event_data.get("user_agent", ""),
                effective_license=event_data.get("effective_license", ""),
            )

            logger.info(
                f"Task completed [task=create_usage_event_task, task_id={self.request.id}, usage_event_id={usage_event.id}, user_id={user.id}]"
            )
            return True

    except Exception as exc:
        logger.error(f"Failed to create usage event: {exc}")
        logger.warning(
            f"Retrying create_usage_event_task [task_id={self.request.id}, retry={self.request.retries + 1}/{self.max_retries}, exc={exc}]"
        )
        raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1)) from exc


@shared_task
def cleanup_stuck_multipart_uploads_task(older_than_hours: int = 2):
    """
    Periodic task to cleanup stuck recitations multipart uploads to R2

    This task should run every 4 hours to catch uploads that:
    - Were started but never completed (browser closed, network failure, etc.)
    - Failed but weren't properly aborted by the client
    - Have been stuck for more than the threshold

    Args:
        older_than_hours: Cleanup uploads older than this many hours (default: 2)

    Returns:
        Dictionary with cleanup statistics
    """
    logger.info(f"Task started [task=cleanup_stuck_multipart_uploads_task, older_than_hours={older_than_hours}]")
    try:
        from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
            AssetRecitationAudioTracksDirectUploadService,
        )

        service = AssetRecitationAudioTracksDirectUploadService()
        result = service.cleanup_stuck_uploads(older_than_hours=older_than_hours)

        logger.info(f"Cleanup stuck uploads completed. aborted={result.get('abortedUploads', 0)}")

        return result

    except Exception as exc:
        message = f"Failed to cleanup stuck multipart uploads: {exc}"
        logger.error(message)
        return {"abortedUploads": 0, "message": message}


@shared_task
def notify_asset_version_created(asset_version_id: int) -> None:
    logger.info(f"Task started [task=notify_asset_version_created, asset_version_id={asset_version_id}]")
    from apps.content.services.asset_version_notifier import AssetVersionNotifier

    AssetVersionNotifier().notify_new_version(asset_version_id)
    logger.info(f"Task completed [task=notify_asset_version_created, asset_version_id={asset_version_id}]")


@shared_task(bind=True, max_retries=3)
def send_issue_status_update_email(self, report_id: int, old_status: str, new_status: str) -> None:
    """
    Async wrapper that delegates to IssueReportNotificationService.
    Retries up to 3 times on transient failures with linear back-off.
    """
    logger.info(
        f"Task started [task=send_issue_status_update_email, report_id={report_id}, {old_status!r} -> {new_status!r}]"
    )
    try:
        from apps.content.services.issue_report_notifications import IssueReportNotificationService

        IssueReportNotificationService().notify_status_changed(report_id, old_status, new_status)
        logger.info(f"Task completed [task=send_issue_status_update_email, report_id={report_id}]")
    except Exception as exc:
        logger.error(f"Task failed [task=send_issue_status_update_email, report_id={report_id}]: {exc}")
        raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1)) from exc


@shared_task(bind=True, max_retries=3)
def send_issue_comment_email(self, comment_id: int) -> None:
    """Email a new issue report comment to the reporter; retries like send_issue_status_update_email."""
    logger.info(f"Task started [task=send_issue_comment_email, comment_id={comment_id}]")
    try:
        from apps.content.services.issue_report_notifications import IssueReportNotificationService

        IssueReportNotificationService().notify_comment_added(comment_id)
        logger.info(f"Task completed [task=send_issue_comment_email, comment_id={comment_id}]")
    except Exception as exc:
        logger.error(f"Task failed [task=send_issue_comment_email, comment_id={comment_id}]: {exc}")
        raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1)) from exc


@shared_task
def send_access_request_outcome_email(request_id: int) -> None:
    logger.info(f"Task started [task=send_access_request_outcome_email, request_id={request_id}]")
    from apps.content.services.access_request_notification_service import AccessRequestNotificationService

    AccessRequestNotificationService().send_developer_outcome_email(request_id)
    logger.info(f"Task completed [task=send_access_request_outcome_email, request_id={request_id}]")


@shared_task
def notify_publishers_pending_access_requests() -> None:
    logger.info("Task started [task=notify_publishers_pending_access_requests]")
    from apps.content.services.access_request_notification_service import AccessRequestNotificationService

    AccessRequestNotificationService().notify_publishers_of_pending_requests()
    logger.info("Task completed [task=notify_publishers_pending_access_requests]")


@shared_task(
    bind=True,
    max_retries=3,
    soft_time_limit=1500,
    time_limit=1800,
)
def compute_track_waveform_peaks_task(self, track_id: int, audio_fields_only: bool = False) -> dict | None:
    """
    Precompute the waveform peaks the portal's timestamp editor draws for one track.

    Retries only transient storage failures (ItqanError "storage_error"), with the same
    linear backoff as slice_recitation_track_task. A track deleted before the task ran is
    skipped. A missing ffmpeg or an undecodable file is logged and not retried: the editor
    falls back to decoding in the browser, so a failure here costs speed, not the feature.

    Time limits: ffmpeg decodes a two-hour surah to 8 kHz mono in about a minute; its own
    timeout is 20 minutes, under soft_time_limit=1500 (25 min) / time_limit=1800 (30 min).
    """
    logger.info(
        f"Task started [task=compute_track_waveform_peaks_task, task_id={self.request.id}, track_id={track_id}]"
    )
    from apps.content.services.admin.recitation_waveform_peaks_service import RecitationWaveformPeaksService
    from apps.core.ninja_utils.errors import ItqanError

    try:
        result = RecitationWaveformPeaksService().compute_for_track(track_id, audio_fields_only=audio_fields_only)
    except ItqanError as exc:
        if exc.error_name == "storage_error" and self.request.retries < self.max_retries:
            logger.warning(
                f"Retrying compute_track_waveform_peaks_task [task_id={self.request.id}, track_id={track_id}, "
                f"retry={self.request.retries + 1}/{self.max_retries}]"
            )
            raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1)) from exc
        if exc.error_name == "source_audio_missing":
            # A data problem (the track's file is gone), not a failure of this task.
            logger.warning(
                f"Task skipped [task=compute_track_waveform_peaks_task, task_id={self.request.id}, "
                f"track_id={track_id}, error_name={exc.error_name}]"
            )
            return None
        logger.error(
            f"Task failed [task=compute_track_waveform_peaks_task, task_id={self.request.id}, track_id={track_id}, "
            f"error_name={exc.error_name}]"
        )
        return None

    logger.info(
        f"Task completed [task=compute_track_waveform_peaks_task, task_id={self.request.id}, track_id={track_id}, "
        f"bytes={result['peaks_bytes']}]"
    )
    return result


@shared_task(
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=30,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
)
def sync_recitations_json_task(self, asset_id: int, quality_id: int) -> None:
    """
    Rebuild one quality's recitations JSON after a timing save.

    Runs on its own after the save commits (apart from cache invalidation and slicing), and
    retries with backoff: a storage outage must not leave the export behind the timings.
    The quality row is locked while rebuilding, so two saves on one quality can't rebuild
    concurrently and let the one that read older timings finish last. The lock is FOR NO KEY
    UPDATE: it still excludes another rebuild but not the FK check of a track insert.
    """
    logger.info(
        f"Task started [task=sync_recitations_json_task, task_id={self.request.id}, "
        f"asset_id={asset_id}, quality_id={quality_id}, retry={self.request.retries}]"
    )
    from apps.content.models import RecitationQuality
    from apps.content.services.admin import asset_recitation_json_file_sync_service as sync_service

    with transaction.atomic():
        RecitationQuality.objects.select_for_update(no_key=True).filter(pk=quality_id).exists()
        sync_service.sync_asset_recitations_json_file(asset_id=asset_id, quality_id=quality_id)


@shared_task(
    bind=True,
    max_retries=3,
    soft_time_limit=1500,
    time_limit=1800,
)
def slice_recitation_track_task(self, track_id: int, ayah_keys: list[str] | None = None) -> dict:
    """
    Slice one recitation surah track into per-ayah audio files.

    Delegates to RecitationAudioSlicingService.slice_track and invalidates the
    asset's recitation caches only after a fully successful service run.

    Retries are limited to transient storage failures (ItqanError
    "storage_error"): validation, missing-track and ffmpeg failures are
    permanent and never retried. Backoff follows the linear pattern used by
    send_issue_status_update_email (countdown=60s * (retries + 1)).

    Time limits: slicing runs ffmpeg once per ayah with its own 30s timeout,
    so the repository-wide 60s soft limit does not apply. The longest surah
    (Al-Baqarah, 286 ayahs) at a generous ~5s per slice takes ~24 minutes;
    soft_time_limit=1500 (25 min) / time_limit=1800 (30 min) keep the same
    20% headroom convention.

    Args:
        track_id: RecitationSurahTrack primary key.
        ayah_keys: Slice only these ayahs (e.g. the ones a timing edit changed); None slices every ayah.

    Returns:
        The slicing service result: track_id, asset_id, sliced count and keys.
    """
    logger.info(f"Task started [task=slice_recitation_track_task, task_id={self.request.id}, track_id={track_id}]")
    from apps.content.cache import invalidate_recitation_tracks_cache
    from apps.content.services.admin.recitation_audio_slicing_service import RecitationAudioSlicingService
    from apps.core.ninja_utils.errors import ItqanError

    try:
        service = RecitationAudioSlicingService()
        result = (
            service.slice_track(track_id) if ayah_keys is None else service.slice_track(track_id, ayah_keys=ayah_keys)
        )
    except ItqanError as exc:
        if exc.error_name == "storage_error" and self.request.retries < self.max_retries:
            logger.warning(
                f"Retrying slice_recitation_track_task [task_id={self.request.id}, track_id={track_id}, "
                f"retry={self.request.retries + 1}/{self.max_retries}]"
            )
            raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1)) from exc
        logger.error(
            f"Task failed [task=slice_recitation_track_task, task_id={self.request.id}, track_id={track_id}, "
            f"error_name={exc.error_name}]"
        )
        raise

    invalidate_recitation_tracks_cache(asset_id=result["asset_id"])
    logger.info(
        f"Task completed [task=slice_recitation_track_task, task_id={self.request.id}, track_id={track_id}, "
        f"sliced={result['sliced']}]"
    )
    return result


@shared_task(
    soft_time_limit=300,
    time_limit=360,
)
def compute_similar_recommendations_task() -> dict:
    """
    Nightly recompute of "similar content" recommendation scores.

    Delegates to RecommendationsService.compute_similar_recommendations, which scores
    every READY, publicly-visible asset against others sharing reciter/riwayah/qiraah/
    category and writes the top matches per asset to Redis as sorted sets. See
    apps.content.services.recommendations for the scoring design.

    Runs nightly at 2:00 via Celery beat (config/celery.py). Catalog-sized workloads
    are expected to finish well within the 5-minute soft limit; the limits keep a
    20% headroom (300s soft / 360s hard).
    """
    logger.info("Task started [task=compute_similar_recommendations_task]")
    from apps.content.services.recommendations import compute_similar_recommendations

    result = compute_similar_recommendations()
    logger.info(f"Task completed [task=compute_similar_recommendations_task, result={result}]")
    return result


@shared_task(
    soft_time_limit=120,
    time_limit=180,
)
def compute_trending_recommendations_task() -> dict:
    """
    Recompute "trending" recommendation scores from recent usage events.

    Delegates to RecommendationsService.compute_trending_recommendations, which
    aggregates recent UsageEvent rows (weighted by event kind) into a global and a
    per-category Redis leaderboard. See apps.content.services.recommendations for the
    scoring design.

    Runs every 15 minutes via Celery beat (config/celery.py) -- much more often than
    similar/personalized, since "trending" is meant to track recent activity rather
    than a nightly snapshot. The 2-minute soft limit reflects that this only scans a
    trailing usage-event window, not the whole catalog.
    """
    logger.info("Task started [task=compute_trending_recommendations_task]")
    from apps.content.services.recommendations import compute_trending_recommendations

    result = compute_trending_recommendations()
    logger.info(f"Task completed [task=compute_trending_recommendations_task, result={result}]")
    return result


@shared_task(
    soft_time_limit=300,
    time_limit=360,
)
def compute_personalized_recommendations_task() -> dict:
    """
    Nightly recompute of personalized recommendation scores for recently active users.

    Delegates to RecommendationsService.compute_personalized_recommendations, which
    builds each active user's facet profile from their recent usage history and scores
    the catalog against it, writing the top matches per user to Redis. See
    apps.content.services.recommendations for the scoring design.

    Runs nightly at 2:15 (config/celery.py), just after compute_similar_recommendations
    at 2:00 -- both draw on the same catalog snapshot without racing each other. Limits
    mirror compute_similar_recommendations' convention (300s soft / 360s hard).
    """
    logger.info("Task started [task=compute_personalized_recommendations_task]")
    from apps.content.services.recommendations import compute_personalized_recommendations

    result = compute_personalized_recommendations()
    logger.info(f"Task completed [task=compute_personalized_recommendations_task, result={result}]")
    return result


@shared_task(
    soft_time_limit=300,
    time_limit=360,
)
def slice_all_recitation_tracks_task() -> dict:
    """
    Enqueue slice_recitation_track_task for every published recitation track (drafts are
    never served, so never sliced).

    Only track IDs are loaded (values_list) and each track is scheduled as its
    own child task; no slicing happens inside this task. Intended for manual or
    one-off invocations; no beat schedule is attached.

    Returns:
        Dictionary with the number of scheduled child tasks.
    """
    from apps.content.models import RecitationSurahTrack

    track_ids = list(RecitationSurahTrack.objects.filter(is_published=True).values_list("id", flat=True))
    for track_id in track_ids:
        slice_recitation_track_task.delay(track_id)
    logger.info(f"Task completed [task=slice_all_recitation_tracks_task, scheduled={len(track_ids)}]")
    return {"scheduled_count": len(track_ids)}


@shared_task(bind=True, max_retries=3, ignore_result=True)
def delete_withdrawn_export_task(self, name: str) -> None:
    """Delete a withdrawn recitation export's file, then purge its URL (see
    ``delete_withdrawn_export``). A failed delete is retried a few times; the withdrawal also
    recorded it in ``StorageDeletion``, so the daily cleanup deletes it if every retry fails."""
    from apps.content.services.admin.asset_recitation_json_file_sync_service import delete_withdrawn_export

    logger.info(f"Task started [task=delete_withdrawn_export_task, name={name}, retry={self.request.retries}]")
    deleted = delete_withdrawn_export(name)
    if deleted is None and self.request.retries < self.max_retries:
        raise self.retry(countdown=60 * 2**self.request.retries)
    logger.info(f"Task completed [task=delete_withdrawn_export_task, name={name}, deleted={deleted}]")


@shared_task(soft_time_limit=1500, time_limit=1560, ignore_result=True)
def delete_storage_files_task(file_names: list[str]) -> None:
    """Best-effort removal of media files whose rows were bulk-deleted (no per-row post_delete)."""
    from django.core.files.storage import default_storage

    logger.info(f"Task started [task=delete_storage_files_task, files={len(file_names)}]")
    failed = 0
    for name in file_names:
        try:
            default_storage.delete(name)
        except Exception as e:
            failed += 1
            logger.warning(f"Failed to delete file {name}: {e}")
    logger.info(f"Task completed [task=delete_storage_files_task, files={len(file_names)}, failed={failed}]")


_FILE_CLEANUP_CHUNK = 100


def default_storage_delete(name: str) -> None:
    from django.core.files.storage import default_storage

    default_storage.delete(name)


@shared_task(soft_time_limit=1500, time_limit=1560, ignore_result=True)
def delete_expired_storage_files_task() -> None:
    """Delete the deferred files whose retention has passed (B40-245), daily.

    Each chunk is locked like ``delete_recitation_track_files_task`` and re-checked: a name
    that a row stores again (say, an older version published once more) is kept and only
    forgotten, so a file in use is never deleted.
    """
    from datetime import timedelta

    from django.utils import timezone

    from apps.content.repositories.recitation_track import RecitationTrackRepository
    from apps.content.repositories.storage_deletion import StorageDeletionRepository
    from apps.content.repositories.storage_key_locks import lock_storage_keys
    from apps.content.services.admin.asset_recitation_json_file_sync_service import purge_deleted_exports

    repo, tracks = StorageDeletionRepository(), RecitationTrackRepository()
    now = timezone.now()
    deleted = kept = failed = 0
    gone: list[str] = []
    while chunk := repo.due(now=now, limit=_FILE_CLEANUP_CHUNK):
        with transaction.atomic():
            lock_storage_keys(chunk)
            in_use = tracks.get_file_names_in_use(chunk)
            kept += len(in_use)
            retry = []
            for name in chunk:
                if name in in_use:
                    continue
                try:
                    default_storage_delete(name)
                    deleted += 1
                    gone.append(name)
                except Exception as e:
                    failed += 1
                    retry.append(name)
                    logger.warning(f"Failed to delete file {name}: {e}")
            repo.forget(chunk, now=now)
            repo.defer(retry, keep_for=timedelta(days=1))
    # Withdrawn exports are purged once deleted, so the edge can't serve them from cache.
    if gone:
        purge_deleted_exports(gone)
    logger.info(
        f"Task completed [task=delete_expired_storage_files_task, deleted={deleted}, kept={kept}, failed={failed}]"
    )


@shared_task(soft_time_limit=1500, time_limit=1560, ignore_result=True)
def delete_recitation_track_files_task(file_names: list[str]) -> None:
    """
    Best-effort removal of the files of deleted recitation tracks and their ayah timings.

    Files are shared: a draft row, the published row and recitation versions may name the
    same audio (B40). Each chunk of names is locked (``lock_storage_keys``, also held by the
    writers of fixed keys), re-checked against every row that can name a file, and only
    names nothing references are deleted, all under the lock.
    """
    from django.core.files.storage import default_storage

    from apps.content.repositories.recitation_track import RecitationTrackRepository
    from apps.content.repositories.storage_key_locks import lock_storage_keys

    repo = RecitationTrackRepository()
    kept = failed = 0
    for start in range(0, len(file_names), _FILE_CLEANUP_CHUNK):
        chunk = file_names[start : start + _FILE_CLEANUP_CHUNK]
        with transaction.atomic():
            lock_storage_keys(chunk)
            in_use = repo.get_file_names_in_use(chunk)
            kept += len(in_use)
            for name in chunk:
                if name in in_use:
                    continue
                try:
                    default_storage.delete(name)
                except Exception as e:
                    failed += 1
                    logger.warning(f"Failed to delete file {name}: {e}")
    logger.info(
        f"Task completed [task=delete_recitation_track_files_task, files={len(file_names)}, "
        f"kept_in_use={kept}, failed={failed}]"
    )


def queue_recitation_track_files_cleanup(file_names: list[str]) -> None:
    """After the current transaction commits, delete those of ``file_names`` that no track row
    (draft or published) or recitation version names any more (B40). Call it inside the
    transaction that deleted or repointed the rows."""
    names = sorted({name for name in file_names if name})
    if names:
        transaction.on_commit(lambda: delete_recitation_track_files_task.delay(names), robust=True)


def queue_recitation_track_slicing(track_ids: list[int]) -> None:
    """After the current transaction commits, slice the ayahs of these (published) tracks.
    Draft tracks are skipped by the slicer itself."""
    for track_id in dict.fromkeys(track_ids):
        transaction.on_commit(lambda t=track_id: slice_recitation_track_task.delay(t), robust=True)


@shared_task(
    bind=True,
    max_retries=3,
    soft_time_limit=3000,
    time_limit=3300,
)
def generate_track_qualities_task(self, track_id: int) -> dict | None:
    """
    Transcode one uploaded track into its requested lower bitrates (generated qualities).

    Routed to the "transcode" queue (CELERY_TASK_ROUTES), which only the
    celery-transcode-worker consumes, one job at a time: transcoding is CPU-heavy and must
    not hold the default worker's slots. Retries transient storage failures with the same
    linear backoff as the peaks task; any other failure is stored on the track
    (generation_status "failed") for the portal to show, and not retried.

    Time limits: LAME encodes a two-hour surah in about two to three minutes per bitrate on
    one thread; up to six bitrates plus the offset analysis stay well inside 50 minutes.
    """
    logger.info(f"Task started [task=generate_track_qualities_task, task_id={self.request.id}, track_id={track_id}]")
    from apps.content.services.admin.recitation_quality_generation_service import RecitationQualityGenerationService
    from apps.core.ninja_utils.errors import ItqanError

    service = RecitationQualityGenerationService()
    try:
        result = service.generate_for_track(track_id)
    except ItqanError as exc:
        if exc.error_name == "storage_error":
            # The file the job claimed: a restore may have given the track other audio, with its own job.
            audio_name = (exc.extra or {}).get("audio_name")
            if self.request.retries < self.max_retries:
                logger.warning(
                    f"Retrying generate_track_qualities_task [task_id={self.request.id}, track_id={track_id}, "
                    f"retry={self.request.retries + 1}/{self.max_retries}]"
                )
                # Pending again until the retry claims it, so a long queue doesn't make it look interrupted.
                service.repository.release_generation(track_id, audio_name=audio_name)
                try:
                    raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1)) from exc
                except Retry:
                    raise
                except Exception:
                    # The retry could not be queued: record it, or the track waits for a job forever.
                    logger.exception(f"Failed to queue the generation retry [track_id={track_id}]")
                    service.repository.fail_pending_generation(track_id, "queue_unavailable", audio_name=audio_name)
                    return None
            service.mark_failed(track_id, exc.error_name, audio_name=audio_name)
        logger.error(
            f"Task failed [task=generate_track_qualities_task, task_id={self.request.id}, track_id={track_id}, "
            f"error_name={exc.error_name}]"
        )
        return None

    logger.info(
        f"Task completed [task=generate_track_qualities_task, task_id={self.request.id}, track_id={track_id}, "
        f"generated={len(result['generated'])}, skipped={result['skipped']}]"
    )
    return result


@shared_task(
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=30,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
    soft_time_limit=300,
    time_limit=360,
)
def sync_generated_timings_task(self, source_track_ids: list[int]) -> int:
    """Copy the current timings of these source tracks onto their generated tracks (with each offset)."""
    from apps.content.services.admin.recitation_quality_generation_service import RecitationQualityGenerationService

    updated = RecitationQualityGenerationService().sync_timings(source_track_ids)
    logger.info(
        f"Task completed [task=sync_generated_timings_task, task_id={self.request.id}, "
        f"sources={len(source_track_ids)}, updated={updated}]"
    )
    return updated


@shared_task
def requeue_lost_generation_jobs_task() -> int:
    """Every 15 minutes (beat): queue again the generation jobs whose message never reached the queue."""
    from apps.content.services.admin.recitation_quality_generation_service import requeue_lost_generation_jobs

    count = requeue_lost_generation_jobs()
    logger.info(f"Task completed [task=requeue_lost_generation_jobs_task, requeued={count}]")
    return count
