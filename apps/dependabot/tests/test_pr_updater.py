"""Tests for PrUpdaterService (ITQ-28 / #427).

Covers:
- In-Range bump (lockfile updated, manifest untouched, PR opened).
- Out-of-Range bump (manifest updated, lockfile updated, PR opened).
- Supersede/refresh (existing open PR updated, duplicate PR avoided).
- Edge cases: not opted in, feature flag disabled, asset not pinned, already up to date, prereleases ignored.
"""

from __future__ import annotations

import base64
from unittest.mock import MagicMock

import httpx
import pytest

from apps.content.models import Asset, AssetLanguage, AssetVersion, CategoryChoice, VersionStateChoice
from apps.dependabot.models import WatchedRepository
from apps.dependabot.services.github_client import (
    LEGACY_LOCKFILE_PATH,
    LEGACY_MANIFEST_PATH,
    LOCKFILE_PATH,
    MANIFEST_PATH,
    GitHubContentsClient,
)
from apps.dependabot.services.github_token import GitHubInstallationTokenService
from apps.dependabot.services.manifest_discovery import ManifestDiscoveryService
from apps.dependabot.services.pr_updater import ChangelogProvider, PrUpdaterService


def _make_updater(
    client: GitHubContentsClient | None = None,
    changelog_provider: ChangelogProvider | None = None,
) -> PrUpdaterService:
    c = client or MagicMock()
    watched_service = MagicMock()
    discovery_service = ManifestDiscoveryService(contents_client=c, watched_service=watched_service)
    return PrUpdaterService(
        github_client=c,
        discovery_service=discovery_service,
        changelog_provider=changelog_provider or (lambda version, old, new: []),
    )


OWNER = "itqan-community"
REPO = "sample-app"
INSTALLATION_ID = 12345
SLUG = "quran-uthmani-hafs"

SAMPLE_MANIFEST = f"""schema_version: 1

assets:
  {SLUG}:
    version: "^1.2.0"
"""

SAMPLE_LOCKFILE = f"""lockfile_version: 1
manifest_schema_version: 1

assets:
  "{SLUG}":
    constraint: "^1.2.0"
    version: "1.2.3"
"""


class StubTokenService(GitHubInstallationTokenService):
    def get_installation_token(self, installation_id: int) -> str:
        return "ghs_test_token"


def _make_asset_and_version(
    *,
    slug: str = SLUG,
    name: str = "1.3.0",
    summary: str = "Fixed verse 5 text",
    state: str = VersionStateChoice.PUBLISHED,
    language: str = "ar",
    is_source: bool = True,
) -> AssetVersion:
    asset = MagicMock(spec=Asset)
    asset.slug = slug
    asset.name = "Quran Uthmani Hafs"
    asset.category = CategoryChoice.MUSHAF
    asset.shelf_id = None  # an official package
    asset.shelf = None

    asset_language = MagicMock(spec=AssetLanguage)
    asset_language.language = language
    asset_language.is_source = is_source

    version = MagicMock(spec=AssetVersion)
    version.asset = asset
    version.asset_language = asset_language
    version.pk = 99
    version.name = name
    version.summary = summary
    version.summary_en = summary
    version.summary_ar = ""
    version.state = state
    return version


def _make_watched_repo(*, status: str = WatchedRepository.StatusChoice.OPTED_IN) -> WatchedRepository:
    repo = MagicMock(spec=WatchedRepository)
    repo.host = "github"
    repo.owner = OWNER
    repo.repository_name = REPO
    repo.installation_id = INSTALLATION_ID
    repo.status = status
    repo.is_opted_in = status == WatchedRepository.StatusChoice.OPTED_IN
    return repo


@pytest.fixture(autouse=True)
def enable_dependabot(settings):
    settings.ENABLE_FANAR_DEPENDABOT = True
    settings.GITHUB_APP_ID = 1
    settings.GITHUB_APP_PRIVATE_KEY = "fake-pem"
    settings.GITHUB_API_BASE_URL = "https://api.github.com"
    settings.GITHUB_HTTP_TIMEOUT_SECONDS = 5.0
    settings.GITHUB_TOKEN_CACHE_SKEW_SECONDS = 60
    settings.GITHUB_WEBHOOK_SECRET = "secret"


