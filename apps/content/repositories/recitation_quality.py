from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Case, Count, Exists, IntegerField, Max, OuterRef, Q, Value, When

from apps.content.models import (
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationWordTiming,
)
from apps.content.repositories.generation_state import generation_in_progress_q, generation_interrupted_q
from apps.content.timing_coverage import timing_coverage_subqueries

if TYPE_CHECKING:
    from django.db.models import QuerySet


# The state a generated quality copies from its source quality: set when it is created and
# kept in sync when the source changes. One list, so a later publish/version state (B40)
# only needs adding here.
GENERATED_QUALITY_STATE_FIELDS: tuple[str, ...] = ("is_visible",)


def source_tracks_q(prefix: str = "") -> Q:
    """Draft tracks uploaded to a quality (not copies, with a file): what copies are made from."""
    return Q(**{f"{prefix}is_published": False, f"{prefix}generated_from__isnull": True}) & ~Q(
        **{f"{prefix}audio_file": ""}
    )


class RecitationQualityRepository:
    def __init__(self) -> None:
        self.model = RecitationQuality

    def list_for_asset(self, asset_id: int, annotate_tracks_count: bool = False) -> QuerySet[RecitationQuality]:
        """Return an asset's qualities, default first then alphabetically."""
        qs = self.model.objects.filter(asset_id=asset_id).select_related("published_version")
        if annotate_tracks_count:
            qs = qs.annotate(
                tracks_count=Count("tracks", filter=Q(tracks__is_published=False)),
                # Source tracks whose lower-bitrate copies are still being made, and those that failed.
                generating_tracks_count=Count("tracks", filter=generation_in_progress_q("tracks__")),
                failed_generation_tracks_count=Count(
                    "tracks",
                    filter=Q(tracks__generation_status=RecitationSurahTrack.GenerationStatus.FAILED)
                    | generation_interrupted_q("tracks__"),
                ),
                # The highest bitrate of the uploaded (source) tracks: lower-bitrate copies are
                # only offered below it. Null for a generated quality, or while any file is
                # unmeasured (it might be higher), as generation then allows every bitrate.
                source_bitrate_kbps=Case(
                    When(
                        Exists(
                            # 0 kbps (stored by an older probe) is no measurement either.
                            RecitationSurahTrack.objects.filter(source_tracks_q(), quality=OuterRef("pk")).filter(
                                Q(bitrate_kbps__isnull=True) | Q(bitrate_kbps=0)
                            )
                        ),
                        then=Value(None),
                    ),
                    default=Max("tracks__bitrate_kbps", filter=source_tracks_q("tracks__")),
                    output_field=IntegerField(),
                ),
                # Which deeper timing levels the drafts hold (ayah follows timed_ayahs_count).
                has_sentence_timings=Exists(
                    RecitationSentenceTiming.objects.filter(track__quality=OuterRef("pk"), track__is_published=False)
                ),
                has_word_timings=Exists(
                    RecitationWordTiming.objects.filter(track__quality=OuterRef("pk"), track__is_published=False)
                ),
                **timing_coverage_subqueries(Q(quality=OuterRef("pk"))),
            )
        return qs.order_by("-is_default", "name")

    def get_by_slug(self, asset_id: int, slug: str, publisher_q: Q | None = None) -> RecitationQuality | None:
        """Return a single quality by its per-asset slug, or None when it does not exist."""
        qs = self.model.objects.filter(asset_id=asset_id, slug=slug)
        if publisher_q is not None:
            qs = qs.filter(publisher_q)
        return qs.first()

    def get_default_for_asset(self, asset_id: int) -> RecitationQuality | None:
        """
        Return the asset's default quality.

        Every recitation asset is given one at creation time (and existing assets were
        backfilled by migration 0048), so a missing default means the asset predates
        the quality feature or was created outside the service layer.
        """
        return self.model.objects.filter(asset_id=asset_id, is_default=True).first()

    def create_quality(
        self,
        *,
        asset_id: int,
        name: str,
        name_ar: str | None = None,
        name_en: str | None = None,
        is_default: bool = False,
    ) -> RecitationQuality:
        """Persist a new quality. The slug is derived from the name by the model."""
        return self.model.objects.create(
            asset_id=asset_id,
            name=name,
            name_ar=name_ar,
            name_en=name_en,
            is_default=is_default,
        )

    def update_quality(
        self, quality: RecitationQuality, fields: dict[str, str | bool | None], also_save: tuple[str, ...] = ()
    ) -> RecitationQuality:
        """Apply field updates to a quality and save only those fields (plus ``also_save``).

        A full save would also write the other loaded values, such as a visibility a source
        change has updated since this quality was read.
        """
        for field, value in fields.items():
            setattr(quality, field, value)
        update_fields = list(dict.fromkeys([*fields, *also_save, "updated_at"]))
        if "name" in fields:
            # Assigning ``name`` writes the active language's translation field too.
            update_fields = list(dict.fromkeys([*update_fields, "name_ar", "name_en"]))
        quality.save(update_fields=update_fields)
        return quality

    def current_names(self, quality_id: int) -> tuple[str | None, str | None]:
        """The quality's stored (name_ar, name_en)."""
        return self.model.objects.values_list("name_ar", "name_en").get(pk=quality_id)

    def lock_quality(self, quality_id: int) -> None:
        """Row-lock a quality until commit (call inside a transaction)."""
        list(self.model.objects.select_for_update().filter(pk=quality_id).values_list("pk", flat=True))

    def copy_state_to_generated(self, source: RecitationQuality) -> list[RecitationQuality]:
        """Give every quality generated from ``source`` the source's state; return the ones changed."""
        changed = []
        for generated in RecitationQuality.objects.filter(generated_from=source):
            fields = [f for f in GENERATED_QUALITY_STATE_FIELDS if getattr(generated, f) != getattr(source, f)]
            if not fields:
                continue
            for field in fields:
                setattr(generated, field, getattr(source, field))
            generated.save(update_fields=[*fields, "updated_at"])
            changed.append(generated)
        return changed

    def delete_quality(self, quality: RecitationQuality) -> list[RecitationQuality]:
        """Delete a quality. Its tracks and their ayah timings cascade with it, and so do the
        qualities generated from it (B43), which are returned so their caches can be cleared."""
        generated = list(RecitationQuality.objects.filter(generated_from=quality))
        quality.delete()
        return generated
