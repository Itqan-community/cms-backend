from __future__ import annotations

from datetime import timedelta
import json
import logging
import re

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.utils.translation import gettext_lazy as _

from apps.content.api.recitation_audio_schemas import track_audio_fields
from apps.content.models import (
    Asset,
    AssetVersion,
    CategoryChoice,
    RecitationQuality,
    RecitationSurahTrack,
    StorageDeletion,
)
from apps.content.repositories.storage_deletion import StorageDeletionRepository
from apps.content.repositories.storage_key_locks import lock_storage_keys
from apps.core.cdn import purge_cdn_urls
from apps.core.mixins.constants import QURAN_SURAHS
from config.settings.base import CLOUDFLARE_R2_PUBLIC_BASE_URL

logger = logging.getLogger(__name__)


def _build_recitations_json(asset: Asset, quality: RecitationQuality) -> tuple[str, str]:
    tracks = (
        # Apps download this file: only the published version's rows go in (B40).
        RecitationSurahTrack.objects.filter(asset=asset, quality=quality, is_published=True)
        .prefetch_related("ayah_timings")
        .order_by("surah_number")
        .only(
            "surah_number",
            "audio_file",
            "duration_ms",
            "size_bytes",
            "bitrate_kbps",
            "sha256",
            "sample_rate_hz",
            "channels",
        )
    )

    # Plain dicts in RecitationSurahTrackOut's field order: built from keywords, the schema's
    # resolvers would replace the audio fields with their defaults.
    result: list[dict] = []
    for track in tracks:
        url = f"{CLOUDFLARE_R2_PUBLIC_BASE_URL}/media/{track.audio_file.name}"
        sorted_ayah_timings_qs = sorted(
            track.ayah_timings.all(),
            key=lambda a: (int(a.ayah_key.split(":")[0]), int(a.ayah_key.split(":")[1])),
        )
        surah = QURAN_SURAHS[track.surah_number]
        result.append(
            {
                **track_audio_fields(track, quality),
                "surah_number": track.surah_number,
                "surah_name": surah["name"],
                "surah_name_en": surah["name_en"],
                "audio_url": url,
                "duration_ms": track.duration_ms,
                "size_bytes": track.size_bytes,
                "revelation_order": surah["revelation_order"],
                "revelation_place": surah["revelation_place"],
                "ayahs_count": surah["ayahs_count"],
                "ayahs_timings": [
                    {"ayah_key": t.ayah_key, "start_ms": t.start_ms, "end_ms": t.end_ms, "duration_ms": t.duration_ms}
                    for t in sorted_ayah_timings_qs
                ],
            }
        )

    payload = json.dumps(result, ensure_ascii=False, indent=2)
    reciter_slug = asset.reciter.slug if getattr(asset, "reciter", None) else ""
    # The quality slug is part of the filename so variants (clear, with-echo, ...)
    # each get their own export instead of overwriting one another.
    parts = [f"asset_{asset.id}"]
    if reciter_slug:
        parts.append(reciter_slug)
    parts.append(quality.slug)
    filename = "_".join(parts) + "_recitations.json"
    return payload, filename


def _same_as_stored(version: AssetVersion, payload: bytes) -> bool:
    """Whether the version's stored export already holds exactly ``payload`` (read only when the
    size matches, so most real changes cost no download)."""
    # The name is not compared: storage slugifies, truncates and may suffix it. The URL stays
    # the same while the content does.
    if not version.file_url or version.size_bytes != len(payload):
        return False
    try:
        with version.file_url.open("rb") as stored:
            return stored.read() == payload
    except Exception:
        return False


def _withdraw_export(version: AssetVersion) -> None:
    """Stop serving ``version``'s export: after commit, ``delete_withdrawn_export_task`` deletes
    its file and then purges its URL from the edge cache. The row stays, without a file, so no
    consumer surface picks it (``Asset.get_published_version`` and the package registry need a
    file) and the next sync of a served quality writes it again under the same name."""
    from apps.content.tasks import delete_withdrawn_export_task

    name = version.file_url.name
    version.file_url = ""
    version.size_bytes = 0
    version.save(update_fields=["file_url", "size_bytes", "updated_at"])
    # Recorded with the withdrawal, so a deletion that fails (or never runs) is done by the
    # daily ``delete_expired_storage_files_task``; the task forgets it once the file is gone.
    StorageDeletionRepository().defer([name], keep_for=timedelta(0))
    transaction.on_commit(lambda: delete_withdrawn_export_task.delay(name), robust=True)


