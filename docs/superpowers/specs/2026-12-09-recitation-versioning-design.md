# Recitation versioning (B40) — design

Date: 2026-12-09 · Branch `feat/recitation-versions` (backend + frontend)

## Problem

Text assets, mushafs and fonts have numbered versions (`AssetVersion`) with a summary, history,
restore and delete rules. Recitations have none: re-uploading a surah's MP3 (delete + upload, the
key is fixed per surah) or editing its timings overwrites the only copy. Consumers cannot pin a
recitation to a known state, and a publisher cannot go back.

## Decisions

1. **A version covers both audio and timings, per quality.** A recitation version is a frozen
   snapshot of one `RecitationQuality`: for every surah track, the audio file (by sha256) plus its
   ayah, word and sentence timings and the timing source metadata. Echo/delay qualities have their
   own offsets, so each quality has its own number sequence (`1.0`, `1.1`, `2.0`, …, same
   `major.minor` scheme and `bump` as mushafs and fonts).
2. **Edits stay live; a version is published explicitly.** Uploads, deletes, timing uploads,
   editor saves, review and "approve all" keep changing the live tracks exactly as today, and every
   consumer surface that does not name a version keeps serving the live tracks (backward
   compatible). The portal shows the *unversioned changes* since the latest version (surahs added,
   removed, audio replaced, timings changed) and a "Publish version" action freezes them into the
   next number with a summary (en/ar). So timing-only edits never create versions on their own;
   they accumulate like a draft and are published as one version. Review state (approved/flagged)
   is not part of a version: it is editorial, not something consumers get.
3. **Storage: content-addressed, deduplicated by sha256.** Live keys stay as they are (no change to
   the upload or delete code paths). When a version is published, a Celery task copies (server-side
   `CopyObject` on R2) each surah's audio that is not yet frozen to
   `uploads/assets/{asset}/recitations/{quality}/versions/{sha256}.mp3`. A file already stored under
   that sha256 (an unchanged surah, or the same MP3 uploaded again) is not stored twice, so an old
   version only costs the surahs whose audio really changed. Timing snapshots are deduplicated the
   same way (`RecitationTimingSnapshot`, keyed by a fingerprint of the timing content), so an
   unchanged surah's timings are stored once across all versions. Files no version uses any more
   (after a version or quality is deleted) are removed by a task.
4. **Reuse `AssetVersion`, not a second version table.** A recitation version is an `AssetVersion`
   row with the new nullable FK `recitation_quality`. It reuses number, label/summary (en/ar via
   modeltranslation), `created_by`, audit history, and `first_published_at` / withdrawal / removal
   fields, which is what the quran-pm package registry and Dependabot already work with, so CLI
   pinning (follow-up) needs no new concepts. `AssetVersionEntry` / `AssetVersionChange` are keyed
   to text units and hold text; a surah snapshot needs a file key, sha256, size, duration and a
   timings blob, so it gets a small table `RecitationVersionTrack` (one row per surah per version).
   The change list of a version is computed by comparing it with the previous version (per surah:
   added / removed / audio / timings), not stored.
5. **The existing per-quality JSON export rows stay.** Today each quality has one `AssetVersion`
   named after the quality slug holding the live recitations JSON (rewritten on every change and
   served by the gallery download). They keep doing that; recitation versions are told apart by
   `recitation_quality IS NOT NULL`, and the newest-wins "version consumers get" for recitations
   ignores them (`Asset.get_published_version`), so the gallery download is unchanged.
6. **Restore** makes the live tracks equal to an older version (copies its audio back to the live
   keys, replaces timings, recreates or deletes surahs) and publishes the result as a new version
   ("Restored from 1.2"), like text-asset restore. Live changes not in any version are first
   published as their own version, so a restore never loses work. Sliced ayah MP3s and waveform peaks of the
   restored surahs are rebuilt by the existing tasks; the quality's JSON export is rebuilt.
7. **Delete**: only the newest version of a quality can be deleted (A1 rule); the live tracks are
   untouched.
8. **Existing data becomes version 1.0.** A data migration creates version `1.0` for every quality
   that has tracks, with its current audio and timings, summary "Initial version" / "الإصدار الأول".
   Its audio still points at the live keys (a migration must not copy R2 objects); the deploy runs
   `manage.py freeze_recitation_versions` once, and the track-file cleanup (B41) freezes any
   unfrozen version audio before it deletes a live file, so a deleted-and-reuploaded surah never
   loses its version-1.0 audio.

## Data model

- `AssetVersion.recitation_quality` FK → `RecitationQuality` (null, CASCADE, `related_name="versions"`);
  unique `(recitation_quality, name)` when set.
- `RecitationTimingSnapshot`: `fingerprint` (unique, sha256 hex of the canonical timing JSON),
  `data` (JSON: `ayahs`, `words`, `sentences`, `source`), counts.
- `RecitationVersionTrack`: `version` FK, `surah_number`, `audio_name` (storage name), `audio_frozen`,
  `audio_sha256`, `size_bytes`, `duration_ms`, `original_filename`, source fingerprint of the live
  file it was taken from (`source_name`, `source_size`, `source_uploaded_at`), `timings` FK (null:
  no timings). Unique `(version, surah_number)`.

## API

Portal (`/portal/`, permission as the recitation's tracks):
- `GET  recitations/{slug}/qualities/{quality}/versions/` — list (number, label, summary, created by/at,
  surah count, frozen state, delete_blocked_reason).
- `GET  …/versions/pending/` — unversioned changes since the latest version.
- `POST …/versions/` — publish `{bump, label_en, label_ar, summary_en, summary_ar}`; 400
  `no_changes` when the live tracks equal the latest version.
- `GET  …/versions/{id}/changes/` — per-surah changes against the previous version.
- `PATCH …/versions/{id}/` — label/summary. `DELETE …/versions/{id}/` — newest only.
- `POST …/versions/{id}/restore/` — `{summary_en?, summary_ar?}`.

Public: `GET /recitations/{asset_id}/?quality=&version=1.2` serves that version's tracks and ayah
timings (same shape); `GET /recitations/{asset_id}/versions/?quality=` lists versions. Omitting
`version` behaves exactly as before.

## Out of scope (follow-ups)

- quran-pm: recitations are not installable yet (`NON_INSTALLABLE_CATEGORIES`); pinning by version
  and Dependabot release notes come with that work.
- New-version emails to subscribers for recitations (not sent; question logged).
- Torrents per version (B42), generated lower qualities (B43): each generated quality gets its own
  sequence automatically.
