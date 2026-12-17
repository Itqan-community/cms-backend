from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
import logging
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import PermissionDenied

from apps.content.models import ASSET_CHANNEL_FIELDS, Asset, AssetAccess, AssetAccessRequest
from apps.content.repositories.access_request import AssetAccessRequestRepository
from apps.core.ninja_utils.errors import ItqanError
from apps.core.permission_utils import check_permission
from apps.core.permissions import PermissionChoice
from apps.publishers.repositories.publisher import PublisherRepository
from apps.publishers.services.membership import get_user_member_publisher_ids

if TYPE_CHECKING:
    from django.db.models import Count, QuerySet

    from apps.publishers.models import Publisher
    from apps.users.models import User

logger = logging.getLogger(__name__)


class AssetAccessRequestService:
    def __init__(self, repo: AssetAccessRequestRepository, publisher_repo: PublisherRepository | None = None) -> None:
        self.repo = repo
        self.publisher_repo = publisher_repo or PublisherRepository()

    # --- scoping ---
    @staticmethod
    def _default_scope(user: User) -> Q | None:
        """The user's own publishers (staff: every publisher), for callers without a selected one."""
        return None if user.is_staff else Q(asset__publisher_id__in=get_user_member_publisher_ids(user))

    def list_requests(self, user: User, publisher_q: Q | None = None) -> QuerySet[AssetAccessRequest]:
        """Requests on assets matching ``publisher_q`` (the portal's selected publisher), else the user's own."""
        return self.repo.list_qs(q_filter=publisher_q if publisher_q is not None else self._default_scope(user))

    def _get_in_scope(
        self, user: User, request_id: int, publisher_q: Q | None, *, for_update: bool = False
    ) -> AssetAccessRequest:
        q_filter = publisher_q if publisher_q is not None else self._default_scope(user)
        req = self.repo.get_by_id(request_id, q_filter=q_filter, for_update=for_update)
        if req is None:
            raise ItqanError("not_found", _("Not found."), status_code=404)
        return req

    @staticmethod
    def _require_permission(user: User, permission: PermissionChoice, publisher_id: int) -> None:
        """Staff, or a user holding ``permission`` at the asset's own publisher (not the selected one)."""
        if user.is_staff or check_permission(user, permission, publisher=publisher_id):
            return
        raise PermissionDenied(_("You do not have permission to handle this publisher's access requests."))

    def get_for_user(self, user: User, request_id: int, publisher_q: Q | None = None) -> AssetAccessRequest:
        req = self._get_in_scope(user, request_id, publisher_q)
        self._require_permission(user, PermissionChoice.PORTAL_VIEW_ACCESS_REQUESTS, req.asset.publisher_id)
        return req

    def _lock_for_decision(self, user: User, request_id: int, publisher_q: Q | None) -> AssetAccessRequest:
        """Lock the request's asset, then the request, and check the reviewer's rights at the asset's publisher.

        The asset row is locked first, as ``request_access`` does, so the two never deadlock. Holding it
        also keeps the asset from moving to another publisher between the check and the decision.
        """
        asset = self.repo.get_request_asset_for_update(request_id)
        if asset is None:
            raise ItqanError("not_found", _("Not found."), status_code=404)
        req = self._get_in_scope(user, request_id, publisher_q, for_update=True)
        if req.asset_id != asset.pk:
            # Moved to another asset (an admin edit) between the two locks: the asset lock no longer covers it.
            raise ItqanError("not_found", _("Not found."), status_code=404)
        self._require_permission(user, PermissionChoice.PORTAL_ACCEPT_OR_REJECT_ACCESS_REQUESTS, asset.publisher_id)
        return req

    @staticmethod
    def _guard_pending(req: AssetAccessRequest) -> None:
        if req.status != AssetAccessRequest.StatusChoice.PENDING:
            raise ItqanError(
                "invalid_status",
                _("Cannot act on request with status '{status}'.").format(status=req.status),
                status_code=409,
            )

    # --- publisher actions ---
    @transaction.atomic
    def accept(self, user: User, request_id: int, publisher_q: Q | None = None) -> AssetAccessRequest:
        req = self._lock_for_decision(user, request_id, publisher_q)
        self._guard_pending(req)
        self.repo.mark_approved(req, approved_by=user)
        self._enqueue_outcome_email(req.id)
        logger.info(f"Asset access request accepted [request_id={req.pk}, approved_by={user.pk}]")
        return req

    @transaction.atomic
    def reject(self, user: User, request_id: int, reason: str, publisher_q: Q | None = None) -> AssetAccessRequest:
        if not (reason or "").strip():
            raise ItqanError("validation_error", _("Rejection reason is required."), status_code=400)
        req = self._lock_for_decision(user, request_id, publisher_q)
        self._guard_pending(req)
        self.repo.mark_rejected(req, rejected_by=user, reason=reason.strip())
        self._enqueue_outcome_email(req.id)
        logger.info(f"Asset access request rejected [request_id={req.pk}, rejected_by={user.pk}]")
        return req

    @staticmethod
    def _enqueue_outcome_email(request_id: int) -> None:
        from apps.content.tasks import send_access_request_outcome_email

        transaction.on_commit(lambda: send_access_request_outcome_email.delay(request_id))

    # --- developer flow ---
    @transaction.atomic
    def request_access(
        self, *, user: User, asset: Asset, purpose: str, intended_use: str
    ) -> tuple[AssetAccessRequest, AssetAccess | None]:
        asset = self.repo.get_asset_for_update(asset.pk)
        auto_approve = asset.publisher.auto_accept_access_requests
        existing_request = self.repo.get_existing(developer_user=user, asset=asset, for_update=True)

        if existing_request:
            if existing_request.status == AssetAccessRequest.StatusChoice.APPROVED:
                logger.warning(
                    f"Access request already approved — returning existing grant "
                    f"[user_id={user.pk}, asset_id={asset.pk}, request_id={existing_request.pk}]"
                )
                # Older duplicate requests may share one user/asset grant.
                access = self.repo.get_access(developer_user=user, asset=asset)
                return existing_request, access
            elif existing_request.status == AssetAccessRequest.StatusChoice.PENDING:
                if auto_approve:
                    access = self.repo.mark_approved(existing_request, approved_by=None)
                    self._enqueue_outcome_email(existing_request.id)
                    return existing_request, access
                return existing_request, None

        request = self.repo.create_request(
            developer_user=user,
            asset=asset,
            developer_access_reason=purpose,
            intended_use=intended_use,
        )
        logger.info(f"Asset access requested [request_id={request.pk}, user_id={user.pk}, asset_id={asset.pk}]")

        access = None
        if auto_approve:
            access = self.repo.mark_approved(request, approved_by=None)
            self._enqueue_outcome_email(request.id)

        return request, access

    # --- settings ---
    def _resolve_publisher_for_user(
        self, user: User, publisher_id: int, permission: PermissionChoice, selected_publisher_id: int | None = None
    ) -> Publisher:
        """The path's publisher, if the user is its member and holds ``permission`` there (not at X-Tenant).

        Staff follow the same rule as for accept and reject: holding ``permission`` at the selected publisher
        (X-Tenant) is enough for any publisher. Staff without it anywhere are refused.
        """
        from django.shortcuts import get_object_or_404

        from apps.publishers.models import Publisher
        from apps.publishers.services.membership import enforce_publisher_membership

        publisher = get_object_or_404(Publisher, id=publisher_id)
        enforce_publisher_membership(user, publisher_id)
        staff_may = user.is_staff and check_permission(user, permission, publisher=selected_publisher_id)
        if not staff_may and not check_permission(user, permission, publisher=publisher_id):
            raise PermissionDenied(_("You do not have permission to handle this publisher's access requests."))
        return publisher

    def get_settings(self, user: User, publisher_id: int, selected_publisher_id: int | None = None) -> dict:
        publisher = self._resolve_publisher_for_user(
            user, publisher_id, PermissionChoice.PORTAL_VIEW_ACCESS_REQUESTS, selected_publisher_id
        )
        return {"publisher_id": publisher.id, "auto_accept_access_requests": publisher.auto_accept_access_requests}

    def set_auto_accept(
        self, user: User, publisher_id: int, value: bool, selected_publisher_id: int | None = None
    ) -> dict:
        publisher = self._resolve_publisher_for_user(
            user, publisher_id, PermissionChoice.PORTAL_MANAGE_ACCESS_REQUESTS_SETTINGS, selected_publisher_id
        )
        self.publisher_repo.set_auto_accept(publisher, value)
        return {"publisher_id": publisher.id, "auto_accept_access_requests": value}


