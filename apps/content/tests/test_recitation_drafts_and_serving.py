"""B40: portal tools edit the draft; consumers read only the published version's rows."""

import json
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetVersion,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    RecitationVersionTrack,
    StatusChoice,
)
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.services.admin import asset_recitation_json_file_sync_service as sync_service
from apps.content.services.recitation_quality_resolution import find_quality_by_token, visible_asset_qualities
from apps.content.tasks import delete_recitation_track_files_task
from apps.content.tests.served_tracks import serve_quality, served_track
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.users.models import User


class DraftAndPublishedTracksTestBase(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            publisher=baker.make(Publisher),
            status=StatusChoice.READY,
            is_open_access=True,
            in_public_api=True,
            name="Drafts Recitation",
            slug="drafts-recitation",
            reciter=baker.make("content.Reciter", name="Drafts Reciter"),
            riwayah=baker.make("content.Riwayah", name="Drafts Riwayah"),
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.staff = User.objects.create_user(email="drafts@example.com", name="Staff", is_staff=True)

    def make_pair(self, surah: int = 1) -> tuple[RecitationSurahTrack, RecitationSurahTrack]:
        """A draft and a published row of one surah, each with its own timing."""
        audio = f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/{surah:03}-aaaaaaaaaaaa.mp3"
        published = served_track(asset=self.asset, quality=self.quality, surah_number=surah, audio_file=audio)
        RecitationAyahTiming.objects.create(track=published, ayah_key=f"{surah}:1", start_ms=0, end_ms=1000)
        draft = RecitationSurahTrack.objects.create(
            asset=self.asset, quality=self.quality, surah_number=surah, audio_file=audio
        )
        RecitationAyahTiming.objects.create(track=draft, ayah_key=f"{surah}:1", start_ms=0, end_ms=2000)
        return draft, published


class PortalEditsDraftTests(DraftAndPublishedTracksTestBase):
    def test_list_portal_tracks_where_draft_and_published_exist_should_list_the_draft_only(self):
        # Arrange
        draft, _published = self.make_pair()
        self.authenticate_user(self.staff)
        self.give_permission(self.staff, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(f"/portal/recitations/{self.asset.slug}/recitation-tracks/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([draft.id], [t["id"] for t in response.json()["results"]])

    def test_get_track_timings_where_track_is_published_should_404(self):
        # Arrange
        _draft, published = self.make_pair()
        self.authenticate_user(self.staff)
        self.give_permission(self.staff, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(f"/portal/recitation-tracks/{published.id}/timings/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("track_not_found", response.json()["error_name"])


class ConsumersReadPublishedTests(DraftAndPublishedTracksTestBase):
    def test_list_public_tracks_where_draft_differs_should_serve_the_published_timings(self):
        # Arrange
        self.make_pair()
        self.authenticate_client(baker.make("oauth2_provider.Application", client_type="confidential"))

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        results = response.json()["results"]
        self.assertEqual(1, len(results))
        self.assertEqual([1000], [a["end_ms"] for a in results[0]["ayahs_timings"]])

    def test_list_public_tracks_where_quality_only_has_drafts_should_serve_nothing(self):
        # Arrange
        RecitationSurahTrack.objects.create(asset=self.asset, quality=self.quality, surah_number=1, audio_file="d.mp3")
        self.authenticate_client(baker.make("oauth2_provider.Application", client_type="confidential"))

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], response.json()["results"])

    def test_visible_asset_qualities_where_quality_has_no_published_version_should_leave_it_out(self):
        # Arrange
        serve_quality(self.quality)
        unpublished = RecitationQuality.objects.create(asset=self.asset, name="Echo", name_en="Echo")

        # Act
        qualities = visible_asset_qualities(
            Asset.objects.prefetch_related("recitation_qualities").get(pk=self.asset.pk)
        )

        # Assert
        self.assertEqual([self.quality.id], [q.id for q in qualities])
        self.assertIsNone(find_quality_by_token(self.asset.id, unpublished.slug, require_visible=True))
        self.assertEqual(unpublished, find_quality_by_token(self.asset.id, unpublished.slug))

    def test_get_public_ayah_where_published_ayah_is_sliced_should_return_the_rows_slice_url(self):
        # Arrange
        _draft, published = self.make_pair()
        timing = published.ayah_timings.get()
        RecitationAyahTiming.objects.filter(pk=timing.pk).update(audio_file="uploads/x/001/ayah_001_abcdefabcdef.mp3")
        self.authenticate_client(baker.make("oauth2_provider.Application", client_type="confidential"))

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/1:1/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertTrue(response.json()["audio_url"].endswith("/media/uploads/x/001/ayah_001_abcdefabcdef.mp3"))
        self.assertEqual(1000, response.json()["duration_ms"])


class JsonExportTests(DraftAndPublishedTracksTestBase):
    def _payload(self) -> list[dict]:
        version = AssetVersion.objects.get(asset=self.asset, name=self.quality.slug)
        with version.file_url.open("rb") as f:
            return json.loads(f.read().decode())

    def test_sync_json_where_draft_differs_should_export_the_published_rows(self):
        # Arrange
        self.make_pair()

        # Act
        sync_service.sync_asset_recitations_json_file(self.asset.id, self.quality.id)

        # Assert
        self.assertEqual([[1000]], [[a["end_ms"] for a in t["ayahs_timings"]] for t in self._payload()])

    def test_sync_json_where_content_changed_should_purge_its_url_after_commit(self):
        # Arrange
        self.make_pair()

        # Act
        with patch.object(sync_service, "purge_cdn_urls") as purge, self.captureOnCommitCallbacks(execute=True):
            version, _ = sync_service.sync_asset_recitations_json_file(self.asset.id, self.quality.id)

        # Assert
        purge.assert_called_once()
        (urls,) = purge.call_args.args
        self.assertEqual(1, len(urls))
        self.assertTrue(urls[0].endswith(f"/media/{version.file_url.name}"))

    def test_sync_json_where_published_content_unchanged_should_not_rewrite_or_purge(self):
        # Arrange - a draft edit triggers a rebuild, but drafts are not in the export
        draft, _published = self.make_pair()
        first, _ = sync_service.sync_asset_recitations_json_file(self.asset.id, self.quality.id)
        updated_at = first.updated_at
        RecitationAyahTiming.objects.filter(track=draft).update(end_ms=3000)

        # Act
        with patch.object(sync_service, "purge_cdn_urls") as purge, self.captureOnCommitCallbacks(execute=True):
            second, _ = sync_service.sync_asset_recitations_json_file(self.asset.id, self.quality.id)

        # Assert
        purge.assert_not_called()
        second.refresh_from_db()
        self.assertEqual(updated_at, second.updated_at)


class SharedFilesTests(DraftAndPublishedTracksTestBase):
    def test_get_file_names_in_use_where_named_by_a_published_row_or_a_version_should_count_them(self):
        # Arrange
        _draft, published = self.make_pair()
        version = AssetVersion.objects.create(asset=self.asset, name="1.1", recitation_quality=self.quality)
        RecitationVersionTrack.objects.create(version=version, surah_number=2, audio_name="old/002.mp3")

        # Act
        in_use = RecitationTrackRepository().get_file_names_in_use(
            [published.audio_file.name, "old/002.mp3", "gone/003.mp3"]
        )

        # Assert
        self.assertEqual({published.audio_file.name, "old/002.mp3"}, in_use)

    def test_delete_draft_track_where_audio_is_shared_should_keep_the_file(self):
        # Arrange
        draft, published = self.make_pair()
        default_storage.save(published.audio_file.name, ContentFile(b"mp3"))

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            draft.delete()

        # Assert
        self.assertTrue(default_storage.exists(published.audio_file.name))

    def test_delete_track_where_audio_is_named_by_no_one_should_delete_the_file_after_commit(self):
        # Arrange
        name = f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/009-bbbbbbbbbbbb.mp3"
        default_storage.save(name, ContentFile(b"mp3"))
        track = RecitationSurahTrack.objects.create(
            asset=self.asset, quality=self.quality, surah_number=9, audio_file=name
        )

        # Act
        with (
            patch.object(
                delete_recitation_track_files_task, "delay", side_effect=delete_recitation_track_files_task
            ) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            track.delete()

        # Assert
        delay.assert_called_once_with([name])
        self.assertFalse(default_storage.exists(name))

    def test_delete_tracks_where_many_deleted_in_one_transaction_should_queue_one_cleanup(self):
        # Arrange
        for surah in (1, 2, 3):
            self.make_pair(surah)

        # Act
        with (
            patch.object(delete_recitation_track_files_task, "delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            RecitationSurahTrack.objects.filter(asset=self.asset).delete()

        # Assert
        delay.assert_called_once()
        self.assertEqual(3, len(delay.call_args.args[0]))


class UnpublishedRecitationsHiddenFromListsTests(DraftAndPublishedTracksTestBase):
    """B40-248: a recitation with nothing published stays off consumer lists until its first publish."""

    def setUp(self):
        super().setUp()
        self.asset.in_tenants = True
        self.asset.in_gallery = True
        self.asset.save(update_fields=["in_tenants", "in_gallery"])
        RecitationSurahTrack.objects.create(asset=self.asset, quality=self.quality, surah_number=1)

    def listed_ids(self) -> dict[str, list[int]]:
        self.authenticate_client(baker.make("oauth2_provider.Application", client_type="confidential"))
        public = self.client.get("/recitations/")
        self.authenticate_user(self.staff)
        gallery = self.client.get("/cms-api/recitations/")
        assets = self.client.get("/cms-api/assets/", {"category": "recitation"})
        for response in (public, gallery, assets):
            self.assertEqual(200, response.status_code, response.content)
        return {
            "public": [r["id"] for r in public.json()["results"]],
            "gallery": [r["id"] for r in gallery.json()["results"]],
            "assets": [a["id"] for a in assets.json()["results"]],
        }

    def test_list_recitations_where_nothing_published_should_leave_the_recitation_out(self):
        # Act
        ids = self.listed_ids()

        # Assert
        self.assertNotIn(self.asset.id, ids["public"])
        self.assertNotIn(self.asset.id, ids["gallery"])
        self.assertNotIn(self.asset.id, ids["assets"])

    def test_list_recitations_where_a_visible_quality_is_published_should_list_it(self):
        # Arrange
        serve_quality(self.quality)

        # Act
        ids = self.listed_ids()

        # Assert
        self.assertIn(self.asset.id, ids["public"])
        self.assertIn(self.asset.id, ids["gallery"])
        self.assertIn(self.asset.id, ids["assets"])

    def test_list_recitations_where_only_a_hidden_quality_is_published_should_leave_it_out(self):
        # Arrange
        serve_quality(self.quality)
        self.quality.is_visible = False
        self.quality.save(update_fields=["is_visible"])

        # Act
        ids = self.listed_ids()

        # Assert
        self.assertNotIn(self.asset.id, ids["public"])
