from __future__ import annotations

import logging

from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from apps.content.models import AssetAccess, AssetVersion, StatusChoice, VersionStateChoice
from apps.core.services.email import email_service

logger = logging.getLogger(__name__)


class AssetVersionNotifier:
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

        users = (
            AssetAccess.objects.filter(asset=asset_version.asset)
            .select_related("user")
            .values_list("user__email", flat=True)
            .distinct()
        )

        if not users:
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

        email_service.send_email(
            subject=subject,
            recipients=list(users),
            template="emails/asset_update.html",
            context=context,
        )
        logger.info(
            f"Asset version notification sent [asset_version_id={asset_version_id}, recipients={len(list(users))}]"
        )
