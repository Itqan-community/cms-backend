from __future__ import annotations

from datetime import timedelta
import logging

from django.db.models import Q
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from apps.content.models import AssetAccess, AssetLanguage, AssetVersion, StatusChoice, VersionStateChoice
from apps.content.services.developer_access import DeveloperAccessService
from apps.core.services.email import email_service
from apps.usage_tracking.repositories.app_asset_usage import AppAssetUsageRepository

logger = logging.getLogger(__name__)


class AssetVersionNotifier:
    @staticmethod
    def _is_served(asset_version: AssetVersion) -> bool:
        """Whether consumers are served this version now (it may have been withdrawn since the job was queued).

        A recitation serves each visible quality's published version, so its own quality decides:
        a later quality (a generated bitrate copy, say) does not unserve it.
        """
        if asset_version.recitation_quality_id:
            quality = asset_version.recitation_quality
            asset = asset_version.asset
            return (
                quality.is_visible
                and quality.published_version_id == asset_version.pk
                and AssetLanguage.objects.filter(
                    asset_id=asset.pk, language=asset.language, status=StatusChoice.READY
                ).exists()
            )
        served = DeveloperAccessService().latest_versions([asset_version.asset_id]).get(asset_version.asset_id)
        return served is not None and served.version_id == asset_version.pk

    def _still_announced_to_app_owners(self, asset_version_id: int) -> bool:
        """Read the asset and version again: the publisher may have restricted or hidden the asset, or
        withdrawn the version, since the job started, and app owners hold no grant to cover any of it."""
        fresh = AssetVersion.objects.select_related("asset", "recitation_quality").filter(pk=asset_version_id).first()
        return (
            fresh is not None
            and fresh.asset.status == StatusChoice.READY
            and fresh.asset.is_open_access
            and self._is_served(fresh)
        )

    def notify_new_version(self, asset_version_id: int) -> None:
        logger.info(f"Notifying subscribers [asset_version_id={asset_version_id}]")

        try:
            asset_version = AssetVersion.objects.select_related("asset", "recitation_quality").get(pk=asset_version_id)
        except AssetVersion.DoesNotExist:
            logger.warning(f"AssetVersion not found, skipping email [asset_version_id={asset_version_id}]")
            return

        if asset_version.asset.status != StatusChoice.READY:
            logger.info(f"Asset is a draft, skipping notification [asset_version_id={asset_version_id}]")
            return

        is_first_version = (
            not AssetVersion.objects.filter(asset=asset_version.asset, state=VersionStateChoice.PUBLISHED)
            .exclude(pk=asset_version_id)
            .exists()
        )
        if is_first_version:
            logger.info(f"First version for asset, skipping notification [asset_version_id={asset_version_id}]")
            return

        now = timezone.now()
        # Only live grants: an expired one no longer counts as access anywhere else either.
        holders = set(
            AssetAccess.objects.filter(asset=asset_version.asset)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .values_list("user__email", flat=True)
            .distinct()
        )
        # Open assets need no access grant: whoever used one through their app's key (API or
        # quran-pm) is told too. Restricted assets keep to their grants, so a revoked grant stops the emails.
        users = set()
        if asset_version.asset.is_open_access and self._is_served(asset_version):
            users = set(
                AppAssetUsageRepository().user_emails_of_apps_using(
                    asset_version.asset_id, recent_since=now - timedelta(days=2)
                )
            )
        holders.discard(None)
        users = {email for email in users if email} - holders

        if not holders and not users:
            logger.info(f"No subscribers to notify [asset_version_id={asset_version_id}]")
            return

        subject = format_lazy(_("New Update for {asset_name}"), asset_name=asset_version.asset.name)
        context = {
            "asset_name": asset_version.asset.name,
            # A recitation version belongs to one quality (B40): say which.
            "version": (
                f"{asset_version.name} ({asset_version.recitation_quality.name})"
                if asset_version.recitation_quality_id
                else asset_version.name
            ),
            "summary": asset_version.summary,
        }

        # One group's failed send must not cost the other its email; the task still fails after.
        error: Exception | None = None
        for recipients, via_usage in ((holders, False), (users, True)):
            if not recipients:
                continue
            if via_usage and not self._still_announced_to_app_owners(asset_version_id):
                logger.info(
                    f"Asset no longer open or version withdrawn, skipping app owners [asset_version_id={asset_version_id}]"
                )
                continue
            try:
                email_service.send_email(
                    subject=subject,
                    recipients=sorted(recipients),
                    template="emails/asset_update.html",
                    context={**context, "via_usage": via_usage},
                )
            except Exception as exc:
                logger.error(
                    f"Asset version notification failed [asset_version_id={asset_version_id}, via_usage={via_usage}]: {exc}"
                )
                error = error or exc
        if error is not None:
            raise error
        logger.info(
            f"Asset version notification sent [asset_version_id={asset_version_id}, "
            f"holders={len(holders)}, users={len(users)}]"
        )
