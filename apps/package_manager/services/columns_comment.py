"""The ``# quran-pm:columns`` comment block above a manifest entry.

The quran-pm CLI writes it when adding a multi-column translation / tafsir, and
Dependabot refreshes it when a bump changes the columns. Both must render it
byte for byte the same; the format is specified in docs/ASSET_MANIFEST.md
("Column comment block").

Manifests written before the CLI rename carry ``# itqan:columns``. Both markers
are recognised; a block is written with ``# itqan:columns`` in a file named
``itqan-assets.yaml`` (so older CLIs still read it) and ``# quran-pm:columns``
everywhere else.
"""

from __future__ import annotations

from apps.content.services.asset_columns import VersionStructure

MARKER = "# quran-pm:columns"
LEGACY_MARKER = "# itqan:columns"
MARKERS = (MARKER, LEGACY_MARKER)
LEGACY_MANIFEST_NAME = "itqan-assets.yaml"


def marker_for(manifest_path: str) -> str:
    """The marker to write in ``manifest_path``: the old one only in an ``itqan-assets.yaml``."""
    return LEGACY_MARKER if manifest_path.rsplit("/", 1)[-1] == LEGACY_MANIFEST_NAME else MARKER


def _one_line(value: str) -> str:
    """``value`` with every run of whitespace (newlines included) as one space: a
    publisher-typed label must never become a line of YAML of its own."""
    return " ".join(value.split())


def render_columns_comment(structure: VersionStructure, indent: str, marker: str = MARKER) -> list[str]:
    """The block's lines (no trailing newlines) at ``indent`` with ``marker``; none for a single column."""
    if len(structure.columns) <= 1:
        return []
    header = ", ".join(_one_line(name) for name in structure.header)
    lines = [f"{indent}{marker} CSV, one row per {_one_line(structure.template)}: {header}"]
    for column in structure.columns:
        labels = " / ".join(_one_line(label) for label in (column.label_en, column.label_ar) if _one_line(label))
        if labels:
            lines.append(f"{indent}{marker}   {_one_line(column.key)}: {labels}")
    return lines
