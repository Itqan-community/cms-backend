"""Pull Request updater service for Fanar Dependabot (ITQ-28 / #427).

Automates opening and superseding version-bump PRs across opted-in repositories:
1. Gated by opt-in consent and feature flag.
2. Identifies affected assets in opted-in repositories.
3. Classifies In-Range vs Out-of-Range version updates.
4. Generates deterministic lockfile/manifest updates.
5. Supersedes / refreshes existing open PRs instead of stacking duplicates.
6. Lists the release notes of every version the bump brings in (as Dependabot does) in the PR body.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
import re

from django.db import DatabaseError

from apps.content.models import REVIEWED_CATEGORIES, AssetVersion
from apps.content.services.asset_columns import version_structure
from apps.core.ninja_utils.errors import ItqanError
from apps.dependabot.models import WatchedRepository
from apps.dependabot.services.github_client import GitHubContentsClient, PullRequestSummary
from apps.dependabot.services.github_token import load_github_app_config
from apps.dependabot.services.manifest_discovery import ManifestDiscoveryService
from apps.dependabot.services.manifest_parse import ManifestDocumentError, ParsedManifest
from apps.dependabot.services.manifest_update import (
    refresh_columns_comment,
    serialize_updated_lockfile,
    update_manifest_content,
)
from apps.dependabot.services.pr_body import BumpDetails, ReleaseNote, render_pr_body
from apps.package_manager.services.columns_comment import marker_for, render_columns_comment
from apps.package_manager.services.package_formats import check_format
from apps.package_manager.services.package_registry import (
    ChangelogVersion,
    PackageRegistryService,
    SemVer,
    _parse_candidate_version,
    constraint_satisfied,
)

logger = logging.getLogger(__name__)

# The versions a bump from the first SemVer (exclusive) to the second (inclusive) brings in, newest first.
ChangelogProvider = Callable[[AssetVersion, SemVer, SemVer], list[ChangelogVersion]]


def registry_changelog(asset_version: AssetVersion, old: SemVer, new: SemVer) -> list[ChangelogVersion]:
    """The versions the package registry serves between ``old`` and ``new``."""
    return PackageRegistryService().changelog_between(
        asset_version.asset, asset_version.asset_language, from_version=old, to_version=new
    )


# Each manifest entry's bump PR lives on `<prefix><entry name>`.
BRANCH_PREFIX = "fanar-dependabot/assets/"
# The prefix before the Fanar rename. Open PRs on it are still found and updated (on their own
# branch), so a repository never gets a second PR for the same entry because the prefix changed.
LEGACY_BRANCH_PREFIX = "itqan-dependabot/assets/"


@dataclass(frozen=True)
class UpdateResult:
    """The result of evaluating and applying dependabot updates to a repository."""

    action: str  # "created", "superseded", "skipped"
    reason: str | None
    pr: PullRequestSummary | None
    old_version: str | None
    new_version: str | None
    is_in_range: bool | None


class PrUpdaterService:
    """Orchestrates version-bump PR creation and refreshment for watched repositories."""

    def __init__(
        self,
        *,
        github_client: GitHubContentsClient | None = None,
        discovery_service: ManifestDiscoveryService | None = None,
        changelog_provider: ChangelogProvider | None = None,
    ) -> None:
        self._github_client = github_client or GitHubContentsClient()
        self._changelog_provider = changelog_provider or registry_changelog
        self._discovery_service = discovery_service or ManifestDiscoveryService(contents_client=self._github_client)

    def process_repository(
        self,
        watched_repo: WatchedRepository,
        asset_version: AssetVersion,
    ) -> UpdateResult:
        """Evaluate and apply a version bump to a watched repository if eligible."""
        if not load_github_app_config().enabled:
            return UpdateResult(
                action="skipped",
                reason="dependabot_disabled",
                pr=None,
                old_version=None,
                new_version=None,
                is_in_range=None,
            )

        if not watched_repo.is_opted_in:
            return UpdateResult(
                action="skipped",
                reason="not_opted_in",
                pr=None,
                old_version=None,
                new_version=None,
                is_in_range=None,
            )

        new_semver = _parse_candidate_version(asset_version.name)
        if new_semver is None:
            return UpdateResult(
                action="skipped",
                reason="invalid_version_name",
                pr=None,
                old_version=None,
                new_version=None,
                is_in_range=None,
            )
        new_version_str = new_semver.to_canonical_string()

        slug = asset_version.asset.slug
        if not slug:
            return UpdateResult(
                action="skipped",
                reason="missing_asset_slug",
                pr=None,
                old_version=None,
                new_version=None,
                is_in_range=None,
            )

        # 1. Run discovery
        discovery = self._discovery_service.discover_watched(watched_repo)
        if discovery.state != "FRESH" or discovery.lockfile is None or discovery.manifest is None:
            logger.info(
                "pr_updater: skipping non-fresh repository [owner=%s, repo=%s, state=%s]",
                watched_repo.owner,
                watched_repo.repository_name,
                discovery.state,
            )
            return UpdateResult(
                action="skipped",
                reason=f"non_fresh_state_{discovery.state.lower()}",
                pr=None,
                old_version=None,
                new_version=new_version_str,
                is_in_range=None,
            )

        # 2. Find the entry pinning this asset's language rendition. Each
        # language has its own version timeline, so a new Azerbaijani version
        # only bumps the entry for Azerbaijani.
        entry_name = _find_entry_name(discovery.manifest, slug, asset_version)
        if entry_name is None or entry_name not in discovery.lockfile.assets:
            return UpdateResult(
                action="skipped",
                reason="asset_not_pinned",
                pr=None,
                old_version=None,
                new_version=new_version_str,
                is_in_range=None,
            )

        current_entry = discovery.lockfile.assets[entry_name]
        # The CLI couldn't install the bump in a format the asset isn't served in; say so as the registry does.
        try:
            check_format(asset_version.asset, discovery.manifest.assets[entry_name].format)
        except ItqanError as exc:
            logger.info(
                "pr_updater: skipping entry in an unserved format [owner=%s, repo=%s, entry=%s, error=%s]",
                watched_repo.owner,
                watched_repo.repository_name,
                entry_name,
                exc.message,
            )
            return UpdateResult(
                action="skipped",
                reason=exc.error_name,
                pr=None,
                old_version=current_entry.version,
                new_version=new_version_str,
                is_in_range=None,
            )
        current_semver = discovery.lockfile.versions.get(entry_name) or _parse_candidate_version(current_entry.version)
        if current_semver is None or new_semver <= current_semver:
            return UpdateResult(
                action="skipped",
                reason="already_up_to_date",
                pr=None,
                old_version=current_entry.version,
                new_version=new_version_str,
                is_in_range=None,
            )

        # 3. Check prerelease on range constraint (§7.4)
        manifest_constraint = discovery.manifest.constraints.get(entry_name)
        if new_semver.is_prerelease and (manifest_constraint is None or manifest_constraint.kind != "exact"):
            return UpdateResult(
                action="skipped",
                reason="prerelease_ignored_by_range",
                pr=None,
                old_version=current_entry.version,
                new_version=new_version_str,
                is_in_range=None,
            )

        # 4. Classify In-Range vs Out-of-Range
        is_in_range = manifest_constraint is not None and constraint_satisfied(new_semver, manifest_constraint)

        structure = version_structure(asset_version) if asset_version.asset.category in REVIEWED_CATEGORIES else None
        # Edit the pair the repository has (never add quran-assets.* next to itqan-assets.*).
        manifest_path, lockfile_path = discovery.manifest_path, discovery.lockfile_path
        marker = marker_for(manifest_path)
        columns_comment = (
            (lambda indent: render_columns_comment(structure, indent, marker)) if structure is not None else None
        )
        if is_in_range:
            new_lockfile_bytes = serialize_updated_lockfile(
                discovery.lockfile,
                slug=entry_name,
                new_constraint=current_entry.constraint,
                new_version=new_version_str,
            )
            files = {lockfile_path: new_lockfile_bytes}
            # A minor version may have added a column: refresh only the manifest's column
            # notes (nothing else changes). Single-column versions have none to refresh;
            # an unreadable or invalid manifest leaves the PR lockfile-only.
            if columns_comment is not None and len(structure.columns) > 1:
                try:
                    manifest_file = self._github_client.get_file(
                        owner=watched_repo.owner,
                        repository_name=watched_repo.repository_name,
                        installation_id=watched_repo.installation_id,
                        path=manifest_path,
                        ref=discovery.default_branch,
                    )
                except ItqanError:
                    # The notes are informational: a GitHub failure must not block the bump.
                    logger.warning(
                        "Manifest column notes not refreshed: manifest unreadable [repo=%s/%s, entry=%s]",
                        watched_repo.owner,
                        watched_repo.repository_name,
                        entry_name,
                    )
                    manifest_file = None
                if manifest_file is not None and manifest_file.content is not None:
                    try:
                        refreshed = refresh_columns_comment(manifest_file.content, entry_name, columns_comment)
                    except ManifestDocumentError:
                        logger.warning(
                            "Manifest column notes not refreshed: invalid manifest [repo=%s/%s, entry=%s]",
                            watched_repo.owner,
                            watched_repo.repository_name,
                            entry_name,
                        )
                        refreshed = manifest_file.content
                    if refreshed != manifest_file.content:
                        files[manifest_path] = refreshed
            title = f"chore(deps): update {entry_name} to {new_version_str}"
            update_type_desc = "In-Range (lockfile only)"
        else:
            current_manifest_version = discovery.manifest.assets[entry_name].version
            if current_manifest_version.startswith("^"):
                new_constraint = f"^{new_version_str}"
            elif current_manifest_version.startswith("~"):
                new_constraint = f"~{new_version_str}"
            else:
                new_constraint = new_version_str

            manifest_file = self._github_client.get_file(
                owner=watched_repo.owner,
                repository_name=watched_repo.repository_name,
                installation_id=watched_repo.installation_id,
                path=manifest_path,
                ref=discovery.default_branch,
            )
            if manifest_file.content is None:
                return UpdateResult(
                    action="skipped",
                    reason="unreadable_manifest",
                    pr=None,
                    old_version=current_entry.version,
                    new_version=new_version_str,
                    is_in_range=None,
                )

            new_manifest_bytes = update_manifest_content(
                manifest_file.content, entry_name, new_constraint, columns_comment=columns_comment
            )
            new_lockfile_bytes = serialize_updated_lockfile(
                discovery.lockfile,
                slug=entry_name,
                new_constraint=new_constraint,
                new_version=new_version_str,
            )
            files = {manifest_path: new_manifest_bytes, lockfile_path: new_lockfile_bytes}
            title = f"chore(deps): bump {entry_name} from {current_entry.version} to {new_version_str}"
            update_type_desc = "Out-of-Range (manifest & lockfile)"

        # 5. Build PR body: the notes of every version the bump brings in, as Dependabot does.
        body = render_pr_body(
            BumpDetails(
                entry_name=entry_name,
                slug=slug,
                language=asset_version.asset_language.language,
                asset_name=getattr(asset_version.asset, "name", slug),
                category=getattr(asset_version.asset, "category", ""),
                asset_url=PackageRegistryService.gallery_url(asset_version.asset),
                old_version=current_entry.version,
                new_version=new_version_str,
                update_type=update_type_desc,
            ),
            self._release_notes(asset_version, current_semver, new_semver),
        )

        commit_msg = f"chore(deps): bump {entry_name} to {new_version_str}"

        # 6. Check for existing open PRs to prevent downgrading (Race conditions)
        existing_pr = self._find_open_pr(watched_repo, entry_name)
        # An open PR keeps its branch, including one opened under the old prefix.
        branch_name = existing_pr.head_ref if existing_pr is not None else f"{BRANCH_PREFIX}{entry_name}"

        if existing_pr is not None:
            # Extract target version from existing PR title (e.g. "... to 1.4.0")
            target_match = re.search(r"\bto\s+([0-9A-Za-z\.\-\+]+)$", existing_pr.title)
            if target_match:
                existing_pr_version = _parse_candidate_version(target_match.group(1))
                if existing_pr_version is not None and new_semver <= existing_pr_version:
                    logger.info(
                        "pr_updater: skipping version older/equal to existing open PR [owner=%s, repo=%s, pr_number=%d, existing=%s, new=%s]",
                        watched_repo.owner,
                        watched_repo.repository_name,
                        existing_pr.number,
                        existing_pr_version.to_canonical_string(),
                        new_version_str,
                    )
                    return UpdateResult(
                        action="skipped",
                        reason="older_or_equal_to_open_pr",
                        pr=existing_pr,
                        old_version=current_entry.version,
                        new_version=new_version_str,
                        is_in_range=is_in_range,
                    )

        # 7. Commit changes to branch
        self._github_client.commit_files(
            owner=watched_repo.owner,
            repository_name=watched_repo.repository_name,
            installation_id=watched_repo.installation_id,
            branch=branch_name,
            base_branch=discovery.default_branch,
            message=commit_msg,
            files=files,
        )

        # 8. Open or refresh PR (Supersede)
        if existing_pr is not None:
            pr = self._github_client.update_pull_request(
                owner=watched_repo.owner,
                repository_name=watched_repo.repository_name,
                installation_id=watched_repo.installation_id,
                pull_number=existing_pr.number,
                title=title,
                body=body,
            )
            logger.info(
                "pr_updater: superseded existing PR [owner=%s, repo=%s, pr_number=%d, entry=%s, new_version=%s]",
                watched_repo.owner,
                watched_repo.repository_name,
                pr.number,
                entry_name,
                new_version_str,
            )
            return UpdateResult(
                action="superseded",
                reason=None,
                pr=pr,
                old_version=current_entry.version,
                new_version=new_version_str,
                is_in_range=is_in_range,
            )

        pr = self._github_client.create_pull_request(
            owner=watched_repo.owner,
            repository_name=watched_repo.repository_name,
            installation_id=watched_repo.installation_id,
            title=title,
            body=body,
            head=branch_name,
            base=discovery.default_branch,
        )
        logger.info(
            "pr_updater: opened new PR [owner=%s, repo=%s, pr_number=%d, entry=%s, new_version=%s]",
            watched_repo.owner,
            watched_repo.repository_name,
            pr.number,
            entry_name,
            new_version_str,
        )
        return UpdateResult(
            action="created",
            reason=None,
            pr=pr,
            old_version=current_entry.version,
            new_version=new_version_str,
            is_in_range=is_in_range,
        )

    def _release_notes(self, asset_version: AssetVersion, old: SemVer, new: SemVer) -> list[ReleaseNote]:
        """Release notes for the bump, newest first. The new version always leads,
        even before the registry serves it; a registry failure leaves just that one."""
        try:
            versions = self._changelog_provider(asset_version, old, new)
        except (ItqanError, DatabaseError):
            # The notes are informational: a failed history read must not block the bump.
            logger.warning("pr_updater: release notes unavailable [asset_version=%s]", asset_version.pk, exc_info=True)
            versions = []
        notes = [
            ReleaseNote(
                version=item.canonical_version,
                summary_en=item.version.summary_en or "",
                summary_ar=item.version.summary_ar or "",
                withdrawn=item.withdrawn,
            )
            for item in versions
            if item.version.pk != asset_version.pk
        ]
        # The registry knows whether the new version was withdrawn since it was published.
        target_withdrawn = any(item.withdrawn for item in versions if item.version.pk == asset_version.pk)
        newest = ReleaseNote(
            version=new.to_canonical_string(),
            summary_en=getattr(asset_version, "summary_en", None) or asset_version.summary or "",
            summary_ar=getattr(asset_version, "summary_ar", None) or "",
            withdrawn=target_withdrawn,
        )
        return [newest, *(note for note in notes if note.version != newest.version)]

    def _find_open_pr(self, watched_repo: WatchedRepository, entry_name: str) -> PullRequestSummary | None:
        """The open bump PR for ``entry_name``: on the current branch prefix, else on the old one.

        The old prefix is asked about only when the current one has no open PR.
        """
        for prefix in (BRANCH_PREFIX, LEGACY_BRANCH_PREFIX):
            branch = f"{prefix}{entry_name}"
            for pr in self._github_client.list_pull_requests(
                owner=watched_repo.owner,
                repository_name=watched_repo.repository_name,
                installation_id=watched_repo.installation_id,
                head=branch,
                state="open",
            ):
                # GitHub filters by head already; checking the ref guards a fork's PR or an odd reply.
                if pr.head_ref == branch:
                    return pr
        return None


def _find_entry_name(manifest: ParsedManifest, slug: str, asset_version: AssetVersion) -> str | None:
    """The manifest entry that installs ``asset_version``'s asset and language.

    An entry installs the asset named by its ``asset`` field (default: its key)
    in its declared ``language``, from its ``shelf`` (None: official packages);
    an entry without a language follows the asset's source language.
    """
    rendition = asset_version.asset_language
    # A community package is pinned through its shelf (`<owner>/<shelf>`), an official one without.
    shelf = asset_version.asset.shelf.address if asset_version.asset.shelf_id else None
    for name, entry in manifest.assets.items():
        if (entry.asset or name) != slug or entry.shelf != shelf:
            continue
        if entry.language == rendition.language or (entry.language is None and rendition.is_source):
            return name
    return None
