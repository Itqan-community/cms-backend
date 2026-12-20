import io
import json
import zipfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationWordTiming,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.content.services.admin.asset_recitation_ayah_timestamps_upload_service import (
    bulk_upload_recitation_ayah_timestamps,
)
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.users.models import User

SHA = "a" * 64


class QualityTimingExportAPITest(BaseTestCase):
    """GET recitations/{slug}/qualities/{quality_slug}/timings/export/?level=..."""

    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create_user(email="export-staff@example.com", name="Staff", is_staff=True)
        qiraah = baker.make(Qiraah, name="Asim")
        self.asset = baker.make(
            Asset,
            publisher=baker.make(Publisher, name="Export Publisher"),
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="R", slug="r-export"),
            qiraah=qiraah,
            riwayah=baker.make(Riwayah, name="Hafs", qiraah=qiraah),
            name="Export Recitation",
            slug="export-recitation",
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.track = self._track(1)
        for number, (start, end) in enumerate(((0, 2_000), (2_000, 4_500)), start=1):
            baker.make(RecitationAyahTiming, track=self.track, ayah_key=f"1:{number}", start_ms=start, end_ms=end)
        RecitationSentenceTiming.objects.create(
            track=self.track, index=1, start_ayah=1, end_ayah=2, text="جملة", start_ms=0, end_ms=4_500
        )
        # ``order`` counts within each ayah, as the upload stores it. Ayah 1's words have the
        # known positions a v1 upload stores; ayah 2's are unknown, as a v2 upload leaves them.
        for ayah, order, position, text, start, end, repetition in (
            (1, 1, 1, "بسم", 0, 900, ""),
            (1, 2, 2, "الله", 900, 2_000, ""),
            (2, 1, None, "الحمد", 2_000, 3_000, ""),
            (2, 2, None, "الحمد", 3_000, 4_500, "waqf_ibtida"),
        ):
            RecitationWordTiming.objects.create(
                track=self.track,
                ayah_key=f"1:{ayah}",
                order=order,
                position=position,
                text=text,
                start_ms=start,
                end_ms=end,
                confidence=0.9,
                repetition_type=repetition,
            )
        RecitationTimingSource.objects.create(
            track=self.track, format_version=2, audio_sha256=SHA, audio_file="orig_001.wav", made_by="munajjam"
        )
        # A surah without timings is left out of the export.
        self._track(2)

    def _track(self, surah_number: int, **fields) -> RecitationSurahTrack:
        return baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=self.quality,
            surah_number=surah_number,
            duration_ms=5_000,
            audio_file=f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/{surah_number:03}.mp3",
            **fields,
        )

    def _url(self, level: str | None = None, quality_slug: str | None = None, slug: str | None = None) -> str:
        url = f"/portal/recitations/{slug or self.asset.slug}/qualities/{quality_slug or self.quality.slug}/timings/export/"
        return f"{url}?level={level}" if level else url

    def _get(self, *args, **kwargs):
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        return self.client.get(self._url(*args, **kwargs))

    @staticmethod
    def _files(response) -> dict[str, dict]:
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            return {name: json.loads(archive.read(name)) for name in archive.namelist()}

    def test_export_timings_where_level_ayah_should_return_ayahs_only_and_a_manifest(self):
        # Act
        response = self._get("ayah")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("application/zip", response["Content-Type"])
        self.assertIn("export-recitation_", response["Content-Disposition"])
        self.assertIn("_ayah_timings.zip", response["Content-Disposition"])
        files = self._files(response)
        self.assertEqual({"001_الفاتحة.json", "khatmah_manifest.json"}, set(files))
        surah = files["001_الفاتحة.json"]
        self.assertEqual(2, surah["format_version"])
        self.assertEqual(1, surah["surah_number"])
        self.assertEqual("second", surah["time_unit"])
        self.assertEqual(SHA, surah["audio_sha256"])
        self.assertEqual("orig_001.wav", surah["audio_file"])
        self.assertEqual("munajjam", surah["made_by"])
        self.assertNotIn("method", surah)  # never stored, so not made up
        self.assertEqual(64, len(surah["fanar_revision"]))
        self.assertEqual(
            [(1, 0.0, 2.0), (2, 2.0, 4.5)], [(a["ayah_number"], a["start"], a["end"]) for a in surah["ayahs"]]
        )
        self.assertTrue(all(a["words"] == [] for a in surah["ayahs"]))
        self.assertEqual([], surah["breath_groups"])
        manifest = files["khatmah_manifest.json"]
        self.assertEqual(1, manifest["total_files"])
        self.assertEqual("001_الفاتحة.json", manifest["items"][0]["json_file"])
        self.assertEqual(SHA, manifest["items"][0]["audio_sha256"])

    def test_export_timings_where_level_sentence_should_add_breath_groups_without_words(self):
        # Act
        response = self._get("sentence")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        surah = self._files(response)["001_الفاتحة.json"]
        self.assertEqual(1, surah["total_breath_groups"])
        group = surah["breath_groups"][0]
        self.assertEqual([1, 2], group["ayah_numbers"])
        self.assertEqual((0.0, 4.5), (group["start_time"], group["end_time"]))
        self.assertEqual([], group["words"])
        self.assertTrue(all(a["words"] == [] for a in surah["ayahs"]))

    def test_export_timings_where_level_word_should_add_words_with_repetitions(self):
        # Act
        response = self._get("word")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        surah = self._files(response)["001_الفاتحة.json"]
        self.assertEqual(["بسم", "الله"], [w["word"] for w in surah["ayahs"][0]["words"]])
        self.assertEqual([1, 2], [w["fanar_position"] for w in surah["ayahs"][0]["words"]])
        self.assertEqual([1, 2], [w["fanar_order"] for w in surah["ayahs"][1]["words"]])
        repeated = surah["ayahs"][1]["words"][1]
        self.assertNotIn("fanar_position", repeated)
        self.assertTrue(repeated["is_repetition"])
        self.assertEqual("waqf_ibtida", repeated["repetition_type"])
        self.assertEqual(4, len(surah["breath_groups"][0]["words"]))

    def test_export_timings_where_file_uploaded_again_should_keep_the_same_timings(self):
        # Arrange
        files = self._files(self._get("word"))
        before = list(
            RecitationWordTiming.objects.filter(track=self.track)
            .order_by("ayah_key", "order")
            .values_list("ayah_key", "order", "position", "text", "start_ms", "end_ms", "repetition_type")
        )
        upload = SimpleUploadedFile(
            "001.json", json.dumps(files["001_الفاتحة.json"], ensure_ascii=False).encode(), "application/json"
        )

        # Act
        result = bulk_upload_recitation_ayah_timestamps(self.asset.id, [upload], quality_id=self.quality.id)

        # Assert
        self.assertEqual([], result["file_errors"])
        self.assertEqual(0, result["created_total"] + result["updated_total"])
        after = list(
            RecitationWordTiming.objects.filter(track=self.track)
            .order_by("ayah_key", "order")
            .values_list("ayah_key", "order", "position", "text", "start_ms", "end_ms", "repetition_type")
        )
        self.assertEqual(before, after)
        self.assertEqual(1, RecitationSentenceTiming.objects.filter(track=self.track).count())

    def test_export_timings_where_timings_saved_after_download_should_refuse_the_upload(self):
        # Arrange
        files = self._files(self._get("ayah"))
        # Someone saves a word in the timing editor after the download.
        RecitationWordTiming.objects.filter(track=self.track, ayah_key="1:1", order=1).update(end_ms=950)
        files["001_الفاتحة.json"]["ayahs"][0]["end"] = 1.5
        upload = SimpleUploadedFile(
            "001.json", json.dumps(files["001_الفاتحة.json"], ensure_ascii=False).encode(), "application/json"
        )

        # Act
        result = bulk_upload_recitation_ayah_timestamps(self.asset.id, [upload], quality_id=self.quality.id)

        # Assert
        self.assertEqual(1, len(result["file_errors"]))
        self.assertIn("Al-Fatihah changed after this file was downloaded", result["file_errors"][0])
        self.assertEqual(2_000, RecitationAyahTiming.objects.get(track=self.track, ayah_key="1:1").end_ms)
        self.assertEqual(4, RecitationWordTiming.objects.filter(track=self.track).count())
        self.assertEqual(1, RecitationSentenceTiming.objects.filter(track=self.track).count())

    def _upload(self, payload: dict) -> dict:
        upload = SimpleUploadedFile("001.json", json.dumps(payload, ensure_ascii=False).encode(), "application/json")
        return bulk_upload_recitation_ayah_timestamps(self.asset.id, [upload], quality_id=self.quality.id)

    def test_export_timings_where_word_text_corrected_after_download_should_refuse_the_upload(self):
        # Arrange: same times, but someone corrected a word's text since the download.
        surah = self._files(self._get("word"))["001_الفاتحة.json"]
        RecitationWordTiming.objects.filter(track=self.track, ayah_key="1:1", order=2).update(text="اللَّه")

        # Act
        result = self._upload(surah)

        # Assert
        self.assertEqual(1, len(result["file_errors"]))
        self.assertEqual("اللَّه", RecitationWordTiming.objects.get(track=self.track, ayah_key="1:1", order=2).text)

    def test_export_timings_where_provenance_changed_after_download_should_refuse_the_upload(self):
        # Arrange
        surah = self._files(self._get("ayah"))["001_الفاتحة.json"]
        RecitationTimingSource.objects.filter(track=self.track).update(made_by="itqan")

        # Act
        result = self._upload(surah)

        # Assert
        self.assertEqual(1, len(result["file_errors"]))
        self.assertEqual("itqan", RecitationTimingSource.objects.get(track=self.track).made_by)

    def test_export_timings_where_track_audio_replaced_after_download_should_refuse_the_upload(self):
        # Arrange: a version restore pointed the draft at other audio, with the same timings.
        surah = self._files(self._get("ayah"))["001_الفاتحة.json"]
        RecitationSurahTrack.objects.filter(pk=self.track.pk).update(audio_file="uploads/restored/001.mp3")

        # Act
        result = self._upload(surah)

        # Assert
        self.assertEqual(1, len(result["file_errors"]))

    def test_export_timings_where_no_provenance_stored_should_upload_the_same_file_twice(self):
        # Arrange: timings without a stored source; the first upload stores a blank one.
        RecitationTimingSource.objects.filter(track=self.track).delete()
        surah = self._files(self._get("word"))["001_الفاتحة.json"]

        # Act
        first = self._upload(surah)
        second = self._upload(surah)

        # Assert
        self.assertEqual([], first["file_errors"])
        self.assertEqual([], second["file_errors"])

    def test_export_timings_where_coarse_download_moves_ayahs_should_refuse_rather_than_drop_words(self):
        # Arrange: an ayah-level download, with an ayah moved.
        surah = self._files(self._get("ayah"))["001_الفاتحة.json"]
        surah["ayahs"][0]["end"] = 1.8
        surah["ayahs"][1]["start"] = 1.8

        # Act
        result = self._upload(surah)

        # Assert
        self.assertEqual(1, len(result["file_errors"]))
        self.assertIn("Download the word level", result["file_errors"][0])
        self.assertEqual(4, RecitationWordTiming.objects.filter(track=self.track).count())
        self.assertEqual(2_000, RecitationAyahTiming.objects.get(track=self.track, ayah_key="1:1").end_ms)

    def test_export_timings_where_word_download_moves_ayahs_should_upload(self):
        # Arrange
        surah = self._files(self._get("word"))["001_الفاتحة.json"]
        surah["ayahs"][0]["end"] = 1.8
        surah["ayahs"][1]["start"] = 1.8

        # Act
        result = self._upload(surah)

        # Assert
        self.assertEqual([], result["file_errors"])
        self.assertEqual(1_800, RecitationAyahTiming.objects.get(track=self.track, ayah_key="1:1").end_ms)
        self.assertEqual(4, RecitationWordTiming.objects.filter(track=self.track).count())

    def test_export_timings_where_word_orders_have_a_gap_should_keep_them_on_upload(self):
        # Arrange: a skipped word left ayah 2's second word at order 3.
        RecitationWordTiming.objects.filter(track=self.track, ayah_key="1:2", order=2).update(order=3)
        surah = self._files(self._get("word"))["001_الفاتحة.json"]

        # Act
        first = self._upload(surah)
        second = self._upload(surah)  # nothing changed, so the same file still fits

        # Assert
        self.assertEqual([], first["file_errors"])
        self.assertEqual([], second["file_errors"])
        self.assertEqual(
            [1, 3],
            list(
                RecitationWordTiming.objects.filter(track=self.track, ayah_key="1:2")
                .order_by("order")
                .values_list("order", flat=True)
            ),
        )

    def test_export_timings_where_surah_has_sentences_only_should_include_it_from_level_sentence(self):
        # Arrange
        track = self._track(3)
        RecitationSentenceTiming.objects.create(
            track=track, index=1, start_ayah=1, end_ayah=1, text="جملة", start_ms=0, end_ms=1_000
        )

        # Act
        ayah_files = self._files(self._get("ayah"))
        sentence_files = self._files(self._get("sentence"))

        # Assert
        self.assertNotIn("003_آل عمران.json", ayah_files)
        surah = sentence_files["003_آل عمران.json"]
        self.assertEqual([], surah["ayahs"])
        self.assertEqual(1, surah["total_breath_groups"])

    def test_export_timings_where_no_level_given_should_default_to_ayah(self):
        # Act
        response = self._get()

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], self._files(response)["001_الفاتحة.json"]["breath_groups"])

    def test_export_timings_where_level_unknown_should_return_validation_error(self):
        # Act
        response = self._get("letter")

        # Assert
        self.assertIn(response.status_code, (400, 422), response.content)

    def test_export_timings_where_quality_has_no_timings_should_return_timings_not_found(self):
        # Arrange
        other = RecitationQuality.objects.create(asset=self.asset, name="Other", name_en="Other")

        # Act
        response = self._get("ayah", quality_slug=other.slug)

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("timings_not_found", response.json()["error_name"])

    def test_export_timings_where_quality_unknown_should_return_quality_not_found(self):
        # Act
        response = self._get("ayah", quality_slug="no-such-quality")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("quality_not_found", response.json()["error_name"])

    def test_export_timings_where_recitation_of_another_publisher_should_return_recitation_not_found(self):
        # Arrange
        other = baker.make(
            Asset,
            publisher=baker.make(Publisher, name="Other Publisher"),
            category=CategoryChoice.RECITATION,
            reciter=self.asset.reciter,
            qiraah=self.asset.qiraah,
            riwayah=self.asset.riwayah,
            slug="other-recitation",
        )
        other_quality = RecitationQuality.objects.get(asset=other, is_default=True)
        # Scoped to the first publisher, the other one's recitation is out of reach.
        self.authenticate_user(self.staff_user, HTTP_X_TENANT=str(self.asset.publisher_id))
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(self._url("ayah", quality_slug=other_quality.slug, slug=other.slug))

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("recitation_not_found", response.json()["error_name"])

    def test_export_timings_where_no_permission_should_return_permission_denied(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self.client.get(self._url("ayah"))

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])

    def test_export_timings_query_count_should_not_grow_with_surahs(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        with CaptureQueriesContext(connection) as one_surah:
            self.client.get(self._url("word"))
        for surah_number in range(3, 8):
            track = self._track(surah_number)
            baker.make(RecitationAyahTiming, track=track, ayah_key=f"{surah_number}:1", start_ms=0, end_ms=1_000)
            RecitationWordTiming.objects.create(
                track=track, ayah_key=f"{surah_number}:1", order=1, text="w", start_ms=0, end_ms=1_000
            )

        # Act
        with CaptureQueriesContext(connection) as many_surahs:
            response = self.client.get(self._url("word"))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(7, len(self._files(response)))  # surahs 1 and 3-7, plus the manifest
        self.assertEqual(len(one_surah), len(many_surahs))

    def test_list_qualities_should_return_the_timing_levels_of_each_quality(self):
        # Arrange
        other = RecitationQuality.objects.create(asset=self.asset, name="Other", name_en="Other")
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        rows = {row["id"]: row for row in response.json()}
        self.assertEqual(["ayah", "sentence", "word"], rows[self.quality.id]["timing_levels"])
        self.assertEqual([], rows[other.id]["timing_levels"])
