---
id: index
title: API Reference
slug: /reference/api/
sidebar_label: Overview
sidebar_position: 0
hide_title: false
---

# API Reference

The Quranic CMS API is a REST API for Quranic recitation data — reciters, recitations, riwayat, qira'at, and ayah-level audio timings — plus the text of tafsirs and translations per ayah, from verified publishers. Base URL: `{{API_BASE}}`.

## Quick links

| | |
|---|---|
| [Quickstart](/docs/getting-started/quickstart) | Make your first API call in under a minute |
| [API Guides](/docs/guides/api-design) | Design conventions, pagination, localization, and more |
| [Authentication](/docs/getting-started/authentication) | OAuth 2 token endpoints (for privileged operations) |

## Conventions

- **Response shape** — [Response Structure](/docs/guides/response-structure): all list endpoints return `{count, results}`.
- **Pagination** — [Pagination](/docs/guides/pagination): `page` and `page_size` params, default 20, max 1 000.
- **Localization** — [Localization](/docs/guides/localization): pass `Accept-Language: ar` for Arabic text in all name/bio fields.
- **Errors** — [Error Handling](/docs/guides/errors): every non-2xx response uses `{error_name, message, extra}`.

## Resource groups

**Reciters** — Verified Quran reciters with name, bio, and recitation count. Start with [List Reciters](/docs/reference/api/apps-content-api-public-reciters-list-reciters).

**Recitations** — Full recitation records linking a reciter, riwayah, qiraah, and publisher. Each includes surah-level track counts. Start with [List Recitations](/docs/reference/api/apps-content-api-public-recitation-list-list-recitations).

**Recitation Tracks** — Surah-level audio track entries for a given recitation, including ayah timings. Start with [List Recitation Tracks](/docs/reference/api/apps-content-api-public-recitation-track-list-list-recitation-tracks).

**Text Assets** — Tafsirs, translations and other text assets for one ayah or a short range, several assets per call. Start with [Get Ayah Text](/docs/reference/api/apps-content-api-public-ayah-text-get-ayah-text) and the [Ayah Text guide](/docs/guides/ayah-text).

**Riwayahs** — Narration chains (e.g. Hafs an Asim, Warsh). Start with [List Riwayahs](/docs/reference/api/apps-content-api-public-riwayahs-list-riwayahs).

**Sample Data** — Ready-made developer samples for one ayah: Quran text with uthmani script, tafsir, translation, and a playable recitation with ayah timings. Start with [Get Joined Ayah](/docs/reference/api/apps-content-api-public-samples-get-joined-ayah).

**Issue Reports** — Let your users report a mistake in an asset; the report reaches its publisher. Start with [Create Issue Report](/docs/reference/api/apps-content-api-public-issue-reports-create-public-issue-report) and the [Reporting Issues guide](/docs/guides/issue-reports).

**Authentication** — Token issuance and revocation for authenticated operations. See the [Authentication guide](/docs/getting-started/authentication).
