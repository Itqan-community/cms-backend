"""A quality's recitations JSON export is served only while apps get the quality: visible and
published (B40's served_recitation_q). Hiding or unpublishing it withdraws the export; showing
or publishing it again rebuilds it. Generated qualities follow their source (B43)."""

import contextlib
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.admin.sites import site
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.test import RequestFactory

from apps.content import tasks
from apps.content.models import Asset, AssetVersion, RecitationQuality, StatusChoice, StorageDeletion
from apps.content.repositories.storage_deletion import StorageDeletionRepository
from apps.content.services.admin import asset_recitation_json_file_sync_service
from apps.content.services.admin.asset_recitation_json_file_sync_service import (
    delete_withdrawn_export,
    purge_cdn_urls,
    sync_asset_recitations_json_file,
    withdraw_unserved_recitation_exports,
)
from apps.content.services.recitation_quality import RecitationQualityService
from apps.content.services.recitation_version import RecitationVersionService
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.tests.base import BaseTestCase


class RecitationExportWithdrawalTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.echo = RecitationQuality.objects.create(asset=self.asset, name="With echo", name_en="With echo")
        self.make_track(1, quality=self.echo)
        with self.captureOnCommitCallbacks(execute=True):
            self.create_and_publish(self.echo)
        self.echo.refresh_from_db()

    def export(self, quality: RecitationQuality) -> AssetVersion:
        return AssetVersion.objects.get(asset=self.asset, name=quality.slug, recitation_quality__isnull=True)

    def set_visible(self, quality: RecitationQuality, visible: bool) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            RecitationQualityService().update_quality(
                asset_id=self.asset.id, quality_slug=quality.slug, fields={"is_visible": visible}
            )

    def test_sync_where_quality_published_and_visible_should_serve_the_export(self):
        # Act
        version, _ = sync_asset_recitations_json_file(self.asset.id, self.echo.id)

        # Assert
        self.assertTrue(version.file_url)
        self.assertTrue(default_storage.exists(version.file_url.name))
        self.assertEqual(version, self.asset.get_published_version())

    def test_update_quality_where_hidden_should_withdraw_its_export_and_purge_it(self):
        # Arrange
        name = self.export(self.echo).file_url.name
        self.assertTrue(default_storage.exists(name))

        # Act
        with patch.object(asset_recitation_json_file_sync_service, purge_cdn_urls.__name__) as purge:
            self.set_visible(self.echo, False)

        # Assert
        export = self.export(self.echo)
        self.assertFalse(export.file_url)
        self.assertEqual(0, export.size_bytes)
        self.assertFalse(default_storage.exists(name))
        purge.assert_called_once()
        self.assertTrue(purge.call_args.args[0][0].endswith(name))

    def test_update_quality_where_shown_again_should_rebuild_its_export(self):
        # Arrange
        self.set_visible(self.echo, False)

        # Act
        self.set_visible(self.echo, True)

        # Assert
        export = self.export(self.echo)
        self.assertTrue(export.file_url)
        self.assertTrue(default_storage.exists(export.file_url.name))
        self.assertGreater(export.size_bytes, 0)

    def test_get_published_version_where_newest_export_withdrawn_should_serve_another_quality(self):
        # Arrange: the default quality's export is older than the echo quality's.
        self.make_track(1)
        with self.captureOnCommitCallbacks(execute=True):
            self.create_and_publish()
        default_export = self.export(self.quality)
        AssetVersion.objects.filter(pk=default_export.pk).update(created_at=self.export(self.echo).created_at)
        AssetVersion.objects.filter(pk=self.export(self.echo).pk).update(
            created_at=self.export(self.echo).created_at.replace(year=2099)
        )
        self.assertEqual(self.export(self.echo), self.asset.get_published_version())

        # Act
        self.set_visible(self.echo, False)

        # Assert
        self.assertEqual(default_export, self.asset.get_published_version())

    def test_unpublish_should_withdraw_the_export(self):
        # Act
        with self.captureOnCommitCallbacks(execute=True):
            RecitationVersionService().unpublish(self.echo, user=self.user, reason="Wrong reciter")

        # Assert
        self.assertFalse(self.export(self.echo).file_url)

    def test_update_quality_where_source_hidden_should_withdraw_its_generated_qualities_exports(self):
        # Arrange: a 64 kbps copy served with the source's version.
        copy = RecitationQuality.objects.create(
            asset=self.asset,
            name="64 kbps",
            name_en="64 kbps",
            generated_from=self.echo,
            generated_bitrate_kbps=64,
        )
        RecitationQuality.objects.filter(pk=copy.pk).update(published_version=self.echo.published_version)
        sync_asset_recitations_json_file(self.asset.id, copy.id)
        self.assertTrue(self.export(copy).file_url)

        # Act
        self.set_visible(self.echo, False)

        # Assert
        self.assertFalse(self.export(copy).file_url)

        # Act
        self.set_visible(self.echo, True)

        # Assert
        self.assertTrue(self.export(copy).file_url)

    def test_delete_quality_should_withdraw_its_export(self):
        # Arrange
        name = self.export(self.echo).file_url.name

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            RecitationQualityService().delete_quality(asset_id=self.asset.id, quality_slug=self.echo.slug)

        # Assert
        self.assertFalse(self.export(self.echo).file_url)
        self.assertFalse(default_storage.exists(name))

    def test_gallery_download_where_newest_export_withdrawn_should_link_the_served_qualitys_export(self):
        # Arrange: the default quality is published too; the echo quality's export is the newest.
        self.make_track(1)
        with self.captureOnCommitCallbacks(execute=True):
            self.create_and_publish()
        Asset.objects.filter(pk=self.asset.pk).update(in_gallery=True)
        self.asset.languages.update(status=StatusChoice.READY)
        echo_export = self.export(self.echo)
        AssetVersion.objects.filter(pk=echo_export.pk).update(created_at=echo_export.created_at.replace(year=2099))
        self.set_visible(self.echo, False)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIn(f"_{self.quality.slug}_recitations", response.json()["download_url"])

    def test_withdraw_unserved_recitation_exports_should_withdraw_only_exports_of_unserved_qualities(self):
        # Arrange: written before hiding withdrew exports; plus a legacy row matching no quality.
        RecitationQuality.objects.filter(pk=self.echo.pk).update(is_visible=False)
        legacy = AssetVersion.objects.create(
            asset=self.asset, name="legacy", file_url=ContentFile(b"[]", name="legacy.json")
        )

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            call_command("withdraw_unserved_recitation_exports", stdout=StringIO())

        # Assert
        self.assertFalse(self.export(self.echo).file_url)
        legacy.refresh_from_db()
        self.assertTrue(legacy.file_url)

    def test_admin_save_where_quality_hidden_should_withdraw_its_export(self):
        # Arrange
        request = RequestFactory().post("/")
        request.user = self.user
        self.echo.is_visible = False

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            site._registry[RecitationQuality].save_model(
                request, self.echo, SimpleNamespace(changed_data=["is_visible"]), change=True
            )

        # Assert
        self.assertFalse(self.export(self.echo).file_url)

    def test_withdraw_should_purge_the_url_only_after_the_file_is_deleted(self):
        # Arrange
        calls = Mock()
        name = self.export(self.echo).file_url.name
        delete = default_storage.delete

        # Act
        with (
            patch.object(default_storage, "delete", side_effect=lambda n: (calls.delete(n), delete(n))),
            patch.object(asset_recitation_json_file_sync_service, purge_cdn_urls.__name__, side_effect=calls.purge),
        ):
            self.set_visible(self.echo, False)

        # Assert
        self.assertEqual(["delete", "purge"], [c[0] for c in calls.mock_calls])
        self.assertEqual(name, calls.mock_calls[0].args[0])
        self.assertFalse(default_storage.exists(name))

    def test_withdraw_where_deletion_only_queued_should_not_purge_yet(self):
        # Act: the worker hasn't deleted the file yet.
        with (
            patch.object(tasks.delete_withdrawn_export_task, "delay"),
            patch.object(tasks.delete_storage_files_task, "delay"),
            patch.object(asset_recitation_json_file_sync_service, purge_cdn_urls.__name__) as purge,
        ):
            self.set_visible(self.echo, False)

        # Assert: purged now, the edge could fill again from the file still in storage.
        purge.assert_not_called()

    def test_withdraw_where_delete_fails_should_not_purge(self):
        # Act
        with (
            patch.object(default_storage, "delete", side_effect=OSError("storage down")),
            patch.object(asset_recitation_json_file_sync_service, purge_cdn_urls.__name__) as purge,
            contextlib.suppress(OSError),
        ):
            self.set_visible(self.echo, False)

        # Assert
        purge.assert_not_called()

    def test_delete_withdrawn_export_where_written_again_meanwhile_should_keep_the_file(self):
        # Arrange: the quality was shown again and its export written under the same name.
        name = self.export(self.echo).file_url.name

        # Act
        with patch.object(asset_recitation_json_file_sync_service, purge_cdn_urls.__name__) as purge:
            deleted = delete_withdrawn_export(name)

        # Assert
        self.assertFalse(deleted)
        self.assertTrue(default_storage.exists(name))
        purge.assert_not_called()

    def test_withdraw_where_delete_fails_should_keep_the_deletion_pending(self):
        # Arrange
        name = self.export(self.echo).file_url.name

        # Act
        with (
            patch.object(default_storage, "delete", side_effect=OSError("storage down")),
            patch.object(tasks.delete_withdrawn_export_task, "retry", side_effect=OSError("no retry")),
            contextlib.suppress(OSError),
        ):
            self.set_visible(self.echo, False)

        # Assert: the daily cleanup deletes it then.
        self.assertTrue(StorageDeletion.objects.filter(name=name).exists())
        self.assertTrue(default_storage.exists(name))

    def test_withdraw_where_deleted_should_leave_nothing_pending(self):
        # Arrange
        name = self.export(self.echo).file_url.name

        # Act
        self.set_visible(self.echo, False)

        # Assert
        self.assertFalse(StorageDeletion.objects.filter(name=name).exists())

    def test_delete_withdrawn_export_task_where_delete_fails_should_retry(self):
        # Arrange: withdrawn (no row names the file any more).
        name = self.export(self.echo).file_url.name
        AssetVersion.objects.filter(file_url=name).update(file_url="")

        # Act
        with (
            patch.object(default_storage, "delete", side_effect=OSError("storage down")),
            patch.object(tasks.delete_withdrawn_export_task, "retry", side_effect=RuntimeError("retried")) as retry,
            self.assertRaises(RuntimeError),
        ):
            tasks.delete_withdrawn_export_task.apply(args=[name]).get()

        # Assert
        retry.assert_called_once()

    def test_delete_expired_storage_files_where_a_withdrawn_export_is_due_should_delete_and_purge_it(self):
        # Arrange: a withdrawal whose deletion failed.
        name = self.export(self.echo).file_url.name
        AssetVersion.objects.filter(file_url=name).update(file_url="")
        StorageDeletionRepository().defer([name], keep_for=timedelta(0))

        # Act
        with patch.object(asset_recitation_json_file_sync_service, purge_cdn_urls.__name__) as purge:
            tasks.delete_expired_storage_files_task()

        # Assert
        self.assertFalse(default_storage.exists(name))
        self.assertFalse(StorageDeletion.objects.filter(name=name).exists())
        purge.assert_called_once()
        self.assertTrue(purge.call_args.args[0][0].endswith(name))

    def test_delete_expired_storage_files_where_export_written_again_should_keep_it(self):
        # Arrange: due for deletion, but the quality was shown again and its export rewritten.
        name = self.export(self.echo).file_url.name
        StorageDeletionRepository().defer([name], keep_for=timedelta(0))

        # Act
        with patch.object(asset_recitation_json_file_sync_service, purge_cdn_urls.__name__) as purge:
            tasks.delete_expired_storage_files_task()

        # Assert
        self.assertTrue(default_storage.exists(name))
        purge.assert_not_called()

    def test_withdraw_unserved_recitation_exports_where_quality_shown_meanwhile_should_keep_its_export(self):
        # Arrange: selected while hidden, then shown again (and its export kept) before its turn.
        RecitationQuality.objects.filter(pk=self.echo.pk).update(is_visible=False)
        lock = asset_recitation_json_file_sync_service.lock_quality_for_export

        def shown_first(quality_id):
            RecitationQuality.objects.filter(pk=quality_id).update(is_visible=True)
            return lock(quality_id)

        # Act
        with (
            patch.object(asset_recitation_json_file_sync_service, "lock_quality_for_export", side_effect=shown_first),
            self.captureOnCommitCallbacks(execute=True),
        ):
            withdrawn = withdraw_unserved_recitation_exports()

        # Assert
        self.assertEqual(0, withdrawn)
        self.assertTrue(self.export(self.echo).file_url)