def guard_channel_changes(asset: Asset, fields: dict[str, Any]) -> None:
    """Block turning a distribution channel off while developers depend on the asset.

    Runs on update when any of the four channel flags goes from True to False. If the
    asset has PENDING or APPROVED access requests, the change is refused with a 409
    carrying the counts and the channel names, unless the request set
    ``confirm_channel_change``. Turning a flag on never needs confirmation.

    ``confirm_channel_change`` is not a model field, so it is always removed from
    ``fields`` here, before the repository writes the fields generically.
    """
    confirmed = bool(fields.pop("confirm_channel_change", False))
    for name in ASSET_CHANNEL_FIELDS:
        if name in fields and fields[name] is None:
            del fields[name]  # PATCH sent null: leave the flag as it is
    turned_off = [name for name in ASSET_CHANNEL_FIELDS if fields.get(name) is False and getattr(asset, name)]
    if not turned_off:
        return

    counts = AssetAccessRequest.objects.filter(
        asset=asset,
        status__in=[AssetAccessRequest.StatusChoice.PENDING, AssetAccessRequest.StatusChoice.APPROVED],
    ).aggregate(
        approved=Count("pk", filter=Q(status=AssetAccessRequest.StatusChoice.APPROVED)),
        pending=Count("pk", filter=Q(status=AssetAccessRequest.StatusChoice.PENDING)),
    )
    approved_count, pending_count = counts["approved"], counts["pending"]
    if not approved_count and not pending_count:
        return

    if confirmed:
        logger.warning(
            f"Distribution channels turned off with confirmation [asset_id={asset.pk}, channels={turned_off}, "
            f"approved_count={approved_count}, pending_count={pending_count}]"
        )
        return

    logger.warning(
        f"Blocked turning channels off — open or granted access requests exist "
        f"[asset_id={asset.pk}, channels={turned_off}]"
    )
    raise ItqanError(
        "channel_has_active_consumers",
        _(
            "This asset has developers with pending or approved access requests. "
            "Turning off its distribution channels may break their integrations. "
            "Confirm the change to proceed."
        ),
        status_code=409,
        extra={"approved_count": approved_count, "pending_count": pending_count, "channels": turned_off},
    )


