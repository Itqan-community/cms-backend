# Recitation versioning (B40) — plan

Spec: `docs/superpowers/specs/2026-12-09-recitation-versioning-design.md`. TDD for each step.

## Backend
1. Models: `AssetVersion.recitation_quality`, `RecitationTimingSnapshot`, `RecitationVersionTrack`;
   schema migration (content + audit history field); `get_published_version` ignores recitation versions.
2. Repository `apps/content/repositories/recitation_version.py`: live fingerprints (SQL aggregate
   md5 per track and level), timing snapshot read/write, version rows, entries, unreferenced files.
3. Service `apps/content/services/recitation_version.py`: pending changes, publish, changes vs
   previous, update, delete (newest only), restore; storage helpers (copy, sha256) in
   `apps/content/services/recitation_version_storage.py`.
4. Tasks: `freeze_recitation_version_audio_task`, `delete_unused_recitation_version_files_task`;
   hook in `delete_recitation_track_files_task` (freeze before deleting a live file);
   command `freeze_recitation_versions`.
5. Data migration: version 1.0 for every quality with tracks (tested on scratch DB with seeded data).
6. Portal endpoints `apps/content/api/portal/recitation_versions.py`; public `version` param +
   versions list.
7. i18n (ar), docs (ARCHITECTURE.md, docs-website recitations page), query counts vs base.

## Frontend
1. Models + `RecitationVersionsService`.
2. `recitation-versions-panel` component on the recitation detail page (selected quality):
   pending changes, publish modal (bump, label, summaries), history table, changes drawer,
   edit summary, restore (confirm), delete newest. i18n en/ar. Specs.
3. Checks from AGENT-BRIEF; browser check via sonnet sub-agent.
