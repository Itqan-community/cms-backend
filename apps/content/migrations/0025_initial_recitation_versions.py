"""Everything live becomes published version 1.0, so nothing disappears for apps (B40).

For every recitation quality that has tracks:

1. version 1.0 freezes its current timings (deduplicated snapshots) and points at its current
   audio files (no storage I/O: no writer overwrites a track file any more, so the names are
   stable), and becomes the quality's published version;
2. the existing rows are marked published (``is_published``): they keep their ids, files and
   sliced ayah MP3s, so every served id and URL stays the same;
3. they are copied as the quality's draft (INSERT ... SELECT, no rows through Python) with
   their ayah, word and sentence timings and timing source. The draft keeps the review state
   and the waveform peaks (an editor-only file); the published rows drop the peaks, and draft
   ayah rows have no sliced MP3.

The SQL and the snapshot shape are frozen copies of ``RecitationVersionRepository`` as of this
migration, so the fingerprints match what the service computes for the live tracks.
"""

from datetime import timedelta
import hashlib
import json

from django.db import connection as default_connection, migrations
from django.utils import timezone

SUMMARY_EN = "Initial version"
SUMMARY_AR = "الإصدار الأول"

_LEVEL_SQL = {
    "ayahs": (
        "content_recitationayahtiming",
        "json_build_array(ayah_key, start_ms, end_ms, confidence)::text",
        'ayah_key COLLATE "C"',
    ),
    "words": (
        "content_recitationwordtiming",
        "json_build_array(ayah_key, \"order\", position, text, start_ms, end_ms, confidence, repetition_type)::text",
        'ayah_key COLLATE "C", "order"',
    ),
    "sentences": (
        "content_recitationsentencetiming",
        "json_build_array(index, start_ayah, end_ayah, text, start_ms, end_ms, confidence, repetition_type)::text",
        "index",
    ),
}
_SOURCE_SKIP = {"id", "track", "created_at", "updated_at"}
_LOCKED_TABLES = (
    "content_recitationsurahtrack",
    "content_recitationayahtiming",
    "content_recitationwordtiming",
    "content_recitationsentencetiming",
    "content_recitationtimingsource",
)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fingerprint(ayahs, words, sentences, source):
    if not (ayahs or words or sentences or source):
        return None
    raw = "|".join([ayahs or "", words or "", sentences or "", _canonical(source) if source else ""])
    return hashlib.sha256(raw.encode()).hexdigest()


def _ayah_sort_key(ayah_key: str) -> tuple:
    """Numeric order for "surah:ayah" keys; any other stored key sorts after them, by text."""
    try:
        return (0, *(int(part) for part in ayah_key.split(":")))
    except ValueError:
        return (1, ayah_key)


