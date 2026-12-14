"""
Whether a source track's generation job is still in progress.

A job "running" for longer than GENERATION_STALE_AFTER was stopped without recording it
(a deploy recreating the transcode worker, an out-of-memory kill, the hard time limit):
it will never finish, so it counts as failed ("interrupted") and can be retried.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from apps.content.models import RecitationSurahTrack

# Over generate_track_qualities_task's hard time limit (55 minutes).
GENERATION_STALE_AFTER = timedelta(hours=1)
INTERRUPTED_ERROR = "interrupted"

_PENDING = RecitationSurahTrack.GenerationStatus.PENDING
_RUNNING = RecitationSurahTrack.GenerationStatus.RUNNING


def _stale_cutoff() -> datetime:
    return timezone.now() - GENERATION_STALE_AFTER


def generation_interrupted(status: str, updated_at: datetime | None) -> bool:
    return status == _RUNNING and updated_at is not None and updated_at < _stale_cutoff()


def generation_in_progress(status: str, updated_at: datetime | None) -> bool:
    return status == _PENDING or (status == _RUNNING and not generation_interrupted(status, updated_at))


def generation_interrupted_q(prefix: str = "") -> Q:
    """Tracks (``prefix`` "tracks__" from a quality) whose running job was interrupted."""
    return Q(**{f"{prefix}generation_status": _RUNNING, f"{prefix}updated_at__lt": _stale_cutoff()})


def generation_in_progress_q(prefix: str = "") -> Q:
    """Tracks whose job is pending, or running and not interrupted."""
    return Q(**{f"{prefix}generation_status": _PENDING}) | Q(
        **{f"{prefix}generation_status": _RUNNING, f"{prefix}updated_at__gte": _stale_cutoff()}
    )
