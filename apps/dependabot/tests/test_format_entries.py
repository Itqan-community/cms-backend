"""Dependabot with formats: entries that pick a file format (`quran-pm add --format json`)
parse, keep their `format` (and `shelf`) through a bump, and a format the asset isn't served
in is reported as the registry reports it."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx

from apps.content.models import CategoryChoice
from apps.content.services.asset_columns import version_structure
from apps.dependabot.services import pr_updater as pr_updater_module
from apps.dependabot.services.github_client import LOCKFILE_PATH, MANIFEST_PATH, GitHubContentsClient
from apps.dependabot.services.manifest_parse import (
    STALE,
    classify_discovery,
    parse_lockfile_document,
    parse_manifest_document,
)
from apps.dependabot.services.manifest_update import serialize_updated_lockfile
from apps.dependabot.tests.test_manifest_parse import _present
from apps.dependabot.tests.test_pr_updater import (  # noqa: F401 - autouse: turns Dependabot on for these tests too
    SLUG,
    StubTokenService,
    _columns_handler,
    _make_asset_and_version,
    _make_updater,
    _make_watched_repo,
    enable_dependabot,
)

MANIFEST = f"""schema_version: 1
shelves:
  - "community/tafsirs"

assets:
  {SLUG}:
    language: "en"
    shelf: "community/tafsirs"
    format: "json"
    version: "~1.2.0"
"""

LOCKFILE = f"""lockfile_version: 1
manifest_schema_version: 1

assets:
  "{SLUG}":
    language: "en"
    shelf: "community/tafsirs"
    format: "json"
    constraint: "~1.2.0"
    version: "1.2.3"
"""


def _bump(manifest: str, lockfile: str, *, category: str = CategoryChoice.TEXT):
    """Run a 1.3.0 bump of the English rendition on the community/tafsirs shelf;
    returns the result and the committed files (path -> content)."""
    committed: dict = {}
    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(_columns_handler(manifest, lockfile, committed))),
        token_service=StubTokenService(),
    )
    version = _make_asset_and_version(name="1.3.0", language="en", is_source=False)
    version.asset.category = category
    version.asset.shelf_id = 1
    version.asset.shelf = MagicMock(address="community/tafsirs")
    with patch.object(pr_updater_module, version_structure.__name__, return_value=None):
        result = _make_updater(client).process_repository(_make_watched_repo(), version)
    files = {item["path"]: item["content"] for item in json.loads(committed["body"])["tree"]} if committed else {}
    return result, files


def test_parse_manifest_document_where_entry_has_format_should_keep_it():
    # Arrange
    raw = f'schema_version: 1\n\nassets:\n  {SLUG}:\n    format: json\n    version: "^1.0.0"\n'.encode()

    # Act
    manifest = parse_manifest_document(raw)

    # Assert
    assert manifest.assets[SLUG].format == "json"


def test_parse_lockfile_document_where_entry_has_format_should_keep_it():
    # Arrange
    raw = (
        f'lockfile_version: 1\nmanifest_schema_version: 1\n\nassets:\n  "{SLUG}":\n'
        f'    format: "sqlite"\n    constraint: "^1.0.0"\n    version: "1.0.0"\n'
    ).encode()

    # Act
    lockfile = parse_lockfile_document(raw)

    # Assert
    assert lockfile.assets[SLUG].format == "sqlite"


def test_classify_discovery_where_lockfile_format_differs_should_be_stale():
    # Arrange
    lockfile = LOCKFILE.replace('format: "json"', 'format: "sqlite"')

    # Act
    result = classify_discovery(
        manifest=_present(MANIFEST_PATH, "a" * 40, MANIFEST), lockfile=_present(LOCKFILE_PATH, "b" * 40, lockfile)
    )

    # Assert
    assert result.state == STALE


def test_serialize_updated_lockfile_where_entry_has_shelf_and_format_should_keep_them_in_cli_order():
    # Arrange
    lockfile = parse_lockfile_document(LOCKFILE.encode())

    # Act
    updated = serialize_updated_lockfile(lockfile, slug=SLUG, new_constraint="~1.2.0", new_version="1.2.4")

    # Assert
    assert updated == LOCKFILE.replace('version: "1.2.3"', 'version: "1.2.4"').encode()


def test_process_repository_where_out_of_range_entry_has_format_should_keep_format_and_shelf():
    # Arrange
    expected_manifest = MANIFEST.replace('version: "~1.2.0"', 'version: "~1.3.0"')
    expected_lockfile = LOCKFILE.replace('"~1.2.0"', '"~1.3.0"').replace('"1.2.3"', '"1.3.0"')

    # Act
    result, files = _bump(MANIFEST, LOCKFILE)

    # Assert
    assert result.action == "created"
    assert files == {MANIFEST_PATH: expected_manifest, LOCKFILE_PATH: expected_lockfile}


def test_process_repository_where_entry_format_not_served_should_skip_with_format_not_available():
    # Arrange
    manifest = MANIFEST.replace('format: "json"', 'format: "xml"')
    lockfile = LOCKFILE.replace('format: "json"', 'format: "xml"')

    # Act
    result, files = _bump(manifest, lockfile)

    # Assert
    assert result.action == "skipped"
    assert result.reason == "format_not_available"
    assert files == {}


def test_process_repository_where_format_set_on_uploaded_only_category_should_skip_with_format_not_available():
    # Arrange: a mushaf is served only as uploaded, so any `format` is refused by the registry

    # Act
    result, files = _bump(MANIFEST, LOCKFILE, category=CategoryChoice.MUSHAF)

    # Assert
    assert result.action == "skipped"
    assert result.reason == "format_not_available"
    assert files == {}
