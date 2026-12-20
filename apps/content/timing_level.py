"""
Timing level of a recitation: how fine-grained its timings are.

Ayah timings (`RecitationAyahTiming`) come from every timing upload. Alignment files that also
carry breath groups or words fill `RecitationSentenceTiming` / `RecitationWordTiming`, and the
level is the finest one present: `word`, then `sentence`, then `ayah`, else none.

The level is read from `Exists` annotations on the asset row (`timing_level_annotations`), so
a list adds correlated subqueries to its main query instead of a query per row.
"""

from typing import Literal

from django.db.models import Exists, Model, OuterRef

from apps.content.models import (
    RecitationAyahTiming,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationWordTiming,
)

TimingLevel = Literal["ayah", "word", "sentence"]

TIMING_LEVEL_DESCRIPTION = (
    "Finest timing the recitation has: `word`, `sentence` (breath groups) or `ayah`; null without timings."
)
TIMING_LEVELS_DESCRIPTION = (
    "Every timing level the recitation has, coarsest first (`ayah`, `sentence`, `word`); empty without timings."
)


def _timings_exists(model: type[Model], *, visible_qualities_only: bool) -> Exists:
    # Consumers read the published version's rows of visible qualities; the portal reads the
    # drafts it edits (B40).
    if visible_qualities_only:
        tracks = RecitationSurahTrack.objects.filter(asset=OuterRef("pk"), is_published=True, quality__is_visible=True)
    else:
        tracks = RecitationSurahTrack.objects.filter(asset=OuterRef("pk"), is_published=False)
    # Asset -> its tracks -> one index probe per track into the timings. Joining the timings to the
    # tracks instead let Postgres scan a timing table per asset row: up to 10 s on /cms-api/assets/
    # in production (Sentry 169007694).
    return Exists(tracks.filter(Exists(model.objects.filter(track=OuterRef("pk")))))


def has_ayah_timings_exists(*, visible_qualities_only: bool) -> Exists:
    """`Exists` for an asset row (``OuterRef("pk")``) that has at least one ayah timing.

    Consumer surfaces pass ``visible_qualities_only=True``: only published rows of visible
    qualities count (a hidden or unpublished quality is withdrawn from consumers). The
    portal counts the drafts of every quality.
    """
    return _timings_exists(RecitationAyahTiming, visible_qualities_only=visible_qualities_only)


def timing_level_annotations(*, visible_qualities_only: bool, with_ayah: bool = True) -> dict[str, Exists]:
    """Annotations `timing_level_of` reads: `has_ayah_timings` (unless the caller already counts
    ayah timings), `has_sentence_timings` and `has_word_timings`."""
    annotations = {
        "has_sentence_timings": _timings_exists(
            RecitationSentenceTiming, visible_qualities_only=visible_qualities_only
        ),
        "has_word_timings": _timings_exists(RecitationWordTiming, visible_qualities_only=visible_qualities_only),
    }
    if with_ayah:
        annotations["has_ayah_timings"] = has_ayah_timings_exists(visible_qualities_only=visible_qualities_only)
    return annotations


def timing_level(
    has_ayah_timings: bool | None, has_sentence_timings: bool | None = False, has_word_timings: bool | None = False
) -> TimingLevel | None:
    """The finest level present."""
    if has_word_timings:
        return "word"
    if has_sentence_timings:
        return "sentence"
    return "ayah" if has_ayah_timings else None


def timing_levels_of(obj: object) -> list[TimingLevel]:
    """Every level of an asset annotated with `timing_level_annotations`, coarsest first."""
    flags = (
        ("ayah", getattr(obj, "has_ayah_timings", False)),
        ("sentence", getattr(obj, "has_sentence_timings", False)),
        ("word", getattr(obj, "has_word_timings", False)),
    )
    return [level for level, present in flags if present]


def timing_level_of(obj: object, *, has_ayah_timings: bool | None = None) -> TimingLevel | None:
    """The level of an asset annotated with `timing_level_annotations`."""
    if has_ayah_timings is None:
        has_ayah_timings = getattr(obj, "has_ayah_timings", None)
    return timing_level(
        has_ayah_timings, getattr(obj, "has_sentence_timings", False), getattr(obj, "has_word_timings", False)
    )
