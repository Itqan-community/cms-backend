# Fanar — System Architecture

This document provides an overview of the Fanar system architecture from a product perspective, showing the main components, their responsibilities, how they interact, and where the system boundaries lie.

---

## Overview

Fanar is a **Quranic Content Management System** designed to help **Publishers** distribute high-quality, licensed content while enabling **Developers** to integrate it into their applications.

```mermaid
flowchart TB
    subgraph External["External Users"]
        DEV["Developers"]
        PUB["Publishers"]
        STAFF["Internal Staff"]
    end

    subgraph ItqanCMS["Fanar Platform"]
        CMS_API["CMS API<br/>(Internal Frontend)<br/>cms-api/"]
        DEV_API["Public API<br/>(Developers' API)<br/>/"]
        TENANT_API["Tenant API<br/>(Publisher SaaS)<br/>tenant/"]
        PORTAL_API["Portal API<br/>(Admin CRUD)<br/>portal/"]
        CORE["Core System"]
    end

    DEV -->|"Create Account & OAuth Apps"| CMS_API
    DEV -->|"Consume Content (OAuth2)"| DEV_API
    PUB -->|"Branded Domain Access"| TENANT_API
    STAFF -->|"Upload & Manage Content"| PORTAL_API
    CMS_API --> CORE
    DEV_API --> CORE
    TENANT_API --> CORE
    PORTAL_API --> CORE
```

---

## User Types

The system serves **four distinct API surfaces**, each with their own audience and authentication mechanism:

