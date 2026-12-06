from typing import Any

from django.db.models import QuerySet
from ninja import Schema
from ninja.pagination import PageNumberPagination as NinjaPageNumberPagination
from pydantic import Field

MAX_PAGE_SIZE = 1000
DEFAULT_PAGE_SIZE = 20
PUBLIC_RECITATION_MAX_PAGE_SIZE = 114


class NinjaPagination(NinjaPageNumberPagination):
    items_attribute: str = "results"

    class Input(Schema):
        page: int = Field(1, ge=1)
        page_size: int = Field(DEFAULT_PAGE_SIZE, ge=1)

        def __init__(self, page_size: int = DEFAULT_PAGE_SIZE, **kwargs: Any) -> None:
            super().__init__(page_size=min(page_size, MAX_PAGE_SIZE), **kwargs)

    class Output(Schema):
        results: list[Any]
        count: int

    def paginate_queryset(
        self,
        queryset: QuerySet,
        pagination: Input,
        **params: Any,
    ) -> Any:
        offset = (pagination.page - 1) * pagination.page_size
        return {
            "results": queryset[offset : offset + pagination.page_size],
            "count": self._items_count(queryset),
        }

    async def apaginate_queryset(
        self,
        queryset: QuerySet,
        pagination: Input,
        **params: Any,
    ) -> Any:
        offset = (pagination.page - 1) * pagination.page_size
        return {
            "results": queryset[offset : offset + pagination.page_size],
            "count": await self._aitems_count(_count_queryset(queryset)),
        }

    def _items_count(self, queryset: QuerySet) -> int:
        return super()._items_count(_count_queryset(queryset))


def _count_queryset(queryset: Any) -> Any:
    """The queryset to count for a page: for a model queryset with DISTINCT, its distinct ids.

    Counting `SELECT DISTINCT <every column and annotation>` makes Postgres evaluate each
    annotation (e.g. the timing EXISTS subqueries) for every row only to count them; on
    /cms-api/assets/ that took up to 3s in production (Sentry 161792399). Distinct rows of
    one model are distinct ids, so the count is the same.
    """
    if (
        isinstance(queryset, QuerySet)
        and queryset.query.distinct
        and not queryset.query.distinct_fields
        and queryset._fields is None  # not a values() / values_list() queryset
        and not queryset.query.combinator  # union() and friends can't take values()
    ):
        return queryset.values("pk").order_by()
    return queryset


class PublicRecitationPagination(NinjaPageNumberPagination):
    """Pagination for the public recitation tracks endpoint.

    Caps page_size at 114 (full Quran surah count) to prevent pathological requests
    while keeping the mobile app working without changes.
    """

    items_attribute: str = "results"

    class Input(Schema):
        page: int = Field(1, ge=1)
        page_size: int = Field(DEFAULT_PAGE_SIZE, ge=1)

        def __init__(self, page_size: int = DEFAULT_PAGE_SIZE, **kwargs: Any) -> None:
            super().__init__(page_size=min(page_size, PUBLIC_RECITATION_MAX_PAGE_SIZE), **kwargs)

    class Output(Schema):
        results: list[Any]
        count: int

    def paginate_queryset(
        self,
        queryset: Any,
        pagination: Input,
        **params: Any,
    ) -> Any:
        offset = (pagination.page - 1) * pagination.page_size
        return {
            "results": queryset[offset : offset + pagination.page_size],
            "count": self._items_count(queryset),
        }
