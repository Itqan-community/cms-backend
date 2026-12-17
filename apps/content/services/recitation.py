from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.db.models import ProtectedError, Q, QuerySet
from django.utils.translation import gettext as _

from apps.content.models import CategoryChoice, LicenseChoice, Qiraah, Reciter, Riwayah, StatusChoice
from apps.content.repositories.recitation import RecitationRepository
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.services.asset_access import guard_channel_changes
from apps.content.services.asset_slug import AssetSlugService
from apps.content.services.recitation_quality_resolution import find_quality_by_token, is_served_quality
from apps.core.ninja_utils.errors import ItqanError
from apps.package_manager.services.shelf import guard_shelf_suspension
from apps.publishers.models import Publisher
from config.settings.base import CLOUDFLARE_R2_PUBLIC_BASE_URL

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from apps.content.models import Asset, RecitationQuality, RecitationSurahTrack


class RecitationService:
    """Business layer for recitation reads/writes; owns validation and 404 semantics."""

    def __init__(self, repo: RecitationRepository | None = None) -> None:
        self.repo = repo or RecitationRepository()

    def get_all_recitations(
        self, publisher_q: Q | None = None, filters: Any = None, annotate_surahs_count: bool = False
    ) -> QuerySet[Asset]:
        """
        Business Logic: Retrieve all recitations with optional filtering.
        """
        filters_dict = filters.model_dump(exclude_none=True) if filters and hasattr(filters, "model_dump") else {}
        return self.repo.list_recitations_qs(publisher_q, filters_dict, annotate_surahs_count=annotate_surahs_count)

    def _get_recitation_or_404(self, recitation_slug: str, publisher_q: Q | None = None) -> Asset:
        """Fetch a READY recitation by slug or raise the canonical 404 error."""
        recitation = self.repo.get_recitation(recitation_slug, publisher_q=publisher_q)
        if recitation is None:
            raise ItqanError(
                error_name="recitation_not_found",
                message=_("Recitation with slug {slug} not found.").format(slug=recitation_slug),
                status_code=404,
            )
        return recitation

    def get_recitation_for_upload(self, asset_id: int, publisher_q: Q | None = None) -> Asset:
        """Resolve an upload target inside the caller's publisher scope."""
        recitation = self.repo.get_recitation_by_id(asset_id, publisher_q=publisher_q)
        if recitation is None:
            raise ItqanError(
                error_name="asset_not_found",
                message=_("Asset with id {id} not found.").format(id=asset_id),
                status_code=404,
            )
        return recitation

    def delete_ayah_timings(self, asset_id: int, quality_id: int) -> int:
        """
        Remove all ayah timings of one quality, keeping its surah tracks; return the count.

        The caller resolves the asset (publisher-scoped) and the quality first, then
        re-syncs that quality's recitations JSON and busts the public caches. Sliced ayah
        MP3s are removed from storage by a task once the transaction commits, so a rollback
        never leaves rows pointing at deleted files.
        """
        from apps.content.tasks import delete_storage_files_task

        deleted, file_names = self.repo.delete_ayah_timings(asset_id, quality_id)
        if file_names:
            transaction.on_commit(lambda: delete_storage_files_task.delay(file_names))
        logger.info(
            f"Deleted ayah timings [asset_id={asset_id}, quality_id={quality_id}, deleted={deleted}, "
            f"sliced_files={len(file_names)}]"
        )
        return deleted

    def delete_tracks(self, track_ids: list[int], publisher_q: Q | None = None) -> list[RecitationQuality]:
        """
        Delete surah tracks (with their timings) in one go; return the qualities they belonged to.

        The generated (lower-bitrate) copies of the tracks are deleted with them.

        Every id must name a track inside the caller's publisher scope, or nothing is deleted.
        After commit, a task removes the files and each affected quality's recitations JSON is
        rebuilt; the caller clears the public caches of the returned qualities.
        """
        from apps.content.tasks import delete_recitation_track_files_task, sync_recitations_json_task

        unique_ids = list(dict.fromkeys(track_ids))
        track_repo = RecitationTrackRepository()
        with transaction.atomic():
            tracks = track_repo.get_recitation_tracks_by_ids(unique_ids, publisher_q=publisher_q, lock=True)
            if not unique_ids or len(tracks) != len(unique_ids):
                raise ItqanError(
                    error_name="track_not_found",
                    message=_("Some track IDs are invalid or do not exist."),
                    status_code=400,
                )

            # Lower-bitrate copies the server generated from these tracks go with them.
            tracks += track_repo.get_generated_tracks_of([t.id for t in tracks], exclude_ids=unique_ids)
            file_names = track_repo.delete_recitation_tracks(tracks)
            qualities = list({track.quality_id: track.quality for track in tracks}.values())

            if file_names:
                transaction.on_commit(lambda: delete_recitation_track_files_task.delay(file_names), robust=True)
            for quality in qualities:
                transaction.on_commit(
                    lambda q=quality: sync_recitations_json_task.delay(asset_id=q.asset_id, quality_id=q.id),
                    robust=True,
                )

        logger.info(
            f"Deleted recitation tracks [tracks={len(tracks)}, qualities={[q.id for q in qualities]}, "
            f"files={len(file_names)}]"
        )
        return qualities

    def create_recitation(
        self,
        *,
        publisher_id: int,
        name_ar: str,
        name_en: str,
        description_ar: str,
        description_en: str,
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
        slug: str | None = None,
    ) -> Asset:
        """
        Business Logic: Create a new recitation.
        Validates publisher exists and computes base name/description.
        """
        # Trim all fields
        normalized_name_ar = (name_ar or "").strip()
        normalized_name_en = (name_en or "").strip()
        normalized_description_ar = (description_ar or "").strip()
        normalized_description_en = (description_en or "").strip()

        # Compute base name and description
        name = normalized_name_ar or normalized_name_en
        if not name:
            raise ItqanError(
                error_name="recitation_name_required",
                message=_("Recitation name (Arabic or English) is required."),
                status_code=400,
            )

        description = normalized_description_ar or normalized_description_en

        # Validate metadata existence and relationships
        self._validate_recitation_metadata(
            publisher_id=publisher_id,
            reciter_id=reciter_id,
            qiraah_id=qiraah_id,
            riwayah_id=riwayah_id,
        )

        # No AI here: the portal sends the slug its Translate call returned (POST /portal/ai/translate/).
        slug = AssetSlugService().resolve_slug(
            category=CategoryChoice.RECITATION,
            requested=slug,
            name_en=normalized_name_en,
            name_ar=normalized_name_ar,
            reciter_id=reciter_id,
            riwayah_id=riwayah_id,
            year=year,
        )
        recitation = self.repo.create_recitation(
            slug=slug,
            publisher_id=publisher_id,
            name=name,
            name_ar=normalized_name_ar,
            name_en=normalized_name_en,
            description=description,
            description_ar=normalized_description_ar,
            description_en=normalized_description_en,
            license=license,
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
            status=status,
        )
        logger.info(
            f"Recitation created [asset_id={recitation.pk}, publisher_id={publisher_id}, reciter_id={reciter_id}]"
        )
        return recitation

    def update_recitation(
        self,
        recitation_slug: str,
        fields: dict[str, Any],
        publisher_q: Q | None = None,
    ) -> Asset:
        """
        Business Logic: Update an existing recitation.
        """
        asset = self._get_recitation_or_404(recitation_slug, publisher_q=publisher_q)

        guard_channel_changes(asset, fields)
        guard_shelf_suspension(asset, fields)

        # Defaults for generated (lower-bitrate) qualities: None means "leave as is".
        for field in ("generate_lower_qualities", "generated_bitrates_kbps"):
            if field in fields and fields[field] is None:
                fields.pop(field)
        if "generated_bitrates_kbps" in fields:
            from apps.content.services.admin.recitation_quality_generation_service import validate_bitrates

            fields["generated_bitrates_kbps"] = validate_bitrates(fields["generated_bitrates_kbps"])

        # Trim input fields if present
        for field in ["name_ar", "name_en", "description_ar", "description_en"]:
            if field in fields:
                fields[field] = (fields[field] or "").strip()

        # Validate name fields if user is trying to update them
        if "name_ar" in fields or "name_en" in fields:
            final_name_ar = fields.get("name_ar") if "name_ar" in fields else getattr(asset, "name_ar", "")
            final_name_en = fields.get("name_en") if "name_en" in fields else getattr(asset, "name_en", "")

            if not final_name_ar and not final_name_en:
                raise ItqanError(
                    error_name="recitation_name_required",
                    message=_("Recitation name (Arabic or English) is required."),
                    status_code=400,
                )

        # Validate metadata if any ID is changing
        if any(f in fields for f in ["publisher_id", "reciter_id", "qiraah_id", "riwayah_id"]):
            self._validate_recitation_metadata(
                publisher_id=fields.get("publisher_id", asset.publisher_id),
                reciter_id=fields.get("reciter_id", asset.reciter_id),
                qiraah_id=fields.get("qiraah_id", asset.qiraah_id),
                riwayah_id=fields.get("riwayah_id", asset.riwayah_id),
                # Only when the pair itself changes: a pair saved before the check must not block other edits,
                # even when a full update resends it unchanged.
                check_pair=fields.get("qiraah_id", asset.qiraah_id) != asset.qiraah_id
                or fields.get("riwayah_id", asset.riwayah_id) != asset.riwayah_id,
            )

        updated = self.repo.update_recitation(asset, fields=fields)
        logger.info(f"Recitation updated [asset_id={updated.pk}, slug={recitation_slug}]")
        return updated

    def _validate_recitation_metadata(
        self,
        publisher_id: int,
        reciter_id: int,
        qiraah_id: int | None,
        riwayah_id: int | None,
        check_pair: bool = True,
    ) -> None:
        """
        Ensures all foreign keys exist and are consistent: a riwayah must belong to the recitation's qiraah.
        """
        if not Publisher.objects.filter(id=publisher_id).exists():
            raise ItqanError(
                error_name="publisher_not_found",
                message=_("Publisher with id {id} not found.").format(id=publisher_id),
                status_code=404,
            )

        if not Reciter.objects.filter(id=reciter_id).exists():
            raise ItqanError(
                error_name="reciter_not_found",
                message=_("Reciter with id {id} not found.").format(id=reciter_id),
                status_code=404,
            )

        if qiraah_id and not Qiraah.objects.filter(id=qiraah_id).exists():
            raise ItqanError(
                error_name="qiraah_not_found",
                message=_("Qiraah with id {id} not found.").format(id=qiraah_id),
                status_code=404,
            )

        if riwayah_id and not Riwayah.objects.filter(id=riwayah_id).exists():
            raise ItqanError(
                error_name="riwayah_not_found",
                message=_("Riwayah with id {id} not found.").format(id=riwayah_id),
                status_code=404,
            )

        if (
            check_pair
            and qiraah_id
            and riwayah_id
            and not Riwayah.objects.filter(id=riwayah_id, qiraah_id=qiraah_id).exists()
        ):
            raise ItqanError(
                error_name="invalid_riwayah_qiraah_combo",
                message=_("This riwayah does not belong to the chosen qiraah."),
                status_code=400,
            )

    def delete_recitation(self, recitation_slug: str, publisher_q: Q | None = None) -> None:
        """
        Business Logic: Delete a recitation and its resource.
        """
        asset = self._get_recitation_or_404(recitation_slug, publisher_q=publisher_q)
        # Once apps got any version (the migrated 1.0 included) a recitation stays: apps and
        # projects may pin it. Unpublishing or hiding it is the way out (B40 decision B).
        if self.repo.was_ever_published(asset):
            raise ItqanError(
                error_name="related_objects_exist",
                message=_(
                    "This recitation has been published, so it can't be deleted. Unpublish its qualities or hide it instead."
                ),
                status_code=400,
            )
        try:
            self.repo.delete_recitation(asset)
            logger.info(f"Recitation deleted [asset_id={asset.pk}, slug={recitation_slug}]")
        except ProtectedError as exc:
            raise ItqanError(
                error_name="related_objects_exist",
                message=str(_("Cannot delete Recitation because they are referenced through other objects")),
                status_code=400,
            ) from exc

    def get_asset_tracks(
        self,
        asset_id: int,
        publisher_q: Q,
        prefetch_timings: bool = False,
        quality: str | None = None,
        require_visible_quality: bool = False,
    ) -> QuerySet[RecitationSurahTrack]:
        """
        Business Logic: Retrieve tracks for a specific asset if it belongs to the publisher.

        Results are scoped to one quality (variant): the one identified by ``quality``,
        which accepts either the quality's slug or its name, or the asset's default
        quality when it is None. An unresolvable value raises ``quality_not_found``
        rather than returning an empty list, so callers can tell a typo apart from a
        quality that has no tracks yet.
        """
        quality_id = None
        if quality is not None:
            matched = find_quality_by_token(asset_id, quality, require_visible=require_visible_quality)
            if matched is None:
                raise ItqanError(
                    error_name="quality_not_found",
                    message=_("Quality {quality} not found.").format(quality=quality),
                    status_code=404,
                )
            quality_id = matched.id

        return self.repo.list_recitation_tracks_for_asset(
            asset_id,
            publisher_q=publisher_q,
            prefetch_timings=prefetch_timings,
            quality_id=quality_id,
        )

    def get_all_reciters(self, publisher_q: Q, filters: Any = None) -> QuerySet:
        """
        Business Logic: Retrieve all reciters that have READY recitations for a specific publisher/tenant.
        """
        filters_dict = filters.model_dump(exclude_none=True) if filters and hasattr(filters, "model_dump") else {}
        return self.repo.list_reciters_qs(publisher_q, filters_dict=filters_dict)

    def get_sample_recitation(self, publisher_q: Q | None = None) -> Asset | None:
        """
        Business Logic: First complete READY recitation for the public media-player
        sample endpoint (None when no qualifying recitation exists).
        """
        return self.repo.get_sample_asset(publisher_q)

    def get_sample_track(self, asset_id: int, surah_number: int) -> RecitationSurahTrack | None:
        """
        Business Logic: The default-quality track covering one surah of the
        sample recitation, with ayah timings prefetched in playback order.
        """
        return self.repo.get_default_track_for_surah(asset_id, surah_number)

    def get_range_segment(
        self,
        asset_id: int,
        surah_number: int,
        from_ayah: int,
        to_ayah: int,
        quality: str | None = None,
        require_visible_quality: bool = True,
    ) -> tuple[RecitationSurahTrack, Any, list[Any], int, int]:
        # Resolve and validate one contiguous ayah range within a single surah.
        # Returns (track, quality, timings_subset, start_ms, end_ms) where the
        # subset covers every ayah in [from_ayah, to_ayah] in playback order.
        # Range problems (order, bounds, gaps) raise 400 validation_error so
        # clients can tell bad input apart from a missing track (404).
        from apps.core.mixins.constants import QURAN_SURAHS

        if surah_number not in QURAN_SURAHS:
            raise ItqanError(
                error_name="validation_error",
                message=_("Surah {surah} is out of range (1-114).").format(surah=surah_number),
                status_code=400,
            )

        if from_ayah > to_ayah:
            raise ItqanError(
                error_name="validation_error",
                message=_("Invalid ayah range: from ({from_ayah}) must not exceed to ({to_ayah}).").format(
                    from_ayah=from_ayah, to_ayah=to_ayah
                ),
                status_code=400,
            )

        ayahs_count = QURAN_SURAHS[surah_number]["ayahs_count"]

        if from_ayah < 1 or to_ayah > ayahs_count:
            raise ItqanError(
                error_name="validation_error",
                message=_("Ayah range {from_ayah}-{to_ayah} is outside surah {surah} (1-{max}).").format(
                    from_ayah=from_ayah,
                    to_ayah=to_ayah,
                    surah=surah_number,
                    max=ayahs_count,
                ),
                status_code=400,
            )

        quality_id = None
        matched_quality = None

        if quality is not None:
            matched_quality = find_quality_by_token(
                asset_id,
                quality,
                require_visible=require_visible_quality,
            )

            if matched_quality is None:
                raise ItqanError(
                    error_name="quality_not_found",
                    message=_("Quality {quality} not found.").format(quality=quality),
                    status_code=404,
                )

            quality_id = matched_quality.id

        track = self.repo.get_single_track(
            asset_id,
            surah_number,
            quality_id=quality_id,
        )

        if track is None:
            raise ItqanError(
                error_name="track_not_found",
                message=_("No track for surah {surah} on this recitation.").format(surah=surah_number),
                status_code=404,
            )

        if matched_quality is None:
            matched_quality = track.quality
            if require_visible_quality and not is_served_quality(matched_quality):
                # The omitted-quality path resolves the default variant without
                # consulting visibility (the repo lookup filters is_default
                # only). A hidden default must 404 like an explicitly requested
                # hidden quality -- otherwise its audio stays publicly servable
                # (CWE-862). track.quality is select_related, so this adds no query.
                raise ItqanError(
                    error_name="quality_not_found",
                    message=_("Default quality for asset {id} not found.").format(id=asset_id),
                    status_code=404,
                )

        by_ayah = {t.ayah_key: t for t in track.ayah_timings.all()}

        subset = []

        for ayah_number in range(from_ayah, to_ayah + 1):
            timing = by_ayah.get(f"{surah_number}:{ayah_number}")

            if timing is None:
                raise ItqanError(
                    error_name="validation_error",
                    message=_("Ayah {surah}:{ayah} has no timing on this track.").format(
                        surah=surah_number,
                        ayah=ayah_number,
                    ),
                    status_code=400,
                )

            subset.append(timing)

        start_ms = subset[0].start_ms
        end_ms = subset[-1].end_ms

        if end_ms <= start_ms:
            raise ItqanError(
                error_name="validation_error",
                message=_("Ayah range {from_ayah}-{to_ayah} has invalid timings.").format(
                    from_ayah=from_ayah,
                    to_ayah=to_ayah,
                ),
                status_code=400,
            )

        return track, matched_quality, subset, start_ms, end_ms

    def get_ayah_audio_data(
        self,
        asset_id: int,
        ayah_key: str,
        quality: str | None = None,
        publisher_q: Q | None = None,
        require_visible_quality: bool = False,
    ) -> dict[str, Any]:
        """
        Business Logic: Retrieve audio URL and metadata for a single ayah of an asset.

        Args:
            asset_id: The ID of the asset.
            ayah_key: Canonical ayah identifier (e.g. '2:255').
            quality: Optional quality slug or name variant.
            publisher_q: Optional publisher access constraint filter.
            require_visible_quality: When True, rejects hidden qualities (is_visible=False).

        Returns:
            Dict containing asset, quality, timing metadata, and Cloudflare R2 audio URL.
        """
        parts = ayah_key.strip().split(":")

        if len(parts) != 2:
            raise ItqanError(
                error_name="ayah_not_found",
                message=_("Ayah {ayah_key} not found.").format(ayah_key=ayah_key),
                status_code=404,
            )

        try:
            surah_number = int(parts[0])
            ayah_number = int(parts[1])
        except ValueError as exc:
            raise ItqanError(
                error_name="ayah_not_found",
                message=_("Ayah {ayah_key} not found.").format(ayah_key=ayah_key),
                status_code=404,
            ) from exc

        if not (1 <= surah_number <= 114) or ayah_number < 1:
            raise ItqanError(
                error_name="ayah_not_found",
                message=_("Ayah {ayah_key} not found.").format(ayah_key=ayah_key),
                status_code=404,
            )

        asset = self.repo.get_asset_object(
            asset_id,
            publisher_q=publisher_q,
        )

        if asset is None:
            raise ItqanError(
                error_name="asset_not_found",
                message=_("Asset with id {id} not found.").format(id=asset_id),
                status_code=404,
            )

        if quality is not None:
            quality_obj = find_quality_by_token(
                asset_id,
                quality,
                require_visible=require_visible_quality,
            )

            if quality_obj is None:
                raise ItqanError(
                    error_name="quality_not_found",
                    message=_("Quality {quality} not found.").format(quality=quality),
                    status_code=404,
                )
        else:
            default_qs = asset.recitation_qualities.filter(is_default=True)

            if require_visible_quality:
                default_qs = default_qs.filter(is_visible=True, published_version__isnull=False)

            quality_obj = default_qs.first()

            if quality_obj is None:
                raise ItqanError(
                    error_name="quality_not_found",
                    message=_("Default quality for asset {id} not found.").format(id=asset_id),
                    status_code=404,
                )

        normalized_ayah_key = f"{surah_number}:{ayah_number}"

        timing = self.repo.get_ayah_timing_for_asset(
            asset_id=asset_id,
            quality_id=quality_obj.id,
            surah_number=surah_number,
            ayah_key=normalized_ayah_key,
        )

        if timing is None:
            raise ItqanError(
                error_name="ayah_not_found",
                message=_("Ayah {ayah_key} not found.").format(ayah_key=ayah_key),
                status_code=404,
            )

        # Media URL generation: Follows the project-wide storage architecture
        # (MediaFileStorage / CLOUDFLARE_R2_PUBLIC_BASE_URL). Access control is enforced
        # at the API gateway layer via enforce_asset_access_on_public_api before this URL
        # is returned to consumers, matching recitation_track_list and samples endpoints.
        base_url = getattr(
            settings,
            "CLOUDFLARE_R2_PUBLIC_BASE_URL",
            CLOUDFLARE_R2_PUBLIC_BASE_URL,
        ).rstrip("/")

        # The slicer stores each ayah's MP3 under a content-addressed name on the row, so
        # read it from there. A row not sliced yet falls back to the old fixed key, as
        # before slices were content-addressed (the URL answers once slicing has run).
        slice_key = (
            timing.audio_file.name
            if timing.audio_file
            else f"uploads/assets/{asset_id}/recitations/{quality_obj.id}/{surah_number:03}/ayah_{ayah_number:03}.mp3"
        )
        audio_url = f"{base_url}/media/{slice_key}"

        # Prefer the exact size stored by the slicer on the timing row itself.
        # Fall back to the proportional estimate (track_size × ayah_ratio) for
        # timings that were created before the slicing pipeline ran or before
        # ITQ-7 was deployed, so callers always receive a reasonable value.
        size_bytes: int | None = timing.size_bytes if timing.size_bytes else None
        if size_bytes is None:
            track = timing.track
            if track and track.duration_ms and track.size_bytes:
                size_bytes = int(track.size_bytes * timing.duration_ms // track.duration_ms)

        return {
            "asset": asset,
            "quality": quality_obj,
            "surah_number": surah_number,
            "ayah_number": ayah_number,
            "ayah_key": normalized_ayah_key,
            "duration_ms": timing.duration_ms,
            "size_bytes": size_bytes,
            "audio_url": audio_url,
        }
