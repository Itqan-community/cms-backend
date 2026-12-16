from __future__ import annotations

from django.db import models
from simple_history.models import HistoricalRecords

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


class Shelf(BaseModel):
    """A publisher's own source of quran-pm packages, like a Homebrew tap or an apt PPA.

    The publisher puts its assets on a shelf and releases them without Itqan curation.
    Consumers install them as ``<owner>/<shelf>/<asset slug>``; the registry, the CLI and
    the gallery label them as community packages. Assets on no shelf are the official,
    un-prefixed packages.

    ``owner`` is the publisher's slug when its first shelf was created. It never changes
    afterwards, so renaming the publisher doesn't break the manifests that name its shelves.

    Itqan staff can suspend a shelf (a takedown): its READY assets go back to draft, so
    every consumer surface stops serving them, and the registry answers ``shelf_suspended``
    with the reason. Reinstating it restores those assets.
    """

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    publisher = models.ForeignKey("publishers.Publisher", on_delete=models.CASCADE, related_name="shelves")
    owner = models.SlugField(
        max_length=60, help_text="First part of the shelf's address: the publisher's slug, frozen at creation"
    )
    slug = models.SlugField(max_length=40, help_text="Second part of the shelf's address, unique per owner")
    name = models.CharField(max_length=100, help_text="Display name")
    description = models.TextField(blank=True, default="", help_text="What the shelf holds")

    suspended_at = models.DateTimeField(
        null=True, blank=True, help_text="Set while Itqan staff have suspended the shelf (a takedown)"
    )
    suspension_reason = models.TextField(blank=True, default="", help_text="Shown to consumers while suspended")
    suspended_asset_ids = models.JSONField(
        default=list, blank=True, help_text="Assets the suspension moved from ready to draft; reinstating restores them"
    )

    class Meta:
        ordering = ["owner", "slug"]
        verbose_name_plural = "shelves"
        constraints = [
            models.UniqueConstraint(fields=["owner", "slug"], name="shelf_owner_slug_unique"),
        ]

    def __str__(self) -> str:
        return f"Shelf({self.address})"

    @property
    def address(self) -> str:
        """``<owner>/<shelf>``, as the CLI and manifests write it."""
        return f"{self.owner}/{self.slug}"

    @property
    def is_suspended(self) -> bool:
        return self.suspended_at is not None
