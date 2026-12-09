"""Shelves: publishers' own package sources for quran-pm (see :class:`Shelf`)."""

from __future__ import annotations

import logging
import re
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.content.models import Asset, CategoryChoice, StatusChoice
from apps.core.ninja_utils.errors import ItqanError
from apps.package_manager.models import Shelf
from apps.package_manager.repositories.shelf import ShelfRepository
from apps.publishers.models import Publisher

logger = logging.getLogger(__name__)

# The shelf part of an address: lowercase ASCII, digits and single hyphens.
SHELF_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SHELF_SLUG_MAX_LENGTH = 40


def split_shelf_address(address: str) -> tuple[str, str] | None:
    """``"<owner>/<shelf>"`` → (owner, shelf); None when it isn't one."""
    owner, sep, slug = address.strip().partition("/")
    if not sep or not owner or not slug or "/" in slug:
        return None
    return owner, slug


def shelf_address(asset: Asset) -> str | None:
    """The address of the shelf ``asset`` is on; None for an official package.
    Needs ``shelf`` loaded with the asset (``select_related("shelf")``)."""
    return asset.shelf.address if asset.shelf_id else None


def shelf_not_found(address: str) -> ItqanError:
    return ItqanError(
        error_name="shelf_not_found",
        message=_("There is no shelf {shelf}.").format(shelf=address),
        status_code=404,
    )


def shelf_suspended(shelf: Shelf) -> ItqanError:
    message = _("The shelf {shelf} was taken down by Itqan.").format(shelf=shelf.address)
    if shelf.suspension_reason:
        message = _("The shelf {shelf} was taken down by Itqan: {reason}").format(
            shelf=shelf.address, reason=shelf.suspension_reason
        )
    return ItqanError(error_name="shelf_suspended", message=message, status_code=410)


def guard_shelf_suspension(asset: Asset, fields: dict[str, Any]) -> None:
    """Refuse making an asset of a suspended shelf ready again; Itqan reinstates it."""
    if fields.get("status") != StatusChoice.READY or asset.status == StatusChoice.READY or not asset.shelf_id:
        return
    if asset.shelf.is_suspended:
        raise ItqanError(
            error_name="shelf_suspended",
            message=_("This asset's shelf was taken down by Itqan, so it can't be made ready."),
            status_code=409,
        )


