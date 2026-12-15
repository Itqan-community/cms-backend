from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any

from django.db import connection
from django.db.models import Count, Q, QuerySet
from django.utils import timezone

from apps.content.models import (
    AssetVersion,
    AssetVersionChange,
    AssetVersionChangeReview,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSnapshot,
    RecitationTimingSource,
    RecitationVersionTrack,
    RecitationWordTiming,
    ReviewStateChoice,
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


def ayah_sort_key(ayah_key: str) -> tuple:
    """Numeric order for "surah:ayah" keys; any other stored key sorts after them, by text."""
    try:
        return (0, *(int(part) for part in ayah_key.split(":")))
    except ValueError:
        return (1, ayah_key)


# Measured from the file itself (B43): rows sharing a file share them.
AUDIO_FIELDS = ("bitrate_kbps", "sha256", "sample_rate_hz", "channels")


@dataclass(frozen=True, slots=True)
class TrackState:
    """The parts of a draft or published surah track that a version freezes or compares."""

    id: int
    surah_number: int
    audio_name: str
    size_bytes: int
    duration_ms: int
    original_filename: str
    timings_fingerprint: str | None


# Per level: the table, one row as a JSON array (field and row boundaries survive any text,
# and NULL stays distinct from ""), and the order the rows are digested in. md5 is only a change
# detector here; the per-track result is combined into a sha256 in Python.
_LEVEL_SQL = {
    "ayahs": (
        RecitationAyahTiming,
        "json_build_array(ayah_key, start_ms, end_ms, confidence)::text",
        'ayah_key COLLATE "C"',
    ),
    "words": (
        RecitationWordTiming,
        'json_build_array(ayah_key, "order", position, text, start_ms, end_ms, confidence, repetition_type)::text',
        'ayah_key COLLATE "C", "order"',
    ),
    "sentences": (
        RecitationSentenceTiming,
        "json_build_array(index, start_ayah, end_ayah, text, start_ms, end_ms, confidence, repetition_type)::text",
        "index",
    ),
}


class RecitationVersionRepository:
    """Data access for recitation versions (``AssetVersion`` rows with a ``recitation_quality``)."""

    # ---- live state -----------------------------------------------------------------------

    def lock_quality(self, quality_id: int) -> RecitationQuality:
        """Lock the quality row so two publishes / restores of one quality run one at a time."""
        return RecitationQuality.objects.select_for_update().select_related("asset").get(pk=quality_id)

    def quality_tracks(self, quality_id: int, *, published: bool, lock: bool = False) -> list[TrackState]:
        """The quality's draft (or published) surah tracks with their timing fingerprints
        (5 queries, any size)."""
        qs = RecitationSurahTrack.objects.filter(quality_id=quality_id, is_published=published).order_by("surah_number")
        if lock:
            qs = qs.select_for_update(of=("self",))
        rows = list(
            qs.values_list("id", "surah_number", "audio_file", "size_bytes", "duration_ms", "original_filename")
        )
        fingerprints = self.timing_fingerprints([row[0] for row in rows])
        return [
            TrackState(
                id=row[0],
                surah_number=row[1],
                audio_name=row[2] or "",
                size_bytes=row[3] or 0,
                duration_ms=row[4] or 0,
                original_filename=row[5] or "",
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
                    f"SELECT track_id, md5('[' || string_agg({row_sql}, ',' ORDER BY {order_sql}) || ']') "  # noqa: S608  # nosec B608 - constant SQL fragments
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
            item["ayahs"].sort(key=lambda r: ayah_sort_key(r[0]))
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
        """A version consumers may get: one that was published, never one an admin removed."""
        return (
            self.versions(quality_id)
            .filter(name=name, removed_at__isnull=True, first_published_at__isnull=False)
            .first()
        )

    def version_named(self, quality_id: int, name: str) -> AssetVersion | None:
        """The quality's version called ``name`` (published or not), unless an admin removed it."""
        return self.versions(quality_id).filter(name=name, removed_at__isnull=True).first()

    def generated_qualities(self, quality_id: int, *, lock: bool = True) -> list[RecitationQuality]:
        """The qualities generated from ``quality_id`` (B43) in id order; ``lock`` row-locks them
        (call inside a transaction, after locking the source quality)."""
        qs = RecitationQuality.objects.select_related("asset").filter(generated_from_id=quality_id).order_by("id")
        if lock:
            qs = qs.select_for_update(of=("self",))
        return list(qs)

    def copies_in_progress(self, quality_id: int) -> bool:
        """Whether lower-quality copies of the quality's draft tracks are still pending or being made."""
        from apps.content.repositories.generation_state import generation_in_progress_q

        return (
            RecitationSurahTrack.objects.filter(quality_id=quality_id, is_published=False)
            .filter(generation_in_progress_q())
            .exists()
        )

    def public_versions(self, quality_id: int) -> QuerySet[AssetVersion]:
        return (
            self.versions(quality_id)
            .filter(removed_at__isnull=True, first_published_at__isnull=False)
            .annotate(tracks_count=Count("recitation_tracks"))
        )

    def version_for_update(self, version_id: int) -> AssetVersion:
        return AssetVersion.objects.select_for_update(of=("self",)).get(pk=version_id)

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

    # ---- review (AssetVersionChange per surah) -------------------------------------------

    @staticmethod
    def _ensure_surahs(numbers: set[int]) -> None:
        """The quran.Surah rows the changes point at (seeded everywhere real; filled from
        the constants where a database has none, e.g. a fresh test database)."""
        from apps.core.mixins.constants import QURAN_SURAHS
        from apps.quran.models import Surah

        missing = numbers - set(Surah.objects.filter(id__in=numbers).values_list("id", flat=True))
        if not missing:
            return
        offsets, running = {}, 0
        for number in range(1, 115):
            offsets[number] = running
            running += QURAN_SURAHS[number]["ayahs_count"]
        Surah.objects.bulk_create(
            [
                Surah(
                    id=n,
                    name=QURAN_SURAHS[n]["name"],
                    transliterated_name=QURAN_SURAHS[n]["name_en"],
                    english_name=QURAN_SURAHS[n]["name_en"],
                    ayahs_count=QURAN_SURAHS[n]["ayahs_count"],
                    start_offset=offsets[n],
                    revelation_type="Meccan" if QURAN_SURAHS[n]["revelation_place"] == "Makkah" else "Medinan",
                    revelation_order=QURAN_SURAHS[n]["revelation_order"],
                    rukus_count=0,
                )
                for n in sorted(missing)
            ],
            ignore_conflicts=True,
        )

    def create_changes(self, version: AssetVersion, changes: list[tuple[int, str]]) -> None:
        """One review row per changed surah: ``(surah_number, change_type)``."""
        from simple_history.utils import bulk_create_with_history

        if not changes:
            return
        self._ensure_surahs({surah for surah, _ in changes})
        bulk_create_with_history(
            [
                AssetVersionChange(version=version, surah_id=surah, change_type=kind, column=None, order=surah)
                for surah, kind in changes
            ],
            AssetVersionChange,
        )

    def changes_by_surah(self, version_id: int) -> dict[int, AssetVersionChange]:
        return {
            change.surah_id: change
            for change in AssetVersionChange.objects.filter(version_id=version_id, surah__isnull=False)
            .select_related("review", "review__reviewed_by")
            .order_by("order")
        }

    def review_counts(self, version_ids: list[int]) -> dict[int, tuple[int, int]]:
        """``{version_id: (changes, approved changes)}``."""
        rows = (
            AssetVersionChange.objects.filter(version_id__in=version_ids)
            .values("version_id")
            .annotate(total=Count("id"), approved=Count("id", filter=Q(review__state=ReviewStateChoice.APPROVED)))
            .values_list("version_id", "total", "approved")
        )
        return {vid: (total, approved) for vid, total, approved in rows}

    def pending_review_count(self, version_id: int) -> int:
        return (
            AssetVersionChange.objects.filter(version_id=version_id)
            .exclude(review__state=ReviewStateChoice.APPROVED)
            .count()
        )

    def change(self, version_id: int, change_id: int) -> AssetVersionChange | None:
        return AssetVersionChange.objects.filter(version_id=version_id, pk=change_id, surah__isnull=False).first()

    def approve_changes(self, version_id: int, change_ids: list[int] | None, user) -> int:
        """Approve the version's changes (all when ``change_ids`` is None) that aren't yet."""
        qs = AssetVersionChange.objects.filter(version_id=version_id).exclude(review__state=ReviewStateChoice.APPROVED)
        if change_ids is not None:
            qs = qs.filter(id__in=change_ids)
        ids = list(qs.values_list("id", flat=True))
        if not ids:
            return 0
        now = timezone.now()
        existing = {r.change_id: r for r in AssetVersionChangeReview.objects.filter(change_id__in=ids)}
        to_update = []
        for review in existing.values():
            review.state, review.comment, review.reviewed_by, review.reviewed_at = (
                ReviewStateChoice.APPROVED,
                "",
                user,
                now,
            )
            to_update.append(review)
        from simple_history.utils import bulk_create_with_history, bulk_update_with_history

        if to_update:
            bulk_update_with_history(
                to_update, AssetVersionChangeReview, fields=["state", "comment", "reviewed_by", "reviewed_at"]
            )
        bulk_create_with_history(
            [
                AssetVersionChangeReview(
                    change_id=cid, state=ReviewStateChoice.APPROVED, reviewed_by=user, reviewed_at=now
                )
                for cid in ids
                if cid not in existing
            ],
            AssetVersionChangeReview,
        )
        return len(ids)

    def set_review(self, change: AssetVersionChange, *, state: str, comment: str, user) -> AssetVersionChangeReview:
        review, _ = AssetVersionChangeReview.objects.update_or_create(
            change=change,
            defaults={"state": state, "comment": comment, "reviewed_by": user, "reviewed_at": timezone.now()},
        )
        return review

    # ---- publish writes -------------------------------------------------------------------

    def set_published_version(self, quality: RecitationQuality, version: AssetVersion, *, reason: str) -> None:
        """Make ``version`` the quality's served version. On a rollback, each version released
        after it up to the one published until now records ``reason`` as its withdrawal reason."""
        previous = quality.published_version
        if previous is not None and (version.created_at, version.pk) < (previous.created_at, previous.pk):
            rolled_back = (
                AssetVersion.objects.filter(recitation_quality=quality, first_published_at__isnull=False)
                .filter(Q(created_at__gt=version.created_at) | Q(created_at=version.created_at, pk__gt=version.pk))
                .filter(Q(created_at__lt=previous.created_at) | Q(created_at=previous.created_at, pk__lte=previous.pk))
            )
            for withdrawn in rolled_back:  # few rows; saved one by one so the audit history records them
                withdrawn.withdrawal_reason = reason
                withdrawn.save(update_fields=["withdrawal_reason", "updated_at"])
        if version.first_published_at is None or version.withdrawal_reason:
            version.first_published_at = version.first_published_at or timezone.now()
            version.withdrawal_reason = ""
            version.save(update_fields=["first_published_at", "withdrawal_reason", "updated_at"])
        quality.published_version = version
        quality.save(update_fields=["published_version", "updated_at"])

    def unpublish(self, quality: RecitationQuality, version: AssetVersion, *, reason: str) -> None:
        version.withdrawal_reason = reason
        version.save(update_fields=["withdrawal_reason", "updated_at"])
        quality.published_version = None
        quality.save(update_fields=["published_version", "updated_at"])

    def unmeasured_track_ids(self, track_ids: list[int]) -> list[int]:
        if not track_ids:
            return []
        return list(
            RecitationSurahTrack.objects.filter(id__in=track_ids, sha256="", bitrate_kbps__isnull=True)
            .exclude(audio_file="")
            .order_by("id")
            .values_list("id", flat=True)
        )

    def create_published_tracks(self, quality: RecitationQuality, entries: list[RecitationVersionTrack]) -> list[int]:
        """Published rows (track, timings, source) for ``entries``, built from their snapshots
        in bulk. Returns the new track ids."""
        from simple_history.utils import bulk_create_with_history

        if not entries:
            return []
        now = timezone.now()
        # The file's measured audio fields (B43), from any row that points at the same file.
        measured = {
            row["audio_file"]: row
            for row in RecitationSurahTrack.objects.filter(audio_file__in=[e.audio_name for e in entries])
            .filter(Q(sha256__gt="") | Q(bitrate_kbps__isnull=False))
            .values(*AUDIO_FIELDS, "audio_file")
        }
        tracks = bulk_create_with_history(
            [
                RecitationSurahTrack(
                    asset_id=quality.asset_id,
                    quality_id=quality.id,
                    surah_number=e.surah_number,
                    audio_file=e.audio_name,
                    size_bytes=e.size_bytes,
                    duration_ms=e.duration_ms,
                    original_filename=e.original_filename,
                    upload_finished_at=now,
                    is_published=True,
                    **{f: measured[e.audio_name][f] for f in AUDIO_FIELDS if e.audio_name in measured},
                )
                for e in entries
            ],
            RecitationSurahTrack,
        )
        track_ids = {t.surah_number: t.id for t in tracks}
        if any(t.id is None for t in tracks):  # backends without RETURNING
            track_ids = dict(
                RecitationSurahTrack.objects.filter(
                    quality_id=quality.id, is_published=True, surah_number__in=[e.surah_number for e in entries]
                ).values_list("surah_number", "id")
            )
        ayahs, words, sentences, sources = [], [], [], []
        for e in entries:
            if not e.timings_id:
                continue
            data, tid = e.timings.data, track_ids[e.surah_number]
            ayahs += [
                RecitationAyahTiming(
                    track_id=tid,
                    ayah_key=a[0],
                    start_ms=a[1],
                    end_ms=a[2],
                    duration_ms=max(0, a[2] - a[1]),
                    confidence=a[3],
                )
                for a in data["ayahs"]
            ]
            words += [
                RecitationWordTiming(
                    track_id=tid,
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
            ]
            sentences += [
                RecitationSentenceTiming(
                    track_id=tid,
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
            ]
            if data.get("source"):
                sources.append(RecitationTimingSource(track_id=tid, **data["source"]))
        bulk_create_with_history(ayahs, RecitationAyahTiming, batch_size=2000)
        RecitationWordTiming.objects.bulk_create(words, batch_size=2000)
        RecitationSentenceTiming.objects.bulk_create(sentences, batch_size=2000)
        RecitationTimingSource.objects.bulk_create(sources)
        return list(track_ids.values())

    # ---- restore writes -------------------------------------------------------------------

    def point_track_at_audio(
        self, track_id: int, *, audio_name: str, size_bytes: int, duration_ms: int, original_filename: str
    ) -> str:
        """Point a draft track at a version's audio file (no copy); return its old peaks name.

        The measured audio fields follow the file: taken from a row that still has it, else
        cleared until the file is measured again (the caller queues that)."""
        track = RecitationSurahTrack.objects.get(pk=track_id)
        old_peaks = track.waveform_peaks.name if track.waveform_peaks else ""
        measured = (
            RecitationSurahTrack.objects.filter(audio_file=audio_name)
            .filter(Q(sha256__gt="") | Q(bitrate_kbps__isnull=False))
            .values(*AUDIO_FIELDS)
            .first()
        ) or {"bitrate_kbps": None, "sha256": "", "sample_rate_hz": None, "channels": None}
        for field_name, value in measured.items():
            setattr(track, field_name, value)
        track.audio_file = audio_name
        track.size_bytes = size_bytes
        track.duration_ms = duration_ms
        track.original_filename = original_filename
        track.upload_finished_at = timezone.now()
        track.waveform_peaks = ""
        track.save(
            update_fields=[
                "audio_file",
                "size_bytes",
                "duration_ms",
                "original_filename",
                "upload_finished_at",
                "waveform_peaks",
                *AUDIO_FIELDS,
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