def user_has_asset_id_access(user: User, asset_id: int) -> bool:
    try:
        access = AssetAccess.objects.get(user=user, asset_id=asset_id)
        return access.is_active
    except AssetAccess.DoesNotExist:
        return False


def user_has_access(user: User, asset: Asset) -> bool:
    if asset.is_open_access:
        return True

    return user_has_asset_id_access(user, asset.pk)


def enforce_asset_access_on_public_api(
    user: User | None,
    asset: Asset | None = None,
    *,
    asset_id: int | None = None,
    is_open_access: bool | None = None,
) -> None:
    """Gate consumption of an asset's content behind an API key + approved access.

    Open-access assets are free to consume by anyone. For assets the publisher keeps
    behind the access-request cycle, the consumer must (1) be authenticated — i.e. pass
    a valid API key — and (2) hold an active access grant (an approved access request).
    A missing/invalid key yields 401; an authenticated consumer without an approved
    grant (not requested, pending, or rejected) yields 403.
    """

    if not settings.ENFORCE_ASSET_ACCESS_ON_PUBLIC_API:
        return

    open_access = asset.is_open_access if asset is not None else bool(is_open_access)
    if open_access:
        return

    if not (user and user.is_authenticated):
        raise ItqanError(
            "authentication_required",
            _("An API key is required to access this asset's content."),
            status_code=401,
        )

    target_asset_id = asset.pk if asset is not None else asset_id
    if target_asset_id is None or not user_has_asset_id_access(user, target_asset_id):
        raise ItqanError(
            "access_denied",
            _("You don't have an approved access request for this asset."),
            status_code=403,
        )


@dataclass(frozen=True)
class PublicAssetRef:
    """The fields the public-API access check needs about one served asset."""

    id: int
    slug: str
    is_open_access: bool


def enforce_assets_access_on_public_api(user: User | None, assets: Sequence[PublicAssetRef]) -> None:
    """:func:`enforce_asset_access_on_public_api` for several assets served in one response.

    Same rules — open assets are free, restricted ones need an API key (401) and an
    approved, unexpired grant (403) — checked with one query whatever the number of
    assets. The error's ``extra.assets`` lists the slugs that failed the check.
    """
    if not settings.ENFORCE_ASSET_ACCESS_ON_PUBLIC_API:
        return

    restricted = [asset for asset in assets if not asset.is_open_access]
    if not restricted:
        return

    if not (user and user.is_authenticated):
        raise ItqanError(
            "authentication_required",
            _("An API key is required to access the content of these assets."),
            status_code=401,
            extra={"assets": [asset.slug for asset in restricted]},
        )

    granted = AssetAccessRequestRepository().active_access_asset_ids(
        user=user, asset_ids=[asset.id for asset in restricted]
    )
    denied = [asset.slug for asset in restricted if asset.id not in granted]
    if denied:
        raise ItqanError(
            "access_denied",
            _("You don't have an approved access request for these assets."),
            status_code=403,
            extra={"assets": denied},
        )


class AssetAccessStatus(str, Enum):  # noqa: UP042 - StrEnum would change str() output
    NOT_REQUESTED = "not_requested"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


def get_access_status(user: User | None, asset: Asset) -> AssetAccessStatus | None:
    if asset.is_open_access:
        return None

    if not (user and user.is_authenticated):
        return None

    if user_has_access(user, asset):
        return AssetAccessStatus.APPROVED

    req = AssetAccessRequestRepository().get_existing(developer_user=user, asset=asset)
    if req is None:
        return AssetAccessStatus.NOT_REQUESTED

    return AssetAccessStatus(req.status)
