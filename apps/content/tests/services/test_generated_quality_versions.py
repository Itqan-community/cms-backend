"""Generated (lower-bitrate) qualities follow their source quality's versions (B43 on B40).

Copies are made from the draft upload as drafts, frozen into a version named like the source's
when it is created, published and unpublished with it; apps only ever get published copies.
"""

from __future__ import annotations

from unittest.mock import patch

from django.core.cache import cache as django_cache
from oauth2_provider.models import Application

from apps.content.models import AssetVersion, RecitationAyahTiming, RecitationQuality, RecitationSurahTrack
from apps.content.services.admin import audio_probe as audio_probe_module
from apps.content.services.admin.recitation_quality_generation_service import RecitationQualityGenerationService
from apps.content.services.recitation_version import RecitationVersionService
from apps.content.tests.services.test_recitation_quality_generation_service import _fake_ffmpeg
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.ninja_utils.errors import ItqanError
from apps.core.tests.base import BaseTestCase


class GeneratedQualityVersionsTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        django_cache.clear()
        self.make_recitation()
        self.service = RecitationVersionService()
        self.app = Application.objects.create(
            user=self.user, name="GenQ Versions App", client_type="confidential", authorization_grant_type="password"
        )

    def upload_with_copy(self, surah_number: int = 1, audio: bytes = b"source-mp3") -> RecitationSurahTrack:
        """A draft upload whose 64 kbps copy the generation job made."""
        track = self.make_track(surah_number, audio=audio)
        RecitationSurahTrack.objects.filter(pk=track.pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.PENDING, generation_bitrates_kbps=[64]
        )
        with (
            patch.object(audio_probe_module.subprocess, "run", side_effect=_fake_ffmpeg()),
            self.captureOnCommitCallbacks(execute=False),
        ):
            RecitationQualityGenerationService().generate_for_track(track.id)
        return track

    @property
    def generated(self) -> RecitationQuality:
        return RecitationQuality.objects.get(generated_from=self.quality)

    def served(self, quality: RecitationQuality) -> list[dict] | None:
        """The public tracks of ``quality``, or None when apps don't get it."""
        django_cache.clear()
        self.authenticate_client(self.app)
        response = self.client.get(f"/recitations/{self.asset.id}/?quality={quality.slug}")
        if response.status_code == 404:
            return None
        self.assertEqual(200, response.status_code, response.content)
        return response.json()["results"]

    def publish(self, version: AssetVersion, **kwargs) -> AssetVersion:
        with self.captureOnCommitCallbacks(execute=False):
            return self.service.publish(version, user=self.user, **kwargs)

    def test_draft_upload_should_be_copied_as_a_draft_and_served_only_once_the_source_is_published(self):
        # Arrange
        self.upload_with_copy()
        copy = RecitationSurahTrack.objects.get(quality=self.generated)

        # Assert: the copy is a draft under its own key, and apps don't get it.
        self.assertFalse(copy.is_published)
        self.assertNotEqual(copy.audio_file.name.rsplit("/", 1)[-1], "001.mp3")
        self.assertIsNone(self.served(self.generated))

        # Act
        version = self.create_approved()
        self.publish(version)

        # Assert
        generated = self.generated
        self.assertEqual(version.name, generated.published_version.name)
        rows = self.served(generated)
        self.assertEqual([1], [r["surah_number"] for r in rows])
        self.assertTrue(rows[0]["generated"])
        self.assertEqual(64, rows[0]["bitrate_kbps"])
        self.assertTrue(rows[0]["audio_url"].endswith(copy.audio_file.name))
        self.assertEqual(["1:1", "1:2"], [t["ayah_key"] for t in rows[0]["ayahs_timings"]])
        self.assertFalse(self.served(self.quality)[0]["generated"])

    def test_unpublish_source_should_stop_serving_its_copies(self):
        # Arrange
        self.upload_with_copy()
        self.publish(self.create_approved())

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self.service.unpublish(self.quality, user=self.user, reason="Wrong reciter")

        # Assert
        generated = self.generated
        self.assertIsNone(generated.published_version_id)
        self.assertEqual("Wrong reciter", AssetVersion.objects.get(recitation_quality=generated).withdrawal_reason)
        self.assertIsNone(self.served(generated))
        self.assertFalse(RecitationSurahTrack.objects.filter(quality=generated, is_published=True).exists())

    def test_publish_source_again_after_unpublish_should_serve_the_copies_again(self):
        # Arrange
        self.upload_with_copy()
        version = self.create_approved()
        self.publish(version)
        with self.captureOnCommitCallbacks(execute=False):
            self.service.unpublish(self.quality, user=self.user, reason="Oops")

        # Act
        self.publish(version)

        # Assert
        self.assertEqual(1, len(self.served(self.generated)))

    def test_create_where_copies_still_being_made_should_raise_generation_in_progress(self):
        # Arrange
        track = self.make_track(1)
        RecitationSurahTrack.objects.filter(pk=track.pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.PENDING, generation_bitrates_kbps=[64]
        )

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.create(self.quality, user=self.user)
        self.assertEqual("generation_in_progress", ctx.exception.error_name)

    def test_create_where_timing_sync_never_ran_should_freeze_the_copies_with_the_sources_timings(self):
        # Arrange: a timing edit whose sync task was lost (broker down) left the copy behind.
        track = self.upload_with_copy()
        RecitationAyahTiming.objects.filter(track=track, ayah_key="1:2").update(start_ms=1500, end_ms=2500)

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self.service.create(self.quality, user=self.user)

        # Assert
        copy = RecitationSurahTrack.objects.get(quality=self.generated, is_published=False)
        self.assertEqual(
            (1500, 2500),
            RecitationAyahTiming.objects.filter(track=copy, ayah_key="1:2").values_list("start_ms", "end_ms").get(),
        )

    def test_create_where_copies_already_in_step_should_not_copy_timings_again(self):
        # Arrange
        self.upload_with_copy()

        # Act
        with patch(
            "apps.content.repositories.recitation_generated_track.RecitationGeneratedTrackRepository.copy_timings"
        ) as copy_timings:
            self.service.create(self.quality, user=self.user)

        # Assert
        copy_timings.assert_not_called()

    def test_restore_where_copies_still_being_made_should_raise_generation_in_progress(self):
        # Arrange: the restore would first save the draft as a version, which needs the copies.
        self.upload_with_copy()
        first = self.create_approved()
        track = self.make_track(2)
        RecitationSurahTrack.objects.filter(pk=track.pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.PENDING, generation_bitrates_kbps=[64]
        )

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.restore(first, user=self.user)
        self.assertEqual("generation_in_progress", ctx.exception.error_name)

    def test_create_should_freeze_the_copies_into_a_version_of_the_same_name_needing_no_review(self):
        # Arrange
        self.upload_with_copy()

        # Act
        version = self.service.create(self.quality, user=self.user)

        # Assert
        mirrored = AssetVersion.objects.get(recitation_quality=self.generated)
        self.assertEqual(version.name, mirrored.name)
        self.assertEqual(1, mirrored.recitation_tracks.count())
        self.assertFalse(mirrored.changes.exists())

    def test_create_where_only_copies_changed_should_make_a_version_that_publishes_them(self):
        # Arrange: 1.0 is published without copies; copies are generated for it afterwards.
        track = self.make_track(1)
        self.publish(self.create_approved())
        self.assertFalse(self.service.copies_changed(self.quality))
        self.upload_with_copy_from(track)
        self.assertTrue(self.service.copies_changed(self.quality))

        # Act
        version = self.service.create(self.quality, user=self.user)
        self.publish(version)

        # Assert
        self.assertEqual([], self.service.changes(version))
        self.assertEqual(1, len(self.served(self.generated)))
        self.assertFalse(self.service.copies_changed(self.quality))

    def test_version_actions_on_a_generated_quality_should_raise_generated_quality_read_only(self):
        # Arrange
        self.upload_with_copy()
        version = self.create_approved()
        mirrored = AssetVersion.objects.get(recitation_quality=self.generated)

        # Act / Assert
        for action in (
            lambda: self.service.create(self.generated, user=self.user),
            lambda: self.service.publish(mirrored, user=self.user),
            lambda: self.service.unpublish(self.generated, user=self.user, reason="x"),
            lambda: self.service.restore(mirrored, user=self.user),
            lambda: self.service.delete(mirrored),
        ):
            with self.subTest(action=action), self.assertRaises(ItqanError) as ctx:
                action()
            self.assertEqual("generated_quality_read_only", ctx.exception.error_name)
        self.assertIsNotNone(version)

    def test_publish_where_generated_quality_postdates_the_version_should_unpublish_it(self):
        # Arrange: 1.0 has no copy; 1.1 does; going back to 1.0 can't serve 1.1's copy.
        self.make_track(2)
        old = self.create_approved()
        self.upload_with_copy(1)
        new = self.create_approved()
        self.publish(new)
        self.assertIsNotNone(self.served(self.generated))

        # Act
        self.publish(old, reason="Back to 1.0")

        # Assert
        self.assertIsNone(self.generated.published_version_id)
        self.assertIsNone(self.served(self.generated))

    def test_delete_source_version_should_delete_the_copies_version_of_the_same_name(self):
        # Arrange
        self.upload_with_copy()
        version = self.create_approved()

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self.service.delete(version)

        # Assert
        self.assertFalse(AssetVersion.objects.filter(recitation_quality=self.generated).exists())

    def test_restore_source_with_other_audio_should_drop_stale_copies_and_queue_new_ones(self):
        # Arrange
        track = self.upload_with_copy()
        self.publish(self.create_approved())
        self.replace_audio(track, b"other-audio")
        RecitationSurahTrack.objects.filter(quality=self.generated, is_published=False).delete()
        self.upload_with_copy_from(track)
        first = AssetVersion.objects.get(recitation_quality=self.quality, name="1.0")
        stale_copy = RecitationSurahTrack.objects.get(quality=self.generated, is_published=False)

        # Act
        with (
            patch("apps.content.services.admin.recitation_quality_generation_service.dispatch_generation") as dispatch,
            self.captureOnCommitCallbacks(execute=True),
            patch("apps.content.tasks.delete_recitation_track_files_task.delay"),
            patch("apps.content.tasks.compute_track_waveform_peaks_task.delay"),
        ):
            self.service.restore(first, user=self.user)

        # Assert
        self.assertFalse(RecitationSurahTrack.objects.filter(pk=stale_copy.pk).exists())
        track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.PENDING, track.generation_status)
        self.assertEqual([64], track.generation_bitrates_kbps)
        dispatch.assert_called_once_with(track.id)

    def test_restore_other_audio_during_the_first_generation_job_should_queue_a_job_for_the_restored_audio(self):
        # Arrange: 1.0 and 2.0 hold different audio; the draft matches 2.0 and its first copy job
        # (no generated quality exists yet) is running when 1.0 is restored.
        track = self.make_track(1, audio=b"audio-a")
        first = self.create_approved()
        self.replace_audio(track, b"audio-b")
        self.create_approved()
        RecitationSurahTrack.objects.filter(pk=track.pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.RUNNING, generation_bitrates_kbps=[64]
        )

        # Act
        with (
            patch("apps.content.services.admin.recitation_quality_generation_service.dispatch_generation") as dispatch,
            patch("apps.content.tasks.delete_recitation_track_files_task.delay"),
            patch("apps.content.tasks.compute_track_waveform_peaks_task.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.restore(first, user=self.user)

        # Assert: the running job (for the replaced audio) will store nothing; a new one takes over.
        track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.PENDING, track.generation_status)
        self.assertEqual([64], track.generation_bitrates_kbps)
        dispatch.assert_called_once_with(track.id)

    def upload_with_copy_from(self, track: RecitationSurahTrack) -> None:
        RecitationSurahTrack.objects.filter(pk=track.pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.PENDING, generation_bitrates_kbps=[64]
        )
        with (
            patch.object(audio_probe_module.subprocess, "run", side_effect=_fake_ffmpeg()),
            self.captureOnCommitCallbacks(execute=False),
        ):
            RecitationQualityGenerationService().generate_for_track(track.id)
