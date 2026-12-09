from __future__ import annotations

from django.db.models import Count, Q, QuerySet

from apps.content.models import Asset, StatusChoice
from apps.package_manager.models import Shelf


class ShelfRepository:
    def create(self, **fields: object) -> Shelf:
        return Shelf.objects.create(**fields)

    def save(self, shelf: Shelf, fields: list[str]) -> Shelf:
        shelf.save(update_fields=[*fields, "updated_at"])
        return shelf

    def delete(self, shelf: Shelf) -> None:
        shelf.delete()

    def exists(self, owner: str, slug: str) -> bool:
        return Shelf.objects.filter(owner=owner, slug=slug).exists()

    def owner_of_publisher(self, publisher_id: int) -> str | None:
        """The owner name the publisher's existing shelves use, if it has any."""
        return Shelf.objects.filter(publisher_id=publisher_id).values_list("owner", flat=True).first()

    def owner_taken_by_other(self, owner: str, publisher_id: int) -> bool:
        return Shelf.objects.filter(owner=owner).exclude(publisher_id=publisher_id).exists()

    def get_by_address(self, owner: str, slug: str) -> Shelf | None:
        return Shelf.objects.select_related("publisher").filter(owner=owner, slug=slug).first()

    def has_assets(self, shelf: Shelf) -> bool:
        return Asset.objects.filter(shelf=shelf).exists()

    def set_asset_shelf(self, asset: Asset, shelf: Shelf | None) -> Asset:
        asset.shelf = shelf
        asset.save(update_fields=["shelf", "updated_at"])
        return asset

    def ready_assets(self, shelf: Shelf) -> list[Asset]:
        return list(Asset.objects.filter(shelf=shelf, status=StatusChoice.READY).order_by("pk"))

    def draft_assets(self, shelf: Shelf, ids: list[int]) -> list[Asset]:
        return list(Asset.objects.filter(shelf=shelf, pk__in=ids, status=StatusChoice.DRAFT).order_by("pk"))

    def set_asset_status(self, asset: Asset, status: StatusChoice) -> None:
        # A save per asset, not a bulk update: the content signals refresh the caches and
        # history records each status change.
        asset.status = status
        asset.save(update_fields=["status", "updated_at"])

    def list_public(self) -> QuerySet[Shelf]:
        """Shelves that are not suspended, with how many packages they list."""
        return (
            Shelf.objects.select_related("publisher")
            .filter(suspended_at__isnull=True)
            .annotate(package_count=Count("assets", filter=Q(assets__status=StatusChoice.READY, assets__in_cli=True)))
            .order_by("owner", "slug")
        )
