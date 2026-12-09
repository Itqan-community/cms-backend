"""Publishers manage their shelves: their own quran-pm package sources (see ``Shelf``).

A shelf's packages are the publisher's assets put on it. Consumers install them as
``<owner>/<shelf>/<slug>``, labelled as community packages.
"""

import logging
from typing import Literal

from django.db.models import Count
from django.utils.translation import gettext_lazy as _
from ninja import Field, Schema
from pydantic import AwareDatetime

from apps.content.models import Asset, CategoryChoice
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import permission_class
from apps.core.permissions import PermissionChoice
from apps.package_manager.models import Shelf
from apps.package_manager.services.shelf import ShelfService
from apps.publishers.models import Publisher
from apps.publishers.services.membership import enforce_publisher_membership

router = ItqanRouter(tags=[NinjaTag.PACKAGES])
logger = logging.getLogger(__name__)


class ShelfOut(Schema):
    id: int
    publisher_id: int
    owner: str
    slug: str
    address: str = Field(..., description="`<owner>/<shelf>`: what `quran-pm shelf add` takes.")
    name: str
    description: str
    is_suspended: bool
    suspension_reason: str
    package_count: int = Field(0, description="Assets on the shelf, whatever their status.")
    created_at: AwareDatetime

    @staticmethod
    def resolve_package_count(obj: Shelf) -> int:
        return getattr(obj, "package_count", 0)


class ShelfAssetOut(Schema):
    id: int
    slug: str
    name: str
    category: str
    status: str
    in_cli: bool


class ShelfDetailOut(ShelfOut):
    assets: list[ShelfAssetOut]

    @staticmethod
    def resolve_assets(obj: Shelf) -> list[Asset]:
        return list(obj.assets.order_by("name", "pk"))


class ShelfCreateIn(Schema):
    publisher_id: int
    slug: str = Field(..., max_length=40, description="Lowercase letters, digits and hyphens; fixed once created.")
    name: str = Field(..., min_length=1, max_length=100)
    description: str = Field("", max_length=2000)


class ShelfUpdateIn(Schema):
    name: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = Field(None, max_length=2000)


def _shelves(request: Request):
    return Shelf.objects.filter(request.publisher_q("publisher")).annotate(package_count=Count("assets"))


def _get_shelf(request: Request, shelf_id: int) -> Shelf:
    try:
        return _shelves(request).get(pk=shelf_id)
    except Shelf.DoesNotExist as exc:
        raise ItqanError(
            error_name="shelf_not_found", message=_("Shelf {id} not found.").format(id=shelf_id), status_code=404
        ) from exc


def _get_asset(request: Request, asset_id: int) -> Asset:
    try:
        return Asset.objects.select_related("shelf").filter(request.publisher_q("publisher")).get(pk=asset_id)
    except Asset.DoesNotExist as exc:
        raise ItqanError(
            error_name="asset_not_found", message=_("Asset {id} not found.").format(id=asset_id), status_code=404
        ) from exc


@router.get("shelves/", response=list[ShelfOut])
@permission_required([permission_class(PermissionChoice.PORTAL_ACCESS)])
def list_shelves(request: Request):
    """The current publisher's shelves."""
    return list(_shelves(request).order_by("slug"))