def test_in_range_bump_updates_lockfile_only_and_opens_pr():
    created_pr = {}
    committed_files = {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        # 1. Metadata
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        # 2. Get manifest
        if f"/contents/{MANIFEST_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_MANIFEST.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": MANIFEST_PATH,
                    "sha": "a" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_MANIFEST),
                    "encoding": "base64",
                },
            )
        # 3. Get lockfile
        if f"/contents/{LOCKFILE_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_LOCKFILE.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": LOCKFILE_PATH,
                    "sha": "b" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_LOCKFILE),
                    "encoding": "base64",
                },
            )
        # 4. Git ref for main
        if url.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "base_commit_1"}})
        # 5. Git commit base_commit_1
        if url.endswith("/git/commits/base_commit_1"):
            return httpx.Response(200, json={"sha": "base_commit_1", "tree": {"sha": "base_tree_1"}})
        # 6. Create tree
        if url.endswith("/git/trees"):
            body = request.read().decode("utf-8")
            committed_files["body"] = body
            return httpx.Response(201, json={"sha": "new_tree_sha"})
        # 7. Create commit
        if url.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": "new_commit_sha"})
        # 8. Create or update ref
        if url.endswith("/git/refs"):
            return httpx.Response(201, json={"ref": "refs/heads/fanar-dependabot/assets/quran-uthmani-hafs"})
        # 9. List open PRs
        if "/pulls" in url and request.method == "GET":
            return httpx.Response(200, json=[])
        # 10. Create PR
        if "/pulls" in url and request.method == "POST":
            import json

            payload = json.loads(request.read())
            created_pr.update(payload)
            return httpx.Response(
                201,
                json={
                    "number": 101,
                    "title": payload["title"],
                    "body": payload["body"],
                    "head": {"ref": payload["head"]},
                    "base": {"ref": payload["base"]},
                    "state": "open",
                    "html_url": "https://github.com/itqan-community/sample-app/pull/101",
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {url}"})

    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        token_service=StubTokenService(),
    )
    updater = _make_updater(client)
    watched = _make_watched_repo()
    version = _make_asset_and_version(name="1.3.0")

    result = updater.process_repository(watched, version)

    assert result.action == "created"
    assert result.is_in_range is True
    assert result.old_version == "1.2.3"
    assert result.new_version == "1.3.0"
    assert result.pr is not None
    assert result.pr.number == 101
    assert "update quran-uthmani-hafs to 1.3.0" in result.pr.title
    # No open PR on either prefix: the new PR uses the current one.
    assert created_pr["head"] == "fanar-dependabot/assets/quran-uthmani-hafs"
    assert "Automatically generated by [Fanar Dependabot]" in created_pr["body"]

    # Lockfile only was updated in git tree
    assert "quran-assets.lock" in committed_files["body"]
    assert "quran-assets.yaml" not in committed_files["body"]


def test_out_of_range_bump_updates_both_and_opens_pr():
    out_of_range_manifest = f"""schema_version: 1

assets:
  {SLUG}:
    version: "~1.2.0"
"""
    out_of_range_lockfile = f"""lockfile_version: 1
manifest_schema_version: 1

assets:
  "{SLUG}":
    constraint: "~1.2.0"
    version: "1.2.5"
"""
    created_pr = {}
    committed_files = {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        if f"/contents/{MANIFEST_PATH}" in url:
            encoded = base64.b64encode(out_of_range_manifest.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": MANIFEST_PATH,
                    "sha": "a" * 40,
                    "content": encoded,
                    "size": len(out_of_range_manifest),
                    "encoding": "base64",
                },
            )
        if f"/contents/{LOCKFILE_PATH}" in url:
            encoded = base64.b64encode(out_of_range_lockfile.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": LOCKFILE_PATH,
                    "sha": "b" * 40,
                    "content": encoded,
                    "size": len(out_of_range_lockfile),
                    "encoding": "base64",
                },
            )
        if url.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "base_commit_1"}})
        if url.endswith("/git/commits/base_commit_1"):
            return httpx.Response(200, json={"sha": "base_commit_1", "tree": {"sha": "base_tree_1"}})
        if url.endswith("/git/trees"):
            body = request.read().decode("utf-8")
            committed_files["body"] = body
            return httpx.Response(201, json={"sha": "new_tree_sha"})
        if url.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": "new_commit_sha"})
        if url.endswith("/git/refs"):
            return httpx.Response(201, json={"ref": "refs/heads/fanar-dependabot/assets/quran-uthmani-hafs"})
        if "/pulls" in url and request.method == "GET":
            return httpx.Response(200, json=[])
        if "/pulls" in url and request.method == "POST":
            import json

            payload = json.loads(request.read())
            created_pr.update(payload)
            return httpx.Response(
                201,
                json={
                    "number": 102,
                    "title": payload["title"],
                    "body": payload["body"],
                    "head": {"ref": payload["head"]},
                    "base": {"ref": payload["base"]},
                    "state": "open",
                    "html_url": "https://github.com/itqan-community/sample-app/pull/102",
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {url}"})

    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        token_service=StubTokenService(),
    )
    updater = _make_updater(client)
    watched = _make_watched_repo()
    version = _make_asset_and_version(name="1.3.0")

    result = updater.process_repository(watched, version)

    assert result.action == "created"
    assert result.is_in_range is False
    assert result.old_version == "1.2.5"
    assert result.new_version == "1.3.0"
    assert result.pr is not None
    assert result.pr.number == 102
    assert "bump quran-uthmani-hafs from 1.2.5 to 1.3.0" in result.pr.title

    # Both manifest and lockfile were updated
    assert "quran-assets.lock" in committed_files["body"]
    assert "quran-assets.yaml" in committed_files["body"]


@pytest.mark.parametrize(
    "open_branch",
    ["fanar-dependabot/assets/quran-uthmani-hafs", "itqan-dependabot/assets/quran-uthmani-hafs"],
    ids=["current-prefix", "pre-rename-prefix"],
)
def test_supersedes_existing_pr_instead_of_stacking_duplicates(open_branch):
    # A PR opened before the Fanar rename (old branch prefix) is updated in place, never duplicated.
    updated_pr = {}
    patched_refs = []
    pr_queries = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        if f"/contents/{MANIFEST_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_MANIFEST.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": MANIFEST_PATH,
                    "sha": "a" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_MANIFEST),
                    "encoding": "base64",
                },
            )
        if f"/contents/{LOCKFILE_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_LOCKFILE.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": LOCKFILE_PATH,
                    "sha": "b" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_LOCKFILE),
                    "encoding": "base64",
                },
            )
        if url.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "base_commit_1"}})
        if url.endswith("/git/commits/base_commit_1"):
            return httpx.Response(200, json={"sha": "base_commit_1", "tree": {"sha": "base_tree_1"}})
        if url.endswith("/git/trees"):
            return httpx.Response(201, json={"sha": "new_tree_sha"})
        if url.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": "new_commit_sha"})
        if url.endswith("/git/refs"):
            # Ref already exists, returns 422
            return httpx.Response(422, json={"message": "Reference already exists"})
        if "/git/refs/heads/" in url and request.method == "PATCH":
            patched_refs.append(url.split("/git/refs/heads/", 1)[1])
            return httpx.Response(200, json={"ref": f"refs/heads/{patched_refs[-1]}"})
        # List open PRs: GitHub filters by head, and only `open_branch` has PR #88.
        if "/pulls" in url and request.method == "GET":
            pr_queries.append(request.url.params["head"])
            if request.url.params["head"] != f"{OWNER}:{open_branch}":
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 88,
                        "title": "chore: old pr",
                        "body": "old body",
                        "head": {"ref": open_branch},
                        "base": {"ref": "main"},
                        "state": "open",
                        "html_url": "https://github.com/itqan-community/sample-app/pull/88",
                    }
                ],
            )
        # Update PR #88
        if url.endswith("/pulls/88") and request.method == "PATCH":
            import json

            payload = json.loads(request.read())
            updated_pr.update(payload)
            return httpx.Response(
                200,
                json={
                    "number": 88,
                    "title": payload["title"],
                    "body": payload["body"],
                    "head": {"ref": open_branch},
                    "base": {"ref": "main"},
                    "state": "open",
                    "html_url": "https://github.com/itqan-community/sample-app/pull/88",
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {url}"})

    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        token_service=StubTokenService(),
    )
    updater = _make_updater(client)
    watched = _make_watched_repo()
    version = _make_asset_and_version(name="1.3.0")

    result = updater.process_repository(watched, version)

    assert result.action == "superseded"
    assert result.pr is not None
    assert result.pr.number == 88
    assert "update quran-uthmani-hafs to 1.3.0" in updated_pr["title"]
    assert "Bumps `quran-uthmani-hafs` from `1.2.3` to `1.3.0`" in updated_pr["body"]
    assert patched_refs == [open_branch]
    # The old prefix is only asked about when the current one has no open PR.
    expected_queries = [f"{OWNER}:fanar-dependabot/assets/quran-uthmani-hafs"]
    if open_branch.startswith("itqan-"):
        expected_queries.append(f"{OWNER}:{open_branch}")
    assert pr_queries == expected_queries


def test_skips_when_repository_not_opted_in():
    updater = _make_updater()
    watched = _make_watched_repo(status=WatchedRepository.StatusChoice.OPTED_OUT)
    version = _make_asset_and_version(name="1.3.0")

    result = updater.process_repository(watched, version)
    assert result.action == "skipped"
    assert result.reason == "not_opted_in"


def test_skips_when_dependabot_disabled(settings):
    settings.ENABLE_FANAR_DEPENDABOT = False
    updater = _make_updater()
    watched = _make_watched_repo()
    version = _make_asset_and_version(name="1.3.0")

    result = updater.process_repository(watched, version)
    assert result.action == "skipped"
    assert result.reason == "dependabot_disabled"


def test_skips_when_asset_not_pinned():
    manifest_without_asset = """schema_version: 1

assets:
  other-asset:
    version: "^1.0.0"
"""
    lockfile_without_asset = """lockfile_version: 1
manifest_schema_version: 1

assets:
  "other-asset":
    constraint: "^1.0.0"
    version: "1.0.0"
"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        if f"/contents/{MANIFEST_PATH}" in url:
            encoded = base64.b64encode(manifest_without_asset.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": MANIFEST_PATH,
                    "sha": "a" * 40,
                    "content": encoded,
                    "size": len(manifest_without_asset),
                    "encoding": "base64",
                },
            )
        if f"/contents/{LOCKFILE_PATH}" in url:
            encoded = base64.b64encode(lockfile_without_asset.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": LOCKFILE_PATH,
                    "sha": "b" * 40,
                    "content": encoded,
                    "size": len(lockfile_without_asset),
                    "encoding": "base64",
                },
            )
        return httpx.Response(404)

    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        token_service=StubTokenService(),
    )
    updater = _make_updater(client)
    watched = _make_watched_repo()
    version = _make_asset_and_version(slug="quran-uthmani-hafs", name="1.3.0")

    result = updater.process_repository(watched, version)
    assert result.action == "skipped"
    assert result.reason == "asset_not_pinned"


def test_skips_when_already_up_to_date():
    lockfile_up_to_date = f"""lockfile_version: 1
manifest_schema_version: 1

assets:
  "{SLUG}":
    constraint: "^1.2.0"
    version: "1.3.0"
"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        if f"/contents/{MANIFEST_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_MANIFEST.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": MANIFEST_PATH,
                    "sha": "a" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_MANIFEST),
                    "encoding": "base64",
                },
            )
        if f"/contents/{LOCKFILE_PATH}" in url:
            encoded = base64.b64encode(lockfile_up_to_date.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": LOCKFILE_PATH,
                    "sha": "b" * 40,
                    "content": encoded,
                    "size": len(lockfile_up_to_date),
                    "encoding": "base64",
                },
            )
        return httpx.Response(404)

    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        token_service=StubTokenService(),
    )
    updater = _make_updater(client)
    watched = _make_watched_repo()
    version = _make_asset_and_version(name="1.3.0")

    result = updater.process_repository(watched, version)
    assert result.action == "skipped"
    assert result.reason == "already_up_to_date"