def create_initial_versions(apps, schema_editor):
    RecitationQuality = apps.get_model("content", "RecitationQuality")
    RecitationSurahTrack = apps.get_model("content", "RecitationSurahTrack")
    RecitationAyahTiming = apps.get_model("content", "RecitationAyahTiming")
    RecitationWordTiming = apps.get_model("content", "RecitationWordTiming")
    RecitationSentenceTiming = apps.get_model("content", "RecitationSentenceTiming")
    RecitationTimingSource = apps.get_model("content", "RecitationTimingSource")
    RecitationTimingSnapshot = apps.get_model("content", "RecitationTimingSnapshot")
    RecitationVersionTrack = apps.get_model("content", "RecitationVersionTrack")
    AssetVersion = apps.get_model("content", "AssetVersion")
    AssetLanguage = apps.get_model("content", "AssetLanguage")
    connection = schema_editor.connection if schema_editor is not None else default_connection
    if connection.vendor == "postgresql":
        # The previous release keeps serving (and saving timings) while this runs: hold its
        # writers off until the migration commits, so each fingerprint and the snapshot stored
        # under it are read from the same state.
        with connection.cursor() as cursor:
            cursor.execute(f"LOCK TABLE {', '.join(_LOCKED_TABLES)} IN SHARE MODE")  # nosec B608 - constant names

    source_fields = [
        f.attname
        for f in RecitationTimingSource._meta.concrete_fields
        if f.name not in _SOURCE_SKIP and f.attname != "track_id"
    ]
    qualities = (
        RecitationQuality.objects.filter(tracks__isnull=False, versions__isnull=True)
        .select_related("asset")
        .distinct()
        .order_by("id")
    )
    now = timezone.now()
    for quality in qualities:
        tracks = list(
            RecitationSurahTrack.objects.filter(quality_id=quality.id)
            .order_by("surah_number")
            .values_list(
                "id", "surah_number", "audio_file", "size_bytes", "duration_ms", "original_filename", "upload_finished_at"
            )
        )
        track_ids = [t[0] for t in tracks]
        digests = {}
        with connection.cursor() as cursor:
            for level, (table, row_sql, order_sql) in _LEVEL_SQL.items():
                cursor.execute(
                    f"SELECT track_id, md5('[' || string_agg({row_sql}, ',' ORDER BY {order_sql}) || ']') "  # noqa: S608  # nosec B608 - constant SQL fragments
                    f"FROM {table} WHERE track_id = ANY(%s) GROUP BY track_id",
                    [track_ids],
                )
                digests[level] = dict(cursor.fetchall())
        sources = {
            row["track_id"]: {field: row[field] for field in source_fields}
            for row in RecitationTimingSource.objects.filter(track_id__in=track_ids).values("track_id", *source_fields)
        }
        fingerprints = {
            tid: _fingerprint(
                digests["ayahs"].get(tid), digests["words"].get(tid), digests["sentences"].get(tid), sources.get(tid)
            )
            for tid in track_ids
        }

        wanted = {fp for fp in fingerprints.values() if fp}
        existing = dict(
            RecitationTimingSnapshot.objects.filter(fingerprint__in=wanted).values_list("fingerprint", "id")
        )
        missing = [tid for tid, fp in fingerprints.items() if fp and fp not in existing]
        if missing:
            data = {}

            def bucket(track_id, data=data):
                return data.setdefault(track_id, {"ayahs": [], "words": [], "sentences": [], "source": None})

            for row in RecitationAyahTiming.objects.filter(track_id__in=missing).values_list(
                "track_id", "ayah_key", "start_ms", "end_ms", "confidence"
            ):
                bucket(row[0])["ayahs"].append(list(row[1:]))
            for row in (
                RecitationWordTiming.objects.filter(track_id__in=missing)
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
                RecitationSentenceTiming.objects.filter(track_id__in=missing)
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
            for tid in missing:
                if tid in sources:
                    bucket(tid)["source"] = sources[tid]
            for item in data.values():
                item["ayahs"].sort(key=lambda r: _ayah_sort_key(r[0]))
            RecitationTimingSnapshot.objects.bulk_create(
                [
                    RecitationTimingSnapshot(
                        fingerprint=fingerprints[tid],
                        data=data[tid],
                        ayah_count=len(data[tid]["ayahs"]),
                        word_count=len(data[tid]["words"]),
                        sentence_count=len(data[tid]["sentences"]),
                    )
                    for tid in missing
                    if tid in data
                ],
                batch_size=200,
                ignore_conflicts=True,
            )
            existing = dict(
                RecitationTimingSnapshot.objects.filter(fingerprint__in=wanted).values_list("fingerprint", "id")
            )

        asset = quality.asset
        source_language = AssetLanguage.objects.filter(asset_id=asset.id, is_source=True).first()
        if source_language is None:
            source_language, _ = AssetLanguage.objects.get_or_create(
                asset_id=asset.id, language=asset.language, defaults={"is_source": True, "status": asset.status}
            )
        version = AssetVersion.objects.create(
            asset_id=asset.id,
            asset_language_id=source_language.id,
            recitation_quality_id=quality.id,
            name="1.0",
            summary=SUMMARY_EN,
            summary_en=SUMMARY_EN,
            summary_ar=SUMMARY_AR,
            state="published",
            first_published_at=now,
        )
        # The previous release serves a recitation's newest published AssetVersion as the
        # gallery download until its processes are replaced: date 1.0 before the asset's JSON
        # export rows so that stays the export.
        oldest_export = (
            AssetVersion.objects.filter(asset_id=asset.id, recitation_quality__isnull=True)
            .order_by("created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        if oldest_export is not None:
            AssetVersion.objects.filter(pk=version.id).update(created_at=oldest_export - timedelta(seconds=1))
        RecitationVersionTrack.objects.bulk_create(
            [
                RecitationVersionTrack(
                    version_id=version.id,
                    surah_number=t[1],
                    audio_name=t[2] or "",
                    size_bytes=t[3] or 0,
                    duration_ms=t[4] or 0,
                    original_filename=t[5] or "",
                    timings_id=existing.get(fingerprints[t[0]]) if fingerprints[t[0]] else None,
                )
                for t in tracks
            ],
            batch_size=500,
        )
        RecitationQuality.objects.filter(pk=quality.id).update(published_version_id=version.id)

    _copy_published_rows_as_drafts(apps, connection)


def _columns(model, skip):
    return [f.column for f in model._meta.concrete_fields if f.column not in skip]


def _copy_published_rows_as_drafts(apps, connection):
    Track = apps.get_model("content", "RecitationSurahTrack")
    track_table = Track._meta.db_table
    if Track.objects.filter(is_published=True).exists():
        return  # already split into published rows and drafts
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE {track_table} SET is_published = true")  # noqa: S608  # nosec B608 - table name
        cols = _columns(Track, {"id", "is_published"})
        col_sql = ", ".join(f'"{c}"' for c in cols)
        cursor.execute(
            f"INSERT INTO {track_table} ({col_sql}, is_published) "  # noqa: S608  # nosec B608 - model columns
            f"SELECT {col_sql}, false FROM {track_table} WHERE is_published"
        )
        # Draft and published row of one surah, joined by (quality, surah).
        pair_sql = (
            f"JOIN {track_table} p ON t.track_id = p.id AND p.is_published "
            f"JOIN {track_table} d ON d.quality_id = p.quality_id AND d.surah_number = p.surah_number "
            "AND NOT d.is_published"
        )
        overrides = {
            "RecitationAyahTiming": {"audio_file": "NULL", "size_bytes": "0"},
            "RecitationWordTiming": {},
            "RecitationSentenceTiming": {},
            "RecitationTimingSource": {},
        }
        for model_name, override in overrides.items():
            model = apps.get_model("content", model_name)
            cols = _columns(model, {"id", "track_id"})
            col_sql = ", ".join(f'"{c}"' for c in cols)
            select_sql = ", ".join(override.get(c, f't."{c}"') for c in cols)
            cursor.execute(
                f"INSERT INTO {model._meta.db_table} ({col_sql}, track_id) "  # noqa: S608  # nosec B608 - model columns
                f"SELECT {select_sql}, d.id FROM {model._meta.db_table} t {pair_sql}"
            )
        cursor.execute(f"UPDATE {track_table} SET waveform_peaks = '' WHERE is_published")  # noqa: S608  # nosec B608


def remove_initial_versions(apps, schema_editor):
    """Undo the split before 0024 drops ``is_published``: the published rows stay the live ones
    (getting their peaks back), and drafts, numbered versions and snapshots are removed.
    Draft edits not yet published are lost, as a rollback to the previous release must."""
    connection = schema_editor.connection if schema_editor is not None else default_connection
    Track = apps.get_model("content", "RecitationSurahTrack")
    track_table = Track._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            f"UPDATE {track_table} p SET waveform_peaks = d.waveform_peaks FROM {track_table} d "  # noqa: S608  # nosec B608
            "WHERE p.is_published AND NOT d.is_published AND d.quality_id = p.quality_id "
            "AND d.surah_number = p.surah_number"
        )
        drafts = f"SELECT id FROM {track_table} WHERE NOT is_published"  # noqa: S608  # nosec B608
        for model_name in ("RecitationAyahTiming", "RecitationWordTiming", "RecitationSentenceTiming", "RecitationTimingSource"):
            table = apps.get_model("content", model_name)._meta.db_table
            cursor.execute(f"DELETE FROM {table} WHERE track_id IN ({drafts})")  # noqa: S608  # nosec B608
        cursor.execute(f"DELETE FROM {track_table} WHERE NOT is_published")  # noqa: S608  # nosec B608
        # Raw SQL: no model signals (file cleanup, audit) for rows that only this release has.
        tables = {
            name: apps.get_model("content", name)._meta.db_table
            for name in (
                "AssetVersion",
                "AssetVersionChange",
                "AssetVersionChangeReview",
                "RecitationQuality",
                "RecitationTimingSnapshot",
                "RecitationVersionTrack",
            )
        }
        numbered = f"SELECT id FROM {tables['AssetVersion']} WHERE recitation_quality_id IS NOT NULL"  # noqa: S608  # nosec B608
        changes = f"SELECT id FROM {tables['AssetVersionChange']} WHERE version_id IN ({numbered})"  # noqa: S608  # nosec B608
        for sql in (
            f"UPDATE {tables['RecitationQuality']} SET published_version_id = NULL",  # noqa: S608  # nosec B608
            f"DELETE FROM {tables['AssetVersionChangeReview']} WHERE change_id IN ({changes})",  # noqa: S608  # nosec B608
            f"DELETE FROM {tables['AssetVersionChange']} WHERE version_id IN ({numbered})",  # noqa: S608  # nosec B608
            f"DELETE FROM {tables['RecitationVersionTrack']}",  # noqa: S608  # nosec B608
            f"DELETE FROM {tables['RecitationTimingSnapshot']}",  # noqa: S608  # nosec B608
            f"DELETE FROM {tables['AssetVersion']} WHERE recitation_quality_id IS NOT NULL",  # noqa: S608  # nosec B608
        ):
            cursor.execute(sql)  # nosec B608 - model table names

class Migration(migrations.Migration):
    dependencies = [
        ("content", "0024_recitation_versions"),
    ]

    operations = [
        migrations.RunPython(create_initial_versions, remove_initial_versions),
    ]