def delete_withdrawn_export(name: str) -> bool | None:
    """Delete a withdrawn export's file, then purge its URL. Returns True when deleted, False when
    kept (named again), None when the delete failed: its pending deletion stays recorded.

    Purged only once the file is gone: purged before, a request could fill the edge cache again
    from the file still in storage. Under the name's storage lock, which the sync holds while
    writing an export, a file that an export row names again (the quality was shown again
    meanwhile) is kept.
    """
    from apps.content.repositories.storage_key_locks import lock_storage_keys

    with transaction.atomic():
        lock_storage_keys([name])
        if AssetVersion.objects.filter(file_url=name).exists():
            logger.info(f"Withdrawn recitation export written again, kept [name={name}]")
            StorageDeletion.objects.filter(name=name).delete()
            return False
        try:
            default_storage.delete(name)
        except Exception as exc:
            logger.warning(f"Failed to delete withdrawn recitation export [name={name}]: {exc}")
            return None
        StorageDeletion.objects.filter(name=name).delete()
    purge_cdn_urls([f"{CLOUDFLARE_R2_PUBLIC_BASE_URL}/media/{name}"])
    return True


# An export's storage name: ``..._recitations.json``, or with the suffix storage adds to a taken name.
_EXPORT_NAME = re.compile(r"_recitations(_[A-Za-z0-9]{7})?\.json$")


def purge_deleted_exports(names: list[str]) -> None:
    """Purge the URLs of the recitation exports among ``names``, files the daily cleanup has just
    deleted (withdrawals whose own deletion failed)."""
    purge_cdn_urls([f"{CLOUDFLARE_R2_PUBLIC_BASE_URL}/media/{name}" for name in names if _EXPORT_NAME.search(name)])


def withdraw_recitation_exports(asset_id: int, quality_slugs: list[str]) -> None:
    """Withdraw the exports of deleted qualities (named after their slugs). Call it inside the
    transaction that deletes them."""
    versions = AssetVersion.objects.filter(
        asset_id=asset_id, name__in=quality_slugs, recitation_quality__isnull=True
    ).exclude(file_url="")
    for version in versions:
        _withdraw_export(version)


def lock_quality_for_export(quality_id: int) -> RecitationQuality | None:
    """Lock the quality while its export is rebuilt or withdrawn (inside a transaction) and
    return it as stored now. FOR NO KEY UPDATE: it excludes another rebuild but not the FK
    check of a track insert."""
    return RecitationQuality.objects.select_for_update(no_key=True).filter(pk=quality_id).first()


def withdraw_unserved_recitation_exports() -> int:
    """Withdraw every export that still holds a file although apps don't get its quality (hidden,
    or without a published version): exports written before hiding withdrew them. Rows that
    match no quality (a legacy pre-quality export) are left alone. Returns how many were withdrawn."""
    # Aliased: inside a RecitationQuality query, modeltranslation would rewrite ``name`` (a
    # translated field there) to ``name_en``.
    unserved = RecitationQuality.objects.filter(asset_id=OuterRef("asset_id"), slug=OuterRef("export_name")).filter(
        Q(is_visible=False) | Q(published_version__isnull=True)
    )
    candidates = list(
        AssetVersion.objects.annotate(export_name=F("name"))
        .filter(Exists(unserved), asset__category=CategoryChoice.RECITATION, recitation_quality__isnull=True)
        .exclude(file_url="")
        .annotate(quality_id=Subquery(unserved.values("pk")[:1]))
        .values_list("pk", "quality_id")
    )
    withdrawn = 0
    for version_id, quality_id in candidates:
        with transaction.atomic():
            # The sync's lock: a show or publish synced meanwhile is seen here, and one after
            # waits; withdraw only what is still unserved and still holds a file.
            quality = lock_quality_for_export(quality_id)
            if quality is None or (quality.is_visible and quality.published_version_id is not None):
                continue
            version = AssetVersion.objects.filter(pk=version_id).exclude(file_url="").first()
            if version is None:
                continue
            _withdraw_export(version)
            withdrawn += 1
    logger.info(f"Unserved recitation exports withdrawn [count={withdrawn}]")
    return withdrawn


