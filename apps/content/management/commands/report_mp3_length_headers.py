"""
List the uploaded recitation tracks whose MP3 has no Xing/Info length header with a frame count (B44).

New uploads without one are refused at finish; this finds the ones stored before that, so they can
be fixed with the same procedure as on 2026-12-09: insert the Info frame in place on R2, update
duration_ms/size_bytes, then refresh the measured audio fields (sha256 changes with the bytes) of
every row sharing the file with `compute_waveform_peaks --audio-fields --track <id>`, which also
rebuilds the JSON export, and purge the CDN. It only reads, the start of each file (one or two
range reads of about 136 KB), so it is safe to run on production:

    python manage.py report_mp3_length_headers                 # every uploaded track
    python manage.py report_mp3_length_headers --asset 38      # one recitation (repeatable)
    python manage.py report_mp3_length_headers --all-rows      # every track's status, not only the problems

Writes CSV to stdout (track_id, asset_id, quality_id, surah_number, audio_file, status) and a
count per status to stderr. Generated lower-bitrate copies are skipped: ffmpeg writes their header.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
    AssetRecitationAudioTracksDirectUploadService,
)
from apps.content.services.mp3_length_header import LengthHeader

READ_FAILED = "read_failed"


class Command(BaseCommand):
    help = "Report uploaded recitation tracks whose MP3 has no Xing/Info length header (CSV on stdout)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--asset", action="append", type=int, dest="asset_ids", help="Only this recitation id.")
        parser.add_argument("--all-rows", action="store_true", help="List every track, not only the problems.")
        parser.add_argument("--workers", type=int, default=8, help="Parallel storage reads (default 8).")

    def handle(self, *args: Any, **options: Any) -> None:
        service = AssetRecitationAudioTracksDirectUploadService()
        s3 = service._get_s3_client()
        tracks = RecitationTrackRepository().get_uploaded_track_audio(options["asset_ids"])

        def status_of(audio_file: str) -> str:
            try:
                return service.read_length_header(s3, service._to_r2_key(audio_file)).value
            except Exception as e:
                self.stderr.write(f"{audio_file}: {e}")
                return READ_FAILED

        # Draft and published rows share files (B40): read each file once.
        files = list(dict.fromkeys(track[4] for track in tracks))
        with ThreadPoolExecutor(max_workers=max(1, options["workers"])) as pool:
            status_by_file = dict(zip(files, pool.map(status_of, files), strict=True))
        statuses = [status_by_file[track[4]] for track in tracks]

        writer = csv.writer(self.stdout)
        writer.writerow(["track_id", "asset_id", "quality_id", "surah_number", "audio_file", "status"])
        counts: dict[str, int] = {}
        for track, status in zip(tracks, statuses, strict=True):
            counts[status] = counts.get(status, 0) + 1
            if options["all_rows"] or status != LengthHeader.PRESENT.value:
                writer.writerow([*track, status])
        summary = ", ".join(f"{count} {status}" for status, count in sorted(counts.items())) or "no tracks"
        self.stderr.write(f"{len(tracks)} uploaded track(s): {summary}.")
