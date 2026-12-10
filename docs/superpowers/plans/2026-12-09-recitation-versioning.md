# Recitation versioning (B40) — plan

Spec: `docs/superpowers/specs/2026-12-09-recitation-versioning-design.md`, revised 2026-12-10
(drafts, then approve, then publish). Each step is test-first and gets its own commit.

## Backend (rework on top of the first B40 commits)

1. **Models**:
   - `RecitationSurahTrack.is_published`, with uniqueness `(quality, surah_number, is_published)`
   - `RecitationQuality.published_version`
   - drop `RecitationVersionTrack.audio_frozen` / `audio_sha256`
   - rewrite migrations 0024 / 0025 (never deployed), plus the audit history migration
2. **Data migration** (0025):
   - existing rows become published version 1.0
   - INSERT … SELECT draft copies of tracks, ayah, word and sentence timings, and sources
   - peaks move to the draft
   - test it on a scratch DB with seeded tracks and timings
3. **Storage**:
   - unique draft upload keys (direct upload, admin `upload_to`); `parse_key` accepts the token
   - reference-counted file cleanup across draft and published rows and version tracks
   - single-row deletes go through the cleanup task
   - remove the freeze task, command and copy helpers
4. **Draft-only editing**: every portal write path and query (tracks, upload duplicate check,
   timings, editor, review, delete timings, bulk delete) filters `is_published = false`. Slicing
   skips draft rows.
5. **Serving**: every consumer read filters `is_published = true`:
   - public, tenant and internal track lists, recitation lists and detail
   - ayah slices and range clips
   - samples and previews
   - `timing_level` / package catalog
   - the JSON export
   - usage reports
   - caches

   Qualities with no published version are treated as hidden. The public `?version=` and the
   versions list cover published versions only.
6. **Slices**: content-addressed slice keys; the public ayah endpoint reads the row's
   `audio_file`, not a rebuilt key.
7. **Version service**:
   - create version (draft → version, surah changes as `AssetVersionChange`, optional
     reviewed-timings setting)
   - review (approve / comment / approve all with `portal_review_content`)
   - publish (`portal_publish_content`, all approved, rollback reason, materialize published rows,
     on-commit slice, JSON, cache and CDN purge)
   - restore to draft; delete rules
8. **CDN purge helper**: `apps/core/cdn.py` `purge_cdn_urls`, settings `CLOUDFLARE_ZONE_ID` /
   `CLOUDFLARE_CACHE_PURGE_TOKEN` (no-op when unset). Called after the JSON export rebuild.
9. **Portal API**:
   - `POST versions/` (create)
   - `POST versions/{id}/publish/`
   - `GET versions/{id}/changes/` with review state
   - `POST versions/{id}/changes/approve/`
   - `PATCH versions/{id}/changes/{change_id}/`
   - `published_version` and `is_published` on the quality and recitation schemas
10. **Docs, i18n, query counts**: i18n (ar) and docs. Compare query counts on the served endpoints
    with `origin/staging` and keep them flat.

## Frontend

1. Models and service methods: create version, publish, review changes (approve, comment, approve
   all), quality `published_version`.
2. Versions panel:
   - "Create version" instead of "Publish version"
   - version states
   - review controls per surah and approve all
   - publish button with the rollback reason
   - restore to draft
   - "Not published yet" tags on the recitation detail and list
3. Run the checks from AGENT-BRIEF, then a Chrome check on :4471 (sonnet sub-agent), English and
   Arabic.