def sync_asset_recitations_json_file(asset_id: int, quality_id: int | None = None) -> tuple[AssetVersion, str]:
    """
    Build the recitation JSON for one quality of the Asset and save it to an AssetVersion.

    Each quality (variant) gets its own AssetVersion, named after the quality slug, because
    echo/delay variants have genuinely different ayah offsets and must not overwrite each
    other's export. ``quality_id`` defaults to the asset's default quality.

    The export is served only while apps get the quality (visible, with a published version,
    as ``served_recitation_q``): otherwise it is withdrawn (its file removed and purged), and
    written again by the sync after the quality is shown or published again.

    - Raises ValueError if the Asset or the quality does not exist.
    - Returns (asset_version, filename) on success.
    """
    logger.info(f"Recitation JSON sync started [asset_id={asset_id}, quality_id={quality_id}]")

    asset: Asset | None = Asset.objects.filter(pk=asset_id).first()
    if not asset:
        raise ValueError(_("Asset {asset_id} not found").format(asset_id=asset_id))

    if quality_id is not None:
        quality: RecitationQuality | None = RecitationQuality.objects.filter(pk=quality_id, asset_id=asset_id).first()
    else:
        quality = RecitationQuality.objects.filter(asset_id=asset_id, is_default=True).first()

    if not quality:
        raise ValueError(
            _("Quality {quality_id} not found for asset {asset_id}").format(quality_id=quality_id, asset_id=asset_id)
        )

    # One version per quality, identified by the quality slug. Looking it up by name
    # keeps repeated syncs of the same variant updating a single row.
    version_name = quality.slug
    version: AssetVersion | None = AssetVersion.objects.filter(asset=asset, name=version_name).first()
    if not version:
        version = AssetVersion.objects.create(asset=asset, name=version_name)

    payload, filename = _build_recitations_json(asset, quality)
    if not quality.is_visible or quality.published_version_id is None:
        if version.file_url:
            with transaction.atomic():
                _withdraw_export(version)
            logger.info(
                f"Recitation JSON withdrawn, quality not served [asset_id={asset_id}, quality_id={quality.pk}, "
                f"version_id={version.pk}]"
            )
        return version, filename
    payload_bytes = payload.encode("utf-8")
    track_count = payload.count('"surah_number"')

    if _same_as_stored(version, payload_bytes):
        # Draft edits rebuild the export too, but drafts are not in it: nothing to write or
        # purge when the published content is unchanged.
        logger.info(
            f"Recitation JSON sync unchanged [asset_id={asset_id}, quality_id={quality.pk}, version_id={version.pk}]"
        )
        return version, filename

    # Atomic write to this quality's version file
    with transaction.atomic():
        # The lock a withdrawn export's deletion takes: it can't delete a file written again
        # under the same name before this row names it.
        lock_storage_keys([version.file_url.field.generate_filename(version, filename)])
        content = ContentFile(payload_bytes)
        version.file_url.save(filename, content, save=False)
        version.size_bytes = len(payload_bytes)
        version.save(update_fields=["file_url", "size_bytes", "updated_at"])
        # The file is rewritten under the same URL, which the storage edge caches: purge it
        # once the new content is committed.
        url = f"{CLOUDFLARE_R2_PUBLIC_BASE_URL}/media/{version.file_url.name}"
        transaction.on_commit(lambda: purge_cdn_urls([url]), robust=True)

    logger.info(
        f"Recitation JSON sync complete [asset_id={asset_id}, quality_id={quality.pk}, version_id={version.pk}, "
        f"tracks={track_count}, size_bytes={len(payload_bytes)}, filename={filename}]"
    )
    return version, filename
