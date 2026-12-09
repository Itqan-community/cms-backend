"""Recitation versions: numbered, frozen snapshots of one quality's audio and timings (B40).

The live tracks stay the working copy every consumer surface serves; a version freezes them
when the publisher publishes one. See docs/superpowers/specs/2026-12-09-recitation-versioning-design.md.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Literal

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _, override

from apps.content.models import (
    AssetVersion,
    RecitationQuality,
    RecitationTimingSnapshot,
    RecitationVersionTrack,
    VersionStateChoice,
)
from apps.content.repositories.recitation_version import LiveTrack, RecitationVersionRepository
from apps.content.repositories.storage_key_locks import lock_storage_keys
from apps.content.services.asset_content import VersionBump, next_version_number
from apps.content.services.recitation_version_storage import (
    copy_file,
    delete_file,
    file_exists,
    file_sha256,
    frozen_audio_name,
)
from apps.core.ninja_utils.errors import ItqanError

logger = logging.getLogger(__name__)

FIRST_VERSION_NUMBER = "1.0"
ChangeKind = Literal["added", "removed", "modified"]


@dataclass(frozen=True, slots=True)
class SurahChange:
    surah_number: int
    change: ChangeKind
    audio_changed: bool
    timings_changed: bool


def surah_display_name(surah_number: int) -> str:
    """The surah's name in the active language ("Al-Mulk" / "الملك"), for user-facing messages."""
    from django.utils.translation import get_language

    from apps.core.mixins.constants import QURAN_SURAHS

    surah = QURAN_SURAHS.get(surah_number)
    if not surah:
        return str(surah_number)
    return surah["name"] if (get_language() or "").startswith("ar") else surah["name_en"]


def _same_audio(live: LiveTrack, entry: RecitationVersionTrack) -> bool:
    """Whether a live track still has the file a version entry was taken from."""
    return (
        live.audio_name == entry.source_name
        and live.size_bytes == entry.source_size
        and live.uploaded_at == entry.source_uploaded_at
    )


def _entry_fingerprint(entry: RecitationVersionTrack) -> str | None:
    return entry.timings.fingerprint if entry.timings_id else None


def _diff(live: list[LiveTrack], entries: list[RecitationVersionTrack]) -> list[SurahChange]:
    live_by = {t.surah_number: t for t in live}
    entry_by = {e.surah_number: e for e in entries}
    changes: list[SurahChange] = []
    for surah in sorted(set(live_by) | set(entry_by)):
        track, entry = live_by.get(surah), entry_by.get(surah)
        if entry is None:
            changes.append(SurahChange(surah, "added", True, track.timings_fingerprint is not None))
        elif track is None:
            changes.append(SurahChange(surah, "removed", True, entry.timings_id is not None))
        else:
            audio = not _same_audio(track, entry)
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
            same_bytes = bool(before.audio_sha256) and before.audio_sha256 == after.audio_sha256
            audio = not (
                same_bytes
                or before.audio_name == after.audio_name
                and before.source_size == after.source_size
                and before.source_uploaded_at == after.source_uploaded_at
            )
            timings = before.timings_id != after.timings_id
            if audio or timings:
                changes.append(SurahChange(surah, "modified", audio, timings))
    return changes


