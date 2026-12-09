from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING

from django.db import connection

if TYPE_CHECKING:
    from collections.abc import Iterable


def storage_key_lock_id(name: str) -> int:
    """The Postgres advisory-lock id of one storage name (a signed 64-bit hash)."""
    return int.from_bytes(sha256(name.encode()).digest()[:8], "big", signed=True)


def lock_storage_keys(names: Iterable[str]) -> None:
    """
    Take the transaction-level advisory locks of ``names``; call inside ``transaction.atomic()``.

    Recitation files live at fixed keys (one per surah, ayah or peaks file), so a cleanup
    deleting a removed row's file and a writer publishing a new file at the same key must not
    interleave: the writer holds the lock from publishing the object until its row is saved,
    the cleanup from re-checking that no row uses the name until the object is deleted. The
    locks are taken in id order, so two callers locking several keys never deadlock.
    """
    ids = sorted({storage_key_lock_id(name) for name in names if name})
    if not ids:
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(pg_advisory_xact_lock(k)) FROM (SELECT unnest(%s::bigint[]) AS k ORDER BY 1) AS ordered",
            [ids],
        )