@router.post(
    "shelves/",
    response={
        201: ShelfOut,
        400: NinjaErrorResponse[Literal["shelf_slug_invalid"]],
        404: NinjaErrorResponse[Literal["publisher_not_found"]],
        409: NinjaErrorResponse[Literal["shelf_slug_taken"]] | NinjaErrorResponse[Literal["shelf_owner_taken"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_MANAGE_SHELVES)])
def create_shelf(request: Request, data: ShelfCreateIn):
    enforce_publisher_membership(request.user, data.publisher_id)
    publisher = Publisher.objects.filter(pk=data.publisher_id).first()
    if publisher is None:
        raise ItqanError(error_name="publisher_not_found", message=_("Publisher not found."), status_code=404)
    shelf = ShelfService().create_shelf(
        publisher=publisher, slug=data.slug, name=data.name, description=data.description
    )
    logger.info(f"Shelf created [shelf_id={shelf.pk}, user_id={request.user.id}]")
    return 201, shelf


@router.get("shelves/{shelf_id}/", response={200: ShelfDetailOut, 404: NinjaErrorResponse[Literal["shelf_not_found"]]})
@permission_required([permission_class(PermissionChoice.PORTAL_ACCESS)])
def retrieve_shelf(request: Request, shelf_id: int):
    """A shelf and the assets on it."""
    return _get_shelf(request, shelf_id)


@router.patch("shelves/{shelf_id}/", response={200: ShelfOut, 404: NinjaErrorResponse[Literal["shelf_not_found"]]})
@permission_required([permission_class(PermissionChoice.PORTAL_MANAGE_SHELVES)])
def update_shelf(request: Request, shelf_id: int, data: ShelfUpdateIn):
    """Rename a shelf or change its description; its address never changes."""
    shelf = _get_shelf(request, shelf_id)
    return ShelfService().update_shelf(shelf, name=data.name, description=data.description)


@router.delete(
    "shelves/{shelf_id}/",
    response={
        204: None,
        404: NinjaErrorResponse[Literal["shelf_not_found"]],
        409: NinjaErrorResponse[Literal["shelf_not_empty"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_MANAGE_SHELVES)])
def delete_shelf(request: Request, shelf_id: int):
    """Delete an empty shelf."""
    ShelfService().delete_shelf(_get_shelf(request, shelf_id))
    return 204, None


@router.get(
    "shelves/{shelf_id}/available-assets/",
    response={200: list[ShelfAssetOut], 404: NinjaErrorResponse[Literal["shelf_not_found"]]},
)
@permission_required([permission_class(PermissionChoice.PORTAL_ACCESS)])
def list_available_assets(request: Request, shelf_id: int):
    """The shelf publisher's assets that could go on it: on no shelf, and not recitations
    (quran-pm doesn't serve them)."""
    shelf = _get_shelf(request, shelf_id)
    return list(
        Asset.objects.filter(publisher_id=shelf.publisher_id, shelf__isnull=True)
        .exclude(category=CategoryChoice.RECITATION)
        .order_by("name", "pk")
    )


_ASSET_MOVE_ERRORS = {
    400: NinjaErrorResponse[Literal["shelf_publisher_mismatch"]]
    | NinjaErrorResponse[Literal["category_not_installable"]],
    404: NinjaErrorResponse[Literal["shelf_not_found"]] | NinjaErrorResponse[Literal["asset_not_found"]],
    410: NinjaErrorResponse[Literal["shelf_suspended"]],
}


@router.put("shelves/{shelf_id}/assets/{asset_id}/", response={200: ShelfAssetOut, **_ASSET_MOVE_ERRORS})
@permission_required([permission_class(PermissionChoice.PORTAL_MANAGE_SHELVES)])
def add_shelf_asset(request: Request, shelf_id: int, asset_id: int):
    """Put an asset on the shelf (moving it from another shelf if it was on one).

    It is then installed as `<owner>/<shelf>/<slug>`: manifests that install it by its
    bare slug, or from its old shelf, stop resolving."""
    shelf = _get_shelf(request, shelf_id)
    asset = ShelfService().set_asset_shelf(_get_asset(request, asset_id), shelf)
    logger.info(f"Asset put on shelf [asset_id={asset.pk}, shelf_id={shelf.pk}, user_id={request.user.id}]")
    return asset


@router.delete("shelves/{shelf_id}/assets/{asset_id}/", response={204: None, **_ASSET_MOVE_ERRORS})
@permission_required([permission_class(PermissionChoice.PORTAL_MANAGE_SHELVES)])
def remove_shelf_asset(request: Request, shelf_id: int, asset_id: int):
    """Take an asset off the shelf: it becomes an official package, installed by its bare slug."""
    shelf = _get_shelf(request, shelf_id)
    asset = _get_asset(request, asset_id)
    if asset.shelf_id != shelf.pk:
        raise ItqanError(
            error_name="asset_not_found",
            message=_("Asset {id} is not on this shelf.").format(id=asset_id),
            status_code=404,
        )
    ShelfService().set_asset_shelf(asset, None)
    logger.info(f"Asset taken off shelf [asset_id={asset.pk}, shelf_id={shelf.pk}, user_id={request.user.id}]")
    return 204, None
