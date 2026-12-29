from typing import Literal
from urllib.parse import urlencode

from django.db.models.fields.files import FieldFile
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from ninja import Field, Query, Schema
from ninja.pagination import paginate
from pydantic import AwareDatetime

from apps.content.api.recitation_audio_schemas import RecitationQualityOut, quality_rows
from apps.content.asset_tag_schemas import AssetTagOut, CategoryFilter
from apps.content.models import REVIEWED_CATEGORIES, Asset, AssetAccessRequest, AssetVersion, CategoryChoice
from apps.content.repositories.access_request import AssetAccessRequestRepository
from apps.content.services.asset_access import AssetAccessRequestService, enforce_asset_access_on_public_api
from apps.content.services.asset_columns import version_structure
from apps.content.services.recitation_quality_resolution import visible_asset_qualities
from apps.content.timing_level import TIMING_LEVEL_DESCRIPTION, TimingLevel, timing_level
from apps.core.ninja_utils.auth import PublicAuth
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.searching_base import searching
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.utils.media_urls import public_media_url
from apps.package_manager.models import PackageExport
from apps.package_manager.services.download_links import TOKEN_PARAM, download_token, is_signed_download
from apps.package_manager.services.package_formats import (
    PackageFormatService,
    available_formats,
    check_format,
    needs_export,
)
from apps.package_manager.services.package_registry import (
    CatalogAccess,
    PackageChangelog,
    PackageRegistryService,
    PackageRequest,
    ResolvedPackage,
)
from apps.package_manager.services.shelf import shelf_address
from apps.usage_tracking.services.install_events import record_installs

router = ItqanRouter(tags=[NinjaTag.PACKAGES])


class PackageColumnOut(Schema):
    key: str = Field(..., description="The CSV header of this text column; the same in every language.")
    label_en: str
    label_ar: str


class PackageStructureOut(Schema):
    template: str = Field(..., description="What one row is: `surah`, `ayah`, `word` or `page`.")
    header: list[str] = Field(..., description="The CSV header: unit columns, then one per text column.")
    columns: list[PackageColumnOut]


def _structure(version: AssetVersion | None, asset: Asset) -> PackageStructureOut | None:
    """The layout of ``version``'s file; None for categories without text columns."""
    if version is None or asset.category not in REVIEWED_CATEGORIES:
        return None
    version.asset = asset  # reuse the loaded asset (and its prefetched columns)
    structure = version_structure(version)
    return PackageStructureOut(
        template=structure.template,
        header=structure.header,
        columns=[
            PackageColumnOut(key=column.key, label_en=column.label_en, label_ar=column.label_ar)
            for column in structure.columns
        ],
    )


class PackageVersionOut(Schema):
    name: str = Field(..., description="Manifest entry name (the slug unless the entry sets `asset`).")
    slug: str
    language: str = Field(..., description="Language code of the resolved rendition.")
    asset_version_id: int
    resolved_version: str
    asset_name: str
    publisher_id: int | None = None
    publisher_name: str | None = None
    download_url: str | None = None
    withdrawn: bool = Field(
        False,
        description="The publisher rolled back past this version: new installs skip it, and only an exact "
        "(lockfile) pin resolves to it. The client should warn and suggest updating.",
    )
    withdrawal_reason: str | None = Field(None, description="The publisher's reason for the rollback.")
    latest_version: str | None = Field(
        None, description="Newest released version of this language, whatever the request's constraint allows."
    )
    latest_in_range: str | None = Field(
        None,
        description="Newest released version the request's range allows: the range in `version`, or "
        "`constraint` when `version` is an exact (lockfile) pin. Null when the request has no range.",
    )
    structure: PackageStructureOut | None = Field(
        None, description="Translations / tafsirs: the resolved version's CSV layout. Null otherwise."
    )
    format: str | None = Field(
        None,
        description="The file format `download_url` serves, as requested (`json`, `sqlite`, …); "
        "null for the file as the publisher's version stores it.",
    )
    shelf: str | None = Field(
        None,
        description="`<owner>/<shelf>` for a community package, published on a shelf without Itqan review; "
        "null for an official package. Clients should label community packages as unverified.",
    )


