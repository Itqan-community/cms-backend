"""Serving a text version in another file format (JSON, SQLite) than its CSV.

The registry converts the version's CSV once per (version, format) and stores
the result as a ``PackageExport``; later downloads in that format are a plain
redirect to the stored file, like the CSV itself. Every format has the same rows
and columns as the CSV: one row per unit, unit columns first, then one per text
column.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
import io
import json
import os
import sqlite3
import tempfile
from typing import TYPE_CHECKING

from django.utils.translation import gettext as _

from apps.content.columns import REFERENCE_TEXT_HEADER, UNIT_HEADERS
from apps.content.models import CategoryChoice
from apps.content.repositories.asset_content import AssetContentRepository
from apps.content.services.asset_templates import unit_spec_for
from apps.core.ninja_utils.errors import ItqanError
from apps.package_manager.models import PackageExport, PackageFormat
from apps.package_manager.repositories.package_exports import PackageExportRepository

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from apps.content.models import Asset, AssetVersion

# What each category can be served in, the default (its stored file) first.
# Categories missing here are served only as uploaded and take no `format`.
FORMATS_BY_CATEGORY: dict[str, tuple[str, ...]] = {
    CategoryChoice.TEXT: (PackageFormat.CSV, PackageFormat.JSON, PackageFormat.SQLITE),
}

# Unit columns hold whole numbers (surah, ayah, word, page, range ends).
_INTEGER_HEADERS = UNIT_HEADERS - {"surah_name", "ayah_text", REFERENCE_TEXT_HEADER}

SQLITE_TABLE = "entries"


def available_formats(asset: Asset) -> list[str]:
    """The formats ``asset`` can be downloaded in, the default first; empty when
    it is served only as uploaded."""
    return [str(fmt) for fmt in FORMATS_BY_CATEGORY.get(asset.category, ())]


def stored_format(version: AssetVersion) -> str:
    """The format of the file ``version`` is served as by default: its stored
    file's extension, or CSV, which a version without a file is rebuilt as."""
    if version.file_url and "." in version.file_url.name:
        return version.file_url.name.rsplit(".", 1)[-1].lower()
    return PackageFormat.CSV


def needs_export(version: AssetVersion, fmt: str | None) -> bool:
    """Whether serving ``version`` in ``fmt`` takes a converted file."""
    return fmt is not None and fmt != stored_format(version)


def download_filename(version: AssetVersion, fmt: str) -> str:
    asset, language = version.asset, version.asset_language.language
    return f"{asset.slug}-{language}-{version.name}.{fmt}".replace(" ", "_")


def check_format(asset: Asset, fmt: str | None) -> str | None:
    """``fmt`` normalized, or 400 ``format_not_available`` when ``asset`` isn't
    served in it. None (no format asked for) stays None: the stored file."""
    if fmt is None:
        return None
    normalized = fmt.strip().lower()
    formats = available_formats(asset)
    if normalized not in formats:
        if formats:
            message = _("{slug} is available as {formats}, not {format}.").format(
                slug=asset.slug, formats=", ".join(formats), format=fmt
            )
        else:
            message = _("{slug} is only available in its uploaded format; leave out format.").format(slug=asset.slug)
        raise ItqanError(error_name="format_not_available", message=message, status_code=400)
    return normalized


# -- Converters ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Table:
    header: list[str]
    rows: list[list[str]]

    @classmethod
    def from_csv(cls, content: bytes) -> _Table:
        reader = csv.reader(io.StringIO(content.decode("utf-8-sig")))
        header = next(reader, [])
        return cls(header=header, rows=[row for row in reader if row])

    def integer_columns(self) -> list[bool]:
        return [name in _INTEGER_HEADERS for name in self.header]

    def typed_rows(self) -> Iterable[list[int | str | None]]:
        """Rows padded to the header, unit columns as integers."""
        integers = self.integer_columns()
        width = len(self.header)
        for row in self.rows:
            cells = (row + [""] * width)[:width]
            yield [_as_int(cell) if is_int else cell for cell, is_int in zip(cells, integers, strict=True)]