class ShelfService:
    def __init__(self, repo: ShelfRepository | None = None) -> None:
        self.repo = repo or ShelfRepository()

    @transaction.atomic
    def create_shelf(self, *, publisher: Publisher, slug: str, name: str, description: str = "") -> Shelf:
        slug = slug.strip().lower()
        if len(slug) > SHELF_SLUG_MAX_LENGTH or not SHELF_SLUG_RE.match(slug):
            raise ItqanError(
                error_name="shelf_slug_invalid",
                message=_("A shelf name may only hold lowercase letters, digits and single hyphens (up to 40)."),
                status_code=400,
            )
        # Every shelf of a publisher shares one owner name, frozen when the first was made.
        owner = self.repo.owner_of_publisher(publisher.pk) or publisher.slug
        if self.repo.owner_taken_by_other(owner, publisher.pk):
            raise ItqanError(
                error_name="shelf_owner_taken",
                message=_("Another publisher already owns shelves under {owner}; ask Itqan to rename yours.").format(
                    owner=owner
                ),
                status_code=409,
            )
        taken = ItqanError(
            error_name="shelf_slug_taken",
            message=_("You already have a shelf called {slug}.").format(slug=slug),
            status_code=409,
        )
        if self.repo.exists(owner, slug):
            raise taken
        try:
            with transaction.atomic():  # a savepoint: a concurrent create may take the address first
                shelf = self.repo.create(
                    publisher=publisher, owner=owner, slug=slug, name=name.strip(), description=description.strip()
                )
        except IntegrityError as exc:
            raise taken from exc
        logger.info(f"Shelf created [shelf_id={shelf.pk}, address={shelf.address}, publisher_id={publisher.pk}]")
        return shelf

    def update_shelf(self, shelf: Shelf, *, name: str | None = None, description: str | None = None) -> Shelf:
        """Name and description only: the address (owner and slug) never changes,
        since manifests name the shelf by it."""
        changed: list[str] = []
        if name is not None:
            shelf.name = name.strip()
            changed.append("name")
        if description is not None:
            shelf.description = description.strip()
            changed.append("description")
        return self.repo.save(shelf, changed) if changed else shelf

    def delete_shelf(self, shelf: Shelf) -> None:
        if self.repo.has_assets(shelf):
            raise ItqanError(
                error_name="shelf_not_empty",
                message=_("Take every asset off the shelf before deleting it."),
                status_code=409,
            )
        logger.info(f"Shelf deleted [shelf_id={shelf.pk}, address={shelf.address}]")
        self.repo.delete(shelf)

    def set_asset_shelf(self, asset: Asset, shelf: Shelf | None) -> Asset:
        """Put ``asset`` on ``shelf``, or take it off (None) to make it an official package.

        Either move changes how the package is installed (``<owner>/<shelf>/<slug>`` on a
        shelf, the bare slug off it), so manifests that name the old address stop resolving.
        """
        if shelf is not None:
            if shelf.publisher_id != asset.publisher_id:
                raise ItqanError(
                    error_name="shelf_publisher_mismatch",
                    message=_("An asset can only go on a shelf of its own publisher."),
                    status_code=400,
                )
            if shelf.is_suspended:
                raise shelf_suspended(shelf)
            if asset.category == CategoryChoice.RECITATION:
                raise ItqanError(
                    error_name="category_not_installable",
                    message=_("Recitations aren't served by quran-pm, so they can't go on a shelf."),
                    status_code=400,
                )
        elif asset.shelf_id and asset.shelf.is_suspended:
            # Taking it off would publish the taken-down asset as an official package.
            raise shelf_suspended(asset.shelf)
        logger.info(
            f"Asset shelf changed [asset_id={asset.pk}, from={asset.shelf_id}, to={shelf.pk if shelf else None}]"
        )
        return self.repo.set_asset_shelf(asset, shelf)

    @transaction.atomic
    def suspend(self, shelf: Shelf, *, reason: str) -> Shelf:
        """Take a shelf down: its ready assets go to draft, which hides them on every
        consumer surface, and the registry answers ``shelf_suspended`` with ``reason``."""
        if shelf.is_suspended:
            return shelf
        assets = self.repo.ready_assets(shelf)
        for asset in assets:
            self.repo.set_asset_status(asset, StatusChoice.DRAFT)
        shelf.suspended_at = timezone.now()
        shelf.suspension_reason = reason.strip()
        shelf.suspended_asset_ids = [asset.pk for asset in assets]
        logger.warning(f"Shelf suspended [shelf_id={shelf.pk}, address={shelf.address}, assets={len(assets)}]")
        return self.repo.save(shelf, ["suspended_at", "suspension_reason", "suspended_asset_ids"])

    @transaction.atomic
    def reinstate(self, shelf: Shelf) -> Shelf:
        """Undo :meth:`suspend`: the assets it moved to draft (and are still on the shelf) are ready again."""
        if not shelf.is_suspended:
            return shelf
        for asset in self.repo.draft_assets(shelf, list(shelf.suspended_asset_ids or [])):
            self.repo.set_asset_status(asset, StatusChoice.READY)
        shelf.suspended_at = None
        shelf.suspension_reason = ""
        shelf.suspended_asset_ids = []
        logger.info(f"Shelf reinstated [shelf_id={shelf.pk}, address={shelf.address}]")
        return self.repo.save(shelf, ["suspended_at", "suspension_reason", "suspended_asset_ids"])