class PackageLanguageOut(Schema):
    language: str
    is_source: bool
    latest_version: str = Field(..., description="Newest stable version; what a `^` constraint on it resolves to.")
    structure: PackageStructureOut | None = Field(
        None, description="Translations / tafsirs: `latest_version`'s CSV layout. Null otherwise."
    )


class PackageCatalogOut(Schema):
    slug: str
    name: str
    category: str
    tags: list[AssetTagOut] = Field(default_factory=list, description="Text assets only: what kind of text it holds.")
    is_open_access: bool
    access: CatalogAccess = Field(
        ...,
        description="The caller's access: `open` and `granted` can be installed; "
        "`pending`, `rejected` and `none` need an approved access request first.",
    )
    access_request_url: str | None = Field(
        None, description="CMS page where access to a gated asset is requested; null for open assets."
    )
    publisher_name: str | None = None
    languages: list[PackageLanguageOut]
    formats: list[str] = Field(
        default_factory=list,
        description="File formats a resolve can ask for with `format`, the default first: `csv`, `json` and "
        "`sqlite` for translations and tafsirs. Empty when the asset is served only as uploaded.",
    )
    timing_level: TimingLevel | None = Field(None, description=TIMING_LEVEL_DESCRIPTION)
    qualities: list[RecitationQualityOut] | None = Field(
        None,
        description="Recitations only: their visible qualities, generated (lower-bitrate) ones labelled. "
        "Per-file audio fields (bitrate_kbps, sha256, sample_rate_hz, channels) are on the recitation tracks "
        "endpoint. Null for other categories.",
    )
    shelf: str | None = Field(
        None,
        description="`<owner>/<shelf>` for a community package, published on a shelf without Itqan review; "
        "null for an official package. Clients should label community packages as unverified.",
    )

    @staticmethod
    def resolve_qualities(obj: Asset) -> list[dict] | None:
        if obj.category != CategoryChoice.RECITATION:
            return None
        return quality_rows(obj, visible_asset_qualities(obj))

    @staticmethod
    def resolve_formats(obj: Asset) -> list[str]:
        return available_formats(obj)

    @staticmethod
    def resolve_shelf(obj: Asset) -> str | None:
        return shelf_address(obj)

    @staticmethod
    def resolve_timing_level(obj: Asset) -> TimingLevel | None:
        return timing_level(getattr(obj, "has_ayah_timings", False))

    @staticmethod
    def resolve_access(obj: Asset) -> CatalogAccess:
        return PackageRegistryService.catalog_access(obj)

    @staticmethod
    def resolve_access_request_url(obj: Asset) -> str | None:
        return PackageRegistryService.access_request_url(obj)

    @staticmethod
    def resolve_publisher_name(obj: Asset) -> str | None:
        return obj.publisher.name if obj.publisher_id else None

    @staticmethod
    def resolve_languages(obj: Asset) -> list[PackageLanguageOut]:
        return [
            PackageLanguageOut(
                language=lang.language,
                is_source=lang.is_source,
                latest_version=lang.latest_version,
                structure=_structure(lang.latest, obj),
            )
            for lang in PackageRegistryService().catalog_languages(obj)
        ]


class PackageAccountOut(Schema):
    name: str
    email: str


class PackageSingleOut(Schema):
    result: PackageVersionOut


class PackageRequestIn(Schema):
    version: str
    asset: str | None = Field(None, description="Asset slug; defaults to the entry name.")
    language: str | None = Field(None, description="Language rendition; defaults to the asset's source language.")
    constraint: str | None = Field(
        None,
        description="The manifest's range when `version` is a lockfile pin. It doesn't change what is "
        "resolved; it only sets `latest_in_range`.",
    )
    format: str | None = Field(
        None,
        description="File format to download, one of the catalog's `formats`; defaults to the stored file "
        "(CSV for translations and tafsirs).",
    )
    shelf: str | None = Field(
        None,
        description="`<owner>/<shelf>` to install a community package from its shelf. Without it only "
        "official packages resolve.",
    )


