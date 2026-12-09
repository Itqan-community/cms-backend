from __future__ import annotations

from django.db import models

from apps.content.models import AssetVersion
from apps.core.mixins.storage import DeleteFilesOnDeleteMixin
from apps.core.models import BaseModel


class PackageFormat(models.TextChoices):
    """File formats the package registry can serve a text version in."""

    CSV = "csv", "CSV"
    JSON = "json", "JSON"
    SQLITE = "sqlite", "SQLite"


def upload_to_package_exports(instance: PackageExport, filename: str) -> str:
    """Next to the version's own file (``uploads/assets/<asset>/versions/<version>/``),
    so the usage reports count a download of it as a download of the version."""
    return f"uploads/assets/{instance.version.asset_id}/versions/{instance.version_id}/{filename}"


class PackageExport(DeleteFilesOnDeleteMixin, BaseModel):
    """A version's content converted to another format, built on the first
    download in that format and served from storage afterwards.

    A committed version's content never changes, so an export stays valid for
    the version's lifetime and is deleted with it.
    """

    version = models.ForeignKey(AssetVersion, on_delete=models.CASCADE, related_name="package_exports")
    format = models.CharField(max_length=16, choices=PackageFormat)
    file = models.FileField(upload_to=upload_to_package_exports, max_length=500)
    size_bytes = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["version", "format"], name="package_export_version_format_uniq"),
        ]

    def __str__(self) -> str:
        return f"PackageExport({self.version_id}, {self.format})"