class RecitationVersionService:
    def __init__(self, repo: RecitationVersionRepository | None = None) -> None:
        self.repo = repo or RecitationVersionRepository()

    # ---- reads ----------------------------------------------------------------------------

    def pending_changes(self, quality: RecitationQuality) -> list[SurahChange]:
        """What the live tracks changed since the quality's latest version (all surahs
        when it has none)."""
        latest = self.repo.latest_version(quality.id)
        entries = self.repo.entries(latest.id) if latest else []
        return _diff(self.repo.live_tracks(quality.id), entries)

    def changes(self, version: AssetVersion) -> list[SurahChange]:
        """What ``version`` changed against the version before it."""
        previous = self.repo.previous_version(version)
        return _diff_entries(self.repo.entries(previous.id) if previous else [], self.repo.entries(version.id))

    # ---- consumers (public API) ----------------------------------------------------------

    def resolve_public_quality(self, asset_id: int, quality: str | None) -> RecitationQuality:
        """The visible quality a public caller named (slug or name), or the default one."""
        from apps.content.services.recitation_quality_resolution import find_quality_by_token

        if quality is not None:
            matched = find_quality_by_token(asset_id, quality, require_visible=True)
        else:
            matched = RecitationQuality.objects.filter(asset_id=asset_id, is_default=True, is_visible=True).first()
        if matched is None:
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

    # ---- publish --------------------------------------------------------------------------

    def publish(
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
        """Freeze the quality's live tracks into its next version number."""
        with transaction.atomic():
            quality = self.repo.lock_quality(quality.id)
            version = self._publish_locked(
                quality,
                user=user,
                bump=bump,
                label_en=label_en,
                label_ar=label_ar,
                summary_en=summary_en,
                summary_ar=summary_ar,
            )
        logger.info(
            f"Recitation version published [asset_id={quality.asset_id}, quality_id={quality.id}, "
            f"version_id={version.id}, name={version.name}]"
        )
        return version

    def _publish_locked(
        self,
        quality: RecitationQuality,
        *,
        user,
        bump: VersionBump,
        label_en: str,
        label_ar: str,
        summary_en: str,
        summary_ar: str,
        restored_audio: dict[int, RecitationVersionTrack] | None = None,
    ) -> AssetVersion:
        """``restored_audio``: surahs whose live audio a restore just copied from these entries,
        so the new version points at the same frozen file instead of freezing it again."""
        live = self.repo.live_tracks(quality.id, lock=True)
        restored_audio = restored_audio or {}
        latest = self.repo.latest_version(quality.id)
        previous = {e.surah_number: e for e in (self.repo.entries(latest.id) if latest else [])}
        if not _diff(live, list(previous.values())):
            raise ItqanError(
                error_name="no_changes",
                message=_("Nothing changed since the latest version of this quality."),
                status_code=400,
            )

        name = next_version_number(self.repo.version_names(quality.id), start=FIRST_VERSION_NUMBER, bump=bump)
        now = timezone.now()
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
            first_published_at=now,
        )
        snapshot_ids = self._ensure_snapshots(live)

        entries: list[RecitationVersionTrack] = []
        for track in live:
            prior = previous.get(track.surah_number)
            reuse = prior is not None and _same_audio(track, prior)
            if not reuse and track.surah_number in restored_audio:
                prior, reuse = restored_audio[track.surah_number], True
            entries.append(
                RecitationVersionTrack(
                    version=version,
                    surah_number=track.surah_number,
                    audio_name=prior.audio_name if reuse else track.audio_name,
                    audio_frozen=prior.audio_frozen if reuse else False,
                    audio_sha256=prior.audio_sha256 if reuse else "",
                    size_bytes=track.size_bytes,
                    duration_ms=track.duration_ms,
                    original_filename=track.original_filename,
                    source_name=track.audio_name,
                    source_size=track.size_bytes,
                    source_uploaded_at=track.uploaded_at,
                    timings_id=snapshot_ids.get(track.timings_fingerprint) if track.timings_fingerprint else None,
                )
            )
        self.repo.create_entries(entries)

        if any(not e.audio_frozen for e in entries):
            from apps.content.tasks import freeze_recitation_version_audio_task

            version_id = version.id
            transaction.on_commit(lambda: freeze_recitation_version_audio_task.delay(version_id), robust=True)
        return version

    def _ensure_snapshots(self, live: list[LiveTrack]) -> dict[str, int]:
        """Snapshot ids by timing fingerprint, creating the snapshots that don't exist yet
        (only those tracks' rows are read)."""
        wanted = {t.timings_fingerprint for t in live if t.timings_fingerprint}
        ids = self.repo.snapshot_ids(wanted)
        missing = [t for t in live if t.timings_fingerprint and t.timings_fingerprint not in ids]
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
        """Delete the quality's newest version; files no version uses any more go too."""
        with transaction.atomic():
            self.repo.lock_quality(version.recitation_quality_id)
            latest = self.repo.latest_version(version.recitation_quality_id)
            if latest is None or latest.pk != version.pk:
                raise ItqanError(
                    error_name="version_not_latest",
                    message=_("Only the newest version of a quality can be deleted."),
                    status_code=400,
                )
            entries = self.repo.entries(version.id)
            frozen = sorted({e.audio_name for e in entries if e.audio_frozen})
            snapshot_ids = {e.timings_id for e in entries if e.timings_id}
            version.delete()
            self.repo.delete_unused_snapshots(snapshot_ids)
            if frozen:
                from apps.content.tasks import delete_unused_recitation_version_files_task

                transaction.on_commit(lambda: delete_unused_recitation_version_files_task.delay(frozen), robust=True)
        logger.info(f"Recitation version deleted [version_id={version.pk}, frozen_files={len(frozen)}]")

    # ---- restore --------------------------------------------------------------------------

    def restore(
        self,
        version: AssetVersion,
        *,
        user,
        summary_en: str | None = None,
        summary_ar: str | None = None,
    ) -> AssetVersion:
        """Make the live tracks equal to ``version`` and publish that as a new version.

        Returns the latest version unchanged when the live tracks already equal it.
        """
        from apps.content.repositories.recitation_track import RecitationTrackRepository
        from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
            AssetRecitationAudioTracksDirectUploadService,
        )
        from apps.content.tasks import (
            compute_track_waveform_peaks_task,
            delete_recitation_track_files_task,
            slice_recitation_track_task,
            sync_recitations_json_task,
        )

        with transaction.atomic():
            quality = self.repo.lock_quality(version.recitation_quality_id)
            self._save_pending_before_restore(quality, version, user)
            entries = self.repo.entries_with_timings(version.id)
            live = {t.surah_number: t for t in self.repo.live_tracks(quality.id, lock=True)}
            wanted = {e.surah_number for e in entries}
            now = timezone.now()
            cleanup: list[str] = []
            peaks: list[int] = []
            reslice: dict[int, list[str] | None] = {}
            restored_audio: dict[int, RecitationVersionTrack] = {}

            for entry in entries:
                track = live.get(entry.surah_number)
                if track is None or not _same_audio(track, entry):
                    if not entry.audio_frozen:
                        # The live file it pointed at was replaced before the freeze ran.
                        raise ItqanError(
                            error_name="version_audio_unavailable",
                            message=_(
                                "The audio of Surah {surah} in this version is no longer stored, so it can't be restored."
                            ).format(surah=surah_display_name(entry.surah_number)),
                            status_code=409,
                        )
                    target = (
                        track.audio_name
                        if track
                        else AssetRecitationAudioTracksDirectUploadService()._build_key(
                            quality.asset_id, quality.id, entry.surah_number
                        )
                    )
                    lock_storage_keys([target])
                    copy_file(entry.audio_name, target)
                    if track:
                        old_peaks = self.repo.update_track_audio(
                            track.id,
                            size_bytes=entry.size_bytes,
                            duration_ms=entry.duration_ms,
                            original_filename=entry.original_filename,
                            uploaded_at=now,
                        )
                        if old_peaks:
                            cleanup.append(old_peaks)
                        track_id = track.id
                    else:
                        track_id = self.repo.create_track(
                            asset_id=quality.asset_id,
                            quality=quality,
                            surah_number=entry.surah_number,
                            audio_file=target,
                            size_bytes=entry.size_bytes,
                            duration_ms=entry.duration_ms,
                            original_filename=entry.original_filename,
                            upload_finished_at=now,
                        ).id
                    peaks.append(track_id)
                    reslice[track_id] = None
                    restored_audio[entry.surah_number] = entry
                    track_fingerprint = None if track is None else track.timings_fingerprint
                else:
                    track_id = track.id
                    track_fingerprint = track.timings_fingerprint
                if track_fingerprint != _entry_fingerprint(entry) or (track is None and entry.timings_id):
                    changed_keys, removed_files = self.repo.replace_track_timings(
                        track_id, entry.timings.data if entry.timings_id else None
                    )
                    cleanup.extend(removed_files)
                    if track_id not in reslice and changed_keys:
                        reslice[track_id] = changed_keys

            gone = [t.id for s, t in live.items() if s not in wanted]
            if gone:
                track_repo = RecitationTrackRepository()
                cleanup.extend(track_repo.delete_recitation_tracks(self.repo.tracks_by_ids(gone)))

            label = version.name
            with override("en"):
                default_en = str(_("Restored from version {name}").format(name=label))
            with override("ar"):
                default_ar = str(_("Restored from version {name}").format(name=label))
            try:
                restored = self._publish_locked(
                    quality,
                    user=user,
                    bump="minor",
                    label_en="",
                    label_ar="",
                    summary_en=summary_en or default_en,
                    summary_ar=summary_ar or default_ar,
                    restored_audio=restored_audio,
                )
            except ItqanError as exc:
                if exc.error_name != "no_changes":
                    raise
                restored = self.repo.latest_version(quality.id)

            asset_id, quality_id = quality.asset_id, quality.id
            if cleanup:
                transaction.on_commit(lambda: delete_recitation_track_files_task.delay(cleanup), robust=True)
            for track_id in peaks:
                transaction.on_commit(lambda t=track_id: compute_track_waveform_peaks_task.delay(t), robust=True)
            for track_id, keys in reslice.items():
                transaction.on_commit(lambda t=track_id, k=keys: slice_recitation_track_task.delay(t, k), robust=True)
            transaction.on_commit(
                lambda: sync_recitations_json_task.delay(asset_id=asset_id, quality_id=quality_id), robust=True
            )

        from apps.content.cache import invalidate_recitation_quality_cache

        invalidate_recitation_quality_cache(asset_id, quality)
        logger.info(
            f"Recitation version restored [version_id={version.id}, new_version_id={restored.id}, "
            f"audio={len(peaks)}, timings={len(reslice)}, deleted={len(gone)}]"
        )
        return restored

    def _save_pending_before_restore(self, quality: RecitationQuality, version: AssetVersion, user) -> None:
        """Live changes not in any version would be lost by a restore: publish them first."""
        latest = self.repo.latest_version(quality.id)
        if latest is None or not _diff(self.repo.live_tracks(quality.id), self.repo.entries(latest.id)):
            return
        with override("en"):
            summary_en = str(_("Changes saved before restoring version {name}").format(name=version.name))
        with override("ar"):
            summary_ar = str(_("Changes saved before restoring version {name}").format(name=version.name))
        self._publish_locked(
            quality, user=user, bump="minor", label_en="", label_ar="", summary_en=summary_en, summary_ar=summary_ar
        )


