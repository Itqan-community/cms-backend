from collections.abc import Iterator
from contextlib import contextmanager

from django.db import connection, transaction


@contextmanager
def consistent_reads() -> Iterator[None]:
    """Run the block's queries against one snapshot of the database.

    Under the default READ COMMITTED each statement sees the latest commit, so two
    reads can straddle a write (a track and the timing rows read a moment later, after
    a publication replaced both). This opens a REPEATABLE READ transaction, in which
    every statement sees the snapshot taken at the first one. Inside an existing
    transaction (a request already in ``atomic``, or a test) the isolation level can no
    longer be set, and the block just runs in that transaction.
    """
    if connection.in_atomic_block or connection.vendor != "postgresql":
        yield
        return
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield
