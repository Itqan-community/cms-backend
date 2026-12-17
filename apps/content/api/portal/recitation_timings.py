"""The portal timing editor's API: one recitation track's ayah timings and their review state."""

from datetime import datetime
from typing import Any, Literal

from django.db import transaction
from django.db.models import IntegerField
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from ninja import Field, Schema

from apps.content.api.portal.asset_content import OPEN_ISSUE_STATUSES
from apps.content.cache import invalidate_recitation_quality_cache
from apps.content.models import ContentIssueReport, RecitationQuality
from apps.content.services.admin.recitation_quality_generation_service import schedule_generated_timings_sync
from apps.content.services.admin.recitation_track_timings_service import RecitationTrackTimingsService
from apps.content.services.issue_report import can_view_issue_reports
from apps.content.tasks import sync_recitations_json_task
from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import permission_class
from apps.core.permissions import PermissionChoice
from apps.publishers.middlewares.publisher_middleware import get_portal_publisher

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class TrackTimingAyahOut(Schema):
    ayah_key: str
    number: int
    text: str
    start_ms: int | None
    end_ms: int | None
    review_status: Literal["unreviewed", "approved", "flagged"] | None
    reviewed_by: str | None
    reviewed_at: datetime | None
    confidence: float | None = Field(None, description="Aligner confidence for the ayah (0..1), when the file gave one")


class TrackTimingWordOut(Schema):
    ayah_key: str
    order: int = Field(..., description="1-based place in what was recited in the ayah (repetitions included)")
    position: int | None = Field(None, description="1-based word position in the ayah's text, when known")
    text: str
    start_ms: int
    end_ms: int
    confidence: float | None
    repetition_type: str = Field(..., description='Why the word is recited again (e.g. "waqf_ibtida"); "" if not')


class TrackTimingSentenceOut(Schema):
    index: int = Field(..., description="1-based order of the sentence (breath group) in the track")
    start_ayah: int
    end_ayah: int
    text: str
    start_ms: int
    end_ms: int
    confidence: float | None
    repetition_type: str


class TrackTimingsOut(Schema):
    track_id: int
    asset_id: int
    quality_id: int
    surah_number: int
    duration_ms: int | None
    revision: str
    levels: list[Literal["ayah", "sentence", "word"]] = Field(
        ..., description="Timing levels the track has, coarsest first"
    )
    ayahs: list[TrackTimingAyahOut]
    words: list[TrackTimingWordOut] = Field(..., description="Word timings, by ayah then recited order")
    sentences: list[TrackTimingSentenceOut] = Field(..., description="Sentence (breath group) timings, by index")


