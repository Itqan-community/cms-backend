"""The recitations-JSON rebuild after a timing save runs as its own retrying task."""

from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import Asset, CategoryChoice, RecitationQuality, Reciter, Riwayah
from apps.content.services.admin import asset_recitation_json_file_sync_service as sync_service
from apps.content.services.admin.asset_recitation_json_file_sync_service import sync_asset_recitations_json_file
from apps.content.tasks import sync_recitations_json_task
from apps.core.tests.base import BaseTestCase


class SyncRecitationsJsonTaskTest(BaseTestCase):
    def setUp(self) -> None:
        self.asset = baker.make(
            Asset,
            name="test",
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Test Reciter", slug="test-reciter"),
            riwayah=baker.make(Riwayah, name="Test Riwayah"),
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)

    def test_sync_recitations_json_task_where_called_should_rebuild_under_the_quality_row_lock(self):
        # Arrange (two saves on one quality must not rebuild concurrently)
        kwargs = {"asset_id": self.asset.id, "quality_id": self.quality.id}

        # Act
        with (
            patch.object(sync_service, sync_asset_recitations_json_file.__name__) as sync,
            CaptureQueriesContext(connection) as queries,
        ):
            result = sync_recitations_json_task.apply(kwargs=kwargs)

        # Assert
        self.assertTrue(result.successful(), result.result)
        sync.assert_called_once_with(asset_id=self.asset.id, quality_id=self.quality.id)
        locks = [q["sql"] for q in queries.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        self.assertTrue(any("content_recitationquality" in sql for sql in locks), locks)

    def test_sync_recitations_json_task_where_storage_fails_once_should_retry_and_succeed(self):
        # Arrange
        kwargs = {"asset_id": self.asset.id, "quality_id": self.quality.id}

        # Act
        with patch.object(
            sync_service, sync_asset_recitations_json_file.__name__, side_effect=[RuntimeError("r2 down"), None]
        ) as sync:
            result = sync_recitations_json_task.apply(kwargs=kwargs, throw=False)

        # Assert (eager retries run inline)
        self.assertTrue(result.successful(), result.result)
        self.assertEqual(2, sync.call_count)

    def test_sync_recitations_json_task_where_declared_should_retry_any_failure_with_backoff(self):
        # Arrange (eager mode runs only one inline retry, so the policy itself is pinned here)
        task = sync_recitations_json_task

        # Act
        policy = (task.autoretry_for, task.max_retries, task.retry_backoff, task.retry_backoff_max, task.retry_jitter)

        # Assert
        self.assertEqual(((Exception,), 5, 30, 600, True), policy)
