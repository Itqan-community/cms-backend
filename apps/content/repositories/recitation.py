from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.db import models, transaction
from django.db.models import Count, Exists, OuterRef, Prefetch, Q

from apps.content.models import (
    Asset,
    AssetVersion,
    CategoryChoice,
    LicenseChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSnapshot,
    RecitationTimingSource,
    RecitationVersionTrack,
    RecitationWordTiming,
    Reciter,
    Riwayah,
    StatusChoice,
    served_recitation_q,
)
from apps.content.repositories.base import BaseRecitationRepository
from apps.content.repositories.bulk_history import bulk_create_deletion_history

if TYPE_CHECKING:
    from django.db.models import QuerySet


class RecitationRepository(BaseRecitationRepository):
    """ORM access for recitation assets, qualities, tracks and timings."""

    def __init__(self) -> None:
        self.asset_model = Asset
        self.track_model = RecitationSurahTrack
        self.riwayah_model = Riwayah
        self.qiraah_model = Qiraah
        self.timing_model = RecitationAyahTiming

    def list_recitations_qs(
        self, publisher_q: Q | None, filters_dict: dict[str, Any], annotate_surahs_count: bool = False
    ) -> QuerySet[Asset]:
        """
        Returns a queryset of Asset objects.
        """
        qs = (
            self.asset_model.objects.select_related("publisher", "reciter", "riwayah", "qiraah")
            # Qualities are serialized on every list row, so prefetch them: the list is
            # paginated and resolving them lazily would be one extra query per row.
            .prefetch_related("recitation_qualities").filter(
                served_recitation_q(),
                category=CategoryChoice.RECITATION,
                status=StatusChoice.READY,
            )
        )

        if publisher_q is not None:
            qs = qs.filter(publisher_q)

        if filters_dict:
            if ids := filters_dict.get("id"):
                qs = qs.filter(id__in=ids)
            if reciter_ids := filters_dict.get("reciter_id"):
                qs = qs.filter(reciter_id__in=reciter_ids)
            if riwayah_ids := filters_dict.get("riwayah_id"):
                qs = qs.filter(
                    Q(riwayah_id__in=riwayah_ids)
                    # get recitations with combined riwayahs under one qiraah, but no single riwayah
                    | Q(riwayah__isnull=True, qiraah__in=Riwayah.objects.filter(id__in=riwayah_ids).values("qiraah_id"))
                )
            if qiraah_ids := filters_dict.get("qiraah_id"):
                qs = qs.filter(qiraah_id__in=qiraah_ids)
            if publisher_ids := filters_dict.get("publisher_id"):
                qs = qs.filter(publisher_id__in=publisher_ids)
            if madd_levels := filters_dict.get("madd_level"):
                qs = qs.filter(madd_level__in=madd_levels)
            if meem_behaviours := filters_dict.get("meem_behaviour"):
                qs = qs.filter(meem_behaviour__in=meem_behaviours)
            if year := filters_dict.get("year"):
                qs = qs.filter(year=year)
            if license_codes := filters_dict.get("license_code"):
                qs = qs.filter(license__in=license_codes)

        if annotate_surahs_count:
            # Count the default quality's tracks only. Counting every quality would
            # report 228 for a recitation published in two variants, when what the
            # caller wants is "how many surahs does this recitation cover".
            qs = qs.annotate(
                surahs_count=Count(
                    "recitation_tracks",
                    filter=Q(recitation_tracks__quality__is_default=True, recitation_tracks__is_published=True),
                    distinct=True,
                )
            )

        # Sorting support
        qs = qs.annotate(
            reciter_name=models.F("reciter__name"),
            qiraah_name=models.F("qiraah__name"),
            riwayah_name=models.F("riwayah__name"),
        )

        return qs.distinct()

    def get_recitation(self, recitation_slug: str, publisher_q: Q | None = None) -> Asset | None:
        """
        Get a single recitation asset by slug, optionally scoped by publisher membership.
        """
        try:
            qs = self.asset_model.objects.select_related("publisher", "reciter", "riwayah", "qiraah").prefetch_related(
                "versions", "recitation_qualities"
            )
            if publisher_q is not None:
                qs = qs.filter(publisher_q)
            return qs.get(slug=recitation_slug, category=CategoryChoice.RECITATION)
        except Asset.DoesNotExist:
            return None

    def get_recitation_by_id(self, asset_id: int, publisher_q: Q | None = None) -> Asset | None:
        """Get a recitation asset by ID, optionally scoped by publisher membership."""
        qs = self.asset_model.objects.filter(
            id=asset_id,
            category=CategoryChoice.RECITATION,
        )
        if publisher_q is not None:
            qs = qs.filter(publisher_q)
        return qs.first()

    def create_recitation(
        self,
        *,
        publisher_id: int,
        name: str,
        name_ar: str | None = None,
        name_en: str | None = None,
        description: str,
        description_ar: str | None = None,
        description_en: str | None = None,
        license: LicenseChoice,
        reciter_id: int,
        qiraah_id: int | None,
        riwayah_id: int | None,
        madd_level: Asset.MaddLevelChoice | None,
        meem_behaviour: Asset.MeemBehaviourChoice | None,
        year: int | None,
        is_open_access: bool = False,
        in_gallery: bool = True,
        in_public_api: bool = True,
        in_cli: bool = True,
        in_tenants: bool = True,
        status: StatusChoice = StatusChoice.READY,
        slug: str = "",
    ) -> Asset:
        """
        Create an Asset for a new Recitation.
        """
        with transaction.atomic():
            asset = self.asset_model.objects.create(
                slug=slug,
                publisher_id=publisher_id,
                status=status,
                category=CategoryChoice.RECITATION,
                name=name,
                name_ar=name_ar,
                name_en=name_en,
                description=description,
                description_ar=description_ar,
                description_en=description_en,
                license=license,
                language="ar",  # Default for recitations?
                file_size="",
                format="",
                reciter_id=reciter_id,
                qiraah_id=qiraah_id,
                riwayah_id=riwayah_id,
                madd_level=madd_level,
                meem_behaviour=meem_behaviour,
                year=year,
                is_open_access=is_open_access,
                in_gallery=in_gallery,
                in_public_api=in_public_api,
                in_cli=in_cli,
                in_tenants=in_tenants,
            )
            # The default quality is created by the post_save signal on Asset
            # (apps/content/signals.py), which keeps the invariant true for assets
            # created outside this repository too.

        return asset

    def update_recitation(
        self,
        asset: Asset,
        fields: dict[str, Any],
    ) -> Asset:
        """
        Update recitation asset fields.
        """
        translation_fields = {
            "name_ar",
            "name_en",
            "description_ar",
            "description_en",
        }

        with transaction.atomic():
            for field, value in fields.items():
                if field not in translation_fields:
                    setattr(asset, field, value)
                else:
                    setattr(asset, field, (value or "").strip())

            # Mirror localized fields into the unlocalized name/description
            if any(f in fields for f in ["name_ar", "name_en"]):
                name_ar = getattr(asset, "name_ar", "") or ""
                name_en = getattr(asset, "name_en", "") or ""
                asset.name = name_ar or name_en

            if any(f in fields for f in ["description_ar", "description_en"]):
                desc_ar = getattr(asset, "description_ar", "") or ""
                desc_en = getattr(asset, "description_en", "") or ""
                asset.description = desc_ar or desc_en

            asset.save()

        return asset

    def was_ever_published(self, asset: Asset) -> bool:
        """Whether any recitation version of ``asset`` was ever published (B40)."""
        return AssetVersion.objects.filter(
            asset=asset, recitation_quality__isnull=False, first_published_at__isnull=False
        ).exists()

    def delete_recitation(self, asset: Asset) -> None:
        """
        Delete a never-published recitation: its draft tracks with their timings (in bulk,
        files reference-checked after commit), its versions, the timing snapshots only they
        used, then the asset.
        """
        from apps.content.repositories.recitation_track import RecitationTrackRepository
        from apps.content.tasks import queue_recitation_track_files_cleanup

        with transaction.atomic():
            tracks = list(RecitationSurahTrack.objects.filter(asset=asset))
            file_names = RecitationTrackRepository().delete_recitation_tracks(tracks)
            versions = AssetVersion.objects.filter(asset=asset)
            snapshot_ids = set(
                RecitationVersionTrack.objects.filter(version__in=versions, timings__isnull=False).values_list(
                    "timings_id", flat=True
                )
            )
            versions.delete()
            if snapshot_ids:
                RecitationTimingSnapshot.objects.filter(id__in=snapshot_ids).exclude(
                    Exists(RecitationVersionTrack.objects.filter(timings_id=OuterRef("pk")))
                ).delete()
            asset.delete()
            queue_recitation_track_files_cleanup(file_names)

    def delete_ayah_timings(self, asset_id: int, quality_id: int) -> tuple[int, list[str]]:
        """
        Delete every ayah timing of one quality's draft, with its word and sentence
        timings (they only make sense against the ayah timings).

        Returns how many rows were removed and the storage names of their sliced ayah MP3s,
        which the caller removes after commit. A full recitation has ~6,200 rows, so this
        skips the per-row ``post_delete`` signals (one audit insert and one storage call
        each): the history tombstones are written in one bulk insert instead.
        """
        # The quality first, as creating a version does (it then locks the draft tracks): taking
        # track locks without it could deadlock against a version being created.
        list(RecitationQuality.objects.select_for_update().filter(pk=quality_id).values_list("pk", flat=True))
        # Then the quality's tracks, in id order as timing uploads do: a generation job
        # copying these timings (it locks its source track) then either finishes before this
        # delete selects the copies to re-sync, or waits and copies the emptied timings.
        list(
            RecitationSurahTrack.objects.filter(asset_id=asset_id, quality_id=quality_id, is_published=False)
            .order_by("id")
            .select_for_update(of=("self",))
            .values_list("id", flat=True)
        )
        for finer in (RecitationWordTiming, RecitationSentenceTiming, RecitationTimingSource):
            # No files and no history on these: a raw delete skips the per-row signals.
            finer.objects.filter(
                track__asset_id=asset_id, track__quality_id=quality_id, track__is_published=False
            )._raw_delete(finer.objects.db)

        timings = list(
            RecitationAyahTiming.objects.filter(
                track__asset_id=asset_id, track__quality_id=quality_id, track__is_published=False
            ).order_by("id")
        )
        if not timings:
            return 0, []

        bulk_create_deletion_history(RecitationAyahTiming, timings)

        deleted = RecitationAyahTiming.objects.filter(id__in=[t.id for t in timings])._raw_delete(
            RecitationAyahTiming.objects.db
        )
        return deleted, [t.audio_file.name for t in timings if t.audio_file]

    def get_recitation_asset(self, asset_id: int, publisher_q: Q | None) -> dict[str, Any] | None:
        """Build the public recitation summary dict for one asset, or None."""
        try:
            asset = self.get_asset_object(asset_id, publisher_q)
            if not asset:
                return None
            return {
                "id": asset.id,
                "name": asset.name,
                "description": asset.description,
            }
        except Asset.DoesNotExist:
            return None

    def get_asset_object(self, asset_id: int, publisher_q: Q | None) -> Asset | None:
        """Utility for internal use within the service if needed"""
        try:
            query = Q(
                id=asset_id,
                category=CategoryChoice.RECITATION,
                status=StatusChoice.READY,
            )
            if publisher_q is not None:
                query &= publisher_q
            return self.asset_model.objects.select_related("publisher").get(query)
        except Asset.DoesNotExist:
            return None

    def get_sample_asset(self, publisher_q: Q | None = None) -> Asset | None:
        """
        First READY recitation fit for a public media-player sample: the sample
        contract renders reciter/qiraah/riwayah, so incomplete assets are skipped
        rather than served with placeholder names.
        """
        qs = (
            self.asset_model.objects.select_related("publisher", "reciter", "riwayah", "qiraah")
            .filter(
                category=CategoryChoice.RECITATION,
                status=StatusChoice.READY,
                in_public_api=True,
                reciter__isnull=False,
                qiraah__isnull=False,
                riwayah__isnull=False,
            )
            .order_by("id")
        )
        if publisher_q is not None:
            qs = qs.filter(publisher_q)
        return qs.first()

    def get_default_track_for_surah(self, asset_id: int, surah_number: int) -> RecitationSurahTrack | None:
        """
        The default-quality track covering one surah, with its ayah timings
        prefetched in playback order -- the media-player sample needs both in
        a single query round-trip.
        """
        return (
            self.track_model.objects.select_related("quality")
            .prefetch_related(Prefetch("ayah_timings", queryset=RecitationAyahTiming.objects.order_by("start_ms")))
            .filter(asset_id=asset_id, quality__is_default=True, surah_number=surah_number, is_published=True)
            .first()
        )

    def get_single_track(
        self, asset_id: int, surah_number: int, quality_id: int | None = None
    ) -> RecitationSurahTrack | None:
        # Single-surah track for the ayah-range endpoint, with timings prefetched
        # in playback order. quality_id None serves the default variant (same
        # convention as list_recitation_tracks_for_asset) so callers that omit
        # ?quality keep working without resolving the quality first.
        query = Q(asset_id=asset_id, surah_number=surah_number, is_published=True)
        if quality_id is None:
            query &= Q(quality__is_default=True)
        else:
            query &= Q(quality_id=quality_id)
        return (
            self.track_model.objects.select_related("quality")
            .prefetch_related(Prefetch("ayah_timings", queryset=RecitationAyahTiming.objects.order_by("start_ms")))
            .filter(query)
            .first()
        )

    def list_recitation_tracks_for_asset(
        self,
        asset_id: int,
        publisher_q: Q | None,
        prefetch_timings: bool = False,
        quality_id: int | None = None,
    ) -> QuerySet[RecitationSurahTrack]:
        """
        Served tracks (the published version's rows) for one asset ordered by surah,
        optionally scoped to a quality and with ayah timings prefetched in playback order.
        """
        query = Q(asset_id=asset_id, is_published=True)
        if publisher_q is not None:
            query &= publisher_q

        if quality_id is None:
            # No quality requested: serve the default one so callers that predate the
            # quality feature keep seeing exactly one track per surah.
            query &= Q(quality__is_default=True)
        else:
            query &= Q(quality_id=quality_id)

        qs = self.track_model.objects.select_related("asset__reciter", "quality").filter(query).order_by("surah_number")
        if prefetch_timings:
            qs = qs.prefetch_related(
                Prefetch(
                    "ayah_timings",
                    queryset=RecitationAyahTiming.objects.order_by("start_ms"),
                )
            )
        return qs

    def list_reciters_qs(self, publisher_q: Q | None, filters_dict: dict[str, Any]) -> QuerySet[Reciter]:
        """
        Returns a queryset of Reciter objects that have READY recitation assets
        for the given publisher, with optional filters applied.
        """
        recitation_filter = Q(
            assets__category=CategoryChoice.RECITATION,
            assets__status=StatusChoice.READY,
        )
        if publisher_q is not None:
            recitation_filter &= publisher_q

        qs = (
            Reciter.objects.filter(
                is_active=True,
            )
            .filter(recitation_filter)
            .distinct()
            .annotate(
                recitations_count=Count(
                    "assets",
                    filter=recitation_filter,
                )
            )
            .order_by("name")
        )

        # Apply filters if provided
        if filters_dict:
            if names := filters_dict.get("name__in"):
                qs = qs.filter(name__in=names)
            if names_ar := filters_dict.get("name_ar__in"):
                qs = qs.filter(name_ar__in=names_ar)
            if slugs := filters_dict.get("slug__in"):
                qs = qs.filter(slug__in=slugs)
            if nationality := filters_dict.get("nationality"):
                qs = qs.filter(nationality=nationality)

        return qs

    def list_riwayahs_qs(self, publisher_q: Q | None, filters_dict: dict[str, Any]) -> QuerySet[Riwayah]:
        """
        Returns a queryset of Riwayah objects that have READY recitation assets.
        """
        recitation_filter = Q(
            assets__category=CategoryChoice.RECITATION,
            assets__riwayah__isnull=False,
            assets__status=StatusChoice.READY,
        )
        if publisher_q is not None:
            recitation_filter &= publisher_q

        qs = (
            self.riwayah_model.objects.filter(
                is_active=True,
            )
            .filter(recitation_filter)
            .distinct()
            .annotate(
                recitations_count=Count(
                    "assets",
                    filter=recitation_filter,
                )
            )
            .order_by("name")
            .select_related("qiraah")
        )

        if filters_dict:
            if "is_active" in filters_dict:
                qs = qs.filter(is_active=filters_dict.get("is_active"))
            if name := filters_dict.get("name"):
                qs = qs.filter(name__icontains=name)
            if slug := filters_dict.get("slug"):
                qs = qs.filter(slug__icontains=slug)
            if qiraah_id := filters_dict.get("qiraah_id"):
                qs = qs.filter(qiraah_id=qiraah_id)

        return qs

    def list_qiraahs_qs(self, publisher_q: Q | None, filters_dict: dict[str, Any]) -> QuerySet[Qiraah]:
        """
        Returns a queryset of Qiraah objects that have READY recitation assets through riwayahs.
        """
        recitation_filter = Q(
            riwayahs__assets__category=CategoryChoice.RECITATION,
            riwayahs__assets__riwayah__isnull=False,
            riwayahs__assets__status=StatusChoice.READY,
        )
        if publisher_q is not None:
            recitation_filter &= publisher_q

        qs = (
            self.qiraah_model.objects.filter(
                riwayahs__is_active=True,
            )
            .filter(recitation_filter)
            .distinct()
            .annotate(
                riwayahs_count=Count("riwayahs", filter=Q(is_active=True), distinct=True),
                recitations_count=Count(
                    "riwayahs__assets",
                    filter=recitation_filter,
                    distinct=True,
                ),
            )
            .order_by("name")
            .prefetch_related("riwayahs")
        )

        if filters_dict:
            if "is_active" in filters_dict:
                qs = qs.filter(is_active=filters_dict.get("is_active"))
            if name := filters_dict.get("name"):
                qs = qs.filter(name__icontains=name)
            if slug := filters_dict.get("slug"):
                qs = qs.filter(slug__icontains=slug)

        return qs

    def get_ayah_timing_for_asset(
        self, asset_id: int, quality_id: int, surah_number: int, ayah_key: str
    ) -> RecitationAyahTiming | None:
        """Fetch the timing record for a specific ayah scoped by asset, quality, and surah."""
        return (
            self.timing_model.objects.select_related("track", "track__asset", "track__quality")
            .filter(
                track__asset_id=asset_id,
                track__quality_id=quality_id,
                track__surah_number=surah_number,
                track__is_published=True,
                ayah_key=ayah_key,
            )
            .first()
        )