class PackageManifestEntryIn(Schema):
    assets: dict[str, str | PackageRequestIn] = Field(
        ...,
        max_length=100,
        description="Entry name → version constraint, or an object to pick the asset and language explicitly.",
    )

    def to_requests(self) -> dict[str, PackageRequest]:
        requests: dict[str, PackageRequest] = {}
        for name, entry in self.assets.items():
            if isinstance(entry, str):
                requests[name] = PackageRequest(slug=name, version=entry)
            else:
                requests[name] = PackageRequest(
                    slug=entry.asset or name,
                    version=entry.version,
                    language=entry.language,
                    constraint=entry.constraint,
                    format=entry.format,
                    shelf=entry.shelf,
                )
        return requests


class PackageManifestOut(Schema):
    results: list[PackageVersionOut]


def _file_url(request: Request, file: FieldFile, asset: Asset) -> str:
    """Open assets through the CDN, so the edge counts the download; restricted ones keep
    their signed, expiring link."""
    if asset.is_open_access:
        return public_media_url(file, request)
    return request.build_absolute_uri(file.url)


Exports = dict[tuple[int, str], PackageExport]


def _download_url(request: Request, result: ResolvedPackage, exports: Exports) -> str:
    """Absolute URL to fetch the version's file: the stored file (or the stored
    export in the requested format) when there is one, otherwise the download
    endpoint that builds it on first request."""
    version = result.asset_version
    fmt = result.format
    if needs_export(version, fmt):
        if export := exports.get((version.pk, fmt)):
            return _file_url(request, export.file, result.asset)
    elif version.file_url:
        return _file_url(request, version.file_url, result.asset)
    else:
        fmt = None  # the stored format, rebuilt as CSV
    filename = f"{result.asset.slug}-{result.asset_language.language}-{version.name}.{fmt or 'csv'}".replace(" ", "_")
    path = reverse(
        f"{request.resolver_match.namespace}:download_package_file",
        kwargs={"asset_version_id": version.pk, "filename": filename},
    )
    query = {"format": fmt} if fmt else {}
    query[TOKEN_PARAM] = download_token(version.pk)
    return request.build_absolute_uri(f"{path}?{urlencode(query)}")


def _stored_exports(results: list[ResolvedPackage]) -> Exports:
    return PackageFormatService().stored_exports((r.asset_version, r.format) for r in results if r.format)


def _resolve_package_to_schema(request: Request, result: ResolvedPackage, exports: Exports) -> PackageVersionOut:
    return PackageVersionOut(
        name=result.name or result.asset.slug,
        slug=result.asset.slug,
        language=result.asset_language.language,
        asset_version_id=result.asset_version.pk,
        resolved_version=result.canonical_version,
        asset_name=result.asset.name,
        publisher_id=result.asset.publisher_id,
        publisher_name=result.asset.publisher.name if result.asset.publisher_id else None,
        download_url=_download_url(request, result, exports),
        withdrawn=result.withdrawn,
        withdrawal_reason=(result.asset_version.withdrawal_reason or None) if result.withdrawn else None,
        latest_version=result.latest_version,
        latest_in_range=result.latest_in_range,
        structure=_structure(result.asset_version, result.asset),
        format=result.format,
        shelf=shelf_address(result.asset),
    )


@router.get(
    "packages/",
    response={
        200: list[PackageCatalogOut],
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        404: NinjaErrorResponse[Literal["shelf_not_found"]],
        410: NinjaErrorResponse[Literal["shelf_suspended"]],
    },
)
@paginate
@searching(search_fields=["name", "slug", "description", "publisher__name", "tags__slug", "tags__name"])
def list_packages(
    request: Request,
    open_access: bool | None = Query(
        None, description="Only assets that need no access request (true) or only gated ones (false)."
    ),
    category: CategoryFilter | None = Query(None, description="Only assets of this category."),
    tag: str | None = Query(None, description="Only text assets with this tag, such as `tafsir`."),
    shelf: str | None = Query(
        None, description="`<owner>/<shelf>`: list that shelf's community packages instead of the official ones."
    ),
):
    """Installable assets and their language renditions.

    Lists READY assets that have at least one version the registry can resolve,
    each with its available languages (source first) and their newest version.
    Recitations are not served by the package manager and never appear.
    Without `shelf` only official packages are listed; community packages are
    listed per shelf. `quran-pm init` and `quran-pm browse` use it.
    """
    service = PackageRegistryService()
    return service.list_installable_assets(
        open_access=open_access,
        category=category,
        tag=tag,
        user=request.user,
        shelf=service.find_shelf(shelf) if shelf else None,
    )