def test_skips_prerelease_on_ranged_constraint():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        if f"/contents/{MANIFEST_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_MANIFEST.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": MANIFEST_PATH,
                    "sha": "a" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_MANIFEST),
                    "encoding": "base64",
                },
            )
        if f"/contents/{LOCKFILE_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_LOCKFILE.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": LOCKFILE_PATH,
                    "sha": "b" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_LOCKFILE),
                    "encoding": "base64",
                },
            )
        return httpx.Response(404)

    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        token_service=StubTokenService(),
    )
    updater = _make_updater(client)
    watched = _make_watched_repo()
    # New version is a prerelease: 1.4.0-alpha.1, while constraint is ^1.2.0
    version = _make_asset_and_version(name="1.4.0-alpha.1")

    result = updater.process_repository(watched, version)
    assert result.action == "skipped"
    assert result.reason == "prerelease_ignored_by_range"


def test_process_repository_skips_when_newer_pr_already_open():
    commit_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/git/commits" in url:
            commit_calls.append(request)
        if url.endswith(f"/repos/{OWNER}/{REPO}"):
            return httpx.Response(200, json={"default_branch": "main"})
        if f"/contents/{MANIFEST_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_MANIFEST.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": MANIFEST_PATH,
                    "sha": "a" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_MANIFEST),
                    "encoding": "base64",
                },
            )
        if f"/contents/{LOCKFILE_PATH}" in url:
            encoded = base64.b64encode(SAMPLE_LOCKFILE.encode("utf-8")).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": LOCKFILE_PATH,
                    "sha": "b" * 40,
                    "content": encoded,
                    "size": len(SAMPLE_LOCKFILE),
                    "encoding": "base64",
                },
            )
        if "/pulls" in url and request.method == "GET":
            # Existing open PR already bumped to 1.4.0
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 99,
                        "title": "chore(deps): bump quran-uthmani-hafs to 1.4.0",
                        "body": "Existing PR",
                        "head": {"ref": "fanar-dependabot/assets/quran-uthmani-hafs"},
                        "base": {"ref": "main"},
                        "state": "open",
                        "html_url": "https://github.com/itqan-community/sample-app/pull/99",
                    }
                ],
            )
        return httpx.Response(404)

    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        token_service=StubTokenService(),
    )
    updater = _make_updater(client)
    watched = _make_watched_repo()
    # Attempting to process older version 1.3.0
    version = _make_asset_and_version(name="1.3.0")

    result = updater.process_repository(watched, version)
    assert result.action == "skipped"
    assert result.reason == "older_or_equal_to_open_pr"
    assert result.pr.number == 99
    # Ensure commit_files was NOT called
    assert len(commit_calls) == 0


