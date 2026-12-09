from __future__ import annotations

from collections.abc import Callable, Collection
from functools import reduce
import operator

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q

from apps.content.models import AssetVersion
from apps.package_manager.models import PackageExport


class PackageExportRepository:
    def for_versions(self, pairs: Collection[tuple[int, str]]) -> dict[tuple[int, str], PackageExport]:
        """Stored exports for ``(version id, format)`` pairs, in one query."""
        if not pairs:
            return {}
        match = reduce(operator.or_, (Q(version_id=version_id, format=fmt) for version_id, fmt in pairs))
        return {(export.version_id, export.format): export for export in PackageExport.objects.filter(match)}

    def get_or_build(
        self,
        version: AssetVersion,
        fmt: str,
        *,
        filename: str,
        build: Callable[[AssetVersion], bytes | None],
    ) -> PackageExport | None:
        """``version``'s export in ``fmt``, building and storing it when missing.

        A stored export costs one query; only a missing one locks the version
        row, so concurrent first downloads convert it once. Returns None when
        ``build`` finds no content to convert.
        """
        existing = PackageExport.objects.filter(version_id=version.pk, format=fmt).first()
        if existing is not None:
            return existing
        return self._build_locked(version, fmt, filename=filename, build=build)

    @transaction.atomic
    def _build_locked(
        self,
        version: AssetVersion,
        fmt: str,
        *,
        filename: str,
        build: Callable[[AssetVersion], bytes | None],
    ) -> PackageExport | None:
        locked = (
            AssetVersion.objects.select_for_update(of=("self",))
            .select_related("asset", "asset_language")
            .get(pk=version.pk)
        )
        existing = PackageExport.objects.filter(version=locked, format=fmt).first()
        if existing is not None:
            return existing
        content = build(locked)
        if content is None:
            return None
        export = PackageExport(version=locked, format=fmt, size_bytes=len(content))
        export.file.save(filename, ContentFile(content), save=False)
        export.save()
        return export
