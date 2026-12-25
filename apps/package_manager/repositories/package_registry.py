from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Exists,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.utils import timezone

from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetLanguage,
    AssetVersion,
    AssetVersionChange,
    AssetVersionEntry,
    CategoryChoice,
    StatusChoice,
    VersionStateChoice,
    consumer_visible_q,
)
from apps.content.repositories.asset_content import AssetContentRepository
from apps.content.repositories.asset_review import AssetReviewRepository
from apps.content.services.asset_templates import unit_spec_for
from apps.content.timing_level import has_ayah_timings_exists
from apps.package_manager.models import Shelf

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser

    from apps.users.models import User

# Attributes set by :meth:`PackageRegistryRepository.prefetch_catalog_renditions`.
_CATALOG_RENDITIONS = "catalog_renditions"
_ELIGIBLE_VERSIONS = "eligible_package_versions"


class PackageRegistryRepository:
    """Data-access layer for package-registry queries.

    All SemVer validity checks, collision detection and constraint matching
    are business logic and live in the service layer.
    """

    def get_asset_by_slug(self, slug: str) -> Asset | None:
        return (
            Asset.objects.select_related("publisher", "shelf")
            .filter(
                slug=slug,
                status=StatusChoice.READY,
                in_cli=True,
            )
            .first()
        )

    def get_assets_by_slugs(self, slugs: Iterable[str]) -> dict[str, Asset]:
        """`get_asset_by_slug` for many slugs in one query; a missing slug has no key."""
        found: dict[str, Asset] = {}
        for asset in (
            Asset.objects.select_related("publisher", "shelf")
            .filter(slug__in=set(slugs), status=StatusChoice.READY, in_cli=True)
            .order_by("id")
        ):
            found.setdefault(asset.slug, asset)
        return found

    def installable_version_names(self, asset_ids: Collection[int]) -> list[tuple[int, str]]:
        """``(asset_id, name)`` of the assets' versions the catalog counts as installable
        (published, with content, in a READY rendition, not removed)."""
        return list(
            AssetVersion.objects.filter(
                _has_content_q(),
                asset_id__in=asset_ids,
                state=VersionStateChoice.PUBLISHED,
                asset_language__status=StatusChoice.READY,
                removed_at__isnull=True,
            ).values_list("asset_id", "name")
        )

    def list_installable_assets(
        self,
        *,
        open_access: bool | None = None,
        category: str | None = None,
        tag: str | None = None,
        exclude_categories: Collection[str] = (),
        user: User | AnonymousUser | None = None,
        shelf: Shelf | None = None,
    ) -> QuerySet[Asset]:
        """READY, unrestricted, consumer-visible assets with at least one
        installable version in a READY language rendition, ordered by slug.
        Reviewed categories need a language with a published version
        (``consumer_visible_q``); which of its versions install is decided by the
        service.

        Without ``shelf`` only official packages (on no shelf) are listed; with it,
        only that shelf's packages.

        Each asset is annotated for ``user`` with ``caller_has_grant`` (an active
        access grant) and ``caller_request_status`` (their latest access request's
        status, or None)."""
        installable_version = AssetVersion.objects.filter(
            asset=OuterRef("pk"),
            state=VersionStateChoice.PUBLISHED,
            asset_language__status=StatusChoice.READY,
            removed_at__isnull=True,
        ).filter(_has_content_q())
        # `columns`: the catalog describes each language's file layout (`structure`).
        qs = (
            Asset.objects.select_related("publisher", "shelf")
            .prefetch_related("columns", "tags")
            .filter(
                Exists(installable_version),
                consumer_visible_q(),
                status=StatusChoice.READY,
                in_cli=True,
                shelf=shelf,
            )
        )
        if open_access is not None:
            qs = qs.filter(is_open_access=open_access)
        if category is not None:
            qs = qs.filter(category=category)
        if tag is not None:
            qs = qs.filter(tags__slug=tag)
        if exclude_categories:
            qs = qs.exclude(category__in=exclude_categories)
        if CategoryChoice.RECITATION not in exclude_categories:
            # `qualities` in the catalog; recitations are hidden today, so no query is spent.
            qs = qs.prefetch_related("recitation_qualities")
        # `timing_level` in the catalog. Only recitations have timings, so the CASE skips
        # the subquery on every other row.
        qs = qs.annotate(
            has_ayah_timings=Case(
                When(category=CategoryChoice.RECITATION, then=has_ayah_timings_exists(visible_qualities_only=True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        # A tag filter or tag search joins the tags: an asset must still list once.
        return self._annotate_caller_access(qs.distinct(), user).order_by("slug")

    def _annotate_caller_access(self, qs: QuerySet[Asset], user: User | AnonymousUser | None) -> QuerySet[Asset]:
        if user is None or not user.is_authenticated:
            return qs.annotate(
                caller_has_grant=Value(False, output_field=BooleanField()),
                caller_request_status=Value(None, output_field=CharField()),
            )
        active_grant = AssetAccess.objects.filter(asset=OuterRef("pk"), user=user).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
        )
        latest_request = AssetAccessRequest.objects.filter(asset=OuterRef("pk"), developer_user=user).order_by(
            "-created_at"
        )
        return qs.annotate(
            caller_has_grant=Exists(active_grant),
            caller_request_status=Subquery(latest_request.values("status")[:1]),
        )

    def prefetch_catalog_renditions(self, qs: QuerySet[Asset]) -> QuerySet[Asset]:
        """Load what the catalog shows for each asset in a few queries per page,
        instead of a few per asset and language: its READY renditions (source
        first) with their published version and eligible package versions.
        :meth:`list_catalog_renditions` and :meth:`get_eligible_package_versions`
        read them back."""
        versions = self._eligible_package_versions().order_by("-created_at")
        renditions = (
            self._available_languages()
            .select_related("published_version")
            .prefetch_related(Prefetch("versions", queryset=versions, to_attr=_ELIGIBLE_VERSIONS))
        )
        return qs.prefetch_related(Prefetch("languages", queryset=renditions, to_attr=_CATALOG_RENDITIONS))

    def list_catalog_renditions(self, asset: Asset) -> list[AssetLanguage]:
        """The asset's READY renditions, source first, with their published version
        (prefetched by :meth:`prefetch_catalog_renditions` when available)."""
        prefetched = getattr(asset, _CATALOG_RENDITIONS, None)
        if prefetched is not None:
            return prefetched
        return list(self.list_available_languages(asset).select_related("published_version"))

    def _available_languages(self) -> QuerySet[AssetLanguage]:
        return AssetLanguage.objects.filter(status=StatusChoice.READY).order_by("-is_source", "language")

    def list_available_languages(self, asset: Asset) -> QuerySet[AssetLanguage]:
        """The asset's READY renditions, source language first."""
        return self._available_languages().filter(asset=asset)

    def list_available_languages_with_published(self, asset: Asset) -> QuerySet[AssetLanguage]:
        """:meth:`list_available_languages` with each rendition's published version
        loaded, and ``published_installable``: that version is committed, not
        removed and has content to serve."""
        published_installable = AssetVersion.objects.filter(
            pk=OuterRef("published_version_id"),
            state=VersionStateChoice.PUBLISHED,
            removed_at__isnull=True,
        ).filter(_has_content_q())
        return (
            self.list_available_languages(asset)
            .select_related("published_version")
            .annotate(published_installable=Exists(published_installable))
        )

    def get_available_language(self, asset: Asset, language: str | None) -> AssetLanguage | None:
        """The consumer-available (READY) rendition for ``language``, or the
        source rendition when ``language`` is None."""
        renditions = AssetLanguage.objects.filter(asset=asset, status=StatusChoice.READY)
        if language is None:
            return renditions.filter(is_source=True).first()
        return renditions.filter(language=language).first()

    def get_eligible_package_versions(self, asset_language: AssetLanguage) -> list[AssetVersion]:
        """Published versions of one language rendition that have content to
        serve: an uploaded file, or entries / stored changes to build one from.
        Newest first; prefetched by :meth:`prefetch_catalog_renditions` when available."""
        prefetched = getattr(asset_language, _ELIGIBLE_VERSIONS, None)
        if prefetched is not None:
            return prefetched
        return list(
            self._eligible_package_versions()
            .filter(asset_language=asset_language)
            .select_related("asset", "asset_language")
            .order_by("-created_at")
        )

    def _eligible_package_versions(self) -> QuerySet[AssetVersion]:
        return AssetVersion.objects.filter(state=VersionStateChoice.PUBLISHED).filter(_has_content_q())

    def get_portal_version(self, version_id: int, publisher_q: Q) -> AssetVersion | None:
        """A committed version of an asset the caller's publisher scope can see."""
        return (
            AssetVersion.objects.filter(pk=version_id, state=VersionStateChoice.PUBLISHED)
            .filter(publisher_q)
            .select_related("asset", "asset_language__published_version")
            .first()
        )

    def get_language(self, asset: Asset, language: str | None) -> AssetLanguage | None:
        """The asset's rendition for ``language`` (source when None), whatever its status."""
        renditions = AssetLanguage.objects.filter(asset=asset).select_related("published_version")
        if language is None:
            return renditions.filter(is_source=True).first()
        return renditions.filter(language=language).first()

    def set_removed(self, version: AssetVersion, *, user: User | None, reason: str) -> AssetVersion:
        version.removed_at = timezone.now()
        version.removed_by = user
        version.removal_reason = reason
        version.save(update_fields=["removed_at", "removed_by", "removal_reason", "asset_language", "updated_at"])
        return version

    def clear_removed(self, version: AssetVersion, *, reason: str) -> AssetVersion:
        """Undo a removal. ``reason`` is kept as the audit record's change reason."""
        version.removed_at = None
        version.removed_by = None
        version.removal_reason = ""
        version._change_reason = reason
        version.save(update_fields=["removed_at", "removed_by", "removal_reason", "asset_language", "updated_at"])
        return version

    def pending_review_cells_by_version(self, asset: Asset, language: str) -> dict[int, int]:
        """``{version_id: cells awaiting approval}`` for the committed versions of
        (asset, language); 0 means fully approved."""
        return AssetReviewRepository().pending_cells_by_version(asset, language)

    def get_downloadable_version(self, asset_version_id: int) -> AssetVersion | None:
        """A version the registry could have resolved: published, in a READY,
        unrestricted asset and a READY language, with content to serve."""
        return (
            AssetVersion.objects.filter(
                pk=asset_version_id,
                state=VersionStateChoice.PUBLISHED,
                asset__status=StatusChoice.READY,
                asset__in_cli=True,
                asset_language__status=StatusChoice.READY,
            )
            .filter(_has_content_q())
            .select_related("asset", "asset__publisher", "asset_language__published_version")
            .first()
        )

    @transaction.atomic
    def store_generated_package_file(self, version: AssetVersion) -> AssetVersion | None:
        """Build a version's CSV from its content and save it as the version's file.

        Superseded versions lose their file when publishing prunes them; their
        content is rebuilt from the stored changes. Locks the row so concurrent
        downloads generate the file once. Returns None when there is no content
        to build from.
        """
        locked = (
            AssetVersion.objects.select_for_update(of=("self",))
            .select_related("asset", "asset_language")
            .get(pk=version.pk)
        )
        if locked.file_url:
            return locked
        content_repo = AssetContentRepository()
        snapshot = content_repo.reconstruct_entries(locked)
        if not any(snapshot.values()):
            return None
        content = content_repo.snapshot_to_csv_bytes(
            snapshot, unit_spec_for(locked.asset), asset=locked.asset, column_keys=locked.resolved_column_keys
        )
        filename = f"{locked.asset.slug}-{locked.asset_language.language}-{locked.name}.csv".replace(" ", "_")
        locked.file_url.save(filename, ContentFile(content), save=False)
        locked.size_bytes = len(content)
        locked.save(update_fields=["file_url", "size_bytes", "updated_at"])
        return locked


def _has_content_q() -> Q:
    has_entries = Exists(AssetVersionEntry.objects.filter(version=OuterRef("pk")))
    has_changes = Exists(AssetVersionChange.objects.filter(version=OuterRef("pk")))
    has_file = Q(file_url__isnull=False) & ~Q(file_url="")
    return has_file | Q(has_entries) | Q(has_changes)