def _columns_handler(manifest: str, lockfile: str, committed_files: dict, files: dict[str, str] | None = None):
    """A GitHub stub serving ``manifest`` / ``lockfile`` (or ``files``, path -> content; any
    other path is absent) and recording the committed tree."""
    files = files if files is not None else {MANIFEST_PATH: manifest, LOCKFILE_PATH: lockfile}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        for path, content in files.items():
            sha = ("b" if path.endswith(".lock") else "a") * 40
            if url.split("?")[0].endswith(f"/contents/{path}"):
                encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
                return httpx.Response(
                    200,
                    json={
                        "type": "file",
                        "path": path,
                        "sha": sha,
                        "content": encoded,
                        "size": len(content),
                        "encoding": "base64",
                    },
                )
        if url.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "base_commit_1"}})
        if url.endswith("/git/commits/base_commit_1"):
            return httpx.Response(200, json={"sha": "base_commit_1", "tree": {"sha": "base_tree_1"}})
        if url.endswith("/git/trees"):
            committed_files["body"] = request.read().decode("utf-8")
            return httpx.Response(201, json={"sha": "new_tree_sha"})
        if url.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": "new_commit_sha"})
        if url.endswith("/git/refs"):
            return httpx.Response(201, json={"ref": f"refs/heads/fanar-dependabot/assets/{SLUG}"})
        if "/pulls" in url and request.method == "GET":
            return httpx.Response(200, json=[])
        if "/pulls" in url and request.method == "POST":
            import json

            payload = json.loads(request.read())
            return httpx.Response(
                201,
                json={
                    "number": 103,
                    "title": payload["title"],
                    "body": payload["body"],
                    "head": {"ref": payload["head"]},
                    "base": {"ref": payload["base"]},
                    "state": "open",
                    "html_url": "https://github.com/itqan-community/sample-app/pull/103",
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {url}"})

    return handler


def _run_tafsir_bump(manifest: str, lockfile: str, structure, files: dict[str, str] | None = None) -> dict:
    from unittest.mock import patch

    from apps.content.services.asset_columns import version_structure
    from apps.dependabot.services import pr_updater as pr_updater_module

    committed_files: dict = {}
    client = GitHubContentsClient(
        http_client=httpx.Client(
            transport=httpx.MockTransport(_columns_handler(manifest, lockfile, committed_files, files))
        ),
        token_service=StubTokenService(),
    )
    version = _make_asset_and_version(name="1.3.0")
    version.asset.category = CategoryChoice.TEXT
    with patch.object(pr_updater_module, version_structure.__name__, return_value=structure):
        result = _make_updater(client).process_repository(_make_watched_repo(), version)
    assert result.action == "created"
    return committed_files


def _qa_structure(*keys: str):
    from apps.content.services.asset_columns import ColumnInfo, VersionStructure

    return VersionStructure(
        template="ayah", header=["surah", "ayah", *keys], columns=[ColumnInfo(key, "", "") for key in keys]
    )


def test_out_of_range_bump_where_tafsir_has_two_columns_should_write_columns_block():
    manifest = f'schema_version: 1\n\nassets:\n  {SLUG}:\n    version: "~1.2.0"\n'
    lockfile = (
        f'lockfile_version: 1\nmanifest_schema_version: 1\n\nassets:\n  "{SLUG}":\n'
        f'    constraint: "~1.2.0"\n    version: "1.2.5"\n'
    )

    committed = _run_tafsir_bump(manifest, lockfile, _qa_structure("question", "answer"))

    assert "quran-pm:columns CSV, one row per ayah: surah, ayah, question, answer" in committed["body"]


def test_in_range_bump_where_minor_added_a_column_should_also_commit_manifest_block():
    committed = _run_tafsir_bump(SAMPLE_MANIFEST, SAMPLE_LOCKFILE, _qa_structure("question", "answer"))

    assert "quran-assets.yaml" in committed["body"]
    assert "quran-pm:columns CSV, one row per ayah: surah, ayah, question, answer" in committed["body"]


def test_in_range_bump_where_columns_unchanged_should_stay_lockfile_only():
    committed = _run_tafsir_bump(SAMPLE_MANIFEST, SAMPLE_LOCKFILE, _qa_structure("text"))

    assert "quran-assets.lock" in committed["body"]
    assert "quran-assets.yaml" not in committed["body"]


def test_in_range_bump_where_tafsir_single_column_should_not_fetch_or_commit_manifest():
    unquoted = f"schema_version: 1\n\nassets:\n  {SLUG}:\n    version: ^1.2.0\n"

    committed = _run_tafsir_bump(unquoted, SAMPLE_LOCKFILE, _qa_structure("text"))

    assert "quran-assets.yaml" not in committed["body"]


def test_in_range_bump_where_version_unquoted_and_column_added_should_keep_version_line():
    import json

    unquoted = f"schema_version: 1\n\nassets:\n  {SLUG}:\n    version: ^1.2.0\n"

    committed = _run_tafsir_bump(unquoted, SAMPLE_LOCKFILE, _qa_structure("question", "answer"))

    tree = json.loads(committed["body"])["tree"]
    manifest = next(item["content"] for item in tree if item["path"] == "quran-assets.yaml")
    assert "    version: ^1.2.0\n" in manifest
    assert "quran-pm:columns CSV, one row per ayah" in manifest


def test_in_range_bump_where_manifest_invalid_should_fall_back_to_lockfile_only():
    from unittest.mock import patch

    from apps.dependabot.services import pr_updater as pr_updater_module
    from apps.dependabot.services.manifest_parse import ManifestDocumentError
    from apps.dependabot.services.manifest_update import refresh_columns_comment

    with patch.object(
        pr_updater_module, refresh_columns_comment.__name__, side_effect=ManifestDocumentError("invalid", "bad")
    ):
        committed = _run_tafsir_bump(SAMPLE_MANIFEST, SAMPLE_LOCKFILE, _qa_structure("question", "answer"))

    assert "quran-assets.lock" in committed["body"]
    assert "quran-assets.yaml" not in committed["body"]


def test_in_range_bump_where_manifest_read_fails_should_fall_back_to_lockfile_only():
    from unittest.mock import patch

    from apps.core.ninja_utils.errors import ItqanError

    get_file = GitHubContentsClient.get_file
    manifest_reads: list[str] = []

    def flaky_manifest_read(self, **kwargs):
        # Discovery's read succeeds; the in-range column-notes read times out.
        if kwargs["path"] == MANIFEST_PATH:
            manifest_reads.append(kwargs["path"])
            if len(manifest_reads) > 1:
                raise ItqanError(error_name="github_request_failed", message="timeout", status_code=502)
        return get_file(self, **kwargs)

    with patch.object(GitHubContentsClient, "get_file", autospec=True, side_effect=flaky_manifest_read):
        committed = _run_tafsir_bump(SAMPLE_MANIFEST, SAMPLE_LOCKFILE, _qa_structure("question", "answer"))

    assert len(manifest_reads) == 2
    assert "quran-assets.lock" in committed["body"]
    assert "quran-assets.yaml" not in committed["body"]


# --- Manifest file names: quran-assets.* (quran-pm) and the pre-rename itqan-assets.* ---


def _committed_paths(committed: dict) -> list[str]:
    import json

    return sorted(item["path"] for item in json.loads(committed["body"])["tree"])


def _committed_content(committed: dict, path: str) -> str:
    import json

    return next(item["content"] for item in json.loads(committed["body"])["tree"] if item["path"] == path)


TWO_COLUMN_MANIFEST = f'schema_version: 1\n\nassets:\n  {SLUG}:\n    version: "~1.2.0"\n'
TWO_COLUMN_LOCKFILE = (
    f'lockfile_version: 1\nmanifest_schema_version: 1\n\nassets:\n  "{SLUG}":\n'
    f'    constraint: "~1.2.0"\n    version: "1.2.5"\n'
)


def test_in_range_bump_where_repo_uses_itqan_assets_should_update_the_old_lockfile_only():
    # Arrange
    files = {LEGACY_MANIFEST_PATH: SAMPLE_MANIFEST, LEGACY_LOCKFILE_PATH: SAMPLE_LOCKFILE}

    # Act
    committed = _run_tafsir_bump(SAMPLE_MANIFEST, SAMPLE_LOCKFILE, _qa_structure("text"), files=files)

    # Assert
    assert _committed_paths(committed) == [LEGACY_LOCKFILE_PATH]


def test_out_of_range_bump_where_repo_uses_itqan_assets_should_keep_old_names_and_marker():
    # Arrange
    files = {LEGACY_MANIFEST_PATH: TWO_COLUMN_MANIFEST, LEGACY_LOCKFILE_PATH: TWO_COLUMN_LOCKFILE}

    # Act
    committed = _run_tafsir_bump("", "", _qa_structure("question", "answer"), files=files)

    # Assert
    assert _committed_paths(committed) == [LEGACY_LOCKFILE_PATH, LEGACY_MANIFEST_PATH]
    manifest = _committed_content(committed, LEGACY_MANIFEST_PATH)
    assert "  # itqan:columns CSV, one row per ayah: surah, ayah, question, answer\n" in manifest
    assert "quran-pm:columns" not in manifest


def test_out_of_range_bump_where_repo_has_both_pairs_should_update_quran_assets():
    # Arrange
    files = {
        MANIFEST_PATH: TWO_COLUMN_MANIFEST,
        LOCKFILE_PATH: TWO_COLUMN_LOCKFILE,
        LEGACY_MANIFEST_PATH: TWO_COLUMN_MANIFEST,
        LEGACY_LOCKFILE_PATH: TWO_COLUMN_LOCKFILE,
    }

    # Act
    committed = _run_tafsir_bump("", "", _qa_structure("question", "answer"), files=files)

    # Assert
    assert _committed_paths(committed) == [LOCKFILE_PATH, MANIFEST_PATH]
    assert "  # quran-pm:columns CSV, one row per ayah" in _committed_content(committed, MANIFEST_PATH)


def test_in_range_bump_where_quran_assets_has_old_marker_block_should_rewrite_it_with_new_marker():
    # Arrange
    manifest = (
        f"schema_version: 1\n\nassets:\n"
        f"  # itqan:columns CSV, one row per ayah: surah, ayah, question\n"
        f'  {SLUG}:\n    version: "^1.2.0"\n'
    )

    # Act
    committed = _run_tafsir_bump(manifest, SAMPLE_LOCKFILE, _qa_structure("question", "answer"))

    # Assert
    written = _committed_content(committed, MANIFEST_PATH)
    assert "  # quran-pm:columns CSV, one row per ayah: surah, ayah, question, answer\n" in written
    assert "itqan:columns" not in written


def test_discover_where_only_itqan_assets_exist_should_return_old_pair():
    # Arrange
    client = GitHubContentsClient(
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                _columns_handler(
                    "", "", {}, {LEGACY_MANIFEST_PATH: SAMPLE_MANIFEST, LEGACY_LOCKFILE_PATH: SAMPLE_LOCKFILE}
                )
            )
        ),
        token_service=StubTokenService(),
    )
    discovery = ManifestDiscoveryService(contents_client=client, watched_service=MagicMock())

    # Act
    result = discovery.discover_watched(_make_watched_repo())

    # Assert
    assert (result.state, result.manifest_path, result.lockfile_path) == (
        "FRESH",
        LEGACY_MANIFEST_PATH,
        LEGACY_LOCKFILE_PATH,
    )


def test_discover_where_no_manifest_files_should_report_new_pair_absent():
    # Arrange
    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(_columns_handler("", "", {}, {}))),
        token_service=StubTokenService(),
    )
    discovery = ManifestDiscoveryService(contents_client=client, watched_service=MagicMock())

    # Act
    result = discovery.discover_watched(_make_watched_repo())

    # Assert
    assert (result.manifest_path, result.lockfile_path, result.manifest_sha) == (MANIFEST_PATH, LOCKFILE_PATH, None)


def test_discover_where_only_quran_lockfile_exists_should_not_fall_back_to_old_pair():
    # Arrange
    files = {LOCKFILE_PATH: SAMPLE_LOCKFILE, LEGACY_MANIFEST_PATH: SAMPLE_MANIFEST}
    client = GitHubContentsClient(
        http_client=httpx.Client(transport=httpx.MockTransport(_columns_handler("", "", {}, files))),
        token_service=StubTokenService(),
    )
    discovery = ManifestDiscoveryService(contents_client=client, watched_service=MagicMock())

    # Act
    result = discovery.discover_watched(_make_watched_repo())

    # Assert
    assert (result.manifest_path, result.lockfile_path, result.manifest_sha) == (MANIFEST_PATH, LOCKFILE_PATH, None)