def _as_int(cell: str) -> int | str | None:
    if cell == "":
        return None
    return int(cell) if cell.isascii() and cell.isdigit() else cell


def csv_to_json(content: bytes) -> bytes:
    """A JSON array with one object per CSV row, keyed by the CSV header."""
    table = _Table.from_csv(content)
    records = [dict(zip(table.header, row, strict=True)) for row in table.typed_rows()]
    return json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def csv_to_sqlite(content: bytes) -> bytes:
    """A SQLite database with one ``entries`` table: the CSV's columns and rows,
    unit columns as INTEGER (and indexed), text columns as TEXT."""
    table = _Table.from_csv(content)
    integers = table.integer_columns()
    columns = ", ".join(
        f"{_quote(name)} {'INTEGER' if is_int else 'TEXT'}" for name, is_int in zip(table.header, integers, strict=True)
    )
    unit_columns = [_quote(name) for name, is_int in zip(table.header, integers, strict=True) if is_int]
    fd, path = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    try:
        connection = sqlite3.connect(path)
        try:
            connection.execute("PRAGMA journal_mode=OFF")
            connection.execute(f"CREATE TABLE {SQLITE_TABLE} ({columns})")
            # Only "?" placeholders are formatted in; the values are bound parameters.
            placeholders = ", ".join("?" for _name in table.header)
            insert = f"INSERT INTO {SQLITE_TABLE} VALUES ({placeholders})"  # nosec B608
            connection.executemany(insert, table.typed_rows())
            if unit_columns:
                connection.execute(f"CREATE INDEX {SQLITE_TABLE}_unit ON {SQLITE_TABLE} ({', '.join(unit_columns)})")
            connection.commit()
        finally:
            connection.close()
        with open(path, "rb") as handle:
            return handle.read()
    finally:
        os.unlink(path)


CONVERTERS: dict[str, Callable[[bytes], bytes]] = {
    PackageFormat.JSON: csv_to_json,
    PackageFormat.SQLITE: csv_to_sqlite,
}


# -- Service -------------------------------------------------------------------


class PackageFormatService:
    def __init__(self, repo: PackageExportRepository | None = None) -> None:
        self.repo = repo or PackageExportRepository()

    def stored_exports(self, wanted: Iterable[tuple[AssetVersion, str]]) -> dict[tuple[int, str], PackageExport]:
        """Exports already built for ``(version, format)`` pairs, in one query."""
        pairs = {(version.pk, fmt) for version, fmt in wanted if needs_export(version, fmt)}
        if not pairs:
            return {}
        return self.repo.for_versions(pairs)

    def ensure_export(self, version: AssetVersion, fmt: str) -> PackageExport:
        """``version`` in ``fmt``, converting it on the first request."""
        export = self.repo.get_or_build(version, fmt, filename=download_filename(version, fmt), build=self._build(fmt))
        if export is None:
            raise ItqanError(
                error_name="package_content_unavailable",
                message=_("This package version has no downloadable content."),
                status_code=404,
            )
        return export

    @staticmethod
    def _build(fmt: str) -> Callable[[AssetVersion], bytes | None]:
        def build(version: AssetVersion) -> bytes | None:
            source = _source_csv(version)
            if source is None:
                return None
            if fmt == PackageFormat.CSV:
                return source
            return CONVERTERS[fmt](source)

        return build


def _source_csv(version: AssetVersion) -> bytes | None:
    """The CSV consumers download for ``version``: its stored file when that is
    a CSV, otherwise rebuilt from the version's content (a superseded version
    whose file was pruned, or a legacy upload in another format)."""
    if version.file_url and version.file_url.name.lower().endswith(".csv"):
        with version.file_url.open("rb") as handle:
            return handle.read()
    content_repo = AssetContentRepository()
    snapshot = content_repo.reconstruct_entries_or_file(version)
    if not any(snapshot.values()):
        return None
    return content_repo.snapshot_to_csv_bytes(
        snapshot, unit_spec_for(version.asset), asset=version.asset, column_keys=version.resolved_column_keys
    )