@router.get(
    "recitation-tracks/{int:track_id}/timings/",
    response={
        200: TrackTimingsOut,
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["track_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def get_track_timings(request: Request, track_id: int):
    """Every ayah of the track's surah, with its Uthmani text, timing (null when untimed) and review state.

    `revision` fingerprints the timings; send it back when saving so a stale edit is refused.
    """
    service = RecitationTrackTimingsService()
    track = service.get_track(track_id, request.publisher_q("asset__publisher"))
    return service.read(track)


class TrackIssueSourceAppOut(Schema):
    name: str
    slug: str


class TrackIssueOut(Schema):
    id: int
    description: str
    status: ContentIssueReport.StatusChoice
    created_at: datetime
    source_app: TrackIssueSourceAppOut | None = Field(
        None, description="The app that sent the report on behalf of one of its users; null for a report made on Fanar"
    )


class TrackIssueGroupOut(Schema):
    """The open issue reports on one ayah of the track's surah."""

    ayah_key: str
    ayah: int
    issues: list[TrackIssueOut] = Field(..., description="Oldest first")


@router.get(
    "recitation-tracks/{int:track_id}/issues/",
    response={
        200: list[TrackIssueGroupOut],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["track_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def list_track_issues(request: Request, track_id: int):
    """The open (pending / under review) issue reports on the track's surah, grouped by ayah.

    Reports name a surah and ayah of the recitation, not a quality, so every quality's track of
    a surah shows the same reports. Reports without an ayah are left out: no ayah can show them.
    A user who may not view the selected publisher's issue reports gets none, so the editor still opens.
    """
    track = RecitationTrackTimingsService().get_track(track_id, request.publisher_q("asset__publisher"))
    if not can_view_issue_reports(request.user, get_portal_publisher(request)):
        return []
    reports = (
        ContentIssueReport.objects.filter(
            asset_id=track.asset_id,
            status__in=OPEN_ISSUE_STATUSES,
            context__surah__isnull=False,
            context__ayah__isnull=False,
        )
        .annotate(surah=Cast(KT("context__surah"), IntegerField()), ayah=Cast(KT("context__ayah"), IntegerField()))
        .filter(surah=track.surah_number)
        .select_related("source_app")
        .only("id", "description", "status", "created_at", "source_app__name", "source_app__slug")
        .order_by("ayah", "created_at", "id")
    )
    groups: dict[int, dict] = {}
    for report in reports:
        group = groups.get(report.ayah)
        if group is None:
            group = groups[report.ayah] = {
                "ayah_key": f"{track.surah_number}:{report.ayah}",
                "ayah": report.ayah,
                "issues": [],
            }
        group["issues"].append(report)
    return list(groups.values())


# The timing columns are 32-bit integers (PositiveIntegerField).
MAX_TIMING_MS = 2_147_483_647
# Words or sentences per save: Al-Baqarah has ~6.1k words, and closing tiny gaps can move most of them.
MAX_FINER_ROWS = 10_000


class TrackTimingIn(Schema):
    ayah_key: str = Field(..., max_length=20)
    start_ms: int = Field(..., ge=0, le=MAX_TIMING_MS)
    end_ms: int = Field(..., ge=0, le=MAX_TIMING_MS)


class TrackTimingWordIn(Schema):
    ayah_key: str = Field(..., max_length=20)
    order: int = Field(..., ge=1, le=32_767)
    start_ms: int = Field(..., ge=0, le=MAX_TIMING_MS)
    end_ms: int = Field(..., ge=0, le=MAX_TIMING_MS)


class TrackTimingSentenceIn(Schema):
    start_ayah: int = Field(..., ge=1, le=286)
    end_ayah: int = Field(..., ge=1, le=286)
    start_ms: int = Field(..., ge=0, le=MAX_TIMING_MS)
    end_ms: int = Field(..., ge=0, le=MAX_TIMING_MS)
    text: str = Field("", max_length=5_000)


class TrackTimingsIn(Schema):
    revision: str
    ayahs: list[TrackTimingIn] = Field(..., max_length=300)
    words: list[TrackTimingWordIn] = Field(
        default_factory=list, max_length=MAX_FINER_ROWS, description="Changed word timings; each word must exist"
    )
    sentences: list[TrackTimingSentenceIn] | None = Field(
        None,
        max_length=MAX_FINER_ROWS,
        description="When given, the full sentence list replacing the track's (renumbered 1..n in time order)",
    )


class TrackTimingsSaveOut(TrackTimingsOut):
    changed: list[str]


class TimingValidationErrorItem(Schema):
    ayah_key: str = Field(..., description="The ayah (a sentence: the ayah it starts in)")
    code: Literal[
        "ayah_not_in_surah",
        "duplicate_ayah",
        "start_not_before_end",
        "end_after_track",
        "overlap",
        "word_not_found",
        "duplicate_word",
        "word_start_not_before_end",
        "word_end_after_track",
        "word_overlap",
        "word_outside_ayah",
        "sentence_start_not_before_end",
        "sentence_end_after_track",
        "sentence_overlap",
        "sentence_ayahs_invalid",
    ]
    level: Literal["word", "sentence"] | None = Field(
        None, description="Set for a word or sentence; absent for an ayah"
    )
    order: int | None = Field(None, description="The word's recited order, for a word")
    index: int | None = Field(None, description="The sentence's place in the sent list (time order), for a sentence")


class TimingsConflictExtra(Schema):
    revision: str


@router.put(
    "recitation-tracks/{int:track_id}/timings/",
    response={
        200: TrackTimingsSaveOut,
        400: NinjaErrorResponse[Literal["validation_error"], list[TimingValidationErrorItem] | list[dict[str, Any]]]
        | NinjaErrorResponse[Literal["track_duration_unknown"]]
        | NinjaErrorResponse[Literal["generated_quality_read_only"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["track_not_found"]],
        409: NinjaErrorResponse[Literal["timings_conflict"], TimingsConflictExtra],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPLOAD_TIMING)])
def save_track_timings(request: Request, track_id: int, data: TrackTimingsIn):
    """Save the listed ayahs' and words' timings for one track (those left out stay as they
    are) and, when `sentences` is given, replace the track's sentences with that full list.

    Send the `revision` from the last read: if someone saved in between, the request is
    refused with 409 `timings_conflict` and the current revision. A changed approved ayah
    goes back to unreviewed. `changed` lists the ayahs where anything changed. When an ayah's
    own times changed, the quality's recitations JSON is rebuilt, the public recitation caches
    are cleared and those ayahs are re-sliced; words and sentences are not published.

    A 400 `validation_error` comes in two shapes. Timings that parse but break the rules carry
    `extra=[{ayah_key, code, level?, order?, index?}]`. A body that does not match the schema (a missing field, a
    negative or out-of-range number, more than 300 ayahs or 10,000 words or sentences) is refused before that, with the
    project-wide shape: `extra` is the list of schema errors (`type`, `loc`, `msg`).
    """
    service = RecitationTrackTimingsService()
    with transaction.atomic():
        timings, changed, ayahs_changed = service.save(
            track_id,
            request.publisher_q("asset__publisher"),
            data.revision,
            [item.dict() for item in data.ayahs],
            request.user,
            words=[item.dict() for item in data.words],
            sentences=None if data.sentences is None else [item.dict() for item in data.sentences],
        )
        if changed:
            # Generated (lower-bitrate) copies of this track get the new timings too.
            schedule_generated_timings_sync(track_ids=[timings.track_id])
        if ayahs_changed:
            asset_id, quality_id = timings.asset_id, timings.quality_id

            # The editor saves the draft (B40): nothing served changes and drafts are never
            # sliced; the export rebuild is a no-op unless the published content differs.
            # Each step runs (and fails) on its own so a failed JSON rebuild neither turns the
            # saved request into a 500 nor skips the cache.
            # The export rebuild retries on its own (with backoff) if storage fails.
            transaction.on_commit(
                lambda: sync_recitations_json_task.delay(asset_id=asset_id, quality_id=quality_id), robust=True
            )
            transaction.on_commit(
                lambda: invalidate_recitation_quality_cache(asset_id, RecitationQuality.objects.get(pk=quality_id)),
                robust=True,
            )

    return TrackTimingsSaveOut(**timings.__dict__, changed=changed)


class TrackTimingsReviewIn(Schema):
    ayah_keys: list[str] = Field(..., min_length=1, max_length=300)
    status: Literal["approved", "flagged", "unreviewed"]
    # The revision the reviewer read; when sent, a stale one is refused with 409.
    revision: str | None = Field(None, max_length=64)


class TrackTimingReviewOut(Schema):
    ayah_key: str
    review_status: Literal["unreviewed", "approved", "flagged"]
    reviewed_by: str | None
    reviewed_at: datetime | None


class TrackTimingsReviewOut(Schema):
    ayahs: list[TrackTimingReviewOut]
    reviewed_count: int
    timed_count: int


@router.post(
    "recitation-tracks/{int:track_id}/timings/review/",
    response={
        200: TrackTimingsReviewOut,
        400: NinjaErrorResponse[Literal["ayah_not_timed"], list[str]] | NinjaErrorResponse[Literal["validation_error"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["track_not_found"]],
        409: NinjaErrorResponse[Literal["timings_conflict"], TimingsConflictExtra],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPLOAD_TIMING)])
def review_track_timings(request: Request, track_id: int, data: TrackTimingsReviewIn):
    """Mark timed ayahs approved, flagged or unreviewed (at most 300 per call).

    Review state is a QA tracker for the portal only: it changes neither the timings'
    revision nor anything published. Send the `revision` you read so an approval cannot land
    on times someone else saved since (409 `timings_conflict`).
    """
    with transaction.atomic():
        return RecitationTrackTimingsService().set_review(
            track_id,
            request.publisher_q("asset__publisher"),
            data.ayah_keys,
            data.status,
            request.user,
            revision=data.revision,
        )
