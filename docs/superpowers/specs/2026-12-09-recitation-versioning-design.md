# Recitation versioning (B40) — design

Date: 2026-12-09, revised 2026-12-10 after the user's answer to Q200 · Branch `feat/recitation-versions`
(backend + frontend)

## Problem

Text assets, mushafs and fonts have numbered versions (`AssetVersion`), and apps get only what was
reviewed and published. Recitations have neither. Re-uploading a surah's MP3 or editing its timings
changes what apps download at once. Consumers can't pin a known state, and a publisher can't go back.

## Decision (Q200, user, 2026-12-10)

Recitations follow the text-asset model. Uploads and timing edits are a **draft**. Apps get a
recitation's audio and timings only after a version is **approved and published**.

## Concepts

- **Draft**: the working tracks of a quality. These are the `RecitationSurahTrack` rows with
  `is_published = false`, plus their ayah, word and sentence timings and timing source. Every portal
  tool (upload, delete, bulk delete (B41), timing upload, timestamp editor, B32 per-ayah review, B38
  approve-all, delete timings) acts on the draft only. Nothing in the draft is served.
- **Version**: an `AssetVersion` row with `recitation_quality` set. "Create version" freezes the
  draft into it. Each surah's audio is stored by name (`RecitationVersionTrack`) and its timings by
  content (`RecitationTimingSnapshot`, deduplicated by fingerprint). Numbering is `major.minor` per
  quality from 1.0, as for mushafs and fonts. A version also records one `AssetVersionChange` per
  surah that differs from the previous version (unit = surah, `change_type` added / modified /
  removed). Review happens on those changes.
- **Review**: the text-asset review models and permissions. A reviewer with "Review content"
  (`portal_review_content`) approves or comments on each surah change (`AssetVersionChangeReview`,
  `ReviewStateChoice`), or approves them all. The B32 per-ayah timing review stays a separate editor
  tool on the draft. The setting `RECITATION_VERSION_REQUIRES_REVIEWED_TIMINGS` (default off;
  question B40-240) refuses "Create version" while any draft ayah timing is not approved.
- **Published version**: `RecitationQuality.published_version`. Someone with "Publish content"
  (`portal_publish_content`) publishes a version, as for mushafs, fonts and text assets. Every change
  in it must be approved first (`version_not_approved`). Publishing an older version is a rollback
  and needs a reason, as for text assets. The published version's tracks are kept as
  `RecitationSurahTrack` rows with `is_published = true`, with their own timing rows and sliced ayah
  MP3s. Consumers read only these rows, so their queries keep their shape: one extra indexed filter,
  no extra queries.

## Serving

Every consumer surface reads the published rows (`is_published = true`) and never the draft:

- public and tenant recitation lists, track lists and detail
- sliced ayah MP3s and the ayah-range clip
- samples and previews
- the package catalog (`timing_level`)
- the gallery and its download (the per-quality recitations JSON export is built from the published
  rows)
- usage reports
- the public `?version=` pin and the versions list (published versions only, i.e. those with
  `first_published_at` set)

A quality with no published version has no served rows. It is treated like a hidden quality: left
out of quality lists, and refused by `?quality=`.

## Storage

Drafts must never overwrite a published file, so no writer changes a stored object in place any
more:

- **Draft uploads** get a unique key, `uploads/assets/{asset}/recitations/{quality}/{surah:03}-{token}.mp3`,
  with a fresh random token per upload. Publishing points the published row (and the version track)
  at the same name, so publishing copies no audio. Restore points the draft back at a version's
  names, again with no copy. Files already stored (the old fixed keys `{quality}/{surah:03}.mp3` and
  `recitations/{surah:03}.mp3`) are never written again, so they are immutable too.
- **The B40 freeze copies are removed** (`audio_frozen`, the freeze task and command, the
  `versions/{sha256}.mp3` copies). With immutable keys a version can point straight at the uploaded
  file.
- **Files are reference-counted.** A track file is deleted only when no draft row, published row or
  version track names it. This check runs in the existing B41 cleanup task, under the same storage-key
  locks. Single-row deletes go through the same task instead of the per-row file delete, for audio
  and peaks.
