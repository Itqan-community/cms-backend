"""Dependabot with shelves: community entries keep their shelf, and a new version only
bumps the entry that installs the package from the same place (shelf or official)."""

from __future__ import annotations

from unittest.mock import MagicMock

from apps.dependabot.services.manifest_parse import parse_lockfile_document, parse_manifest_document
from apps.dependabot.services.manifest_update import serialize_updated_lockfile
from apps.dependabot.services.pr_updater import _find_entry_name
from apps.dependabot.tests.test_pr_updater import _make_asset_and_version

MANIFEST = b"""schema_version: 1
shelves:
  - "community/tafsirs"

assets:
  tafsir:
    version: "^1.0.0"
    shelf: "community/tafsirs"
"""

LOCKFILE = b"""lockfile_version: 1
manifest_schema_version: 1

assets:
  "tafsir":
    shelf: "community/tafsirs"
    constraint: "^1.0.0"
    version: "1.0.0"
"""


def test_serialize_updated_lockfile_where_entry_has_shelf_should_keep_it():
    # Arrange
    lockfile = parse_lockfile_document(LOCKFILE)

    # Act
    updated = serialize_updated_lockfile(lockfile, slug="tafsir", new_constraint="^1.0.0", new_version="1.1.0")

    # Assert
    assert updated == LOCKFILE.replace(b'version: "1.0.0"', b'version: "1.1.0"')


def test_find_entry_name_where_official_asset_and_entry_on_shelf_should_not_match():
    # Arrange
    manifest = parse_manifest_document(MANIFEST)
    version = _make_asset_and_version(slug="tafsir", name="1.1.0")

    # Act
    name = _find_entry_name(manifest, "tafsir", version)

    # Assert
    assert name is None


def test_find_entry_name_where_asset_on_entry_shelf_should_match():
    # Arrange
    manifest = parse_manifest_document(MANIFEST)
    version = _make_asset_and_version(slug="tafsir", name="1.1.0")
    version.asset.shelf_id = 1
    version.asset.shelf = MagicMock(address="community/tafsirs")

    # Act
    name = _find_entry_name(manifest, "tafsir", version)

    # Assert
    assert name == "tafsir"
