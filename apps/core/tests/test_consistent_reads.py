from unittest import mock

from django.db import connection

from apps.core.tests.base import BaseTestCase
from apps.core.utils.consistent_reads import consistent_reads


class ConsistentReadsTest(BaseTestCase):
    def test_consistent_reads_where_already_in_a_transaction_should_run_the_block_in_it(self):
        # Arrange: tests run inside a transaction, where the isolation level is fixed
        ran = []

        # Act
        with mock.patch.object(connection, "cursor") as cursor, consistent_reads():
            ran.append(connection.in_atomic_block)

        # Assert
        self.assertEqual(ran, [True])
        cursor.assert_not_called()

    def test_consistent_reads_where_outside_a_transaction_should_open_a_repeatable_read_one(self):
        # Arrange
        statements = []
        fake_cursor = mock.MagicMock()
        fake_cursor.__enter__.return_value.execute.side_effect = statements.append

        # Act
        with (
            mock.patch.object(connection, "in_atomic_block", False),
            mock.patch("apps.core.utils.consistent_reads.transaction.atomic") as atomic,
            mock.patch.object(connection, "cursor", return_value=fake_cursor),
            consistent_reads(),
        ):
            pass

        # Assert
        atomic.assert_called_once_with()
        self.assertEqual(statements, ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"])