@router.get(
    "packages/me/",
    response={
        200: PackageAccountOut,
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
    },
)
def get_package_account(request: Request):
    """The account the API key belongs to. 401 `authentication_required` without a key,
    401 `invalid_api_key` for an unknown, revoked or expired one.
    `quran-pm login` uses it to check a key before saving it."""
    user = request.user
    if not user.is_authenticated:
        raise ItqanError(
            error_name="authentication_required",
            message=_("A valid API key is required."),
            status_code=401,
        )
    return 200, PackageAccountOut(name=user.name, email=user.email)


class PackageAccessRequestIn(Schema):
    intended_use: AssetAccessRequest.IntendedUseChoice = Field(
        ..., description="`commercial` or `non-commercial`; the publisher sees it with the request."
    )
    purpose: str = Field(
        "Requested with the quran-pm CLI.", max_length=2000, description="Why the developer needs the asset."
    )


class PackageAccessRequestOut(Schema):
    slug: str
    request_id: int
    status: str = Field(..., description="`pending`, `approved` (auto-approved publishers) or `rejected`.")
    created: bool = Field(..., description="False when an earlier request was returned instead of a new one.")
    access_request_url: str | None = Field(
        None, description="CMS page of the asset, where the request can be followed."
    )


@router.post(
    "packages/{slug}/request-access/",
    response={
        200: PackageAccessRequestOut,
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]],
        400: NinjaErrorResponse[Literal["validation_error"]],
        409: NinjaErrorResponse[Literal["access_not_required"]],
    },
)
def request_package_access(request: Request, slug: str, data: PackageAccessRequestIn):
    """Ask the publisher for access to a gated package; needs an API key.

    Follows the same rules as the gallery: a pending or approved request is returned
    as it is (`created: false`) instead of a duplicate, a rejected one can be
    re-requested, and publishers with auto-accept switched on approve it at once.
    Open assets need no request (409 `access_not_required`).
    """
    user = request.user
    if not user.is_authenticated:
        raise ItqanError(
            error_name="authentication_required",
            message=_("A valid API key is required."),
            status_code=401,
        )
    purpose = data.purpose.strip()
    if not purpose:
        raise ItqanError(error_name="validation_error", message=_("Purpose can't be empty."), status_code=400)

    asset = PackageRegistryService().find_asset(slug)
    if PackageRegistryService.catalog_access(asset) == CatalogAccess.OPEN:
        raise ItqanError(
            error_name="access_not_required",
            message=_("{slug} is open access; no request is needed.").format(slug=slug),
            status_code=409,
        )

    existing = AssetAccessRequestRepository().get_existing(developer_user=user, asset=asset)
    access_request, _grant = AssetAccessRequestService(AssetAccessRequestRepository()).request_access(
        user=user, asset=asset, purpose=purpose, intended_use=data.intended_use
    )
    return 200, PackageAccessRequestOut(
        slug=asset.slug,
        request_id=access_request.pk,
        status=access_request.status,
        created=existing is None or existing.pk != access_request.pk,
        access_request_url=PackageRegistryService.access_request_url(asset),
    )


@router.post(
    "packages/resolve/manifest/",
    response={
        200: PackageManifestOut,
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]]
        | NinjaErrorResponse[Literal["shelf_not_found"]]
        | NinjaErrorResponse[Literal["language_not_found"]]
        | NinjaErrorResponse[Literal["version_not_found"]],
        410: NinjaErrorResponse[Literal["version_removed"]] | NinjaErrorResponse[Literal["shelf_suspended"]],
        400: NinjaErrorResponse[Literal["validation_error"]]
        | NinjaErrorResponse[Literal["invalid_version_constraint"]]
        | NinjaErrorResponse[Literal["no_eligible_package_versions"]]
        | NinjaErrorResponse[Literal["unsatisfiable_version_constraint"]]
        | NinjaErrorResponse[Literal["canonical_version_collision"]]
        | NinjaErrorResponse[Literal["category_not_installable"]]
        | NinjaErrorResponse[Literal["format_not_available"]],
    },
)
def resolve_package_manifest(request: Request, body: PackageManifestEntryIn):
    service = PackageRegistryService()

    # Access check BEFORE any version resolution: look every slug's Asset up in one
    # query, then enforce access slug by slug (the first failing slug decides the error)
    # and hand the objects to resolve_manifest so it does not query them again.
    package_requests = body.to_requests()
    found = service.find_assets(r.slug for r in package_requests.values())
    pre_fetched_assets: dict[str, Asset] = {}
    user = getattr(request, "user", None)
    for package_request in package_requests.values():
        asset = found.get(package_request.slug)
        if asset is None:
            raise service.package_not_found(package_request.slug, package_request.shelf)
        service.ensure_on_shelf(asset, package_request.shelf)
        if package_request.slug in pre_fetched_assets:
            continue
        enforce_asset_access_on_public_api(user, asset)
        pre_fetched_assets[package_request.slug] = asset

    results = service.resolve_manifest(package_requests, assets=pre_fetched_assets)
    record_installs(request, results)

    exports = _stored_exports(results)
    return 200, PackageManifestOut(results=[_resolve_package_to_schema(request, r, exports) for r in results])


@router.get(
    "packages/resolve/{slug}/",
    response={
        200: PackageSingleOut,
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]]
        | NinjaErrorResponse[Literal["shelf_not_found"]]
        | NinjaErrorResponse[Literal["language_not_found"]]
        | NinjaErrorResponse[Literal["version_not_found"]],
        410: NinjaErrorResponse[Literal["version_removed"]] | NinjaErrorResponse[Literal["shelf_suspended"]],
        400: NinjaErrorResponse[Literal["validation_error"]]
        | NinjaErrorResponse[Literal["invalid_version_constraint"]]
        | NinjaErrorResponse[Literal["no_eligible_package_versions"]]
        | NinjaErrorResponse[Literal["unsatisfiable_version_constraint"]]
        | NinjaErrorResponse[Literal["canonical_version_collision"]]
        | NinjaErrorResponse[Literal["category_not_installable"]]
        | NinjaErrorResponse[Literal["format_not_available"]],
    },
)
def resolve_package_single(
    request: Request,
    slug: str,
    version: str = Query(..., description="SemVer constraint or exact pin (e.g. '^1.2.0', '2.4.1')"),
    language: str | None = Query(None, description="Language rendition; defaults to the asset's source language."),
    format: str | None = Query(
        None, description="File format, one of the catalog's `formats`; defaults to the stored file."
    ),
    shelf: str | None = Query(None, description="`<owner>/<shelf>` of a community package."),
):
    service = PackageRegistryService()

    asset = service.find_assets([slug]).get(slug)
    if asset is None:
        raise service.package_not_found(slug, shelf)
    service.ensure_on_shelf(asset, shelf)
    enforce_asset_access_on_public_api(getattr(request, "user", None), asset)
    result = service.resolve_single(slug, version, language=language, asset=asset, format=format)
    record_installs(request, [result])

    return 200, PackageSingleOut(result=_resolve_package_to_schema(request, result, _stored_exports([result])))


@router.get(
    "packages/download/{asset_version_id}/{filename}/",
    auth=PublicAuth(keyless_allowed=is_signed_download),
    url_name="download_package_file",
    response={
        302: None,
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["version_not_found"]]
        | NinjaErrorResponse[Literal["package_content_unavailable"]],
        400: NinjaErrorResponse[Literal["format_not_available"]],
    },
)
def download_package_file(
    request: Request,
    asset_version_id: int,
    filename: str,
    format: str | None = Query(
        None, description="File format, one of the catalog's `formats`; defaults to the stored file."
    ),
):
    """Redirect to a resolved version's file, generating it on the first request.

    Superseded versions have no stored file; the first download rebuilds it as
    CSV from the version's stored changes and saves it, so later downloads are
    a plain redirect. ``format`` serves the version in another format (JSON,
    SQLite), converted on the first download in that format and stored, so it
    too runs once per version. ``filename`` only names the download for the client.
    The link from `/packages/resolve/…` works without the `X-API-Key` header for one hour.
    """
    service = PackageRegistryService()
    version = service.get_downloadable_version(asset_version_id)
    enforce_asset_access_on_public_api(getattr(request, "user", None), version.asset)
    asset = version.asset
    fmt = check_format(asset, format)
    if needs_export(version, fmt):
        export = PackageFormatService().ensure_export(version, fmt)
        return HttpResponseRedirect(_file_url(request, export.file, asset))
    version = service.ensure_package_file(version)
    return HttpResponseRedirect(_file_url(request, version.file_url, asset))


