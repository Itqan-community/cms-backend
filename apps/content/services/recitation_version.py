"""Recitation versions (B40): drafts, review and publishing, as for text assets.

Every portal tool edits a quality's draft tracks (``is_published=False``). "Create version"
freezes the draft into a numbered ``AssetVersion`` with one ``AssetVersionChange`` per changed
surah; reviewers approve those, and publishing an approved version makes it the quality's
``published_version`` and rebuilds its published tracks (``is_published=True``), the only rows
consumers read. See docs/superpowers/specs/2026-12-09-recitation-versioning-design.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import logging
from typing import Literal

from django.db import transaction
from django.utils.translation import gettext_lazy as _, override

from apps.content.models import (
    AssetVersion,
    RecitationQuality,
    RecitationTimingSnapshot,
    RecitationVersionTrack,
    ReviewStateChoice,
    VersionStateChoice,
)
from apps.content.repositories.recitation_version import RecitationVersionRepository, TrackState
from apps.content.services.asset_content import VersionBump, next_version_number
from apps.core.ninja_utils.errors import ItqanError

logger = logging.getLogger(__name__)

FIRST_VERSION_NUMBER = "1.0"
ChangeKind = Literal["added", "removed", "modified"]
VersionStatus = Literal["awaiting_review", "approved", "published", "previously_published"]


@dataclass(slots=True)
class SurahChange:
    surah_number: int
    change: ChangeKind
    audio_changed: bool
    timings_changed: bool
    change_id: int | None = None
    review_state: str | None = None
    comment: str = ""
    reviewed_by: str | None = None
    reviewed_at: datetime | None = field(default=None)


def _entry_fingerprint(entry: RecitationVersionTrack) -> str | None:
    return entry.timings.fingerprint if entry.timings_id else None


def _diff(tracks: list[TrackState], entries: list[RecitationVersionTrack]) -> list[SurahChange]:
    """What ``tracks`` (draft or published rows) change against a version's ``entries``.
    Track files are never overwritten, so the same name is the same audio."""
    track_by = {t.surah_number: t for t in tracks}
    entry_by = {e.surah_number: e for e in entries}
    changes: list[SurahChange] = []
    for surah in sorted(set(track_by) | set(entry_by)):
        track, entry = track_by.get(surah), entry_by.get(surah)
        if entry is None:
            changes.append(SurahChange(surah, "added", True, track.timings_fingerprint is not None))
        elif track is None:
            changes.append(SurahChange(surah, "removed", True, entry.timings_id is not None))
        else:
            audio = track.audio_name != entry.audio_name
            timings = track.timings_fingerprint != _entry_fingerprint(entry)
            if audio or timings:
                changes.append(SurahChange(surah, "modified", audio, timings))
    return changes


def _diff_entries(old: list[RecitationVersionTrack], new: list[RecitationVersionTrack]) -> list[SurahChange]:
    old_by = {e.surah_number: e for e in old}
    new_by = {e.surah_number: e for e in new}
    changes: list[SurahChange] = []
    for surah in sorted(set(old_by) | set(new_by)):
        before, after = old_by.get(surah), new_by.get(surah)
        if before is None:
            changes.append(SurahChange(surah, "added", True, after.timings_id is not None))
        elif after is None:
            changes.append(SurahChange(surah, "removed", True, before.timings_id is not None))
        else:
            audio = before.audio_name != after.audio_name
            timings = before.timings_id != after.timings_id
            if audio or timings:
                changes.append(SurahChange(surah, "modified", audio, timings))
    return changes


def version_status(version: AssetVersion, quality: RecitationQuality, counts: tuple[int, int]) -> VersionStatus:
    if quality.published_version_id == version.pk:
        return "published"
    if version.first_published_at is not None:
        return "previously_published"
    total, approved = counts
    return "approved" if approved >= total else "awaiting_review"


class RecitationVersionService:
    def __init__(self, repo: RecitationVersionRepository | None = None) -> None:
        self.repo = repo or RecitationVersionRepository()

    # ---- reads ----------------------------------------------------------------------------

    def pending_changes(self, quality: RecitationQuality) -> list[SurahChange]:
        """What the draft changed since the quality's newest version (all surahs when it has none)."""
        latest = self.repo.latest_version(quality.id)
        entries = self.repo.entries(latest.id) if latest else []
        return _diff(self.repo.quality_tracks(quality.id, published=False), entries)

    def changes(self, version: AssetVersion) -> list[SurahChange]:
        """What ``version`` changed against the version before it, with each surah's review."""
        previous = self.repo.previous_version(version)
        diff = _diff_entries(self.repo.entries(previous.id) if previous else [], self.repo.entries(version.id))
        rows = self.repo.changes_by_surah(version.id)
        for item in diff:
            row = rows.get(item.surah_number)
            if row is None:
                continue
            item.change_id = row.id
            review = getattr(row, "review", None)
            if review is not None:
                item.review_state = review.state
                item.comment = review.comment
                item.reviewed_by = review.reviewed_by.name if review.reviewed_by else None
                item.reviewed_at = review.reviewed_at
        return diff

    def review_counts(self, version_ids: list[int]) -> dict[int, tuple[int, int]]:
        return self.repo.review_counts(version_ids)

    # ---- consumers (public API) ----------------------------------------------------------

    def resolve_public_quality(self, asset_id: int, quality: str | None) -> RecitationQuality:
        """The visible, published quality a public caller named (slug or name), or the default one."""
        from apps.content.services.recitation_quality_resolution import find_quality_by_token

        if quality is not None:
            matched = find_quality_by_token(asset_id, quality, require_visible=True)
        else:
            matched = RecitationQuality.objects.filter(asset_id=asset_id, is_default=True, is_visible=True).first()
        if matched is None or matched.published_version_id is None:
            raise ItqanError(
                error_name="quality_not_found",
                message=_("Quality {quality} not found.").format(quality=quality or ""),
                status_code=404,
            )
        return matched

    def public_version(self, quality: RecitationQuality, name: str) -> AssetVersion:
        version = self.repo.version_by_name(quality.id, name.strip())
        if version is None:
            raise ItqanError(
                error_name="version_not_found",
                message=_("Version {name} not found for this quality.").format(name=name),
                status_code=404,
            )
        return version

    def public_tracks(self, version: AssetVersion) -> list[dict]:
        """The version's surahs as the public track list serves them (audio name + ayah timings)."""
        tracks = []
        for entry in self.repo.entries_with_timings(version.id):
            ayahs = entry.timings.data["ayahs"] if entry.timings_id else []
            tracks.append(
                {
                    "surah_number": entry.surah_number,
                    "audio_name": entry.audio_name,
                    "duration_ms": entry.duration_ms,
                    "size_bytes": entry.size_bytes,
                    "ayahs_timings": [
                        {"ayah_key": a[0], "start_ms": a[1], "end_ms": a[2], "duration_ms": max(0, a[2] - a[1])}
                        for a in ayahs
                    ],
                }
            )
        return tracks

    # ---- create a version from the draft -------------------------------------------------

    def create(
        self,
        quality: RecitationQuality,
        *,
        user,
        bump: VersionBump = "minor",
        label_en: str = "",
        label_ar: str = "",
        summary_en: str = "",
        summary_ar: str = "",
    ) -> AssetVersion:
        """Freeze the quality's draft into its next version number, to be reviewed and published."""
        with transaction.atomic():
            quality = self.repo.lock_quality(quality.id)
            version = self._create_locked(
                quality,
                user=user,
                bump=bump,
                label_en=label_en,
                label_ar=label_ar,
                summary_en=summary_en,
                summary_ar=summary_ar,
            )
        logger.info(
            f"Recitation version created [asset_id={quality.asset_id}, quality_id={quality.id}, "
            f"version_id={version.id}, name={version.name}]"
        )
        return version

    def _create_locked(
        self,
        quality: RecitationQuality,
        *,
        user,
        bump: VersionBump,
        label_en: str,
        label_ar: str,
        summary_en: str,
        summary_ar: str,
    ) -> AssetVersion:
        draft = self.repo.quality_tracks(quality.id, published=False, lock=True)
        latest = self.repo.latest_version(quality.id)
        changes = _diff(draft, self.repo.entries(latest.id) if latest else [])
        if not changes:
            raise ItqanError(
                error_name="no_changes",
                message=_("Nothing changed since the latest version of this quality."),
                status_code=400,
            )

        name = next_version_number(self.repo.version_names(quality.id), start=FIRST_VERSION_NUMBER, bump=bump)
        version = self.repo.create_version(
            asset=quality.asset,
            recitation_quality=quality,
            name=name,
            label_en=label_en,
            label_ar=label_ar,
            summary_en=summary_en,
            summary_ar=summary_ar,
            created_by=user if getattr(user, "is_authenticated", False) else None,
            state=VersionStateChoice.PUBLISHED,
        )
        snapshot_ids = self._ensure_snapshots(draft)
        self.repo.create_entries(
            [
                RecitationVersionTrack(
                    version=version,
                    surah_number=track.surah_number,
                    audio_name=track.audio_name,
                    size_bytes=track.size_bytes,
                    duration_ms=track.duration_ms,
                    original_filename=track.original_filename,
                    timings_id=snapshot_ids.get(track.timings_fingerprint) if track.timings_fingerprint else None,
                )
                for track in draft
            ]
        )
        self.repo.create_changes(version, [(c.surah_number, c.change) for c in changes])
        return version

    def _ensure_snapshots(self, tracks: list[TrackState]) -> dict[str, int]:
        """Snapshot ids by timing fingerprint, creating the snapshots that don't exist yet
        (only those tracks' rows are read)."""
        wanted = {t.timings_fingerprint for t in tracks if t.timings_fingerprint}
        ids = self.repo.snapshot_ids(wanted)
        missing = [t for t in tracks if t.timings_fingerprint and t.timings_fingerprint not in ids]
        if missing:
            data = self.repo.timing_snapshot_data([t.id for t in missing])
            self.repo.create_snapshots(
                [
                    RecitationTimingSnapshot(
                        fingerprint=t.timings_fingerprint,
                        data=data[t.id],
                        ayah_count=len(data[t.id]["ayahs"]),
                        word_count=len(data[t.id]["words"]),
                        sentence_count=len(data[t.id]["sentences"]),
                    )
                    for t in missing
                    if t.id in data
                ]
            )
            ids = self.repo.snapshot_ids(wanted)
        return ids

    # ---- review ---------------------------------------------------------------------------

    def approve(self, version: AssetVersion, *, user, change_ids: list[int] | None = None) -> int:
        """Approve the version's surah changes (all of them when ``change_ids`` is None)."""
        self._refuse_if_published(version)
        approved = self.repo.approve_changes(version.id, change_ids, user)
        logger.info(f"Recitation version changes approved [version_id={version.id}, approved={approved}]")
        return approved

    def review(self, version: AssetVersion, change_id: int, *, state: str, comment: str, user) -> SurahChange:
        self._refuse_if_published(version)
        change = self.repo.change(version.id, change_id)
        if change is None:
            raise ItqanError(error_name="change_not_found", message=_("This change was not found."), status_code=404)
        comment = (comment or "").strip()
        if state == ReviewStateChoice.COMMENTED and not comment:
            raise ItqanError(
                error_name="comment_required",
                message=_("Write a comment to explain what needs fixing."),
                status_code=400,
            )
        self.repo.set_review(change, state=state, comment=comment, user=user)
        return next(c for c in self.changes(version) if c.change_id == change.id)

    @staticmethod
    def _refuse_if_published(version: AssetVersion) -> None:
        if AssetVersion.objects.filter(pk=version.pk, first_published_at__isnull=False).exists():
            raise ItqanError(
                error_name="version_already_published",
                message=_("This version was already published; its review can't change."),
                status_code=400,
            )

    # ---- publish --------------------------------------------------------------------------

    def publish(self, version: AssetVersion, *, user, reason: str = "") -> AssetVersion:
        """Make an approved version the one apps get, and rebuild the quality's published tracks.

        Surahs whose audio and timings are unchanged keep their published rows (and sliced
        ayah MP3s); changed ones get new rows from the version's snapshots; surahs the
        version doesn't have stop being served.
        """
        from apps.content.repositories.recitation_track import RecitationTrackRepository

        reason = (reason or "").strip()
        with transaction.atomic():
            quality = self.repo.lock_quality(version.recitation_quality_id)
            version = self.repo.version_for_update(version.id)
            if version.removed_at is not None:
                raise ItqanError(
                    error_name="version_removed",
                    message=_("This version was removed by an Itqan admin and can't be published."),
                    status_code=400,
                )
            if quality.published_version_id == version.id:
                return version
            pending = self.repo.pending_review_count(version.id)
            if pending:
                raise ItqanError(
                    error_name="version_not_approved",
                    message=_("This version has {count} change(s) that are not approved yet.").format(count=pending),
                    status_code=400,
                )
            previous = quality.published_version
            # Nothing published (never, or unpublished): no rollback, whatever the language says.
            if previous is not None and version.publishing_rolls_back(previous) and not reason:
                raise ItqanError(
                    error_name="rollback_reason_required",
                    message=_(
                        "Give a reason for going back to an earlier version. Developers still using a newer "
                        "version see it in the quran-pm CLI."
                    ),
                    status_code=400,
                )

            entries = self.repo.entries_with_timings(version.id)
            published = {t.surah_number: t for t in self.repo.quality_tracks(quality.id, published=True, lock=True)}
            wanted = {e.surah_number: e for e in entries}
            stale = []
            to_create = []
            for surah, entry in wanted.items():
                row = published.get(surah)
                if row and row.audio_name == entry.audio_name and row.timings_fingerprint == _entry_fingerprint(entry):
                    continue
                if row:
                    stale.append(row.id)
                to_create.append(entry)
            stale += [row.id for surah, row in published.items() if surah not in wanted]
            track_repo = RecitationTrackRepository()
            # Replaced rows' ayah slices stay downloadable for a while: apps may hold their URLs.
            cleanup = (
                track_repo.delete_recitation_tracks(self.repo.tracks_by_ids(stale), defer_slices=True) if stale else []
            )
            new_track_ids = self.repo.create_published_tracks(quality, to_create)
            self.repo.set_published_version(quality, version, reason=reason)

            self._after_publish_commit(quality, version, new_track_ids, cleanup, first=previous is None)
        logger.info(
            f"Recitation version published [quality_id={quality.id}, version_id={version.id}, "
            f"previous_version_id={previous.id if previous else None}, rebuilt={len(to_create)}, "
            f"stale_rows={len(stale)}]"
        )
        return version

    @staticmethod
    def _after_publish_commit(
        quality: RecitationQuality, version: AssetVersion, new_track_ids: list[int], cleanup: list[str], *, first: bool
    ) -> None:
        from apps.content.cache import invalidate_recitation_quality_cache, invalidate_recitation_tracks_cache
        from apps.content.tasks import (
            notify_asset_version_created,
            queue_recitation_track_files_cleanup,
            queue_recitation_track_slicing,
            sync_recitations_json_task,
        )

        asset_id, quality_id, version_id = quality.asset_id, quality.id, version.id
        queue_recitation_track_files_cleanup(cleanup)
        queue_recitation_track_slicing(new_track_ids)
        transaction.on_commit(
            lambda: sync_recitations_json_task.delay(asset_id=asset_id, quality_id=quality_id), robust=True
        )

        def _invalidate() -> None:
            invalidate_recitation_tracks_cache(asset_id=asset_id)
            invalidate_recitation_quality_cache(asset_id, quality)

        transaction.on_commit(_invalidate, robust=True)
        if not first:
            # Subscribers hear about updates, not a quality's first release (as for text assets).
            transaction.on_commit(lambda: notify_asset_version_created.delay(version_id), robust=True)

    def unpublish(self, quality: RecitationQuality, *, user, reason: str) -> None:
        """Stop serving the quality: apps get nothing from it until a version is published again.

        The published rows go (files reference-checked, replaced ayah MP3s kept for a while);
        the draft and every version stay, and the version that was served records ``reason``.
        No email: subscribers hear about new versions, not withdrawals.
        """
        from apps.content.repositories.recitation_track import RecitationTrackRepository

        reason = (reason or "").strip()
        if not reason:
            raise ItqanError(
                error_name="reason_required",
                message=_("Give a reason for unpublishing this quality."),
                status_code=400,
            )
        with transaction.atomic():
            quality = self.repo.lock_quality(quality.id)
            previous = quality.published_version
            if previous is None:
                raise ItqanError(
                    error_name="not_published",
                    message=_("This quality has no published version."),
                    status_code=400,
                )
            published = self.repo.quality_tracks(quality.id, published=True, lock=True)
            cleanup = RecitationTrackRepository().delete_recitation_tracks(
                self.repo.tracks_by_ids([t.id for t in published]), defer_slices=True
            )
            self.repo.unpublish(quality, previous, reason=reason)
            self._after_unpublish_commit(quality, cleanup)
        logger.info(
            f"Recitation quality unpublished [quality_id={quality.id}, version_id={previous.id}, "
            f"user_id={getattr(user, 'pk', None)}]"
        )

    @staticmethod
    def _after_unpublish_commit(quality: RecitationQuality, cleanup: list[str]) -> None:
        from apps.content.cache import invalidate_recitation_quality_cache, invalidate_recitation_tracks_cache
        from apps.content.tasks import queue_recitation_track_files_cleanup, sync_recitations_json_task

        asset_id, quality_id = quality.asset_id, quality.id
        queue_recitation_track_files_cleanup(cleanup)
        transaction.on_commit(
            lambda: sync_recitations_json_task.delay(asset_id=asset_id, quality_id=quality_id), robust=True
        )

        def _invalidate() -> None:
            invalidate_recitation_tracks_cache(asset_id=asset_id)
            invalidate_recitation_quality_cache(asset_id, quality)

        transaction.on_commit(_invalidate, robust=True)

    # ---- edit / delete --------------------------------------------------------------------

    def update(self, version: AssetVersion, **fields: str | None) -> AssetVersion:
        allowed = {"label_en", "label_ar", "summary_en", "summary_ar"}
        changed = [key for key, value in fields.items() if key in allowed and value is not None]
        for key in changed:
            setattr(version, key, fields[key])
        if changed:
            version.save(update_fields=[*changed, "updated_at"])
        return version

    def delete(self, version: AssetVersion) -> None:
        """Delete the quality's newest version, unless it was ever published (A1 rule)."""
        from apps.content.tasks import delete_recitation_track_files_task

        with transaction.atomic():
            self.repo.lock_quality(version.recitation_quality_id)
            version = self.repo.version_for_update(version.id)
            if version.first_published_at is not None:
                raise ItqanError(
                    error_name="version_published",
                    message=_("A version that was published can't be deleted."),
                    status_code=400,
                )
            latest = self.repo.latest_version(version.recitation_quality_id)
            if latest is None or latest.pk != version.pk:
                raise ItqanError(
                    error_name="version_not_latest",
                    message=_("Only the newest version of a quality can be deleted."),
                    status_code=400,
                )
            entries = self.repo.entries(version.id)
            names = sorted({e.audio_name for e in entries})
            snapshot_ids = {e.timings_id for e in entries if e.timings_id}
            version_id = version.pk
            version.delete()
            self.repo.delete_unused_snapshots(snapshot_ids)
            # Files only this version still named (a draft upload since replaced) can go now.
            transaction.on_commit(lambda: delete_recitation_track_files_task.delay(names), robust=True)
        logger.info(f"Recitation version deleted [version_id={version_id}]")

    # ---- restore into the draft ----------------------------------------------------------

    def restore(self, version: AssetVersion, *, user) -> None:
        """Make the quality's draft equal to ``version`` (audio by name, no copy; timings from
        its snapshots). Draft changes not in any version are first saved as their own version,
        so a restore never loses work. Nothing is published."""
        from apps.content.repositories.recitation_track import RecitationTrackRepository
        from apps.content.tasks import compute_track_waveform_peaks_task, delete_recitation_track_files_task

        with transaction.atomic():
            quality = self.repo.lock_quality(version.recitation_quality_id)
            # Resolved before the lock: a concurrent delete may have removed it since.
            if not AssetVersion.objects.filter(pk=version.pk, recitation_quality_id=quality.id).exists():
                raise ItqanError(
                    error_name="version_not_found",
                    message=_("Version {id} not found for this quality.").format(id=version.pk),
                    status_code=404,
                )
            self._save_draft_before_restore(quality, version, user)
            entries = self.repo.entries_with_timings(version.id)
            draft = {t.surah_number: t for t in self.repo.quality_tracks(quality.id, published=False, lock=True)}
            wanted = {e.surah_number for e in entries}
            cleanup: list[str] = []
            peaks: list[int] = []

            for entry in entries:
                track = draft.get(entry.surah_number)
                if track is None:
                    track_id = self.repo.create_track(
                        asset_id=quality.asset_id,
                        quality=quality,
                        surah_number=entry.surah_number,
                        audio_file=entry.audio_name,
                        size_bytes=entry.size_bytes,
                        duration_ms=entry.duration_ms,
                        original_filename=entry.original_filename,
                        is_published=False,
                    ).id
                    peaks.append(track_id)
                    fingerprint = None
                else:
                    track_id = track.id
                    fingerprint = track.timings_fingerprint
                    if track.audio_name != entry.audio_name:
                        old_peaks = self.repo.point_track_at_audio(
                            track_id,
                            audio_name=entry.audio_name,
                            size_bytes=entry.size_bytes,
                            duration_ms=entry.duration_ms,
                            original_filename=entry.original_filename,
                        )
                        cleanup.append(track.audio_name)
                        if old_peaks:
                            cleanup.append(old_peaks)
                        peaks.append(track_id)
                if fingerprint != _entry_fingerprint(entry):
                    _changed_keys, removed_files = self.repo.replace_track_timings(
                        track_id, entry.timings.data if entry.timings_id else None
                    )
                    cleanup.extend(removed_files)

            gone = [t.id for s, t in draft.items() if s not in wanted]
            if gone:
                cleanup.extend(RecitationTrackRepository().delete_recitation_tracks(self.repo.tracks_by_ids(gone)))
            if cleanup:
                transaction.on_commit(lambda: delete_recitation_track_files_task.delay(cleanup), robust=True)
            for track_id in peaks:
                transaction.on_commit(lambda t=track_id: compute_track_waveform_peaks_task.delay(t), robust=True)
        logger.info(
            f"Recitation version restored into the draft [version_id={version.id}, audio={len(peaks)}, "
            f"deleted={len(gone)}]"
        )

    def _save_draft_before_restore(self, quality: RecitationQuality, version: AssetVersion, user) -> None:
        """Draft changes not in any version would be lost by a restore: save them as a version first."""
        latest = self.repo.latest_version(quality.id)
        if latest is None or not _diff(
            # Locked: an editor save can't slip in between this check and the restore's writes.
            self.repo.quality_tracks(quality.id, published=False, lock=True),
            self.repo.entries(latest.id),
        ):
            return
        with override("en"):
            summary_en = str(_("Changes saved before restoring version {name}").format(name=version.name))
        with override("ar"):
            summary_ar = str(_("Changes saved before restoring version {name}").format(name=version.name))
        self._create_locked(
            quality, user=user, bump="minor", label_en="", label_ar="", summary_en=summary_en, summary_ar=summary_ar
        )
