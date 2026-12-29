from typing import Literal

from django.db.models import Count, Q
from ninja import Schema
from ninja.pagination import paginate
from pydantic import Field

from apps.content.models import CategoryChoice, Riwayah, StatusChoice
from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.ordering_base import ordering
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag

router = ItqanRouter(tags=[NinjaTag.RIWAYAHS])


class RiwayahOut(Schema):
    id: int
    name: str
    bio: str
    recitations_count: int = Field(
        0,
        description="Number of READY recitation assets for this riwayah",
    )


@router.get(
    "riwayahs/",
    response={
        200: list[RiwayahOut],
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
    },
)
@paginate
@ordering(ordering_fields=["name"])
def list_riwayahs(request: Request):
    """
    List riwayahs that have at least one READY recitation Asset.

    Conditions:
    - Riwayah.is_active = True
    - Asset.category = RECITATION
    - Asset.riwayah = this Riwayah
    - Asset.status = READY
    """

    recitation_filter = Q(
        assets__category=CategoryChoice.RECITATION,
        assets__riwayah__isnull=False,
        assets__status=StatusChoice.READY,
        assets__in_public_api=True,
    )

    qs = (
        Riwayah.objects.filter(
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

    return qs