MAX_CHANGELOG_ENTRIES = 200


class PackageChangelogRequestIn(Schema):
    name: str | None = Field(None, description="Manifest entry name, echoed back; defaults to the slug.")
    slug: str
    language: str | None = Field(None, description="Language rendition; defaults to the asset's source language.")
    from_version: str | None = Field(
        None, description="The installed version. Omit for a new entry: only `to_version` is listed."
    )
    to_version: str = Field(..., description="The version the update installs.")
    shelf: str | None = Field(None, description="`<owner>/<shelf>` of a community package.")


class PackageChangelogIn(Schema):
    entries: list[PackageChangelogRequestIn] = Field(..., max_length=MAX_CHANGELOG_ENTRIES)


class PackageChangelogVersionOut(Schema):
    version: str
    summary_en: str = Field(..., description="Release notes in English; empty when the publisher wrote none.")
    summary_ar: str = Field(..., description="Release notes in Arabic; empty when the publisher wrote none.")
    created_at: AwareDatetime
    withdrawn: bool = Field(False, description="The publisher rolled back past this version; ranges no longer pick it.")


class PackageChangelogEntryOut(Schema):
    name: str
    slug: str
    language: str
    asset_name: str
    url: str = Field(..., description="The asset's page in the gallery.")
    versions: list[PackageChangelogVersionOut] = Field(
        ..., description="Versions in (`from_version`, `to_version`], newest first."
    )


class PackageChangelogOut(Schema):
    results: list[PackageChangelogEntryOut]


def _changelog_to_schema(name: str, changelog: PackageChangelog) -> PackageChangelogEntryOut:
    asset = changelog.asset
    return PackageChangelogEntryOut(
        name=name,
        slug=asset.slug,
        language=changelog.asset_language.language,
        asset_name=asset.name,
        url=PackageRegistryService.gallery_url(asset),
        versions=[
            PackageChangelogVersionOut(
                version=item.canonical_version,
                summary_en=(item.version.summary_en or "").strip(),
                summary_ar=(item.version.summary_ar or "").strip(),
                created_at=item.version.created_at,
                withdrawn=item.withdrawn,
            )
            for item in changelog.versions
        ],
    )


@router.post(
    "packages/changelog/",
    response={
        200: PackageChangelogOut,
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]]
        | NinjaErrorResponse[Literal["shelf_not_found"]]
        | NinjaErrorResponse[Literal["language_not_found"]],
        410: NinjaErrorResponse[Literal["shelf_suspended"]],
        400: NinjaErrorResponse[Literal["validation_error"]]
        | NinjaErrorResponse[Literal["invalid_version"]]
        | NinjaErrorResponse[Literal["category_not_installable"]],
    },
)
def package_changelog(request: Request, body: PackageChangelogIn):
    """Release notes for each update a pull request makes, as Dependabot shows them."""
    service = PackageRegistryService()

    # Look every slug's Asset up in one query, then check access before reading any version.
    found = service.find_assets(entry.slug for entry in body.entries)
    user = getattr(request, "user", None)
    checked: set[str] = set()
    for entry in body.entries:
        asset = found.get(entry.slug)
        if asset is None:
            raise service.package_not_found(entry.slug, entry.shelf)
        service.ensure_on_shelf(asset, entry.shelf)
        if entry.slug not in checked:
            enforce_asset_access_on_public_api(user, asset)
            checked.add(entry.slug)

    results = [
        _changelog_to_schema(
            entry.name or entry.slug,
            service.changelog(
                entry.slug,
                to_version=entry.to_version,
                from_version=entry.from_version,
                language=entry.language,
                asset=found[entry.slug],
            ),
        )
        for entry in body.entries
    ]
    return 200, PackageChangelogOut(results=results)
