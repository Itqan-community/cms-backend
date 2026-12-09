from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from typing import Any

from django.db import connection
from django.db.models import Count, Q, QuerySet

from apps.content.models import (
    AssetVersion,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSnapshot,
    RecitationTimingSource,
    RecitationVersionTrack,
    RecitationWordTiming,
    VersionStateChoice,
)

# Timing source columns that are part of a version (provenance metadata, not row bookkeeping).
_SOURCE_SKIP = {"id", "track", "created_at", "updated_at"}


def timing_source_fields() -> list[str]:
    return [
        f.attname
        for f in RecitationTimingSource._meta.concrete_fields
        if f.name not in _SOURCE_SKIP and f.attname != "track_id"
    ]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def combine_fingerprint(ayahs: str | None, words: str | None, sentences: str | None, source: dict | None) -> str | None:
    """One track's timing fingerprint from its per-level digests; None when it has no timings."""
    if not (ayahs or words or sentences or source):
        return None
    raw = "|".join([ayahs or "", words or "", sentences or "", _canonical(source) if source else ""])
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class LiveTrack:
    """The parts of a live surah track that a version freezes."""

    id: int
    surah_number: int
    audio_name: str
    size_bytes: int
    duration_ms: int
    original_filename: str
    uploaded_at: datetime | None
    timings_fingerprint: str | None


# Per level: the table, the digest of one row (nullable columns coalesced so a NULL never
# shifts the other fields), and the order the rows are digested in. md5 is only a change
# detector here; the per-track result is combined into a sha256 in Python.
_LEVEL_SQL = {
    "ayahs": (
        RecitationAyahTiming,
        "concat_ws('|', ayah_key, start_ms, end_ms, coalesce(confidence::text, ''))",
        'ayah_key COLLATE "C"',
    ),
    "words": (
        RecitationWordTiming,
        "concat_ws('|', ayah_key, \"order\", coalesce(position::text, ''), text, start_ms, end_ms, "
        "coalesce(confidence::text, ''), repetition_type)",
        'ayah_key COLLATE "C", "order"',
    ),
    "sentences": (
        RecitationSentenceTiming,
        "concat_ws('|', index, start_ayah, end_ayah, text, start_ms, end_ms, "
        "coalesce(confidence::text, ''), repetition_type)",
        "index",
    ),
}


class RecitationVersionRepository:
    """Data access for recitation versions (``AssetVersion`` rows with a ``recitation_quality``)."""

    # ---- live state -----------------------------------------------------------------------

    def lock_quality(self, quality_id: int) -> RecitationQuality:
        """Lock the quality row so two publishes / restores of one quality run one at a time."""
        return RecitationQuality.objects.select_for_update().select_related("asset").get(pk=quality_id)

    def live_tracks(self, quality_id: int, *, lock: bool = False) -> list[LiveTrack]:
        """The quality's surah tracks with their timing fingerprints (5 queries, any size)."""
        qs = RecitationSurahTrack.objects.filter(quality_id=quality_id).order_by("surah_number")
        if lock:
            qs = qs.select_for_update(of=("self",))
        rows = list(
            qs.values_list(
                "id",
                "surah_number",
                "audio_file",
                "size_bytes",
                "duration_ms",
                "original_filename",
                "upload_finished_at",
            )
        )
        fingerprints = self.timing_fingerprints([row[0] for row in rows])
        return [
            LiveTrack(
                id=row[0],
                surah_number=row[1],
                audio_name=row[2] or "",
                size_bytes=row[3] or 0,
                duration_ms=row[4] or 0,
                original_filename=row[5] or "",
                uploaded_at=row[6],
                timings_fingerprint=fingerprints.get(row[0]),
            )
            for row in rows
        ]

    def timing_fingerprints(self, track_ids: list[int]) -> dict[int, str | None]:
        """Per track, a fingerprint of its timings computed in the database (no rows loaded)."""
        if not track_ids:
            return {}
        digests: dict[str, dict[int, str]] = {}
        with connection.cursor() as cursor:
            for level, (model, row_sql, order_sql) in _LEVEL_SQL.items():
                cursor.execute(
                    f"SELECT track_id, md5(string_agg({row_sql}, E'\\n' ORDER BY {order_sql})) "  # noqa: S608  # nosec B608 - constant SQL fragments
                    f"FROM {model._meta.db_table} WHERE track_id = ANY(%s) GROUP BY track_id",
                    [track_ids],
                )
                digests[level] = dict(cursor.fetchall())
        sources = self._sources(track_ids)
        return {
            track_id: combine_fingerprint(
                digests["ayahs"].get(track_id),
                digests["words"].get(track_id),
                digests["sentences"].get(track_id),
                sources.get(track_id),
            )
            for track_id in track_ids
        }

    @staticmethod
    def _sources(track_ids: list[int]) -> dict[int, dict]:
        fields = timing_source_fields()
        return {
            row["track_id"]: {field: row[field] for field in fields}
            for row in RecitationTimingSource.objects.filter(track_id__in=track_ids).values("track_id", *fields)
        }

    def timing_snapshot_data(self, track_ids: list[int]) -> dict[int, dict]:
        """The full timing rows of ``track_ids`` in snapshot form (only tracks with timings)."""
        if not track_ids:
            return {}
        data: dict[int, dict] = {}

        def bucket(track_id: int) -> dict:
            return data.setdefault(track_id, {"ayahs": [], "words": [], "sentences": [], "source": None})

        for row in RecitationAyahTiming.objects.filter(track_id__in=track_ids).values_list(
            "track_id", "ayah_key", "start_ms", "end_ms", "confidence"
        ):
            bucket(row[0])["ayahs"].append(list(row[1:]))
        for row in (
            RecitationWordTiming.objects.filter(track_id__in=track_ids)
            .order_by("track_id", "ayah_key", "order")
            .values_list(
                "track_id",
                "ayah_key",
                "order",
                "position",
                "text",
                "start_ms",
                "end_ms",
                "confidence",
                "repetition_type",
            )
        ):
            bucket(row[0])["words"].append(list(row[1:]))
        for row in (
            RecitationSentenceTiming.objects.filter(track_id__in=track_ids)
            .order_by("track_id", "index")
            .values_list(
                "track_id",
                "index",
                "start_ayah",
                "end_ayah",
                "text",
                "start_ms",
                "end_ms",
                "confidence",
                "repetition_type",
            )
        ):
            bucket(row[0])["sentences"].append(list(row[1:]))
        for track_id, source in self._sources(track_ids).items():
            bucket(track_id)["source"] = source
        for item in data.values():
            item["ayahs"].sort(key=lambda r: tuple(int(p) for p in r[0].split(":")))
        return data

    # ---- versions -------------------------------------------------------------------------

    def versions(self, quality_id: int) -> QuerySet[AssetVersion]:
        """The quality's versions, newest first."""
        return AssetVersion.objects.filter(
            recitation_quality_id=quality_id, state=VersionStateChoice.PUBLISHED
        ).order_by("-created_at", "-id")

    def latest_version(self, quality_id: int) -> AssetVersion | None:
        return self.versions(quality_id).first()

    def previous_version(self, version: AssetVersion) -> AssetVersion | None:
        return (
            self.versions(version.recitation_quality_id)
            .filter(Q(created_at__lt=version.created_at) | Q(created_at=version.created_at, id__lt=version.id))
            .first()
        )

    def version_by_name(self, quality_id: int, name: str) -> AssetVersion | None:
        """A version consumers may get (never one an admin removed)."""
        return self.versions(quality_id).filter(name=name, removed_at__isnull=True).first()

    def public_versions(self, quality_id: int) -> QuerySet[AssetVersion]:
        return (
            self.versions(quality_id).filter(removed_at__isnull=True).annotate(tracks_count=Count("recitation_tracks"))
        )

    def version_names(self, quality_id: int) -> list[str]:
        return list(AssetVersion.objects.filter(recitation_quality_id=quality_id).values_list("name", flat=True))

    def create_version(self, **fields: Any) -> AssetVersion:
        return AssetVersion.objects.create(**fields)

    def entries(self, version_id: int) -> list[RecitationVersionTrack]:
        return list(
            RecitationVersionTrack.objects.filter(version_id=version_id)
            .select_related("timings")
            .defer("timings__data")
            .order_by("surah_number")
        )

    def entries_with_timings(self, version_id: int) -> list[RecitationVersionTrack]:
        return list(
            RecitationVersionTrack.objects.filter(version_id=version_id)
            .select_related("timings")
            .order_by("surah_number")
        )

    def create_entries(self, entries: list[RecitationVersionTrack]) -> None:
        RecitationVersionTrack.objects.bulk_create(entries, batch_size=500)

    def track_counts(self, version_ids: list[int]) -> dict[int, int]:
        return dict(
            RecitationVersionTrack.objects.filter(version_id__in=version_ids)
            .values("version_id")
            .annotate(n=Count("id"))
            .values_list("version_id", "n")
        )

    def unfrozen_counts(self, version_ids: list[int]) -> dict[int, int]:
        return dict(
            RecitationVersionTrack.objects.filter(version_id__in=version_ids, audio_frozen=False)
            .values("version_id")
            .annotate(n=Count("id"))
            .values_list("version_id", "n")
        )

    # ---- timing snapshots -----------------------------------------------------------------

    def snapshot_ids(self, fingerprints: set[str]) -> dict[str, int]:
        return dict(
            RecitationTimingSnapshot.objects.filter(fingerprint__in=fingerprints).values_list("fingerprint", "id")
        )

    def create_snapshots(self, snapshots: list[RecitationTimingSnapshot]) -> None:
        RecitationTimingSnapshot.objects.bulk_create(snapshots, batch_size=200, ignore_conflicts=True)

    def delete_unused_snapshots(self, snapshot_ids: set[int]) -> None:
        used = set(
            RecitationVersionTrack.objects.filter(timings_id__in=snapshot_ids).values_list("timings_id", flat=True)
        )
        RecitationTimingSnapshot.objects.filter(id__in=snapshot_ids - used).delete()

    # ---- frozen audio ---------------------------------------------------------------------

    def unfrozen_audio_names(self, version_id: int | None = None) -> list[str]:
        qs = RecitationVersionTrack.objects.filter(audio_frozen=False)
        if version_id is not None:
            qs = qs.filter(version_id=version_id)
        return sorted(set(qs.values_list("audio_name", flat=True)))

    def unfrozen_entries_for(self, name: str) -> list[RecitationVersionTrack]:
        return list(
            RecitationVersionTrack.objects.filter(audio_name=name, audio_frozen=False)
            .select_related("version")
            .select_for_update(of=("self",))
        )

    def mark_frozen(self, entry_ids: list[int], *, frozen_name: str, sha256: str) -> None:
        RecitationVersionTrack.objects.filter(id__in=entry_ids).update(
            audio_name=frozen_name, audio_frozen=True, audio_sha256=sha256
        )

    def frozen_names_in_use(self, names: set[str]) -> set[str]:
        return set(
            RecitationVersionTrack.objects.filter(audio_name__in=names, audio_frozen=True).values_list(
                "audio_name", flat=True
            )
        )

    def live_track_by_name(self, name: str) -> RecitationSurahTrack | None:
        return RecitationSurahTrack.objects.filter(audio_file=name).first()

    def unfrozen_names_among(self, names: list[str]) -> list[str]:
        return sorted(
            set(
                RecitationVersionTrack.objects.filter(audio_name__in=names, audio_frozen=False).values_list(
                    "audio_name", flat=True
                )
            )
        )

    # ---- restore writes -------------------------------------------------------------------

    def update_track_audio(
        self, track_id: int, *, size_bytes: int, duration_ms: int, original_filename: str, uploaded_at: datetime
    ) -> str:
        """Point a live track at restored audio (same key, new bytes); return its old peaks name."""
        track = RecitationSurahTrack.objects.get(pk=track_id)
        old_peaks = track.waveform_peaks.name if track.waveform_peaks else ""
        track.size_bytes = size_bytes
        track.duration_ms = duration_ms
        track.original_filename = original_filename
        track.upload_finished_at = uploaded_at
        track.waveform_peaks = ""
        track.save(
            update_fields=[
                "size_bytes",
                "duration_ms",
                "original_filename",
                "upload_finished_at",
                "waveform_peaks",
                "updated_at",
            ]
        )
        return old_peaks

    def create_track(self, **fields: Any) -> RecitationSurahTrack:
        return RecitationSurahTrack.objects.create(**fields)

    def tracks_by_ids(self, track_ids: list[int]) -> list[RecitationSurahTrack]:
        return list(RecitationSurahTrack.objects.filter(id__in=track_ids).select_related("quality"))

    def replace_track_timings(self, track_id: int, data: dict | None) -> tuple[list[str], list[str]]:
        """Make a live track's timings equal to a snapshot (``None``: no timings).

        Ayah rows are updated in place (their sliced MP3 keys and history stay), added or
        deleted; an approval survives only where the ayah's times are unchanged. Word,
        sentence and source rows are replaced wholesale. Returns the ayah keys whose times
        changed (to re-slice) and the storage names of deleted ayah rows' sliced files.
        """
        from simple_history.utils import bulk_create_with_history, bulk_update_with_history

        from apps.content.repositories.bulk_history import bulk_create_deletion_history

        data = data or {"ayahs": [], "words": [], "sentences": [], "source": None}
        existing = {t.ayah_key: t for t in RecitationAyahTiming.objects.filter(track_id=track_id).order_by("id")}
        wanted = {row[0]: row for row in data["ayahs"]}
        to_create, to_update, changed = [], [], []
        for key, (ayah_key, start_ms, end_ms, confidence) in wanted.items():
            obj = existing.get(key)
            if obj is None:
                to_create.append(
                    RecitationAyahTiming(
                        track_id=track_id,
                        ayah_key=ayah_key,
                        start_ms=start_ms,
                        end_ms=end_ms,
                        duration_ms=max(0, end_ms - start_ms),
                        confidence=confidence,
                    )
                )
                changed.append(key)
                continue
            moved = obj.start_ms != start_ms or obj.end_ms != end_ms
            if moved or obj.confidence != confidence:
                obj.start_ms, obj.end_ms, obj.confidence = start_ms, end_ms, confidence
                obj.duration_ms = max(0, end_ms - start_ms)
                if moved:
                    changed.append(key)
                    obj.review_status = RecitationAyahTiming.ReviewStatus.UNREVIEWED
                    obj.reviewed_by = None
                    obj.reviewed_at = None
                to_update.append(obj)
        if to_create:
            bulk_create_with_history(to_create, RecitationAyahTiming, batch_size=2000)
        if to_update:
            bulk_update_with_history(
                to_update,
                RecitationAyahTiming,
                fields=[
                    "start_ms",
                    "end_ms",
                    "duration_ms",
                    "confidence",
                    "review_status",
                    "reviewed_by",
                    "reviewed_at",
                ],
                batch_size=2000,
            )
        removed = [obj for key, obj in existing.items() if key not in wanted]
        file_names = [obj.audio_file.name for obj in removed if obj.audio_file]
        if removed:
            bulk_create_deletion_history(RecitationAyahTiming, removed)
            RecitationAyahTiming.objects.filter(id__in=[obj.id for obj in removed])._raw_delete(
                RecitationAyahTiming.objects.db
            )

        for model in (RecitationWordTiming, RecitationSentenceTiming, RecitationTimingSource):
            model.objects.filter(track_id=track_id)._raw_delete(model.objects.db)
        RecitationWordTiming.objects.bulk_create(
            [
                RecitationWordTiming(
                    track_id=track_id,
                    ayah_key=r[0],
                    order=r[1],
                    position=r[2],
                    text=r[3],
                    start_ms=r[4],
                    end_ms=r[5],
                    confidence=r[6],
                    repetition_type=r[7],
                )
                for r in data["words"]
            ],
            batch_size=2000,
        )
        RecitationSentenceTiming.objects.bulk_create(
            [
                RecitationSentenceTiming(
                    track_id=track_id,
                    index=r[0],
                    start_ayah=r[1],
                    end_ayah=r[2],
                    text=r[3],
                    start_ms=r[4],
                    end_ms=r[5],
                    confidence=r[6],
                    repetition_type=r[7],
                )
                for r in data["sentences"]
            ],
            batch_size=2000,
        )
        if data["source"]:
            RecitationTimingSource.objects.create(track_id=track_id, **data["source"])
        return changed, file_names