| API | Mount | Purpose | Authentication |
|-----|-------|---------|----------------|
| **CMS API** (Internal) | `cms-api/` | Powers the frontend SPA. Users can create accounts, explore the platform, and create OAuth applications. | django-allauth (JWT), social login (Google/GitHub) |
| **Public API** (Developers') | `/` (root) | Public-facing API consumed by external developers using OAuth applications created via the CMS API. **Expected to receive the majority of traffic.** | django-oauth-toolkit (OAuth2 client credentials) |
| **Tenant API** | `tenant/` | Multi-tenant SaaS API for publishers. Each publisher can have their own domain; content is filtered by the `Domain` the request originates from. All tenants share a single database. | JWT/Session |
| **Portal API** | `portal/` | Internal admin portal for uploading, writing, updating, and managing content (full CRUD). All users are internal company staff. | JWT/Session + group-based permissions |

The CMS API also takes the landing page's "contact us to join" form at `POST /cms-api/publisher-inquiries/`
(anonymous, throttled per IP by `PUBLISHER_INQUIRY_THROTTLE_RATE`, default 5/hour). Each request is stored
as a `PublisherInquiry` (read-only in Django admin, with `emailed_at`), then a Celery task emails it to
`PUBLISHER_INQUIRY_EMAIL` (default `connect@itqan.dev`) with `Reply-To` set to the sender. A filled `website` field (a honeypot the form hides) is answered with 200 and dropped.

The portal also exposes `POST /portal/ai/translate/` for the create forms: it translates the
Arabic name/description/bio fields to English with the Gemini free tier (`mode=translate`), or
writes the description fields from the matching Arabic / English Wikipedia articles and returns their `sources`
(`mode=web`). Arabic values whose English is already filled go in `reference`: they are prompt
context only (e.g. the Arabic description helps name the asset) and are never returned. In `web`
mode, `fill_arabic` names description/long_description/bio fields whose Arabic is empty; the same
call writes them in Arabic and returns them in `fields_ar`. It needs any portal create permission for mushafs, text assets, fonts,
recitations or reciters, or (for the version forms and the content editor's commit message) the
update permission for text assets, mushafs or fonts or the text-asset content edit permission, and returns `ai_translate_empty` (400), `ai_rate_limited` (429, a per-minute
limit: retry shortly), `ai_quota_exceeded` (429, the free daily limit) or `ai_unavailable` (503).
With `slug_for` (asset create forms) the same call also returns the new asset's suggested `slug`
(see Asset below), so each click is one Gemini call.

`GET /portal/asset-counts/` feeds the portal home: for each asset type that has a portal list
(text, mushaf, font, recitation) and whose read permission the caller holds at the `X-Tenant`
publisher, it returns `total` (drafts included) and `drafts`, and for text assets a per-tag
breakdown (an asset with two tags counts under both). It needs `portal_access` and is scoped like
the lists (`request.publisher_q()`). It runs two `GROUP BY` queries whatever the number of assets,
cached per scope and language with the usage reports' `cached()` helper for 60 seconds. Saving
(category, status or publisher), deleting or retagging an asset bumps a version in the cache key,
so the change shows on the next request.

---

## Core Domain Models

The system is built around a hierarchy of content entities that ensure **authenticity**, **versioning**, and **controlled access**.

```mermaid
erDiagram
    Publisher ||--o{ Resource : "uploads"
    Publisher ||--o{ PublisherMember : "has members"
    User ||--o{ PublisherMember : "belongs to"
    Publisher ||--o{ PublisherGroup : "owns roles"
    PublisherGroup ||--|| Group : "names"
    Group ||--o{ PublisherMember : "grants permissions to"

    Resource ||--o{ ResourceVersion : "has versions"
    Resource ||--o{ Asset : "derives"

    Asset ||--o{ AssetVersion : "has versions"
    AssetVersion }o--|| ResourceVersion : "linked to"
    Asset }o--o| MushafLayout : "paginated by (template=page)"

    Asset ||--o{ AssetLanguage : "provides languages"
    AssetLanguage }o--o| AssetVersion : "publishes (published_version)"
    Asset ||--o{ AssetColumn : "has text columns"
    Asset }o--o{ AssetTag : "tagged (text assets)"
    Publisher ||--o{ Shelf : "runs (community packages)"
    Shelf |o--o{ Asset : "lists"
    AssetVersion ||--o{ AssetVersionEntry : "holds cells"
    AssetVersion ||--o{ AssetVersionChange : "records per-cell deltas"
    AssetVersion ||--o{ PackageExport : "converted to (json, sqlite)"
    AssetColumn ||--o{ AssetVersionEntry : "holds"
    AssetColumn ||--o{ AssetVersionChange : "changed in"
    AssetVersionChange ||--o| AssetVersionChangeReview : "reviewed as"
    PublisherMember ||--o{ MemberLanguage : "works in languages"

    Asset ||--o{ AssetAccessRequest : "receives"
    Asset ||--o{ AssetAccess : "grants"

    User ||--o{ AssetAccessRequest : "submits"
    User ||--o{ AssetAccess : "holds"
    User ||--o{ AssetVersionChangeReview : "reviews"
    User ||--o| Developer : "has profile"

    PUBLISHER {
        string name
        string slug
        string description
        boolean is_verified
    }

    PUBLISHERGROUP {
        int group_id
        int publisher_id
        string name_en
        string name_ar
    }

    PUBLISHERMEMBER {
        int publisher_id
        int user_id
        int group_id
        string status
    }

    RESOURCE {
        string name
        string category
        string license
        string status
    }

    RESOURCEVERSION {
        string semvar
        file storage_url
        int size_bytes
    }

    ASSET {
        string name
        string category
        string license
        string format
        string template
        boolean is_open_access
        boolean in_gallery
        boolean in_public_api
        boolean in_cli
        boolean in_tenants
        int shelf_id
    }

    SHELF {
        string owner
        string slug
        string name
        datetime suspended_at
        text suspension_reason
    }

    ASSETTAG {
        string slug
        string name
        boolean is_builtin
    }

    ASSETVERSION {
        string name
        string label_en
        string label_ar
        text summary_en
        text summary_ar
        file file_url
        int size_bytes
        datetime first_published_at
        string withdrawal_reason
        datetime removed_at
        json column_keys
    }

    ASSETCOLUMN {
        int asset_id
        string key
        string label_en
        string label_ar
        int order
    }

    ASSETLANGUAGE {
        int asset_id
        string language
        boolean is_source
        string status
        int published_version_id
    }

    ASSETVERSIONENTRY {
        int version_id
        int surah_id
        int ayah_id
        int word_id
        int page_no
        int from_ayah_id
        int to_ayah_id
        int from_word_id
        int to_word_id
        text text
        int order
    }

    ASSETVERSIONCHANGE {
        int version_id
        int surah_id
        int ayah_id
        int word_id
        int page_no
        int from_ayah_id
        int to_ayah_id
        int from_word_id
        int to_word_id
        string change_type
        text old_text
        text new_text
    }

    ASSETVERSIONCHANGEREVIEW {
        int change_id
        string state
        text comment
        int reviewed_by_id
        datetime reviewed_at
    }

    MEMBERLANGUAGE {
        int member_id
        string language
    }

    MUSHAFLAYOUT {
        string name
        int page_count
    }
```

---

## Component Responsibilities

### 1. Publisher

The **Publisher** represents an organization or individual who owns and uploads original content.

- Uploads **Resources** (original, unmodified content)
- Manages licensing terms for their content
- Can require approval for each usage request or enable auto-approval
- Has members, each assigned a **role**: a permission group the publisher owns (`PublisherMember.group`, a Django `auth.Group` with a `PublisherGroup` row naming its publisher)
  - Roles are defined by the publisher's admins through `/portal/groups/` (with `X-Tenant`); nothing is hardcoded or seeded. Each publisher sees and assigns only its own roles, and role names are unique per publisher
  - A role's `auth.Group.name` is opaque (`publisher:<id>:<uuid>`) because Django group names are globally unique; the names admins see live on `PublisherGroup`
  - Each role has an English and an Arabic name (`name_en` / `name_ar`, modeltranslation), both required when creating or renaming and each unique within the publisher. Responses carry `name` in the request's language (`Accept-Language`) plus both names; the groups list searches either name and orders by `name_en` or `name_ar`
  - Permissions are shown by name in the reader's language: `GET /portal/groups/permissions/` lists every permission (`code_name`, `name`) for the role editor, group detail returns its permissions the same way, and the Django admin's permission pickers use the translated names
  - Invitation and welcome emails name the publisher and role in each recipient's preferred language
  - A new publisher starts with no roles: Itqan staff create its first admin role through the portal
  - An editor can only put permissions into a role that they hold at that publisher themselves (`permission_not_grantable`); staff are unrestricted. A role still assigned to members cannot be deleted (`group_in_use`)
  - Members are invited by `group_id`, which must be one of the inviting publisher's roles (`invalid_group` otherwise)
  - Membership is per-publisher, so one user may hold a different role at each publisher they belong to
- **Authorization is per publisher.** A user's permissions at a publisher are their global permissions (direct user permissions and global groups such as Itqan Internal) plus the role on their ACTIVE membership there (`apps.publishers.services.effective_permissions`). Roles are never mirrored into `user.groups` and never count at another publisher
  - Portal checks use the `X-Tenant` publisher. Without it only global permissions apply, plus `portal_access` for users with an active membership, so leaving the header out never combines a user's roles across publishers
  - `GET /portal/publishers/me/` (the portal's tenant picker) needs only `portal_access`: it lists the caller's own memberships (staff see every publisher), each with the caller's effective `permissions` there. The portal gates its UI on the selected publisher's list. Each entry also carries `has_website`: true when the publisher has at least one `Domain` row (active or not), i.e. a website served through the tenant API
  - The profile's `permissions` (`GET /cms-api/auth/profile/`) is the union across all memberships, kept for display compatibility only
  - Issue reports belong to their asset's publisher: list, retrieve, update and delete on `/portal/issue-reports/` see only reports in `request.publisher_q()` (404 `report_not_found` otherwise). Reading other people's reports (list, retrieve, comment thread) needs `portal_view_issue_reports` at the `X-Tenant` publisher, and commenting on them needs `portal_reply_issue_reports` (403 `permission_denied`; reply implies view). Without the view right a member sees only their own reports (the list is filtered, anything else is 404); without `X-Tenant` no role applies, so a member sees only their own there too. A reporter always reads and comments on their own report, and edits or deletes it while pending, whatever their role. Staff need neither permission. A user with no membership (a consumer who reported from the gallery) sees no report in the portal. Both permissions were given to every existing publisher role when they were introduced (`publishers.0010`), since every member could read and answer reports before. Changing a report's status (`PATCH`) is open to staff and to members who may edit the asset at the asset's own publisher (`TRIAGE_PERMISSIONS` in `apps.content.services.issue_report`: `portal_update_recitation`; `portal_update_text_asset` or `portal_edit_text_asset_content`; `portal_update_mushaf`; `portal_update_font`), so the timing editor and the text grid can resolve what they fix. Such a member changes the status only: the description and location stay the reporter's (403 `permission_denied`). Other members may edit only their own pending reports, and a status they send is ignored. The tenant API is create-only: `POST /tenant/issue-reports/` files a report from a publisher's website, and no tenant route reads, edits or deletes existing reports. Creating one stays open to any signed-in user, since the gallery reports on any asset without `X-Tenant`; with `X-Tenant` set the asset must belong to that publisher (404 `asset_not_found` otherwise). The portal form picks its asset from `GET /portal/issue-report-assets/` (the selected publisher's assets, searchable by name)
    - A report carries a `context` (JSON) pointing at where the issue is, validated per asset category by `apps.content.services.issue_context`. It is required on create for: recitation and text assets `{surah, ayah}` (surah 1–114, ayah within that surah), narrowed for text assets to the rows of their template: word and word-group templates take `{surah, ayah, word}` (`word` is the position in the ayah, within its word count; required, 400 `invalid_issue_context` "Choose the word." without it; reports from before this keep their ayah-only context and still mark every word of the ayah) and the page template takes `{page}` (a page of the asset's own layout, not the standard numbering), mushafs `{page}`, fonts `{page?, glyph?}` with at least one (page within the asset's `MushafLayout.page_count` when it has one, else 1–32767; glyph up to 32 characters). Other categories take none. A missing, incomplete or ill-fitting context returns 400 `invalid_issue_context`. On update, leaving `context` out keeps it (so reports from before this field, with a null context, can still change status or description); a sent context must be complete. The portal adds the asset's `asset_template` to reports and `template` to the asset picker so its form can ask for the right fields. Responses add `context_label` (e.g. "Al-Baqarah 2:255", "Al-Baqarah 2:255 · Word 3", "Page 12") in the request language; the status-change email shows it in the recipient's language
    - Reports have a comment thread (`ContentIssueReportComment`: report, author, body, created_at). `GET`/`POST /portal/issue-reports/{id}/comments/` list it oldest first and add to it, for anyone who can see the report there (404 `report_not_found` otherwise; adding needs `portal_reply_issue_reports` unless it is the commenter's own report, 403 `permission_denied`; 400 `comment_empty` / `comment_too_long` for a body that is blank after removing HTML or over 2000 characters). A comment from anyone but the reporter emails the reporter (`emails/issue_comment.html`, in their language; for an app report, its contact address) after commit. The portal shows the reporter's email to staff only (`reporter.email` is null for publisher members), so members reach reporters through comments. A deleted author leaves the comment with `author: null`
    - Apps report issues for their end users with `POST /issue-reports/` on the public API (`apps/content/api/public/issue_reports.py`). It needs an API key (401 `authentication_required` without one) and takes the asset by `asset_id` or `asset_slug` (exactly one, else 400 `validation_error`); the asset must be ready and listed to consumers (404 `asset_not_found`), and a restricted asset needs the same approved access as its content (403 `access_denied`). The `context` and description rules are the portal's. Such a report has no `reporter`: `source_app` points at the key's `UsageApp` (kept when the key is deleted) and `contact_email` holds an optional address the end user left (400 `invalid_contact_email` when malformed). Replies and status changes are emailed to `reporter.email`, else `contact_email`, without links into Fanar; with neither, nothing is sent. A resend of a still-pending report from the same app with the same asset, description, context and address within a day returns it (200, `created: false`) instead of a second report (201). Two throttles sit on top of the API-wide ones: per app (`PUBLIC_ISSUE_REPORT_APP_THROTTLE_RATE`, 300/hour) and per end user of an app (`PUBLIC_ISSUE_REPORT_END_USER_THROTTLE_RATE`, 10/hour), the end user being the `X-External-User-Id` header or else the caller's IP
    - In the portal, reports carry `source_app` (`{name, slug}`, null for reports made on Fanar), `reporter` (null for app reports), `contact_email` (staff only) and `can_reply_by_email` (whether a comment reaches anyone). `?source=app|fanar` filters the list
    - The text-asset editor grid marks rows with open reports from `GET /portal/content/{category}/{slug}/issues/` (`PORTAL_READ_TEXT_ASSET`, asset in `request.publisher_q()`, else 404 `text_asset_not_found`). It returns the asset's pending and under-review reports grouped by the location they name (`{surah, ayah, word}`, or `{page}` for the page template) in one query, with the rows each group lands on (`unit_ids`), by the asset's own row keys: the ayah (ayah template), the surah (surah template), the named word or, for an ayah-only report, every word of the ayah (word template), or the asset's own page from the report (page template; empty past the layout's last page). Group templates return empty `unit_ids`: the client matches the location to the ranges that hold it. Reports without such a location are left out, including ayah-only reports on page assets (pages are opaque slots with no ayah map, so no page of the asset can be told from an ayah). Reports are asset-wide, so every language's grid shows them. `GET .../versions/{id}/entries/?with_open_issues=true` keeps only the rows those open reports land on (same mapping; a group is kept when its range holds a reported ayah or word), combined with the grid's column filters, so the count and paging cover just those rows. Both need `portal_view_issue_reports` at the `X-Tenant` publisher (staff excepted): without it the issues list is empty and the `with_open_issues` filter keeps no rows, rather than an error, so the grid still opens with no issue markers
  - The profile's `is_staff` tells the frontend the caller is Itqan staff; it unlocks the cross-publisher usage reports (`/portal/admin/usage/`) and lets the legacy board pick any publisher (`GET /portal/usage/board-url/?publisher_id=`)
- The `Itqan Internal` group is global, holds every permission, and is never listed or assignable through the portal APIs. It is the only seeded group, reset to every permission on each `migrate`

### 2. Resource

A **Resource** is the **original, authoritative content** uploaded by a Publisher. It acts as the **source of truth** and remains unmodified.

- Belongs to a single Publisher
- Has a **Category**: `recitation`, `mushaf`, or `text`
- Has a **License** (Creative Commons variants)
- Has a **Status**: `draft` or `ready`

### 3. ResourceVersion

Each **ResourceVersion** represents a specific uploaded file of a Resource, enabling **version tracking**.

- Uses **semantic versioning** (e.g., `1.0.0`, `1.1.0`)
- Contains the actual file (`storage_url`)
- Tracks file size

### 4. Asset

An **Asset** is a **derivation** of a Resource. It represents content that has been adapted or transformed for specific use cases.

> **Example**: A publisher uploads a Tafsir as a PDF (Resource). A contributor then creates a JSON version of the same Tafsir for API consumption — this becomes an Asset derived from the original Resource.

- Linked to a parent Resource
- Inherits or specifies its own license
- Has a globally unique **slug** — the quran-pm CLI package name (`quran-pm add <slug>`) and the
  prefix of downloaded file names. It is set **once, when the asset is created**, and never
  changes afterwards. It follows a fixed template per category:
  `recitation-<reciter>-<riwayah>`, `<first tag>-<words>` for text assets
  (`translation-<language>-<words>` when the first tag is `translation`), and
  `<category>-<words>` for mushafs and fonts (e.g. `tafsir-ibn-kathir`,
  `translation-en-sahih-international`, `recitation-mishary-alafasy-hafs`). Slugs of assets
  created before the text-asset merge keep their old `tafsir-` / `translation-` prefix.
  - **Suggested, not computed at create.** When the admin clicks Translate on a create form, the
    same `POST /portal/ai/translate/` call (`slug_for`) returns `slug_words`: 1–4 English words
    the Gemini free tier derives from the name (transliterating Arabic), or the reciter and
    riwayah names for a recitation. `AssetSlugService.slug_from_words` turns them into the
    template slug; the form shows it, requires it before saving, and sends it back as `slug`.
    When the call fails the admin types it instead.
  - **Creating never calls AI** (`AssetSlugService.resolve_slug`), so the request does not wait on
    Gemini. A sent slug must be `[a-z0-9-]`, ≤ 50 characters and carry the category prefix
    (the first tag for a text asset; `asset_slug_invalid`, 400); without one (non-portal callers), the template is built from the
    slugified names.
  - Collisions get `-<year>` (recitations) and then `-2`, `-3`, …, including a suggested slug taken
    since it was suggested; one taken by a concurrent create between the check and the insert is
    retried with a suffix in `Asset.save()`. Assets created outside these services (admin, fixtures)
    get the model's plain slugify fallback.
- Can have multiple preview images
- Has a **status**, `draft` or `ready` (`Asset.status`). Every type's portal create, PUT and
  PATCH take `status` (create defaults to `ready`), so a publisher can mark any asset as a
  draft. A draft stays listed, viewable and editable in the portal, but every consumer surface
  hides it (gallery, public, tenant and developer APIs, the quran-pm CLI), and
  publishing one of its versions neither emails subscribers nor runs Dependabot.
- For recitation assets: linked to a **Reciter** and **Riwayah**, and owns one or more
  **RecitationQuality** variants (see [Recitation-Specific Components](#recitation-specific-components))
- **Text assets** (category `text`) hold tafsirs, translations and any other per-unit Quran
  text. What kind of text an asset holds is its **tags** (`Asset.tags` → `AssetTag`). Itqan
  staff manage the tag list in Django admin; the built-in `tafsir` and `translation` tags (and any
  tag in use) can't be deleted. A text asset needs at least one tag (`text_asset_tag_required`,
  unknown slugs `asset_tag_not_found`); the first one prefixes its slug. `GET /cms-api/asset-tags/`
  lists them. Consumers filter with `?category=text&tag=<slug>` on the gallery and the CLI catalog
  (`/packages/`); a tag filter narrows text assets only, so other categories picked alongside stay
  listed. The pre-merge `category=tafsir` / `category=translation` answer 400 `category_renamed`.
- For text assets: carries a **template** (`surah` / `ayah` /
  `word` / `page`, and for assets tagged `tafsir` only `ayah_group` / `word_group`) that fixes the
  granularity its entries are keyed to — chosen at creation and **immutable afterwards**.
  A `page`-template asset additionally links to a **MushafLayout** (its pagination),
  which every other template leaves unset.
- Group templates: each row covers a publisher-defined **range** — `from_ayah`..`to_ayah`
  or `from_word`..`to_word` on the entry / change — for commentary that explains several
  ayahs together or only part of an ayah. Ranges may overlap, leave gaps and cross ayah /
  surah boundaries; one range appears once per column. Internally a range is keyed by one
  integer, `from_id * 1_000_000 + to_id` (`apps/content/unit_keys.py`), so the content,
  diff and review pipelines handle it like any unit id; changing a range is recorded as
  the old range removed and the new one added. Only the source language adds, moves or
  deletes groups (`POST/PUT/DELETE …/versions/{id}/groups/`, plus `POST …/groups/next/` — a
  blank one-unit group right after the furthest unit any group reaches — and
  `POST …/groups/{id}/extend/` with `by` ±1 to grow or shrink a group's end by one ayah / word);
  a group may be added blank to a draft and is dropped at commit if still blank; a translated language lists
  its source's ranges, may only write text for them (its uploads too), and cannot commit
  text left on a range the source no longer has (`orphaned_groups`). The portal previews a
  range's mushaf text with `GET /portal/content/quran-range/`. The CSV has one row per
  range: `from_surah,from_ayah,to_surah,to_ayah` (ayah group) or
  `from_surah,from_ayah,from_word,to_surah,to_ayah,to_word` (word group, word positions
  within their ayah), then the text columns; group files are always imported strictly.

### 5. AssetVersion

Similar to ResourceVersion, **AssetVersion** tracks each uploaded file version of an Asset.

- Linked to both an Asset and a ResourceVersion
- Contains the actual downloadable file
- Enables tracking of which Asset version corresponds to which Resource version
- For translations and tafsirs, an uploaded CSV is imported into per-unit entries. To
  guide uploaders the portal serves an empty fill-in CSV per template — one row per
  surah / ayah / word / page with a blank cell per text column (before the asset exists,
  the `columns` keys the create form will send, else just `text`; a group template has no
  rows to list, so its sheet is the header alone), in the same columns as a version
  export, so a filled-in sheet imports as is:
  `GET /portal/content/{category}/csv-template/?template=&mushaf_layout_id=&columns=` (asset
  creation; `page` needs the layout; `columns` repeats per key, and invalid or repeated keys
  are refused as on create) and `GET /portal/content/{category}/{slug}/csv-template/`
  (an existing asset's template).
- A translation or tafsir version's file is CSV; the package registry also serves it as
  JSON or SQLite (`format` on `/packages/resolve/…` and `/packages/download/…`, listed in the
  catalog's `formats`). Each conversion is a **PackageExport** (`apps/package_manager/models.py`,
  unique per version and format): built from the version's CSV (or, for a version whose file was
  pruned, its reconstructed content) on the first download in that format, stored next to the
  version's file under `uploads/assets/<asset>/versions/<version>/` so the usage reports count it
  as a download of the version, and deleted with the version. See `ASSET_MANIFEST.md` "Formats".
  Dependabot accepts an entry's `format` in the manifest and lockfile and keeps it through a
  bump; an entry in a format the asset isn't served in is skipped as `format_not_available`
  (`check_format`, the registry's own check).
- For translations, tafsirs, mushafs and fonts, `name` is the **version number**
  (`major.minor`, e.g. `7.0`) and `label` the human-readable version name. The
  package registry only serves versions whose name is a version number, which is why
  publishers never type it. `label` and `summary` are
  bilingual (django-modeltranslation): the portal reads and writes
  `label_en`/`label_ar`/`summary_en`/`summary_ar` (asset create and add-language
  take them as `version_label_en`, …), and a commit's message is its summary — at
  least one language is required (`commit_message_required`). Other categories
  keep a single `summary`, read with a fallback to the other language. Mushafs and
  fonts have one language and no per-ayah content, so they have no drafts or commits:
  a version is numbered when it is uploaded. When the
  fields were split, existing text went into `_ar` when it was mostly Arabic
  script, otherwise into `_en`. Each language has its own
  number sequence. The server issues the number when a version is committed,
  uploaded or restored, and it can't be edited afterwards (`PUT`/`PATCH` change only
  the name and summary). The first version in a sequence takes the caller's
  `version_number` as its start (`version_number_required` /
  `version_number_invalid`); later ones bump the highest existing number by `bump`:
  `minor` (`7.1` → `7.2`, the default) or `major` (`7.1` → `8.0`). Drafts stay
  unnumbered (`name` is blank) until they are committed. Versions that predate
  numbering were renumbered from `1.0` in creation order, with their old names
  moved to `label` (mushafs and fonts in migration
  `content.0005_language_codes_and_mushaf_font_numbers`, into `label_ar` or `label_en` by script).

### 6. MushafLayout

A **MushafLayout** describes one printed mushaf's pagination (e.g. "Madani 604" at
604 pages). Pages are opaque numbered slots with no stored page-to-ayah mapping (an
ayah can straddle a page boundary, which would make such a map lossy). Referenced by
`Asset.mushaf_layout` for `page`-template text assets, and by nothing else.
Migration `content.0004_seed_mushaf_layouts` seeds the two standard printings — Madinah
Mushaf (604 pages) and Shamarly Mushaf (522 pages) — so every environment has
layouts to choose from; further layouts are added through the portal.

---

## Content Lifecycle

```mermaid
flowchart LR
    subgraph Publisher Flow
        A["Upload Resource"] --> B["Create ResourceVersion<br/>(v1.0.0)"]
        B --> C["Set Status: Ready"]
    end

    subgraph Derivation Flow
        C --> D["Create Asset<br/>(Derived from Resource)"]
        D --> E["Create AssetVersion<br/>(linked to ResourceVersion)"]
    end

    subgraph Version Updates
        B -.->|"New version"| F["ResourceVersion<br/>(v1.1.0)"]
        E -.->|"New version"| G["AssetVersion<br/>(linked to v1.1.0)"]
    end
```

### Multi-language content, availability & review

Text assets hold one source-language rendition plus any
number of translation renditions (`AssetLanguage`), each with its own version
history. Languages are stored as codes (`ar`, `en`) on `Asset.language`,
`AssetLanguage.language` and `MemberLanguage.language`, which are compared with each
other; older rows that held names (`Arabic`) were rewritten to codes by migration
`content.0005_language_codes_and_mushaf_font_numbers`.

Each text asset has one or more named text columns (`AssetColumn`): every unit row
holds one *cell* per column (`AssetVersionEntry`, keyed by unit and column). The
column `key` is the CSV header and API name and is the same in every language; its
`label_en` / `label_ar` are only for display, and may be left empty (the key is then
shown). A key is plain ASCII (`a-z`, `0-9`, `_`, starting with a letter) so developers
can use it as a CSV header, JSON field or identifier, and it may not shadow a unit header or any of the importer's unit aliases
(`word_index`, `position`, …). Assets that predate columns — and any new one created
without columns — get a single column keyed `text`, so their files are unchanged:
`Asset.text_columns()` reads it without writing, and the first write saves it
(`Asset.ensure_text_columns()`). The create form may instead give a new asset its
columns (`columns` on `POST /portal/text-assets/`), saved before its first version's
file is imported, so that file can already carry them. A committed version freezes its ordered keys in
`AssetVersion.column_keys`, which is its file's layout; drafts follow the asset's
current columns. Replacing a committed version's file parses it with the asset's
current columns and gives the version those keys, so its stored file carries every
column reviewers approve; columns reordered since that commit are refused
(`major_bump_required`), since its number is already issued. Once a committed version
contains a column, the column can no longer be renamed or deleted. Commits, restores
and file replacements lock the asset before checking the column order, as column
edits do; a file replacement locks its version first, the order publishing uses. Deploying the columns migrations: stop the previous release's workers
before `content.0010` (once it is applied their writes, which set no column, fail);
`0010` is one-way in practice once any unit has cells in two columns.

Every commit — an editor draft committed, an uploaded or replaced version
file, a restore — records a per-cell delta (`AssetVersionChange`) against the
language's previous version, keyed to whichever unit the asset's template uses
(surah, ayah, word or page) and to the column. Uploaded files must parse into entries
(`content_file_unparseable` otherwise), so their content can be reviewed, and must
not contain rows whose text would be dropped — a unit repeated with different text,
a unit that doesn't exist, or an unreadable row (`content_file_invalid_rows`, with
the row numbers in `extra.rows`). A multi-column asset's file needs a header for
every column key (`content_file_missing_columns`, the keys in `extra.missing`) — a
missing column would otherwise read as all its cells removed — while a single-column
asset still accepts the legacy text headers (`translation`, `text`, `content`,
`المحتوى`). A file whose headers don't match can still be imported:
`POST /portal/text-assets/{slug}/import-columns/` reads only the first 64 KB of the file
and returns its header row, sample rows, the asset's fields, the auto-matched columns
and the field sets that must be mapped (`POST /portal/content/text-assets/import-columns/`
does the same for an asset being created, from its `template` and `columns`); the
upload (asset create, version create / replace, add language) then sends a `column_mapping` form field (JSON, field key → 0-based column
index) that overrides header matching and ignores every column it doesn't name
(`column_mapping_incomplete` with the unmapped fields in `extra.fields`, or
`column_mapping_invalid`). An upload identical to the previous version
records no changes. The stored file is then replaced by a CSV generated
from the parsed entries, so consumers download exactly what was reviewed.

- **Availability** — a language is consumable only when the asset is `READY`, the
  `AssetLanguage.status` is `READY` and it has a published version; translations
  start hidden until marked available, which needs a published version
  (`language_has_no_published_version`). The source language starts available and
  is toggled the same way (`PATCH .../languages/{language}/availability/`). A
  translation / tafsir / mushaf / font with no available, published language is left
  out of the gallery (`assets/`, `consumer_visible_q`).
  The gallery's asset detail (`assets/{id}/`) also returns `package`: the asset's
  slug and the languages the quran-pm CLI can install, by the package catalog's rules
  (`PackageRegistryService.installable_languages`), or null when it can't install
  the asset. It runs on every page view, so it reads each language's published
  version in one query and only falls back to the version history for a language
  whose published version can't be installed. The CMS shows the matching `quran-pm add` command from it.
  `assets/{id}/file-structure/?language=` (anonymous, same asset visibility) describes a
  translation's / tafsir's download for one language (default: the source): `format`
  (`csv`), `template`, the CSV `header`, the text `columns` (key + en/ar labels) and up
  to 3 sample `rows` of its published version (rebuilt from its deltas when a rollback
  re-published a pruned commit). It reads only the cells those rows need, and caches
  the rows per served version. No access grant is needed; a language
  consumers can't see, or another category, is 404 `file_structure_unavailable`.
  The other categories get their own anonymous samples, also without an access grant.
  `assets/{id}/recitation-preview/` returns up to the first 3 tracks of a READY
  recitation's default quality (while it is visible) with playable URLs, or 404
  `recitation_preview_unavailable`; each track carries `timing_levels`, and
  `assets/{id}/recitation-preview/surahs/{n}/timings/?level=` returns one preview surah's
  timings at that level plus its ayahs' text, so the gallery can highlight what is recited
  (other surahs: `recitation_preview_unavailable`). `assets/{id}/font-preview/?language=` returns a
  READY font's published file (`font_url`, `file_name`, CSS `format`) and Al-Fatiha's
  ayahs to set in it, or 404 `font_preview_unavailable`. A font uploaded as a zip has
  its first font file (woff2, then woff, ttf, otf) extracted once to
  `previews/fonts/<version id>/…` in storage. Both return CDN URLs for open-access
  assets and signed, expiring links for restricted ones.
- **Commit vs publish** — committing makes a version the *head* (newest wins; what
  the editor builds on, `is_active` in the version list) but does **not** make it
  visible. Consumers (downloads, samples, `available_languages`, subscriber emails,
  Dependabot) are served `AssetLanguage.published_version`, read through
  `Asset.get_published_version()`. The package manager installs the published
  version and older fully approved versions (for exact lockfile pins), never a newer
  commit. A version published once and then rolled back past (`first_published_at`)
  is *withdrawn*: ranges skip it, lockfile pins still install it. A holder of
  `PORTAL_PUBLISH_CONTENT`, assigned to the language, sets it with
  `POST /portal/content/{category}/{slug}/versions/{id}/set-published/` — only for a
  committed (`version_not_publishable`), fully approved (`version_not_approved`)
  version; any approved version may be published, so an older one is a rollback, which
  needs a `reason` (`rollback_reason_required`): each released version rolled back past
  stores it as its `withdrawal_reason`, which the quran-pm CLI shows. A
  version is *approved* when, for every unit, its latest change at or before that
  version is approved (units with no change rows predate tracking and count as
  approved); the version list exposes `is_published`, `is_approved`,
  `pending_review_count`, `publishing_rolls_back` (publishing it would need a reason) and
  `delete_blocked_reason` (the error a delete would return, or null). The published version cannot have its file replaced, and cannot be
  deleted (`version_is_published`) unless it is its language's first and only version:
  deleting that one leaves the language with no published version, so it is set back
  to DRAFT and consumers no longer see it. The portal warns first, and the delete must
  send `confirm_unpublish=true` (409 `unpublish_not_confirmed` otherwise), since the
  version may have been published after the list loaded. It is never pruned when a newer commit lands;
  publishing a pruned version rebuilds its file. History is append-only: only the
  newest committed version of a language can be deleted or have its file replaced
  (`version_not_latest`), since later versions are stored as changes against it.
  Publishing and those changes lock the version row, so neither can slip in after
  the other's checks. Mushafs and fonts are published too (below); other categories
  keep newest-wins.
- **Mushaf and font publishing** — mushafs and fonts serve `AssetLanguage.published_version`
  as well (`PUBLISHED_VERSION_CATEGORIES`), without the review step: any committed
  version can be published with `POST /portal/{mushafs|fonts}/{slug}/versions/{id}/set-published/`
  (`PORTAL_PUBLISH_CONTENT`; going back needs a `reason`). An upload is published right
  away with `publish=true` (also needs `PORTAL_PUBLISH_CONTENT`), otherwise it is staged
  until published; the first version created with the asset is published with it.
  Subscribers are emailed and Dependabot runs on publish, not on upload. The same
  delete rules apply as for translations and tafsirs: only the newest version
  (`version_not_latest`), and the published one only while it is the only version
  (`version_is_published` otherwise; deleting it unpublishes the language, and needs
  `confirm_unpublish=true`). Mushafs and fonts have no availability switch, so
  publishing a version sets the language back to READY. The published version can't
  have its file replaced (`version_is_published`).
  Migration `0007` pinned each mushaf / font language to its newest version.
- **Package removal** — an Itqan admin (`PORTAL_REMOVE_PACKAGE_VERSION`) may *remove* a
  version (`POST /portal/packages/versions/{id}/remove/`, reason required): it is then never
  installed or served (`Asset.get_published_version()` skips it, set-published rejects it),
  and the version consumers are served can't be removed. The admin can undo a removal
  (`POST /portal/packages/versions/{id}/reinstate/`, reason required, kept as the audit record's
  change reason): the version gets back the status the publishing rules give it. The portal version lists expose each
  version's `package_status`. See `ASSET_MANIFEST.md` §4.
- **Viewing history** — any committed version is browsable read-only through the
  same entries endpoint the editor uses (`GET .../versions/{id}/` gives its name and
  language). A version pruned to deltas has its entries rebuilt on first view; the
  next commit prunes it again, along with the head it supersedes.
- **Editing** — changing a text asset's content (the content editor, uploading a
  version file, restoring a version) needs
  `PORTAL_EDIT_TEXT_ASSET_CONTENT`; `PORTAL_UPDATE_*`
  covers metadata only (names, descriptions, license, version label/summary,
  language availability). Both are limited to the member's assigned languages.
- **Columns** — `GET /portal/content/{category}/{slug}/columns/` lists an asset's text
  columns (read permission). Adding, labelling, reordering and deleting them
  (`POST` / `PATCH {key}/` / `PUT order/` / `DELETE {key}/`) needs
  `PORTAL_MANAGE_ASSET_COLUMNS` **and** `PORTAL_ACCESS_ALL_LANGUAGES`, since a column
  applies to every language; only a few users hold it. Filling and translating the
  cells needs only the content-edit permission. A column a committed version contains
  can't be re-keyed or deleted (`column_committed`); the last column can't be deleted
  (`column_last`). The same two permissions, held at the publisher receiving the asset
  (`publisher_id`, not the request's tenant), are needed to send `columns` when creating
  a text asset (`POST /portal/text-assets/`, a JSON list of `{key, label_en, label_ar}`
  in order, replacing the default `text` column; `column_key_invalid`,
  `column_key_taken` for a repeated key, `column_last` for an empty list).
  Adding a column is a minor change; reordering the columns a language's latest
  committed version has makes its next commit or restore major — a minor bump is
  refused with `major_bump_required`, and a draft reports `requires_major`.
- **Opening the editor** — `POST /portal/content/{category}/{slug}/draft/` gets or creates
  the shared draft for `language`; without one it opens the source language's, so the
  editor can open the draft while it lists the languages. The draft (like every version
  the editor reads) carries the asset's unit `template`, which the grid builds its
  columns from before the first page of entries arrives.
- **Reading entries** — the editor pages through
  `GET /portal/content/{category}/{slug}/versions/{id}/entries/` (`page`, `page_size`,
  optional `surah`). Each row carries `cells` (every text column's cell, keyed by column key)
  and, for a translation, the source language's `source_cells`; `text` / `source_text` are
  the first column, for older clients. `PATCH` rows name their `column` (default: the first;
  unknown → `unknown_column`). Its optional `filters` param is the grid's AG Grid filter model as
  JSON, keyed by `cell__<key>` / `source__<key>` per text column (`text` / `source_text` are the
  first column; a column the asset lacks → `unknown_filter_column`), `reference_text` (text filters, case-insensitive and
  ignoring Arabic vocalization — harakat, Quranic marks, alef forms, and Uthmani dagger alefs —
  so plain typing matches Uthmani text; a unit with no stored entry counts as empty) and `unit_surah`, `unit_page`, `surah`, `ayah` (number filters,
  `inRange` inclusive; `unit_surah` is the unit column's surah-name dropdown and `surah` the
  surah-number column, both applied; `unit_page` is the page template's page number, which no
  other template's units have), each a single condition or two joined by `AND`/`OR`. Filters
  narrow the whole unit set before paging, so `count` is the filtered total; unknown
  columns or malformed conditions return 400 `validation_error`. Rows carry the cells of
  the viewed version's own columns (`column_keys`), so an older commit shows its own
  layout. On a draft, each row's `changed` is true when any cell differs from the
  language's latest committed version (what a commit would record; missing rows count
  as empty) and `changed_columns` names those cells' columns — the editor highlights
  those cells. The autosave `PATCH` response carries the same fields for the rows it wrote.
- **Review** — reviewers with `PORTAL_REVIEW_CONTENT`, assigned to languages via
  `MemberLanguage`, approve or comment ("needs changes") each `AssetVersionChange` —
  one per changed cell, so a unit edited in two columns needs both approved.
  State is stored one-per-change as `AssetVersionChangeReview` with
  `reviewed_by`/`reviewed_at` for auditing. Each listed change carries `edited_by`,
  the author (`created_by`) of the commit that made it — editor commits, uploads and
  restores all record theirs. `GET .../review/changes/` lists every change of a
  language, including ones a later commit replaced (so every version can be
  approved), each with `baseline_text` — the last text approved before its commit.
  With `version=<id>` it lists the changes that make up that version (the latest
  change per unit up to it), which is exactly what decides its approval;
  `GET .../review/versions/` lists the versions to pick from. Each change carries
  its unit's `surah` and `ayah` numbers (a range by its start; null for pages).
  The optional `filters` param is the review grid's AG Grid filter model as JSON:
  `unit_surah` / `surah` / `ayah` (number filters on the unit's surah and ayah
  numbers), `text` (the change's text before **or** after it; a negated condition
  or `blank` must hold on both), and `change_type`, `column` (the column key),
  `commit_ref`, `edited_by`, `reviewed_by`, `comment` (text filters). Text filters
  match like the editor's (case- and vocalization-insensitive); they apply after
  `version` picks the changes that make it up, and before paging, so `count` is the
  filtered total. Unknown keys return 400 `validation_error`.
  `POST .../review/changes/bulk-approve/` approves many at once: the given
  `change_ids` (all must belong to the language, `change_not_found` otherwise), or
  without them every change matching the same `state`/`version`/`filters` across
  all pages (sending `change_ids` with any of those is a 400 `validation_error`);
  already-approved changes keep their auditing. An upload can also be
  approved as it lands: `pre_approved=true` on the version upload approves its
  recorded changes under the uploader, who must also hold `PORTAL_REVIEW_CONTENT`
  (403 otherwise; replacing a file always goes back to review). Approval gates
  publishing (see above); reviewers cannot edit content.

---

## Access Control Flow

Publishers control how developers access their content through a **request-approval** workflow.

Developers submit requests through the CMS API at
`/cms-api/assets/{asset_id}/request-access/`. Repeated submissions reuse the latest
pending or approved request. A rejected request remains in the history and allows
a new submission. Access only matters on the surfaces where the asset is visible: each
surface also requires its [distribution channel](#distribution-channels) flag.

```mermaid
sequenceDiagram
    participant Dev as Developer
    participant CMS as CMS API
    participant API as Developers API
    participant System as Fanar
    participant Pub as Publisher

    Dev->>CMS: Request access to Asset
    CMS->>System: Find or create AssetAccessRequest

    alt Auto-Approve Enabled
        System->>System: Auto-approve request
        System->>Dev: Grant AssetAccess
    else Manual Approval Required
        System->>Pub: Notify pending access requests (scheduled)
        Pub->>System: Review & Approve/Reject
        alt Approved
            System->>Dev: Grant AssetAccess
        else Rejected
            System->>Dev: Notify rejection
        end
    end

    Dev->>API: Download Asset (with valid access)
    API->>System: Log UsageEvent
    API->>Dev: Return file
```

### Access Request States

| Status | Description |
|--------|-------------|
| `pending` | Request submitted, awaiting review |
| `approved` | Access granted |
| `rejected` | Access denied by publisher |

Accept and reject act only on pending requests. The service locks the request
inside a transaction before checking its status, so one competing decision wins
and the other receives `409 invalid_status`.

In the portal, requests belong to their asset's publisher. The list and detail see only
requests in `request.publisher_q("asset__publisher")` (the `X-Tenant` publisher; without it,
every publisher the member belongs to; staff without it: all), and anything else is 404
`not_found`. Viewing a request also needs `portal_view_access_requests` at the asset's own
publisher. Accept and reject lock the asset first (the same order as submissions, so the two
cannot deadlock), then the request, and check `portal_accept_or_reject_access_requests` at the
asset's own publisher (403 `permission_denied` otherwise): a role held at the selected publisher
never decides another publisher's requests, and the asset cannot move to another publisher
between the check and the decision. `GET`/`PUT /portal/publishers/{id}/access-requests-settings/`
check `portal_view_access_requests` / `portal_manage_access_requests_settings` at the publisher in
the path, not at `X-Tenant` (403 `permission_denied`). Staff keep access to every publisher.

Submissions lock the asset and, when present, the latest request to prevent
concurrent submissions from creating duplicate requests. Approval and grant
creation commit together. A grant is unique per developer and asset; approving a
later request (after a rejection or a duplicate) reuses that grant, re-links it to
the approving request, and refreshes it to the asset's current license with no
expiry. Outcome emails are queued
after the transaction commits.

---

## Developer API Access

Developers can create **OAuth2 applications** via the CMS frontend to access the public API programmatically.

**Key Points:**
- Register account via CMS frontend
- Create OAuth application at `/o/applications/`
- Receive `client_id` and `client_secret`
- Use client credentials flow to obtain access tokens
- Make authenticated API requests

**For complete OAuth flow diagrams, security best practices, and step-by-step guides, see [AUTHENTICATION.md](./AUTHENTICATION.md)**

### Developer dashboard (CMS API)

The developer's own pages in the frontend (`/account/...`) read these `cms-api/` endpoints. All need a
signed-in user and return only that user's rows; another user's report is 404 `report_not_found`.
Nothing here is in `developers_api`, so `docs-website/` is unaffected.

| Endpoint | Purpose |
|---|---|
| `GET /cms-api/developers/dashboard/` | The home page in one response: `counts` (assets with access, pending requests, open reports, active keys), the getting-started `checklist` (profile, key, access, first API call, CLI install), up to 10 `attention` items (`access_rejected` within 30 days, `report_reply`, `key_expiring` within 14 days, `key_expired`, `asset_updated` within 30 days of a new version on a held asset, or on an open asset the user's apps requested through their key before it came out), the latest 5 `recent_access` and `recent_reports`, the user's `keys`, and `failed_requests` (4xx/5xx from the user's apps in the last 7 days, bots and tag-attributed file requests excluded, top 5 endpoints; cached per user for 5 minutes). A user with nothing gets empty lists, zero counts and an all-false checklist |
| `GET /cms-api/developers/access/` | The user's access requests and grants, newest first, paginated, `?status=` (422 for an unknown value). Each row has the request outcome, the grant (`access`), the served `latest_version`, `updated_since_grant` and `install_name` (the `quran-pm add` name: the slug, `<owner>/<shelf>/<slug>` for a community package, null when the CLI can't install it). `latest_version` is what consumers get: the published version of the default language (translations, tafsirs, mushafs, fonts), the newest published version among a recitation's visible qualities, or the newest committed version (other categories, dated by its creation); it is null while the asset is not READY or its default language is hidden |
| `GET /cms-api/developers/issue-reports/` | The user's own reports, most recently active first, paginated, `?status=`. `description` is cut to 200 characters; `awaiting_reply` is true while the report is open and its newest comment is not the reporter's |
| `GET /cms-api/developers/issue-reports/{id}/` | One report with its whole thread, oldest first. Comments carry `is_mine`; `author_label` is null for the reporter's own, Fanar (translated) for staff who are not members of the publisher (in any status), and the publisher's name for everyone else, staff members included. Removal deletes the membership, so a former member keeps the publisher's name unless they are staff |
| `POST /cms-api/developers/issue-reports/{id}/comments/` | The reporter replies on their own report (400 `comment_empty` / `comment_too_long`; 409 `report_closed` once resolved or dismissed) |
| `GET /cms-api/api-keys/` | Also returns `last_used_at` per key (the newest traffic of the key's app, null if never used) |

The reply checks that the report is still open under a row lock (`select_for_update`) in the same
transaction as the insert, so a publisher closing it meanwhile yields 409 `report_closed`. The
reporter's reply emails the active members of the asset's publisher who hold
`portal_reply_issue_reports` by any grant (role, direct or global, as `effective_permissions`
counts it; `members_holding` does it in one query) (`emails/issue_reporter_reply.html`, after
commit, the reporter excluded), falling back to the publisher's `contact_email` (unless it is the
reporter's own address), and logging a warning when neither exists. Each send checks again that
the address is still a recipient, so a member who lost the permission while the task was queued
gets nothing. `send_issue_reporter_reply_email` fans out one
`send_issue_reporter_reply_email_to` task per address, each retried on its own (3 times, linear
back-off), so a rejected mailbox neither resends to nor blocks the others. Like the other issue
emails, delivery is best effort: queued on commit, never failing the request, and dropped after
the last retry. A report emails at most one reply per 10 minutes (`cache.add` on
`developer-issue-reports:reply-email:{report_id}`); later replies in that window are only shown in
the portal, so a reporter cannot flood a publisher's inbox. A failed enqueue gives the window back. Emails to a reporter (status change, comment) link to `{FRONTEND_BASE_URL}/account/reports/{id}`;
an app's end user has no account, so those emails carry no link. Query counts do not grow with
the number of rows: access list 9 (plus one per community shelf on the page, and one for version names when a row is
installable; quran-pm installs SemVer-named versions only, so `install_name` is null without one), report list 5, report detail 6, api-keys list 4, dashboard 13
beyond the session lookups, one more when the user's apps used assets and one more when a recent access row is installable (one less while the failed-requests
block is cached). The new-version email (`AssetVersionNotifier`) goes to the asset's holders of unexpired grants
and, on an open asset, to the owners of apps that ever requested it through their key (daily rollup
plus the last 2 days of the hourly one; API calls and quran-pm installs only, since file downloads
name their app by a public tag anyone can set), whose email says why they get it; those owners are emailed
only while the version is still the one served (`DeveloperAccessService.latest_versions`; for a
recitation, its own quality's published version, so a later generated copy does not hide it). Both
checks run again from fresh rows right before the owners' send, so a publisher who restricts or drafts the
asset or withdraws the version while holders are being emailed stops it. The
dashboard counts an open asset's first use from the end of the first hour it was requested, since
the rollup keeps no finer time. Holders and app owners get separate emails, and a failed send to
one group still lets the other go out before the task fails.

### Client Release Identification

Consumers of `developers_api` may self-report which build is calling via two optional
request headers, so a defect can be attributed to the release that introduced it:

| Header | Constraint |
|---|---|
| `X-Client-Name` | ≤ 64 chars of `A-Z a-z 0-9 . _ -` |
| `X-Client-Version` | ≤ 32 chars of `A-Z a-z 0-9 . _ + -` |

`apps.core.middlewares.client_version.ClientVersionMiddleware` validates both, exposes
them as `request.client_name` / `request.client_version`, tags the Sentry scope
(`client.name`, `client.version`), and publishes them to the log context consumed by
`apps.core.logging_filters.ClientContextFilter`. The Logpush import records the same
`X-Client-Name` header on traffic events.

The values are **unverified and purely diagnostic** — they never influence identity,
authorization, or throttling, except that `X-Client-Name` may identify an application in the API key
grace period (until 2027-02-28, see [AUTHENTICATION.md](./AUTHENTICATION.md)). A malformed value is dropped rather than rejected, and the
response carries an advisory `X-Fanar-Warning` header (and the same text in the deprecated
`X-Itqan-Warning`, still sent for existing clients); a missing header is silent.

---

## Email Language

Every user has a `preferred_language` (`en` or `ar`, default `ar`). Signup (email or
social) stores the language of the signup request (`Accept-Language`); users change it
through `PUT /cms-api/auth/profile/`, which also returns it.

All emails render in the recipient's preferred language, whether they are sent in a
request or a background task:
- `apps.core.services.email.EmailService` looks up each recipient by email, groups
  recipients by language and renders the subject and template once per language.
  Addresses without an account (e.g. a publisher's `contact_email`) get the
  `language` argument, or the active language when it is omitted. Callers pass the
  subject as a lazy string (`format_lazy(gettext_lazy(...))`) so it is translated too.
- allauth emails (`AccountAdapter.send_mail`) use the account owner's language, and
  the request's language when the address has no account.

---



## Distribution Channels

Every `Asset` carries four booleans, all `true` by default, that decide on which consumer surface it is visible. They are per asset (not per version) and independent of each other and of `is_open_access` and access requests, which still govern *who* may use an asset where it is visible:

| Flag | Surface | Where it is enforced |
| --- | --- | --- |
| `in_gallery` | CMS website (`/cms-api/`) | assets list, detail, download, previews, file structure, recitation list/tracks, reciter list/detail, request-access, usage counts |
| `in_public_api` | Developers API (`/`) | recitation list/detail/ayah/range/tracks, ayah text (`/ayahs/{ayah_key}/`), reciter and riwayah counts, samples |
| `in_cli` | `quran-pm` CLI (quran-pm) registry (`/packages/`) | catalog, resolve, download, and Dependabot dispatch |
| `in_tenants` | Tenant API (`/tenant/`) | recitation list, recitation tracks, reciter/riwayah/qiraah lists |

Restricted assets (`is_open_access=False`) need an approved access request on every surface that serves their content: the public track list, range and ayah endpoints, ayah text, the CLI registry, and the tenant track list (`/tenant/recitation-tracks/{id}/`), all through `enforce_asset_access_on_public_api` (401 `authentication_required` without a signed-in user or API key, 403 `access_denied` without a grant).
The tenant track list links open recitations (and reciter photos) to the CDN (`public_media_url`), like the public API, and keeps signed, expiring links for restricted ones.

The portal labels `in_tenants` "Publisher website" and offers its checkbox only when the asset's publisher has a website (`has_website` on `GET /portal/publishers/me/`). The API still accepts and stores `in_tenants` for a publisher without a domain: the value is kept as is, so it applies once a domain is added.

```mermaid
flowchart TB
    AV["Asset (+ published AssetVersion)"]

    AV -->|in_gallery| D1["CMS website<br/>list, detail, download"]
    AV -->|in_public_api| D2["Developers API<br/>programmatic access"]
    AV -->|in_cli| D3["Package manager<br/>quran-pm install (requires a SemVer version name)"]
    AV -->|in_tenants| D4["Tenant API<br/>publisher domains"]
```

Turning a flag from on to off while developers depend on the asset is guarded
(`guard_channel_changes` in `apps/content/services/asset_access.py`). When a portal create/update
(`/portal/{text-assets,mushafs,fonts,recitations}/`) flips any flag to `false` and the asset
has `PENDING` or `APPROVED` access requests, it answers 409 `channel_has_active_consumers` with
`extra: {approved_count, pending_count, channels}` (the flag names being turned off). Sending
`confirm_channel_change: true` allows the change (it is logged and never stored). Turning a flag on,
or an asset with no pending/approved requests, needs no confirmation. Changing any flag also busts
the cached recitation metadata of the public API.

See [`ASSET_MANIFEST.md`](./ASSET_MANIFEST.md) for how the package manager selects versions.

---

## Shelves (community packages)

A `Shelf` (`apps/package_manager/models.py`) is a publisher's own source of `quran-pm`
packages, like a Homebrew tap or an apt PPA. The publisher puts its assets on it
(`Asset.shelf`) and releases them as usual, without Itqan review; consumers install them as
`<owner>/<shelf>/<slug>`. Assets on no shelf are the official packages.

- **Address.** `owner` is the publisher's slug when its first shelf was made, frozen so a
  publisher rename doesn't break manifests; all of a publisher's shelves share it. `slug` is
  ASCII and fixed at creation. `(owner, slug)` is unique.
- **Portal** (`/portal/shelves/`, `apps/package_manager/api/portal/shelves.py`): list and read
  need `PORTAL_ACCESS`; create, rename, delete (empty shelves only) and putting assets on or
  taking them off (`PUT`/`DELETE /portal/shelves/{id}/assets/{asset_id}/`) need
  `PORTAL_MANAGE_SHELVES`. An asset only goes on a shelf of its own publisher, and
  recitations never do (the CLI doesn't serve them).
- **Registry.** `GET /packages/` lists only official packages unless `?shelf=<owner>/<shelf>`
  asks for one shelf's. Resolve, manifest resolve and changelog take a `shelf` per request and
  check it before access (`PackageRegistryService.ensure_on_shelf`): an entry without one never
  resolves a community package, and one with a shelf only resolves that shelf's packages.
  Results carry `shelf` (null for official). `GET /packages/shelves/` and
  `GET /packages/shelves/{owner}/{shelf}/` list and check shelves. No extra queries: the shelf
  is joined with the asset.
- **Gallery.** The asset list and detail carry `shelf` (`{address, name}` or null) so the
  website labels community packages.
- **Dependabot** reads `shelves` and each entry's `shelf`, keeps `shelf` (and `format`) in the
  lockfile, and only bumps the entry that names the package from the same place.
- **Takedown.** Itqan staff suspend a shelf in Django admin (write the reason, then run the
  "Suspend" action). `ShelfService.suspend` moves its READY assets to draft, which hides them
  on every consumer surface, and records them in `suspended_asset_ids`; the registry answers
  410 `shelf_suspended` with the reason, and the portal refuses making those assets ready
  again (409 `shelf_suspended`, `guard_shelf_suspension`). "Reinstate" restores them. Reports
  on shelf packages are ordinary issue reports; admin filters them by shelf.

---

## Usage Tracking

The system tracks all interactions for analytics and auditing:

```mermaid
flowchart LR
    subgraph Events
        E1["View"]
        E2["File Download"]
        E3["API Access"]
    end

    subgraph Subjects
        S1["Resource"]
        S2["Asset"]
    end

    E1 & E2 & E3 --> UE["UsageEvent"]
    UE --> S1
    UE --> S2

    UE --> Stats["Analytics Dashboard"]
```

### Asset download statistics

Asset-file downloads and plays are counted by the usage-reports pipeline (see *Usage reports:
traffic collection* below). The original Cloudflare GraphQL sync (`AssetDownloadEvent`,
`AssetDownloadHourly`, `AssetDownloadDaily`, `UsageSyncState`, `sync_asset_downloads_task`) was
removed at the Logpush cutover (migration `usage_tracking.0009`).

---

## System Boundaries

```mermaid
flowchart TB
    subgraph External
        Browser["CMS Frontend<br/>(Browser)"]
        DevApp["Developer Apps"]
        PubDomain["Publisher Domains"]
        AdminUI["Admin Portal"]
    end

    subgraph Itqan Platform
        subgraph APIs
            CMS["CMS API - cms-api/<br/>(django-allauth)"]
            PUB["Public API - /<br/>(OAuth2)"]
            TENANT["Tenant API - tenant/<br/>(JWT/Session)"]
            PORTAL["Portal API - portal/<br/>(JWT/Session + Permissions)"]
        end

        subgraph Core
            Models["Domain Models"]
            Services["Business Logic"]
        end

        subgraph Storage
            DB[(PostgreSQL - Default DB)]
            AuditDB[(PostgreSQL - Audit DB)]
            Files[(Cloudflare R2 /<br/>Local Storage)]
        end

        subgraph Background
            Celery["Celery Workers"]
            Redis[(Redis)]
        end
    end

    Browser --> CMS
    DevApp --> PUB
    PubDomain --> TENANT
    AdminUI --> PORTAL
    CMS --> Models
    PUB --> Models
    TENANT --> Models
    PORTAL --> Models
    Models --> Services
    Services --> DB
    Services --> AuditDB
    Services --> Files
    Services --> Celery
    Celery --> Redis
```

---

## Recitation-Specific Components

For recitation-type assets, the system provides specialized tracking:

```mermaid
erDiagram
    Asset ||--o{ RecitationQuality : "has variants"
    RecitationQuality ||--o{ RecitationSurahTrack : "contains"
    RecitationQuality ||--o{ RecitationQuality : "generated from"
    RecitationSurahTrack ||--o{ RecitationSurahTrack : "generated from"
    Asset ||--o{ RecitationSurahTrack : "owns (denormalized)"
    RecitationSurahTrack ||--o{ RecitationAyahTiming : "has timings"
    RecitationSurahTrack ||--o| RecitationTimingSource : "timings came from"
    RecitationQuality ||--o{ AssetVersion : "numbered versions"
    AssetVersion ||--o{ RecitationVersionTrack : "freezes surahs"
    RecitationVersionTrack }o--o| RecitationTimingSnapshot : "timings (deduplicated)"
    Asset }o--|| Reciter : "performed by"
    Asset }o--|| Riwayah : "follows"

    RECITER {
        string name
        string slug
    }

    RIWAYAH {
        string name
        string slug
    }

    RECITATIONQUALITY {
        string name
        string slug
        bool is_default
        int generated_bitrate_kbps
    }

    RECITATIONSURAHTRACK {
        int surah_number
        file audio_file
        int duration_ms
        file waveform_peaks
        int bitrate_kbps
        string sha256
        int timing_offset_ms
        string generation_status
    }

    RECITATIONAYAHTIMING {
        string ayah_key
        int start_ms
        int end_ms
        int duration_ms
        file audio_file
        int size_bytes
    }

    RECITATIONTIMINGSOURCE {
        int format_version
        string audio_sha256
        string riwayah
        string ayah_numbering_system
        string made_by
        string method
    }
```


### Usage reports: traffic collection

Replaced the original GraphQL asset download sync at the cutover
(spec: `docs/superpowers/specs/2026-10-18-usage-reports-design.md`).

```mermaid
flowchart LR
    CF["Cloudflare Logpush<br/>(storage + API hosts, every request)"] --> R2["R2 itqan-usage-logs<br/>http/&lt;env&gt;/YYYYMMDD/*.log.gz"]
    R2 --> I["import_logpush_task (minute 10)<br/>parse → classify → hash ids"]
    I --> E["TrafficEvent"] --> H["TrafficHourly → TrafficDaily"]
    E --> M["usage_maintenance_task (03:30)<br/>TrafficMonthlyUniques + purge"]
    A["R2 analytics (GetObject per object)"] --> RC["reconcile_r2_reads_task (minute 40)"] --> RR["R2ObjectReadsHourly"]
```

| Model | Holds |
|---|---|
| `TrafficEvent` | One row per edge request (Cloudflare `ray_id`, unique) for an asset file, a public-API route or a tenant-API route: kind (`audio_surah`, `audio_ayah`, `version_file`, `gallery_download`, `api_call`, `cli_install`, `cli_update`, `view`), asset/surah/version/language, country, channel, platform, endpoint, path, status class, bytes, and HMAC identities (`listener_id` = IP + user agent, `install_id`, `end_user_id`). Raw IPs are never stored. Purged after `USAGE_EVENT_RETENTION_MONTHS` |
| `TrafficHourly` / `TrafficDaily` | Per hour/day and dimension: `requests`, `bytes`, `sessions` (plays for audio, downloads for files, first install per install id and day, every call for API calls and views), `listened_seconds` (audio bytes × milliseconds per byte ÷ 1,000, rounded; milliseconds per byte is the requested track's or ayah file's `duration_ms` ÷ `size_bytes`; a combined ayah-range clip has no row and uses 8 ÷ its surah track's `bitrate_kbps`, rounded to the nearest standard MP3 bitrate for its sample rate, or that track's ratio when the bitrate is unknown; 0 for unknown paths). Bots and 4xx/5xx are excluded. `manage.py rebuild_traffic_rollups --since YYYY-MM-DD` rebuilds every hour that still has events |
| `TrafficMonthlyUniques` | Distinct listeners, downloaders, installs and end users per month for all traffic, each asset, publisher and app. Kept forever |
| `R2ObjectReadsHourly` | R2 reads per object and hour beside the edge requests seen for it; the difference is traffic the edge never saw |
| `LogFileImport` / `UsageImportState` | Imported Logpush files (idempotency; corrupt files recorded with `error`) and per-job watermark, last run and last error |
| `SearchEvent` | One gallery search (`/cms-api/{assets,recitations,reciters}/?search=`, first page; written by `@track_search`): surface, normalised term, result count, HMAC searcher. A search deletes the same searcher's searches for a prefix of it from the last 30 s (search-as-you-type). Bots skipped; purged with traffic events |

- **Import:** lists the day folders from the watermark day minus one, skips files already in
  `LogFileImport`, stores each file's events and its record (with the hours they touch) in one
  transaction, then rebuilds those hours (plus the next hour when a play may continue into it)
  and marks the file rolled up. Files left un-rolled-up by a failed run are finished first by
  the next run. A run stops taking new files after a 20-minute budget (the task's soft limit is
  25), leaving the rest for the next run. Only `GET` requests count (CORS preflights and `HEAD`
  probes are dropped).
- **Logpush custom fields** (zone-level, shared by the staging and production jobs): request
  headers `x-client-name`, `x-client-version`, `x-external-user-id`, `x-quran-pm-install-id` and
  the older `x-itqan-install-id` (both install headers are read, the new one first), and the
  response headers `x-fanar-app` and the older `x-itqan-app` (read in that order; Django sends
  both).
- **Rollup rebuilds** (`TrafficRepository.rebuild_hours`, shared by the import, the fold-in and
  `rebuild_traffic_rollups`): one transaction per day rebuilds that day's hours and then the day
  once, holding a transaction-level advisory lock on the day, so two jobs rebuilding the same day
  take turns instead of inserting the same rollup rows twice. Jobs pass a deadline and stop
  between days once it has passed.
  Network errors leave a file pending; only corrupt gzip files are recorded with `error`.
- **Audio file names** (`services/download_paths.py`): whole-surah tracks (`{surah}.mp3`, also
  under a quality folder, with an upload token and a replacement suffix), single ayahs
  (`ayah_{ayah}.mp3` or content-addressed `ayah_{ayah}_{token}.mp3`) and combined ayah-range
  clips (`range_{from}_{to}_b{build}_{token}.mp3`, counted as ayah audio). Any other name is not
  counted, so a new name must be added there, and its key builder to the contract test in
  `tests/test_download_paths.py`, which checks that built keys are recognised.
- **Channel** (first match): `publisher_site` (any tenant-API route), `gallery` (`?download=`
  links), `cli` (`quran-pm/` or the older `itqan-cli/` user agent, or an install header),
  `app_identified` (a known app slug), `web` (browsers), `app_unidentified` (Android/iOS media
  players and HTTP libraries), `script` (curl, python, node…), `other`. Bots are kept but flagged
  and excluded.
- **App attribution:** `UsageApp` gives each API key an integer id and a public slug (kept when
  the key is deleted). `AppTaggingMiddleware` adds `?c=<slug>` to storage URLs in API-key JSON
  responses, sets `X-Fanar-App: <slug>` and the deprecated `X-Itqan-App: <slug>` (captured by
  Logpush custom response-header fields) and makes caching private. The importer maps `c` /
  `x-fanar-app` (else `x-itqan-app`) to `UsageApp` ids.
- **Django-side events:** package resolves write one `cli_install` or `cli_update` traffic event
  per package (`source=django`). `cli_update`: the installation (`X-Quran-Pm-Install-Id`, or `X-Itqan-Install-Id` from
  itqan-cli releases before the rename; the same id under either header is one installation) last got
  another version of the same asset and language, looked up in the events still kept
  (`traffic_event_install_idx`); first installs, repeats and clients without an install id are
  `cli_install`. `fold_in_django_events_task` (minute 15) copies gallery views and presigned
  downloads from `content.UsageEvent` (CDN downloads are counted at the edge, behind
  `GALLERY_DOWNLOADS_VIA_CDN`), skips events recorded with Caddy's internal address (before the
  client-IP fix or from old workers mid-deploy), and rebuilds every hour that gained Django rows
  (plus the next hour when an event sits inside the session window of its end). Hours are rebuilt
  1,000 traffic rows at a time, saving the cursor after each batch (an hour is rebuilt once per
  run, however many batches touch it), and a run stops after a 10-minute budget (soft limit 15),
  saving the rows whose hours it finished, so a large backlog is worked off over several runs. Django events
  record the client IP from `X-Forwarded-For` (Caddy forwards `CF-Connecting-IP`) and the country from
  `CF-IPCountry` (`metadata.country`; events recorded before it was kept fold in as `XX`).
- **File URLs:** consumer-facing links to open-access files use the storage custom domain
  (`public_media_url`), so the edge caches and counts them; this covers the `quran-pm` CLI's package
  downloads (`/packages/resolve/…`, `/packages/download/…`). Restricted assets keep presigned
  bucket URLs, which the edge never sees. Rules: `.agents/rules/cms-backend.mdc` → "Serving file URLs".
- **Routes:** API paths are matched against the developer API's and the tenant API's own OpenAPI
  schemas; portal, CMS and OAuth paths are dropped. A URL without its trailing slash counts
  unless answered `301`, `302`, `307` or `308`: some are served as they are (Caddy rewrites them,
  the log keeps the URL as requested), while a redirected client calls the slash URL, which is
  counted itself. A `304` was served, so it counts. The asset comes from the path (`{asset_id}` /
  `{slug}`). `GET /ayahs/{ayah_key}/` names several text assets in `?assets=`, so a successful
  call is stored as one API-call event per requested asset (ray ids `<RayID>`, `<RayID>:1`, ...,
  sharing the call's listener, app and channel, and the surah of its ayah key; its bytes split between them). Each asset's
  `api_calls` and `usage` count the call, including responses Django served from its cache;
  unscoped totals (admin "all", an app's calls) count it once per asset. Failed calls stay one
  event with no asset. Calls imported before that (one asset-less event each) are split the same way by `manage.py backfill_ayah_text_usage --since YYYY-MM-DD [--until …] [--apply]`, which re-reads the imported Logpush files and rebuilds the affected rollups (dry run by default, idempotent).
- **One event per request, whatever served it:** every request is counted from the edge log, so a
  call answered from Cloudflare's cache, from Django's response cache, from the database or with a
  `304` revalidation is the same `api_call` with the same `endpoint` (e.g. the track list is always
  `/recitations/{asset_id}/` on its asset). The old per-handler `track_usage` events, which named
  the track list `recitation_track` on a cache hit and `recitation` on a miss, are gone.
- **Publisher sites:** tenant-API calls (channel `publisher_site`) count in `api_calls`,
  `public_api_calls`, `requests` and `bytes`, but not in `usage`: the site's server makes several
  calls per page view, and search bots crawling the site are hidden behind it.
- **Recovering dropped requests** (one-time): until the release that added the rules above was
  deployed, the import left out publisher-site calls, API calls without a trailing slash and the
  newer audio file names. `manage.py backfill_missing_usage --since YYYY-MM-DD --until YYYY-MM-DD
  [--apply] [--workers N]` re-reads the already imported Logpush files of those days (`--until`
  before today, `--since` within event retention; the last run must have `--until` on the deploy
  day, UTC), adds only those requests and updates their rollups without repricing stored listening
  time. It also recounts `edge_requests` on the `R2ObjectReadsHourly` rows those requests belong to.
  It is a dry run unless `--apply` is given. Each day is one transaction, which also holds the locks
  of the import, fold-in, maintenance and reconciliation jobs; while one of them runs, or imported
  files are not in the rollups yet, it waits up to 30 minutes. A day with a file that still cannot
  be read on the third try is skipped and named at the end: run those dates again (after a killed
  run, search its output for "day skipped"). Files the import itself recorded with `error` are left
  out and listed, without skipping their day. The monthly unique listeners and end users of a month
  are rebuilt once the first day of the next one is finished, and at the end. If a run stops or is
  killed, start again from the last finished day: stored events are not added twice. Do not use
  `rebuild_traffic_rollups` over old hours instead: it recalculates listening time from today's
  files and can lower it.

### Usage reports: API

One engine (`apps/usage_tracking/services/usage_reports.py`, queries in
`repositories/usage_reports.py`) serves four scopes. Additive metrics (`plays`, `downloads`,
`installs`, `updates`, `api_calls`, `public_api_calls`, `views`, `usage`, `requests`, `bytes`, `listening_seconds`) read `TrafficDaily` (`TrafficHourly` for
hourly series and hour-of-week); `usage` sums the sessions of every kind except the quran-pm CLI's
registry calls (`/packages/…`), the files a CLI install downloads and publisher-site calls, so each use counts once;
`public_api_calls` is `api_calls` without those registry calls; unique metrics (`unique_listeners`, `unique_downloaders`,
`unique_end_users`) count distinct identities in `TrafficEvent` (end users as app + id pairs, because each
app picks its own ids), or sum `TrafficMonthlyUniques`
when the range starts before event retention (`uniques_basis`). Dates are inclusive UTC days
(≤ 3660 days; hourly ≤ 31; daily series ≤ 186, else `invalid_granularity`). Responses are cached per scope, language and parameters for
`USAGE_REPORTS_CACHE_SECONDS` (600).

| Scope | Endpoints | Access |
|---|---|---|
| Publisher | `GET /portal/usage/{summary,timeseries,breakdown,export,listeners,cohorts,first-seen,search-terms,recitation-coverage,cli-versions,access-requests}/` | `PORTAL_READ_USAGE`; the X-Tenant publisher, else every publisher the member belongs to (staff without X-Tenant: all) |
| Itqan admin | `GET /portal/admin/usage/{summary,timeseries,breakdown,leaderboard,reconciliation,export,listeners,cohorts,first-seen,search-terms,recitation-coverage,cli-versions,access-requests}/` | `is_staff`; optional `publisher_id`; includes traffic without an asset and `by=publisher` |
| Developer | `GET /cms-api/developers/usage/{summary,timeseries,breakdown}/` | signed in; only the caller's `UsageApp`s; breakdown rows under 3 listeners return `"<3"` |
| Public | `GET /cms-api/assets/{id}/usage-counts/` | anonymous; same visibility as `assets/{id}/`; 404 `usage_counts_disabled` unless `PUBLIC_USAGE_COUNTS_ENABLED`; cached 1 h; `downloads` counts each download or install once (a CLI install's file is part of the install) |

- **Filters:** `asset_id`, `category`, `kind`, `channel`, `platform`, `app`, `country`,
  `language`, `version_id`, `surah`, `reciter_id`, `riwayah_id`, `qiraah_id`.
- **summary:** every metric with previous-period value and change, integrating apps (apps with plays,
  downloads, CLI installs or updates, or API calls), whether
  unidentified apps were seen, `latest_version_share` (with `asset_id`; downloads and installs, each use once), localized metric
  `definitions`, `disclaimers` (`lower_bound`, `uniques_estimated`, `hourly_delay`) and
  `data_updated_at` (newest error-free Logpush or fold-in run).
- **timeseries:** zero-filled `hour|day|week|month` buckets, truncated in the database (ISO weeks,
  Monday to Sunday); `partial_buckets` lists the first/last week or month the range only partly
  covers, and the query count does not change with the granularity. `split_by` keeps
  the top N (`top`, default 8) and folds the rest into the `__other__` series; `compare=previous_period` adds an
  aligned `previous` series.
- **breakdown:** `by=asset|surah|country|channel|platform|app|version|language|kind|endpoint|reciter|riwayah|qiraah|hour_of_week`
  (admin also `publisher`); `hour_of_week` keys are `<ISO weekday>-<hour>` in `tz`. `order=growth`
  ranks by the increase over the previous period (implies `compare`). Reciter, riwayah and qiraah
  are also `split_by` values for timeseries.
- **listeners / cohorts / first-seen** (recitations; events only): a listener's first seen is
  their earliest counted audio event since the retention cutoff. `listeners` gives `new`,
  `returning` and `cumulative` per day/week/month (with `partial_buckets`); `cohorts` weekly cohorts (≤ 182 days) with the
  share active in each later week; `first-seen` the first play per country or app (`new` within
  the range). Ranges starting before retention are clamped (`clamped_start`); ranges ending
  before it return `range_before_retention`.
- **search-terms:** gallery searches by every visitor (publishers see all of them, to show unmet
  demand), terms with ≥ 3 distinct searchers only; `zero_results=true` keeps terms whose latest
  search found nothing; each term is matched to one reciter, riwayah or qiraah when unambiguous.
- **recitation-coverage:** recitations in scope with surahs in the default quality, the missing
  ones (also ordered by platform-wide plays of the last 90 days) and the share of tracks with
  ayah timings; `incomplete_only` (default) hides complete ones.
- **cli-versions** (text-asset reports): CLI `installs` and `updates` per asset version in the
  range, most used first (`limit`, default 50).
- **access-requests** (text-asset reports): access requests made in the range (only the dates,
  `asset_id` and `category` apply) with the previous period and change, the current status of
  each (`pending`, `approved`, `rejected`), a zero-filled `day|week|month` series with
  `partial_buckets`, and the top 10 assets.
- **export:** CSV of the additive metrics per period and asset (admin adds the publisher); names
  that start like a spreadsheet formula are prefixed with `'`.
- **reconciliation:** R2 reads, edge requests and unseen (`max(reads − edge, 0)` per object-hour)
  in total, per asset and per `granularity` bucket (`day|week|month`, in `days`, with `partial_buckets`).
- **Errors:** `invalid_range`, `range_too_large`, `invalid_granularity`, `invalid_metric_for_kind`, `invalid_dimension`,
  `invalid_timezone`, `range_before_retention`, `asset_not_found`, `app_not_found`,
  `usage_counts_disabled`.

### Qualities (recitation variants)

A **RecitationQuality** sits between `Asset` and `RecitationSurahTrack`. It lets one
recitation be published in several forms — clear sound, with echo and delay, 128kbps,
320kbps, video — without splitting it into separate Assets, so the recitation keeps a
single page.

- Each quality holds its own set of up to 114 surah tracks.
- Uniqueness is `(quality, surah_number)`, **not** `(asset, surah_number)`: the same
  surah exists once per variant.
- Ayah timings hang off the track, so they are per-quality automatically — which matters
  because echo/delay variants have genuinely different offsets.
- Every recitation Asset gets exactly one quality flagged `is_default`, created by a
  `post_save` signal on `Asset` so the invariant also holds for assets made through
  Django admin, fixtures, or data imports.
- `Asset` is kept as a denormalized FK on the track alongside `quality`, because
  publisher scoping (`asset__publisher`) and most queries filter by asset. A model-level
  check rejects any track whose `quality.asset_id` disagrees with its `asset_id`.

**API surface.** No new top-level resources were added.

### Recitation versions (B40)

Recitations follow the text-asset model: edits are a **draft**, and apps get a quality's audio and
timings only once a version is **approved and published**. Design:
`docs/superpowers/specs/2026-12-09-recitation-versioning-design.md`.

- **Draft vs published rows.** `RecitationSurahTrack.is_published` splits a quality's tracks
  in two (unique per `(quality, surah_number, is_published)`):
  - Draft rows (`false`) are what every portal tool edits: upload, delete, bulk delete, timing
    upload, the editor, B32 review and B38 approve-all.
  - Published rows (`true`) are the tracks of `RecitationQuality.published_version`, with their
    own timing rows and sliced ayah MP3s. Every consumer surface reads only these.

  A quality with no published version serves nothing and is treated like a hidden one. A
  recitation with no visible published quality is left off every consumer list (public,
  tenant, gallery, catalog; `served_recitation_q` inside
  `consumer_visible_q`) until its first publish.
- **Versions.** A version is an `AssetVersion` with `recitation_quality` set, numbered per
  quality (`1.0`, `1.1`, `2.0`, …). "Create version" freezes the draft into
  `RecitationVersionTrack` rows (surah, `audio_name`, size, duration, original filename) and
  `timings` → `RecitationTimingSnapshot` (content-addressed by fingerprint, so unchanged timings
  are stored once). It also records one `AssetVersionChange` per surah that differs from the
  previous version: `surah` unit, `column` empty, `change_type` added / modified / removed.
- **Review and publish.**
  - Reviewers ("Review content") approve or comment on each surah change
    (`AssetVersionChangeReview`).
  - "Publish content" publishes a version whose changes are all approved. An older version is a
    rollback and needs a reason, which the newer versions record as `withdrawal_reason`.
  - Publishing keeps the published rows of unchanged surahs and rebuilds changed ones in bulk from
    the snapshots. On commit it then:
    - slices the new rows
    - rebuilds the quality's JSON export and purges its CDN URL. The purge is best effort and
      optional: without `CLOUDFLARE_ZONE_ID` / `CLOUDFLARE_CACHE_PURGE_TOKEN` it is skipped
      (info log), so the export can be up to 4 hours stale; purge it by hand in Cloudflare if
      that matters. Publishing never fails on it.
    - clears the caches
    - emails subscribers on updates (not on the first publish)
  - **Unpublish** ("Publish content", reason required, no email) withdraws the quality:
    its published rows are deleted (slices kept 15 days), `published_version` is cleared and
    the version that was served records the reason as `withdrawal_reason`. Apps get nothing
    from the quality until a version is published again, which works as a first publish.
- **Storage.** Draft uploads get a unique key, `{quality}/{surah:03}-{token}.mp3`. No writer
  overwrites a track file, so drafts, published rows and versions share files by name without
  copying. `delete_recitation_track_files_task` deletes a file only when no draft row, published
  row or version track names it.
  Ayah slices of published rows that a publish replaces or an unpublish withdraws (and a
  slice the slicer replaces under a new name) are kept for 15 days, since apps may hold their
  URLs: they are recorded in `StorageDeletion`, and the daily `delete_expired_storage_files_task`
  (03:45) deletes the due ones that no row names any more. A name in use again is never deleted.
- **Restore** loads a version into the draft (audio by name, timings from the snapshot, approvals
  kept where an ayah's times are unchanged). Draft changes not in any version are first saved as
  their own version. **Delete** is allowed only for the newest version, and never for one that
  was published.
- **Deleting a recitation** is allowed only while none of its versions was ever published
  (`first_published_at`): its draft tracks go in bulk (files reference-checked after commit),
  then its versions and the timing snapshots only they used. Once anything was published (the
  migrated 1.0 included, and also after an unpublish) it is refused with 400
  `related_objects_exist`, telling the publisher to unpublish or hide it instead.
- **Migration.** Every quality with tracks became published version `1.0`. The existing rows
  became the published rows (same ids, files and slices), and draft copies were made with INSERT …
  SELECT.
- The per-quality JSON export rows (`AssetVersion` named after the quality slug,
  `recitation_quality` empty) are built from the published rows; `Asset.get_published_version`
  ignores numbered recitation versions and withdrawn exports (`served_newest_wins_version_q`).
  An export is served only while apps get its quality (visible, with a published version).
  Hiding, unpublishing or deleting a quality withdraws it: the row keeps its name and loses its
  file, so the gallery download falls back to a served quality's export. After commit
  `delete_withdrawn_export_task` deletes the file (unless an export row names it again) and only
  then purges its URL (best effort). The deletion is also recorded in `StorageDeletion`, so one
  that keeps failing after the task's retries is done by the daily
  `delete_expired_storage_files_task`, which purges deleted exports too. Showing or publishing the quality again writes the
  export again under the same name. Generated qualities follow their source.
  `manage.py withdraw_unserved_recitation_exports` withdraws the exports written before this.
- **APIs.**
  - Portal: `recitations/{slug}/qualities/{quality}/versions/`. It covers list, `pending/`,
    create, `{id}/changes/`, `{id}/changes/approve/`, `{id}/changes/{change_id}/`,
    `{id}/publish/`, `unpublish/`, edit, delete and `{id}/restore/`. Qualities expose `published_version`, and
    recitation list rows `is_published`.
  - Public: `GET /recitations/{id}/?version=` and `GET /recitations/{id}/versions/` (published
    versions only).

- Every recitation **track** endpoint accepts an optional `?quality=` filter, resolved by
  `find_quality_by_token`: the value may be a quality's slug **or** its name (matched
  case-insensitively across `name`, `name_ar`, `name_en`). Slug wins when both could
  match, since it is unique per asset. Names are not unique — two qualities called "Clear"
  get slugs `clear` and `clear-1` — so an ambiguous name resolves to the default quality
  if present, otherwise the oldest. Omitting the parameter serves the default quality, so
  callers written before qualities existed are unaffected. An unresolvable value returns
  `404 quality_not_found` rather than an empty list, so a typo is distinguishable from a
  variant that has no tracks yet.
- The public track endpoint's cache key embeds the **requested** `?quality=` value, not the
  resolved quality, so a warm cache still serves without a DB read. Because that value is
  user input, `quality_cache_token` sanitizes it first — slug-shaped values pass through for
  readability, anything else (spaces, Arabic, overlong input) is hashed, and case is folded
  so equivalent names share one entry.
- Every recitation **list** endpoint (public, tenant, internal) returns a `qualities` array
  per row — name, slug, `is_default`, default first — so a consumer can discover the valid
  `?quality=` values. Only the portal API has a recitation *detail* endpoint; it carries the
  same array. The list queryset prefetches `recitation_qualities`, so this costs one extra
  query per page rather than one per row. Each entry also says whether the quality is
  `generated` (a server-made lower-bitrate copy), the slug it was `generated_from` and its
  `bitrate_kbps`; recitation **track** endpoints (public, tenant, internal) add each file's
  `generated`, `bitrate_kbps`, `sha256`, `sample_rate_hz` and `channels` (null until
  measured). Shared schemas: `apps/content/api/recitation_audio_schemas.py`. All additive.
- Quality CRUD is nested under the existing portal recitations resource at
  `/portal/recitations/{slug}/qualities/`. The default quality cannot be deleted
  (`400 cannot_delete_default_quality`), since every other endpoint falls back to it.
- Renaming a quality deliberately does **not** change its slug: the slug is the public
  `?quality=` value, and moving it would break existing links and cached responses.

**Storage.** New uploads are keyed
`uploads/assets/{asset_id}/recitations/{quality_id}/{surah:03}.mp3`. Tracks uploaded
before qualities existed keep their original flat keys — nothing in R2 was moved, and each
row stores its own full key, so both layouts coexist permanently.

Portal audio and ayah-timing uploads resolve the target recitation through the caller's
publisher scope. Multipart sign, completion, and abort operations also parse the supplied
storage key, require it to round-trip through the canonical key builder, and verify that
both its asset and quality belong to that scope before mutating object storage.

**Deleting ayah timings (portal).** `DELETE /portal/timing/?asset_id=&quality_id=` (same
`portal_upload_timing` permission and publisher scope as the upload; `quality_id` defaults to
the default quality) removes every `RecitationAyahTiming` of that quality and keeps its surah
tracks. It writes the audit tombstones in one bulk insert and deletes the rows without
per-row signals, since a full recitation has ~6,200 of them; sliced ayah MP3s are removed by
`delete_storage_files_task` after commit. The quality's recitations JSON is then re-synced
(tracks with empty `ayahs_timings`) and the public recitation caches are cleared.

**Deleting surah tracks (portal).** `DELETE /portal/recitation-tracks/` with `{"track_ids": [...]}`
(`portal_delete_recitation`, publisher scope through the track's asset) deletes the tracks with
their ayah, word and sentence timings in one transaction, all or none: an id outside the scope
or unknown answers 400 `track_not_found` and nothing is deleted. The portal sends one id for a
single delete and up to a whole quality for a bulk one. Like the timing delete it writes the
track and ayah-timing tombstones in bulk and raw-deletes the rows, so the request runs a fixed
number of queries whatever the count. After commit `delete_recitation_track_files_task` removes
the track MP3s, waveform peaks and sliced ayah MP3s, skipping any name a row stores again (a
re-upload of the same surah reuses the key). It works in chunks under per-key Postgres advisory
locks (`lock_storage_keys`), which every writer of those fixed keys also holds from publishing
the object until its row is saved (upload finish, peaks save, ayah slicer), so a concurrent
re-upload can't lose its file; and `sync_recitations_json_task` rebuilds the JSON
of each affected quality; the public recitation caches of those qualities are cleared.

**Timing editor and review (portal).** The portal timestamp editor works on one track at a
time through `apps/content/api/portal/recitation_timings.py`:
`GET /portal/recitation-tracks/{id}/timings/` (`portal_read_recitation`) lists every ayah of the
track's surah with its Uthmani text (`apps.quran.Ayah`), its timing (null when untimed), its review
state and a `revision`: an opaque token over the track's ayah, word and sentence timings
(sentence text included; review changes keep it). Clients send back the token they read; they
never compute it. `PUT` on the same path (`portal_upload_timing`) upserts the listed ayahs after checking the
revision (409 `timings_conflict` carries the current one) and validating each row
(`ayah_not_in_surah` for anything but a canonical key, `duplicate_ayah`, `start_not_before_end`,
`end_after_track` with 500 ms tolerance (a tolerated end is stored as the track end), `overlap` against the stored rows), all as one 400
`validation_error` whose `extra` lists `{ayah_key, code}`; a track with no known length is
refused with 400 `track_duration_unknown`. It locks the track row, writes history with the
caller as `history_user`, and after commit (each step on its own, `robust=True`) queues
`sync_recitations_json_task` (rebuilds the quality's recitations JSON under the quality row's
lock, retrying with backoff on failure), clears the quality's public caches and
queues `slice_recitation_track_task(track_id, ayah_keys=changed)` so only the changed ayahs are
re-sliced (and only they are validated). Deploy note: workers older than this change reject the
`ayah_keys` kwarg (and don't know `sync_recitations_json_task`), and such a job fails without
retry, leaving those ayahs' audio stale: finish updating every Celery worker before any web
server runs this code. `RecitationAyahTiming.review_status` (`unreviewed` / `approved` /
`flagged`, with `reviewed_by` and `reviewed_at`) is set by
`POST /portal/recitation-tracks/{id}/timings/review/` (at most 300 timed ayahs per call;
untimed ones are rejected with `ayah_not_timed`; it takes the same track lock as a save; with the `revision` the reviewer read, a stale one gets 409 `timings_conflict`, so an approval cannot land on times saved since). Review state is portal-only: it is not published
and does not gate anything. A saved change sends an approved ayah back to `unreviewed`; a flagged
one stays flagged. The track list returns `reviewed_ayahs_count` (approved ayahs) per track.
The timing editor marks ayahs with open issue reports from
`GET /portal/recitation-tracks/{id}/issues/` (`PORTAL_READ_RECITATION`, track in the publisher
scope, else 404 `track_not_found`): the recitation's pending and under-review reports whose
`context` names the track's surah, grouped by ayah in one query, oldest first, with the
`source_app` of app reports. Reports name no quality, so every quality's track of a surah shows
the same ones; reports without an ayah are left out. A user without `portal_view_issue_reports`
at the `X-Tenant` publisher (staff excepted) gets an empty list, not an error, so the editor still
opens with no issue markers. Their status is changed through
`PATCH /portal/issue-reports/{id}/` as elsewhere.

**Timing file format.** `POST /portal/timing/upload/` takes one JSON file per surah in Munajjam's
alignment format (`apps/content/services/admin/timing_file_format.py`). Format v2 follows Marqoom
Terminology v0.1 and Marqoom Quranic Audio Data v0.1: it names the surah `surah_number` and declares
`format_version` (2), `riwayah` (`hafs_an_asim`, `warsh_an_nafi`), `ayah_numbering_system` (`kufi`
for Hafs, `madani_last` for Warsh), `time_unit` (`second`), `time_origin` (`start_of_audio_file`)
and `audio_sha256`, the fingerprint binding the timings to the exact audio file. The older v1 uses
`surah_id` and `riwaya` (legacy codes `hafsh`/`hafs`/`warsh` are normalised); a v1 file without
metadata takes the recitation's riwayah. A file is refused (`upload_failed`, the reason in
`file_errors`) for an unsupported `format_version`, riwayah, time unit or time origin, a numbering
that doesn't fit its riwayah, a riwayah or numbering other than the recitation's (recognised from the
`Riwayah` name: Hafs/حفص, Warsh/ورش), a malformed `audio_sha256`, or a surah outside 1..114. Every
file is checked before anything is written. A batch's `khatmah_manifest.json` may be uploaded with
the surah files (so one request takes up to 115 files, `DATA_UPLOAD_MAX_NUMBER_FILES`; more is a 400 `too_many_files`): it is not imported, but each surah file must carry the `audio_sha256` it lists. Each
track's provenance (`audio_sha256`, `audio_file`, `reciter_code`, `riwayah`, `ayah_numbering_system`,
`made_by`, `method`, `alignment_engine`, `format_version`) is kept in `RecitationTimingSource`
(one per track, replaced by each upload, dropped with the quality's timings); an editor save that
changes anything turns `method` `tool` into `tool+manual`. When the timings end more than 500 ms
(`AUDIO_LENGTH_TOLERANCE_MS`) past the track's `duration_ms` the upload succeeds with a `warnings` entry: the MP3 probably lacks a length header
(`Xing`/`Info`), so browsers misread its length.

**Timing download.** `GET /portal/recitations/{slug}/qualities/{quality_slug}/timings/export/?level=`
(`ayah`, the default, `sentence` or `word`; read-recitation permission) returns a zip of the
quality's draft timings in that same format v2 (`timing_file_export.py`): one `001_الفاتحة.json`
file per surah that has timings at the levels asked for (a surah with sentences only appears from
`sentence` down), plus a `khatmah_manifest.json`. Each level holds the ones above it: `ayah` writes
`ayahs` with empty `words` and no `breath_groups`, `sentence` adds the breath groups, `word` adds
each ayah's words and the words inside each breath group. All rows are read in one snapshot
(`consistent_reads`). The stored `RecitationTimingSource` fills the metadata (`audio_sha256`,
`audio_file`, `made_by`, ...); provenance that was never stored stays out rather than being made up.
The riwayah comes from the recitation. Three keys are Fanar's own: `fanar_revision`
(`upload_revision`, a fingerprint of everything an upload can overwrite on the surah: every
level's rows with their text, confidence and labels, and the timing source, plus the track's
audio file, so a download made for other audio no longer fits) and a word's
`fanar_order` and `fanar_position` (its stored order, which a skipped word can leave gapped, and
its known place in the written ayah, which v2 otherwise leaves unknown). Uploading the files
again gives back the same timings (an empty level leaves the stored one alone). An upload whose
`fanar_revision` no longer matches is refused, so a stale download can't undo a later save; so is
one that moves ayahs while leaving out a word or sentence level the surah has, since moved ayahs
drop the finer rows the file doesn't carry (edit a `word` download to keep them).
A quality without timings answers 404 `timings_not_found`. The portal's quality list says which levels
each quality's drafts hold (`timing_levels`), so the download offers only those.
Unlike the recitations JSON on the quality's published version, which holds ayah timings only,
this reads the draft and works for every quality, generated ones included.

**Word and sentence timings.** Alignment files (`ayahs[].words[]` and `breath_groups[]`) also fill `RecitationWordTiming` (per track, keyed by
`ayah_key` + `order`, the word's place in what was recited, so a reciter's restart
(`repetition_type` `waqf_ibtida`, `verse_retake`) keeps its repeated words; `position` points at
the word in the ayah's text for v1 files and stays null for v2, whose entries are spoken segments
that may hold several written words) and `RecitationSentenceTiming` (breath groups, numbered `index` 1..n
in time order, `start_ayah`..`end_ayah`). Ayah `similarity` lands in
`RecitationAyahTiming.confidence`. An upload replaces a level the file carries; a file without it
keeps the stored rows unless an ayah moved or was added, when they are dropped (deleting a
quality's timings drops them too). Odd rows (a word ending before it starts) are kept for the
editor to point out; a row with a missing, non-numeric or negative time can't be stored and is
skipped and counted (`words_skipped`, `sentences_skipped`). Replacing a level deletes it in one
statement (`_raw_delete`: no files, no history, no per-row signals). Neither table has history (a full recitation has
~77k words). The editor's `GET` adds `levels`, `words` and `sentences` and folds them into the
`revision` (sentence text included, so two editors changing it conflict); `PUT` takes up to
10,000 changed `words` (by ayah and order) and, optionally, the full `sentences` list (up to 10,000;
split / merge renumber it; a sentence with unchanged times keeps its confidence and repetition
label), validated with `duplicate_word` and `word_*` / `sentence_*` codes that carry `level` and
`order` or `index`. Only new or moved sentences are checked: a stored odd one sent back unchanged
does not block a save. Word and sentence edits neither re-slice nor republish.

**Timings by level for consumers (A14).** The public track list `GET /recitations/{id}/` serves
every level: `ayahs_timings` always, `words_timings` with `?include_words=true` and
`sentences_timings` with `?include_sentences=true` (both off by default, so the default response is
unchanged), each in play order, plus `timing_levels` per track (`with_timing_level_flags`: three
`Exists` in the track query; frozen versions use the snapshot counts). `?surah=` (comma-separated
and/or repeated, 1-114, else 400 `validation_error`) filters the tracks before pagination and `count`.
Word and sentence rows are read only for the page's tracks, one query per level
(`services/recitation_timing_levels.py`); `?version=` reads them from the version's
`RecitationTimingSnapshot`, whose rows share the live layout. The response cache key includes the
surah filter and the includes. Aligner `confidence` stays portal-only (decided 2026-12-17).
Word and sentence `text` is always our `Ayah.text` (one source of truth, decided 2026-12-17), never
the timing file's spelling: `services/quran_text_matching.py` places each entry on the ayah's
written words (tokens with a letter, so a lone ۞ is skipped) by comparing letters without
diacritics, in recited order. Rules, in order: the words the recitation has reached (exact or
loose spelling), the rest of a word split at the last match, the same spelling elsewhere
(repetitions go back), the start of the next word (a pause inside one word, e.g. لَّوۡمَا), a looser
spelling elsewhere. Unplaced entries get null positions and empty text (a v1 file's own word
number is the fallback). Words get `position`/`end_position`, sentences
`start_position`/`end_position` within `start_ayah_key`/`end_ayah_key`. It runs at read time (one
extra query for the page's ayah text), so already uploaded timings and frozen versions benefit
without a backfill. Checked 2026-12-17 on 114 surah files plus the Munajjam v2 Al-Anfal sample:
78,800 of 78,800 words and 10,779 of 10,779 sentences placed, first recitations covering every
ayah in order except Ar-Rum 30:7, whose file starts the ayah a word late; Al-Baqarah takes
about 50 ms (the response is then cached).

**Ayah-timing coverage (portal).** The portal recitation list, quality list and track list
return `ayahs_count`, `timed_ayahs_count` and `timing_status` (`none` / `partial` / `full`)
per row, built in SQL by `apps/content/timing_coverage.py`. Coverage is counted in ayahs:
a track counts its timing rows, capped at its surah's ayah count, against that ayah count,
so a half-timed surah shows as partial. The denominator is only the surahs that have
tracks (missing surahs are a separate gap). The recitation list sums every quality, so an
untimed variant makes the recitation partial; the quality list shows each variant on its own.

**Timing level.** The portal recitation list and detail, the gallery asset list and detail,
the developer API's `GET /recitations/` list, and the `/packages/` catalog return `timing_level`: the finest timing a recitation has
(`ayah`, `word` or `sentence`; `null` without timings), from `apps/content/timing_level.py`.
It is `word` when the recitation has any `RecitationWordTiming` row, else `sentence` with any
`RecitationSentenceTiming` (breath group), else `ayah` with any `RecitationAyahTiming`, else `null`;
the finer rows come from alignment files that carry words and breath groups.
It is read from `Exists` annotations (`timing_level_annotations`; on the portal list the ayah part
comes from `timed_ayahs_count`), so a list adds no query per row. Consumer surfaces count only visible qualities; the portal counts all.
The gallery asset list and detail also return `timing_levels`, every level present, coarsest first
(`["ayah", "sentence", "word"]`; empty without timings), so a recitation with ayah, sentence and word
timings shows all three instead of only `word`.

**Gallery recitation filters.** The gallery asset list (`GET /cms-api/assets/`) narrows recitations by
`?timing_level=` (`ayah`, `sentence`, `word` or `none`; repeated values match any; a level means "has
that level", not "finest is"), `?riwayah_id=` / `?qiraah_id=` (match any), and `?bitrate_kbps=`
(a published track of a visible quality at any of these bitrates). Like `tag` for text assets, these filters
leave other categories listed. Timing levels reuse the list's `Exists` annotations, bitrate is one more
`Exists`, so filtering adds no query per row. `GET /cms-api/recitation-filters/` returns the riwayahs,
qiraahs and track bitrates (highest first) the gallery's recitations use, each with its recitation
count, in three queries.

**Ayah-timing exports.** `sync_asset_recitations_json_file` writes one `AssetVersion`
per quality, named after the quality slug, so variants do not overwrite each other's JSON.
For a quality apps don't get (hidden or unpublished) it withdraws the export instead (see
recitation versions above); the portal's timing upload and delete then return no
`synced_file_url`.

**Ayah-by-ayah sliced audio.** Per-ayah audio files are generated by the audio slicing
pipeline (`RecitationAudioSlicingService`) and stored under the content-addressed key
`uploads/assets/{asset_id}/recitations/{quality_id}/{surah_number:03}/ayah_{ayah_number:03}_{token}.mp3`
(`recitation_ayah_slice_key`). An ayah may end up to 500 ms past the track's measured length
(`END_PAST_TRACK_TOLERANCE_MS`, the same tolerance the timings upload and editor allow) and is then cut at
the track end; anything further, or an ayah starting at or after the end, fails the whole track as
`invalid_ayah_timing`. A job decodes the source MP3 to a 16-bit WAV once (about 1.4 GB in the job's temp
directory for Al-Baqarah), then one ffmpeg run cuts up to `FFMPEG_SLICES_PER_RUN` (25) ayahs, each from its
own input of the WAV seeked to the ayah (`-ss`/`-t` before `-i`). The 20 ms fades are timed on the cut, so
the seek must come before `-i`: cutting after it ran the fades on the surah's timeline and every ayah past
the first seconds came out silent. The key's `token` includes `AYAH_SLICE_FORMAT`, raised when the cut
itself changes, so re-cut slices get new names. A track deleted before its slicing task runs is skipped.
The resulting storage key and exact byte size are recorded directly on `RecitationAyahTiming`
(`audio_file` and `size_bytes`). The model uses `DeleteFilesOnDeleteMixin` to ensure that
associated per-ayah audio files in storage are deleted when a timing record is removed.
The public API serves these sliced files directly, falling back to proportional size estimates
only for un-sliced records.

**MP3 length header.** Finishing a track upload (portal, Django admin, MCP) reads the start of
the stored object (one range read of about 136 KB, a second one when a large ID3 tag such as a
cover comes first) and refuses an MP3 whose first audio frame is not a Xing/Info or VBRI length
header holding a frame count (a bare marker says no length): 400 `mp3_length_header_missing`, with `extra.surah_number` and `extra.fix_url` (Raqim,
which adds the header without re-encoding). Without the header players reckon the length from
the bitrate; Sound Forge exports come out 0.23% short and seeking drifts from the ayah timings.
The refused object is deleted and a replacement upload leaves the surah's draft track as it was.
If storage cannot be read for the check, the upload is kept and a warning logged.
`python manage.py report_mp3_length_headers [--asset <id>] [--all-rows]` lists the uploaded
tracks stored before the check that have no header (CSV, read-only: range reads only).

**Track waveform peaks.** The portal's timestamp editor draws each track's waveform from
`RecitationSurahTrack.waveform_peaks`, computed on a worker instead of decoding the MP3 in
the browser (a two-hour surah does not fit in a tab's memory).
`compute_track_waveform_peaks_task` runs `RecitationWaveformPeaksService` after every finished
upload: ffmpeg decodes the track to 8 kHz mono PCM and it is folded into signed 8-bit
min/max pairs, 100 per second (`WAVEFORM_PEAKS_PER_SECOND`), stored at
`uploads/assets/{asset_id}/recitations/{quality_id}/{surah_number:03}/waveform_peaks.bin`
(about 1.4 MB for two hours). The portal track list returns it as `waveform_peaks_url` with
`waveform_peaks_per_second`; `null` means not computed yet, and the editor then falls back to
decoding in the browser. `python manage.py compute_waveform_peaks` queues the tracks that
have no peaks (`--all` recomputes every track, `--track <id>` one track). A storage read that
fails is retried three times; a track whose audio file is missing from storage is skipped at
once and logged as a warning, since retrying cannot bring the file back.

**Worker queues.** Background jobs run on three queues by importance, each consumed by its own
worker service, so a busy lower queue never takes a higher one's slots (`CELERY_TASK_ROUTES`):

| Queue | Service | Concurrency (env, default) | Jobs |
|---|---|---|---|
| `celery` (default) | `celery-worker` | `CELERY_WORKER_CONCURRENCY`, 3 | emails, notifications, usage events, every beat task |
| `media` | `celery-media-worker` | `CELERY_MEDIA_CONCURRENCY`, 2 on production, 1 elsewhere | waveform peaks, ayah slicing |
| `transcode` | `celery-transcode-worker` | `CELERY_TRANSCODE_CONCURRENCY`, 1 | generated lower qualities |

Each worker process reserves at most one queued job beyond the one it runs (`--prefetch-multiplier=1`). Before the media
queue, a khatmah's slicing jobs filled the default worker until its beat tasks waited past
RabbitMQ's 30-minute delivery timeout and missed their cron check-ins. A message already in
the default queue when the media worker is first deployed still runs on the default worker.

**Generated lower qualities.** A publisher can have the server make lower-bitrate MP3 copies
of uploaded tracks. `Asset.generate_lower_qualities` / `generated_bitrates_kbps` are the
recitation's default (portal `PATCH /portal/recitations/{slug}/`); the upload finish call may
override both per file (`generate_lower_qualities`, `generated_bitrates_kbps`; offered bitrates
192, 128, 96, 64, 48, 32, else 400 `invalid_bitrate`). The finished track is marked
`generation_status="pending"` and `generate_track_qualities_task` is queued after commit on the
`transcode` queue (`CELERY_TASK_ROUTES`), which only the `celery-transcode-worker` service
consumes, one job at a time (`CELERY_TRANSCODE_CONCURRENCY`, default 1), so transcoding never
takes the default worker's slots and uploads never wait on it. The job
(`RecitationQualityGenerationService`) probes the source with ffprobe and stores its Marqoom
audio fields (`bitrate_kbps`, `sha256`, `sample_rate_hz`, `channels`), then for each bitrate
below the source's own (never upscaled) encodes a CBR copy with LAME, measures its shift
against the source (encoder padding: the first 60 s of both are decoded and their per-ms
loudness envelopes cross-correlated within ±200 ms; 0 when the match is weak) and stores it
as a draft track of the generated quality for that bitrate (`RecitationQuality.generated_from` +
`generated_bitrate_kbps`, created on first use; a new storage key per copy, as for uploads, so a
file a published row or a version still serves is never overwritten). The job reads the draft
upload only. The copy has `generated_from` = the source track and `timing_offset_ms`; the
source's draft ayah, word and sentence timings (and timing source) are copied with the offset
added, clamped to the copy's duration, and its peaks are computed after commit. Drafts are not
sliced and not served, so nothing else changes until a publish. The source ends `done`, `skipped` (nothing below its
bitrate) or `failed` with `generation_error`; storage errors retry three times, the track going
back to `pending` until the retry runs. A job claims its track (`pending` -> `running`) for the
file it reads, so a duplicate message does nothing, and a copy of audio a restore replaced
meanwhile is never stored; a copy whose transaction rolls back hands its stored file to the
reference-checked cleanup. Every 15 minutes, `requeue_lost_generation_jobs_task` re-queues jobs
pending for over 15 minutes while the transcode queue is empty (their message was lost).

**Long tasks and the broker.** The default worker reserves one message per process
(`CELERY_WORKER_PREFETCH_MULTIPLIER = 1`) and RabbitMQ waits 2 hours for an acknowledgement
(`consumer_timeout` via `RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS` in the compose files). With the defaults (4 per
process, 30 minutes), messages reserved behind two long slicing jobs passed 30 minutes unacknowledged;
RabbitMQ then closed the channel, which Celery treats as unrecoverable: the worker stayed up but stopped
consuming. The deploy never recreates `rabbitmq` (`up --no-recreate`), so a timeout change takes a
one-time `docker compose -f <compose file> up -d rabbitmq` on each server, which drops connections for
the few seconds RabbitMQ takes to restart (the workers reconnect). Do it when no one is publishing: a task
queued after commit in that window (an ayah slicing job, an email) can run out of publish retries and is
only logged. Re-queue a track published then with `slice_recitation_track_task.delay(track_id)`, not
`slice_all_recitation_tracks_task`, which queues every published track at once.

Generated qualities are read-only: track uploads, timing uploads/deletes and timing edits into
them answer 400 `generated_quality_read_only`. Instead, every timing write on a source (editor
save, timing upload, timing delete) queues `sync_generated_timings_task`, which copies the
timings again. Deleting a source track (`DELETE /portal/recitation-tracks/`) deletes its copies
in the same transaction; deleting a quality cascades to its generated qualities. A re-upload of
a deleted surah generates the copies again. `POST /portal/recitation-tracks/generate-qualities/`
re-queues tracks (retry after a failure, or add copies later); jobs already pending or running
are skipped. `python manage.py generate_lower_qualities` backfills: by default the never-processed
tracks of recitations whose default is on; `--asset`, `--track`, `--bitrates 64,32`, `--all`,
`--dry-run`. From the portal, `POST /portal/recitations/{slug}/qualities/{quality_slug}/generate-lower-qualities/`
queues every uploaded track of one quality for the bitrates it has no copy of yet, skipping
known upscales and jobs already pending or running (so a second call queues nothing new);
`dry_run: true` returns the counts for the confirmation dialog. Once every uploaded track is
measured (ffprobe; under 0.5 kbps counts as unmeasured), a bitrate at or above all of them is
refused (400 `invalid_bitrate`): no copy could be made at it. While any is unmeasured every
bitrate is allowed, and the job skips the upscales it finds. The portal's quality list gives that
cap as `source_bitrate_kbps` (the highest `bitrate_kbps` of the quality's draft uploads; null for a
generated quality or while any upload is unmeasured; the PATCH answer carries it too), and the
portal offers only bitrates below it.
The Marqoom audio fields (`bitrate_kbps`, `sha256`, `sample_rate_hz`, `channels`) are filled for
every upload by the waveform peaks job (ffprobe and a hash of the file it already downloads; best
effort, so an unreadable file still gets its waveform). `manage.py compute_waveform_peaks
--audio-fields` backfills them for tracks still missing them, without decoding a waveform.
They belong to the file: a job saves them against the file it measured (every row pointing at
it), a publish copies them onto the published rows it builds (and measures again a file no row
kept them for), and a restore carries them, or clears them until the restored file is measured. Consumer track rows say `generated` from
their quality (`quality.generated_from`): published rows keep no link to a source track.

Generated qualities follow their source quality's versions (B40). Creating a version of a source
quality first gives every copy its source's current timings (a timing sync still queued, or
lost, is done there; `copied_timings_fingerprint` skips copies already in step), then freezes
each generated quality's draft into a version of the same name (even when
unchanged; it records no surah changes, so it needs no review); it is refused with 400
`generation_in_progress` while copies are pending or running, and allowed when only the copies
changed (`copies_changed` in the pending-changes response), which is how copies made for an
already published quality get published. Publishing the source version publishes those versions
in the same transaction (no email; a generated quality with no version of that name, made after
it, is unpublished instead); unpublishing the source unpublishes them with the same reason;
deleting the source's newest version deletes theirs. Restoring a source version deletes the copies
of the draft audio it replaced or removed, queues new copies of the restored audio, and re-syncs
the copies' timings where only timings changed. Version actions on a generated quality answer
400 `generated_quality_read_only`. Apps therefore only ever get published copies, and a generated
quality is listed only while its source's published version has a copy at its bitrate.


---

## Summary

| Component | Responsibility |
|-----------|---------------|
| **Publisher** | Content ownership and governance |
| **Resource** | Original, authoritative content |
| **ResourceVersion** | Version tracking for resources |
| **Asset** | Derived/transformed content for distribution |
| **AssetVersion** | Version tracking for assets |
| **AssetAccessRequest** | Developer access request workflow |
| **AssetAccess** | Granted access records |
| **UsageEvent** | Tracks all content interactions |

---

**See also:**
- [Authentication Guide](./AUTHENTICATION.md) — Complete OAuth flows and security practices
- [Audit History Guide](./audit-history.md) — Comprehensive guide on django-simple-history, dual-database routing, and tracked models
- [Roadmap](./ROADMAP.md) — Planned features: app/user self-identification auth,
  ayah-by-ayah recitation delivery, developer-ready data views, Fanar Dependabot &
  asset package manager
- [README.md](./README.md) — Quick start and project overview
