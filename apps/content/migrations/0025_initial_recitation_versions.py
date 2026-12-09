"""Version 1.0 for every recitation quality that has tracks (B40).

Each one freezes the quality's current timings (as deduplicated snapshots) and points at its
current audio files. The audio is not copied here (a migration must not do storage I/O): the
entries stay unfrozen until ``manage.py freeze_recitation_versions`` runs after the deploy,
and the track-file cleanup freezes any of them before it deletes a live file.

The SQL and the snapshot shape are frozen copies of ``RecitationVersionRepository`` as of this
migration, so the fingerprints match what the service computes for the live tracks.
"""

import hashlib
import json

from django.db import connection as default_connection, migrations
from django.utils import timezone

SUMMARY_EN = "Initial version"
SUMMARY_AR = "الإصدار الأول"

_LEVEL_SQL = {
    "ayahs": (
        "content_recitationayahtiming",
        "concat_ws('|', ayah_key, start_ms, end_ms, coalesce(confidence::text, ''))",
        'ayah_key COLLATE "C"',
    ),
    "words": (
        "content_recitationwordtiming",
        "concat_ws('|', ayah_key, \"order\", coalesce(position::text, ''), text, start_ms, end_ms, "
        "coalesce(confidence::text, ''), repetition_type)",
        'ayah_key COLLATE "C", "order"',
    ),
    "sentences": (
        "content_recitationsentencetiming",
        "concat_ws('|', index, start_ayah, end_ayah, text, start_ms, end_ms, "
        "coalesce(confidence::text, ''), repetition_type)",
        "index",
    ),
}
_SOURCE_SKIP = {"id", "track", "created_at", "updated_at"}


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fingerprint(ayahs, words, sentences, source):
    if not (ayahs or words or sentences or source):
        return None
    raw = "|".join([ayahs or "", words or "", sentences or "", _canonical(source) if source else ""])
    return hashlib.sha256(raw.encode()).hexdigest()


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
                    f"SELECT track_id, md5(string_agg({row_sql}, E'\\n' ORDER BY {order_sql})) "  # noqa: S608  # nosec B608 - constant SQL fragments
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
                item["ayahs"].sort(key=lambda r: tuple(int(p) for p in r[0].split(":")))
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
        RecitationVersionTrack.objects.bulk_create(
            [
                RecitationVersionTrack(
                    version_id=version.id,
                    surah_number=t[1],
                    audio_name=t[2] or "",
                    audio_frozen=False,
                    size_bytes=t[3] or 0,
                    duration_ms=t[4] or 0,
                    original_filename=t[5] or "",
                    source_name=t[2] or "",
                    source_size=t[3] or 0,
                    source_uploaded_at=t[6],
                    timings_id=existing.get(fingerprints[t[0]]) if fingerprints[t[0]] else None,
                )
                for t in tracks
            ],
            batch_size=500,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0024_recitation_versions"),
    ]

    operations = [
        migrations.RunPython(create_initial_versions, migrations.RunPython.noop),
    ]
