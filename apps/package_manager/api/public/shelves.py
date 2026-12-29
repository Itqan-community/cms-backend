"""Shelves for the quran-pm CLI: publishers' own package sources (see ``Shelf``).

`quran-pm shelf add <owner>/<shelf>` checks a shelf here; `GET /packages/?shelf=` lists its packages.
"""

from typing import Literal

from ninja import Field, Schema
from ninja.pagination import paginate

from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.searching_base import searching
from apps.core.ninja_utils.tags import NinjaTag
from apps.package_manager.models import Shelf
from apps.package_manager.services.package_registry import PackageRegistryService

router = ItqanRouter(tags=[NinjaTag.PACKAGES])


class ShelfPublicOut(Schema):
    address: str = Field(..., description="`<owner>/<shelf>`: install its packages as `<owner>/<shelf>/<slug>`.")
    owner: str
    slug: str
    name: str
    description: str
    publisher_name: str
    package_count: int | None = Field(None, description="Ready packages on the shelf (listing only).")

    @staticmethod
    def resolve_publisher_name(obj: Shelf) -> str:
        return obj.publisher.name

    @staticmethod
    def resolve_package_count(obj: Shelf) -> int | None:
        return getattr(obj, "package_count", None)


@router.get(
    "packages/shelves/",
    response={
        200: list[ShelfPublicOut],
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
    },
)
@paginate
@searching(search_fields=["owner", "slug", "name", "description", "publisher__name"])
def list_shelves(request: Request):
    """Shelves: community package sources that publishers run without Itqan review.

    Their packages are labelled as community packages and install only through the
    shelf, as `<owner>/<shelf>/<slug>`; a bare slug always means an official package.
    Suspended shelves are not listed.
    """
    return PackageRegistryService().list_shelves()


@router.get(
    "packages/shelves/{owner}/{shelf}/",
    response={
        200: ShelfPublicOut,
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        404: NinjaErrorResponse[Literal["shelf_not_found"]],
        410: NinjaErrorResponse[Literal["shelf_suspended"]],
    },
)
def get_shelf(request: Request, owner: str, shelf: str):
    """One shelf. 404 `shelf_not_found` when there is none, 410 `shelf_suspended`
    (with Itqan's reason in `message`) when it was taken down."""
    return PackageRegistryService().find_shelf(f"{owner}/{shelf}")
