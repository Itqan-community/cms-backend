"""Storage operations for recitation versions: server-side copies and sha256 of stored files."""

from __future__ import annotations

import hashlib
import logging

from django.core.files.storage import default_storage

logger = logging.getLogger(__name__)

_CHUNK = 1024 * 1024


def frozen_audio_name(asset_id: int, sha256: str) -> str:
    """The content-addressed storage name of a version's audio file (shared by every version
    and quality of the asset, so the same MP3 is stored once)."""
    return f"uploads/assets/{asset_id}/recitations/versions/{sha256}.mp3"


def _s3_client_and_bucket():
    """The boto3 client and bucket when the default storage is S3/R2, else None."""
    try:
        from storages.backends.s3 import S3Storage
    except ImportError:  # pragma: no cover - storages is a base dependency
        return None
    storage = getattr(default_storage, "_wrapped", default_storage)
    if not isinstance(storage, S3Storage):
        return None
    return storage


def copy_file(source: str, target: str) -> None:
    """Copy a stored file to ``target`` (overwriting it). On R2 this is a server-side
    ``CopyObject``: no bytes pass through the server."""
    s3 = _s3_client_and_bucket()
    if s3 is not None:
        s3.connection.meta.client.copy_object(
            Bucket=s3.bucket_name,
            Key=s3._normalize_name(target),
            CopySource={"Bucket": s3.bucket_name, "Key": s3._normalize_name(source)},
            MetadataDirective="COPY",
        )
        return
    with default_storage.open(source, "rb") as handle:
        content = handle.read()
    if default_storage.exists(target):
        default_storage.delete(target)
    from django.core.files.base import ContentFile

    saved = default_storage.save(target, ContentFile(content))
    if saved != target:  # pragma: no cover - only if the backend renames despite the delete
        logger.warning(f"Storage saved a version copy under another name [target={target}, saved={saved}]")


def file_sha256(name: str) -> str:
    """The sha256 of a stored file, streamed in chunks."""
    digest = hashlib.sha256()
    with default_storage.open(name, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def file_exists(name: str) -> bool:
    return default_storage.exists(name)


def delete_file(name: str) -> None:
    default_storage.delete(name)