# ---- freezing audio ---------------------------------------------------------------------------


def freeze_audio_names(names: list[str]) -> int:
    """Copy each live file that unfrozen version entries point at to its content-addressed
    name (stored once per sha256) and repoint the entries. Returns how many entries froze.

    Each name is locked like every writer of the fixed track keys, so an upload can't
    replace the file mid-copy. Entries whose live track no longer has the file they were
    taken from (replaced before this ran) stay unfrozen: their audio is gone.
    """
    repo = RecitationVersionRepository()
    frozen = 0
    for name in names:
        try:
            with transaction.atomic():
                lock_storage_keys([name])
                entries = repo.unfrozen_entries_for(name)
                if not entries:
                    continue
                live = repo.live_track_by_name(name)
                if live is not None:
                    entries = [
                        e
                        for e in entries
                        if e.source_size == live.size_bytes and e.source_uploaded_at == live.upload_finished_at
                    ]
                if not entries or not file_exists(name):
                    logger.warning(
                        f"Recitation version audio not frozen: the live file changed or is gone [name={name}]"
                    )
                    continue
                sha = file_sha256(name)
                target = frozen_audio_name(entries[0].version.asset_id, sha)
                lock_storage_keys([target])
                if not file_exists(target):
                    copy_file(name, target)
                repo.mark_frozen([e.id for e in entries], frozen_name=target, sha256=sha)
                frozen += len(entries)
        except Exception as exc:  # one bad file must not stop the rest
            logger.error(f"Freezing recitation version audio failed [name={name}]: {exc}")
    return frozen


def delete_unused_version_files(names: list[str]) -> int:
    """Delete content-addressed version files that no version entry uses any more."""
    repo = RecitationVersionRepository()
    deleted = 0
    for name in names:
        if "/recitations/versions/" not in name:
            continue  # never a live key
        with transaction.atomic():
            lock_storage_keys([name])
            if repo.frozen_names_in_use({name}):
                continue
            try:
                delete_file(name)
                deleted += 1
            except Exception as exc:
                logger.warning(f"Failed to delete recitation version file {name}: {exc}")
    return deleted