- **Sliced ayah MP3s** are made for published rows only, under content-addressed names:
  `{quality}/{surah:03}/ayah_{n:03}_{token}.mp3`. The token is a hash of the audio name and the
  ayah's start and end, built like the range clip's. A re-slice never overwrites a served URL.
  Unchanged surahs keep their rows and slices across publishes. Slices made before this change
  (`ayah_{n:03}.mp3`) stay valid where nothing changed.
- **Waveform peaks** belong to draft rows only (the editor). Published rows have none.
- **CDN purge.** The only served URL whose content can still change is the per-quality recitations
  JSON export (`AssetVersion.file_url` is rewritten in place). After each rebuild its URL is purged
  from the Cloudflare edge (`purge_cdn_urls`, zone and token from settings, a no-op when unset).
  Staging caches storage GETs for 4 hours.

## Publish

Steps, in one transaction with the quality row locked:

1. Check permission, that every change is approved, that the version wasn't removed, and the rollback
   reason when publishing an older version.
2. For each surah, compare the version track (audio name and timing fingerprint) with the current
   published row:
   - unchanged: kept as is
   - changed or added: the old published row is deleted and a new one is created from the version
     (track row, then ayah, word and sentence timings and the timing source, all bulk-created from the
     snapshot)
   - gone from the version: the published row is deleted
3. Set `published_version` and `first_published_at`. Versions rolled back past get the
   `withdrawal_reason`.
4. On commit:
   - slice the new rows
   - rebuild and purge the JSON export
   - invalidate the recitation caches
   - hand the files of the deleted rows to the reference-checked cleanup

Reviewed timing state (approved / flagged) is editorial. It is not part of a version or of the
published rows.

## Create version, restore, delete

- **Create version** (permission "update recitation"): refused with `no_changes` when the draft
  equals the newest version. It writes the version, its tracks, its snapshots and its surah changes.
- **Restore** (permission "update recitation") loads a version into the draft: draft rows are pointed
  at its audio names and their timings replaced from its snapshots. Draft changes not in any version
  are first saved as their own version, so nothing is lost. The restored draft is then submitted and
  published like any other. Restore no longer publishes anything.
- **Delete** (permission "delete recitation"): only the newest version, and never the published one
  or one that was ever published (A1 rule).

## Migration (nothing disappears on deploy)

For every quality with tracks, the data migration:

1. Creates version 1.0 ("Initial version" / "الإصدار الأول") from the current rows. It sets
   `first_published_at`, makes it the quality's `published_version`, and auto-approves it (it records
   no changes to review).
2. Marks the existing rows as published (`is_published = true`). They keep their ids, files and
   slices, so every served URL and id stays the same.
3. Copies them as the draft (`is_published = false`), with INSERT … SELECT for tracks and their
   ayah, word and sentence timings and sources. The draft keeps the review state and the waveform
   peaks; the published rows drop their peaks. Draft ayah rows have no slice.

Tested on the scratch DBs with existing tracks and timings.

## Portal

- **Recitation list and detail**: a "Not published yet" tag on qualities (and recitations) with no
  published version.
- **Versions panel, per quality**:
  - draft changes since the newest version, with a "Create version" action
  - version rows showing their state: awaiting review (n of m approved), approved, published, or
    published before
  - per-surah changes with approve and comment (review permission) and "Approve all"
  - publish, with a rollback reason when publishing an older version (publish permission)
  - restore to draft, edit summary, delete newest

## Coordination

- **B43 (#661, generated qualities)**: the generated qualities must be made from the draft upload and
  published together with their source quality's version. Not built here; listed in the PR.
- **B41 bulk delete** deletes draft rows only, so it becomes a draft change like any other.

## Out of scope (follow-ups)

- quran-pm pinning and Dependabot release notes (recitations are not installable yet).
- New-version emails to subscribers for recitations (question B40-207 stays open).
- Deduplicating identical re-uploads by sha256 (each upload is one object).
