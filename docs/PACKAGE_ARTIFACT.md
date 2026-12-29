# Itqan Asset Package Artifact Specification

**Status**: Proposed V1  
**Target Quarter**: Q2 1448 · **Task ID**: ITQ-26 ([#425](https://github.com/Itqan-community/cms-backend/issues/425))  
**Artifact format version**: 1 · **Manifest schema version**: 1  

This document defines the physical packaging, internal structure, checksum integrity, client directory layout, and build lifecycle for distributable Itqan content assets.

It serves as the formal contract between:
- The **Content CMS** (`apps/content`): where versioned asset entities and entries are authored and published.
- The **Package Registry API** (`apps/package_manager/api/public` / [#417](https://github.com/Itqan-community/cms-backend/issues/417)): which serves download references and integrity metadata for resolved artifacts.
- The **CLI Installer** (the `quran-pm` command, alias `quran`, maintained in [quran-pm](https://github.com/Itqan-community/itqan-cli) / [#422](https://github.com/Itqan-community/cms-backend/issues/422)): which downloads, verifies, and unpacks artifacts into a consumer project's `assets/` directory. It was called itqan-cli (command `itqan`) before; its old `itqan-assets.yaml` / `itqan-assets.lock` files, `itqan-cli/` user agent and `X-Itqan-Install-Id` / `X-Itqan-Command` headers are still accepted.
- The **Asset Manifest & Lockfile** ([`docs/ASSET_MANIFEST.md`](./ASSET_MANIFEST.md)): which pins resolved versions and coordinates ecosystem dependency resolution.

---

## Table of Contents

1. [Architectural Context & Motivation](#1-architectural-context--motivation)
2. [Package Archive Format (.tar.gz)](#2-package-archive-format-targz)
3. [Internal Package Manifest: `quran-package.json`](#3-internal-package-manifest-quran-packagejson)
4. [Category Payload Layouts](#4-category-payload-layouts)
5. [Client Installation Layout under `assets/`](#5-client-installation-layout-under-assets)
6. [Integrity Metadata, Verification & Idempotency](#6-integrity-metadata-verification--idempotency)
7. [Mapping to `AssetVersion`](#7-mapping-to-assetversion)
8. [Artifact Build Lifecycle (On Publish vs. On Demand)](#8-artifact-build-lifecycle-on-publish-vs-on-demand)
9. [Registry API Contract & Lockfile Evolution](#9-registry-api-contract--lockfile-evolution)
10. [Security and Extraction Invariants](#10-security-and-extraction-invariants)

---

## 1. Architectural Context & Motivation

### The Problem
In the CMS backend, an asset version is not stored as a single deployable file. Instead, it is persisted across relational database rows and optional media files:
* `Asset`: Root metadata (slug, name, category, language, license, publisher).
* `AssetVersion`: Version header (SemVer name, state, creation timestamp).
* `AssetVersionEntry`: Granular per-unit records — one per surah, ayah, word, page or (group-template tafsirs) ayah / word range, per text column (e.g. up to 6,236 rows per column for an ayah-based translation or tafsir).
* Supporting models: `RecitationSurahTrack`, `RecitationAyahTiming`, fonts, and page image files.

Without a defined artifact format:
1. The **Registry API** cannot provide deterministic download URLs or checksums for content that only exists across database rows.
2. The **Installer CLI** does not know whether to expect raw files, JSON dumps, or archives, nor how to unpack and organize them for consumption.
3. The **Updater (Dependabot)** cannot verify lockfile freshness against stable binary identities.

### The Solution: The Packaged Artifact
A published `AssetVersion` with a valid SemVer name is compiled into a single, immutable, deterministically compressed archive:
```
<asset-slug>-<language>-<canonical-version>.tar.gz
```
This archive contains machine-readable metadata (`quran-package.json`) and structured content payloads under `data/`.

---

## 2. Package Archive Format (.tar.gz)

### Container Choice: Gzipped Tarball (`.tar.gz`)
The official artifact container for Itqan packages is **gzip-compressed TAR (`.tar.gz`)**.

**Rationale**:
* **High Compression Efficiency**: Islamic text assets (translations, tafsirs, linguistic datasets) are predominantly UTF-8 JSON text. Gzip compression achieves 70–85% reduction in size.
* **POSIX & Ecosystem Standard**: Standard container across package ecosystems (npm tarballs, Homebrew bottles, Alpine packages, Go modules).
* **Streaming Friendly**: Can be inspected, validated, and extracted in streaming mode without loading entire archives into memory.
* **Platform Independence**: Standard library support across all major programming platforms (`tarfile` in Python, `archive/tar` in Go, `tar` in Rust/C/Node).

### Deterministic Compression Specification
To guarantee that two independent builds of the exact same asset version produce byte-identical archives and identical checksums, archive creation must strictly adhere to the following reproducibility invariants:
1. **File Ordering**: Archive entries must be sorted strictly in ascending lexicographical byte order of their relative paths.
2. **Normalized Timestamps (`mtime`)**: Every file's modification time in the tar header must be set to UNIX epoch zero (`1970-01-01T00:00:00Z`).
3. **Owner & Group Normalization**: User ID (`uid`) and group ID (`gid`) must be forced to `0` (`root`), with `uname` and `gname` set to empty strings.
4. **File Permissions (`mode`)**: 
   * Directories: `0o755` (`rwxr-xr-x`).
   * Regular files: `0o644` (`rw-r--r--`).
5. **Gzip Header Normalization**: The gzip encapsulation header must set `mtime = 0`, `os = 255` (unknown OS), and contain no original filename or extra metadata flags.

---

## 3. Internal Package Manifest: `quran-package.json`

Every package archive must include a `quran-package.json` manifest at its root. This file describes the package identity, licensing, and contents.

### Example Manifest
```json
{
  "schema_version": 1,
  "asset": {
    "slug": "quran-uthmani-hafs",
    "name": "القرآن الكريم برواية حفص عن عاصم بالرسم العثماني",
    "category": "mushaf",
    "language": "ar",
    "license": "CC-BY-NC-ND",
    "publisher": {
      "id": 1,
      "name": "مجمع الملك فهد لطباعة المصحف الشريف"
    }
  },
  "version": {
    "name": "2.4.1",
    "published_at": "2026-08-15T10:30:00Z"
  },
  "content": {
    "entry_count": 6236,
    "primary_data_file": "data/entries.json"
  },
  "files": [
    {
      "path": "data/entries.json",
      "size_bytes": 1845920,
      "checksum": "sha256:7b91d297d028bfa693998f828a2a7522d0577da71dc1c1f067d020059f38f711"
    }
  ]
}
```

### Schema Definition
| Field | Type | Required | Description |
|---|---|---|---|
| `schema_version` | integer | yes | Must be `1`. Schema version of the package manifest. |
| `asset.slug` | string | yes | Unique asset slug matching the CMS and registry catalog. |
| `asset.name` | string | yes | Primary localized asset name. |
| `asset.category` | string | yes | Category matching `CategoryChoice` (e.g., `translation`, `tafsir`, `mushaf`, `font`). |
| `asset.language` | string | yes | ISO language code of this rendition (e.g., `ar`, `en`, `fr`). |
| `asset.license` | string | yes | Standard license code (e.g., `CC-BY-NC-ND`, `PUBLIC_DOMAIN`). |
| `asset.publisher.id` | integer/null | no | CMS publisher identifier if applicable. |
| `asset.publisher.name` | string/null | no | Publisher display name. |
| `version.name` | string | yes | Canonical 3-component SemVer version string (e.g., `2.4.1`). |
| `version.published_at` | string (ISO-8601) | yes | Timestamp when this version was published. |
| `content.entry_count` | integer | no | Total content items (e.g. 6236 ayahs for full Quran coverage). |
| `content.primary_data_file` | string | yes | Path to main entrypoint relative to package root. |
| `files` | array | yes | List of files included in the archive with sizes and SHA-256 digests. |

---

## 4. Category Payload Layouts

Content payloads are located in the `data/` directory inside the package archive.

### 4.1. Translation and Tafsir (`translation`, `tafsir`)
Text content stored in `AssetVersionEntry` rows is serialized into a standard UTF-8 JSON array:
```
data/
└── entries.json
```
**Structure of `data/entries.json`**:
```json
[
  {
    "surah": 1,
    "ayah": 1,
    "text": "In the name of Allah, the Entirely Merciful, the Especially Merciful."
  },
  {
    "surah": 1,
    "ayah": 2,
    "text": "[All] praise is [due] to Allah, Lord of the worlds -"
  }
]
```
For sparse assets (e.g., partial translations or selected commentaries), only available ayahs are included, ordered by canonical Quranic index (`order`).

### 4.2. Fonts (`font`)
Fonts distributed as packages bundle binary typeface assets and glyph mapping metadata:
```
data/
├── metadata.json
├── quran-hafs.woff2
├── quran-hafs.ttf
└── glyph-map.json
```

### 4.3. Mushaf Page Renditions (`mushaf`)
For image-based or vector Mushafs, pages and coordinate bounding boxes (ayah boundary polygons) are structured hierarchically:
```
data/
├── manifest.json
├── pages/
│   ├── page_001.png
│   ├── page_002.png
│   └── ...
└── boundaries/
    ├── page_001_ayahs.json
    └── ...
```

### 4.4. Audio Recitations (`recitation`)
> **Not served by the registry yet.** The package manager does not install recitations: they are left out of the catalog, `resolve` rejects them with `400 category_not_installable`, and their download links return `404 version_not_found`. The layout below is kept for when they are added.

Recitation packages provide standardized track metadata, timing markers (`RecitationAyahTiming`), and manifest references:
```
data/
├── tracks.json
├── timings/
│   ├── 001.json
│   └── ...
└── audio/
    ├── 001.mp3
    └── ...
```

---

## 5. Client Installation Layout under `assets/`

When a developer runs `quran-pm install` via the CLI, the package is verified and unpacked into the project's local directory structure.

Each **manifest entry** installs into its own folder named after the entry's key (`<entry-name>`, which is the asset slug unless the entry sets `asset`). Two languages of one asset are two entries, so they install side by side — e.g. `assets/tafsir-jalalayn/` and `assets/tafsir-jalalayn-en/` (see [`ASSET_MANIFEST.md`](./ASSET_MANIFEST.md) §2, Languages).

> **Today, before packaged artifacts exist**, the CLI downloads the version's file as-is (typically a CSV) into `assets/<entry-name>/<file>` and records the version in `assets/.quran-pm/<entry-name>` (itqan-cli kept it in `.itqan/` or an `.itqan_version` file; quran-pm still reads and moves those). The layout below is the target once artifacts ship.

### 5.1. Directory Structure
```text
<project-root>/
├── quran-assets.yaml
├── quran-assets.lock
└── assets/
    └── <entry-name>/
        └── <version>/
            ├── quran-package.json
            └── data/
                ├── entries.json
                └── ...
```

### 5.2. Installation Rules
1. **Versioned Subdirectory Isolation**:
   Every installed version is unpacked into `assets/<entry-name>/<version>/`. 
   * Installing version `2.4.1` writes into `assets/quran-uthmani-hafs/2.4.1/`.
   * Multiple versions can co-exist if needed during migrations, and updates never execute in-place overwrites of active files.
2. **Current Version Pointer**:
   To simplify application asset loading, the installer maintains a lightweight JSON pointer file:
   ```text
   assets/<entry-name>/.current
   ```
   Containing:
   ```json
   {
     "version": "2.4.1",
     "installed_at": "2026-09-16T18:00:00Z"
   }
   ```
   *(Note: Symlinks are avoided by default because Windows non-developer environments restrict symlink creation without elevated privileges).*
3. **Atomic Unpacking**:
   Extraction proceeds into a temporary staging folder in the same filesystem:
   ```text
   assets/<entry-name>/.tmp_<version>_<random>/
   ```
   Once fully written and verified, it is atomically renamed via `os.replace` to `assets/<entry-name>/<version>/`. Partial extracts never linger upon download or extraction failure.

---

## 6. Integrity Metadata, Verification & Idempotency

### 6.1. Integrity Standard: SHA-256
Package integrity is identified by a cryptographic SHA-256 checksum formatted with standard algorithm prefixing:
```text
sha256:<64-hexadecimal-characters>
```
*Example*:
```text
sha256:4a355938f22691d4e32537299214ad5f413044b604b49e45d5676019a0a2ad9f
```

### 6.2. Two Levels of Verification
1. **Archive Level (Transport Integrity)**:
   The SHA-256 digest of the raw `.tar.gz` file. The Registry API serves this value, and the installer verifies it during streaming before unpacking.
2. **File Level (Content Integrity)**:
   Inside `quran-package.json`, every individual file under `data/` has its individual SHA-256 recorded in the `files` array. If local files are suspected of corruption, `quran-pm verify` can audit files in place.

### 6.3. Idempotency Flow for `quran-pm install`
The installer enforces strict idempotency to prevent redundant network downloads and disk writes:

```mermaid
flowchart TD
    A["Start resolving asset &lt;slug&gt;@&lt;version&gt;"] --> B{"Directory assets/&lt;slug&gt;/&lt;version&gt; exists?"}
    B -- No --> D["Stream download .tar.gz from Registry"]
    B -- Yes --> C{"quran-package.json exists &amp; checksum matches lockfile?"}
    C -- Yes --> S["SKIP (Already installed &amp; verified)"]
    C -- No --> D
    D --> E["Calculate SHA-256 on the fly while streaming"]
    E --> F{"Calculated SHA-256 == Expected Checksum?"}
    F -- No --> G["Abort: Discard temp file &amp; throw ChecksumMismatchError"]
    F -- Yes --> H["Extract atomically to assets/&lt;slug&gt;/.tmp_..."]
    H --> I["Atomic rename to assets/&lt;slug&gt;/&lt;version&gt;"]
    I --> J["Write assets/&lt;slug&gt;/.current pointer"]
```

---

## 7. Mapping to `AssetVersion`

### Which versions are packaged
There is no per-version opt-in. Every `AssetVersion` that is **published** and whose name is a valid SemVer version (see [`ASSET_MANIFEST.md`](./ASSET_MANIFEST.md) §4) is served by the package manager ecosystem. (An earlier `Distribution` model with a `PACKAGE` channel acted as an opt-in; it was never settable from any UI and has been removed.)

### Artifact metadata
The package artifact metadata is stored on the `AssetVersion` itself:
* **`package_artifact_file`**: Path to the built `.tar.gz` in Django Storage (e.g. `packages/<slug>/<slug>-<language>-<version>.tar.gz`).
* **`package_checksum`**: `sha256:<hex>` string computed upon build.
* **`package_size_bytes`**: Integer byte length of the `.tar.gz` archive.
* **`package_status`**: State machine (`PENDING`, `BUILDING`, `READY`, `FAILED`).

Only versions with `package_status = READY` are served with valid `download_url` references in the Registry API.

---

## 8. Artifact Build Lifecycle (On Publish vs. On Demand)

### Architectural Decision: Asynchronous "On Publish"

We explicitly adopt the **Asynchronous On-Publish** strategy over on-demand building.

| Dimension | On Demand | Asynchronous On Publish (Chosen) |
|---|---|---|
| **API Latency** | High (500ms–15s to query DB, serialize 6k rows, compress) | Instant (< 20ms, returns CDN direct storage URL) |
| **Server Load** | Spikes during release events (CPU & Memory saturation) | Amortized (built once, cached forever) |
| **Reproducibility** | Risk of timestamp differences and DB read inconsistencies | Guaranteed (immutable binary artifact stored in Object Storage) |
| **Offline Reliability** | Dependent on live database availability | Served from Object Storage / Edge CDN |

### The Build Workflow
1. **Trigger**:
   When an admin or editor transitions an `AssetVersion.state` to `PUBLISHED`.
2. **Background Task Execution**:
   A Celery background task (`build_package_artifact(asset_version_id)`) is queued:
   * Fetches the `AssetVersion` and all corresponding `AssetVersionEntry` records ordered by canonical Ayah sequence.
   * Generates the `quran-package.json` manifest.
   * Writes the category payload (`data/entries.json`, fonts, etc.) into an in-memory or temp buffer.
   * Compresses the directory deterministically into `.tar.gz` (normalized timestamps and permissions).
   * Computes the SHA-256 checksum and measures the file size.
   * Saves the `.tar.gz` to Django's default storage backend (S3 / Cloud Storage / MinIO).
   * Updates the `AssetVersion` with `package_checksum`, `package_size_bytes`, `package_artifact_file`, and marks `package_status = READY`.
3. **Immutability Invariant**:
   Once published and packaged, an artifact is **strictly immutable**. If content edits are required, they must be published under a new SemVer version (`AssetVersion`). An existing artifact file is never modified or overwritten in place.

### Interim: Generating a Missing File on First Download
Until artifacts are built, the registry serves each version's stored file (`AssetVersion.file_url`). Publishing prunes superseded versions down to their stored changes, deleting their file. Such a version stays installable:

1. The Registry API returns, as its `download_url`, the download endpoint `GET /packages/download/<asset_version_id>/<slug>-<language>-<version>.csv/` in place of a file URL. The link carries a `token` that is valid for one hour and for that version only, because the CLI fetches `download_url` without its API key; without the token the endpoint needs a key. A restricted asset still needs its access grant.
2. The first request rebuilds the version's content from its stored changes, writes it as CSV (the same columns publishing stores — the unit columns, then the version's `column_keys`), saves it as the version's `file_url`, and redirects to it. The version row is locked while this happens, so concurrent first downloads build the file once.
3. Later requests — and later resolutions, which now see a stored file — go straight to the file.

A version with no file, no entries and no stored changes has nothing to rebuild and is never resolved.

---

## 9. Registry API Contract & Lockfile Evolution

### 9.1. Registry API Payload (`PackageVersionOut`)
The Registry API (`GET /packages/resolve/<slug>/?version=…&language=…` and `POST /packages/resolve/manifest/`) updates its response schema to return artifact identity and integrity metadata. The manifest endpoint takes each entry either as a constraint string (`"quran-uthmani-hafs": "^2.1.0"`) or as an object (`"tafsir-en": {"asset": "tafsir", "language": "en", "version": "^1.0.0"}`); each result echoes the entry's `name` and the resolved `language`:

```json
{
  "name": "quran-uthmani-hafs",
  "slug": "quran-uthmani-hafs",
  "language": "ar",
  "asset_name": "القرآن الكريم برواية حفص عن عاصم بالرسم العثماني",
  "asset_version_id": 42,
  "resolved_version": "2.4.1",
  "publisher_id": 1,
  "publisher_name": "مجمع الملك فهد لطباعة المصحف الشريف",
  "download_url": "https://cdn.itqan.dev/packages/quran-uthmani-hafs/quran-uthmani-hafs-ar-2.4.1.tar.gz",
  "checksum": "sha256:4a355938f22691d4e32537299214ad5f413044b604b49e45d5676019a0a2ad9f",
  "size_bytes": 1420850
}
```

Each result also reports newer versions, so a client can tell the user an update exists without another request:

* `latest_version` — the newest released version of the resolved language (newest prerelease when none is stable), whatever the constraint allows. Withdrawn and removed versions are never reported.
* `latest_in_range` — the newest released version the entry's range allows. For a range request it equals `resolved_version`. A client installing a lockfile pin sends the manifest's range as the entry's optional `constraint` field (`"tafsir-en": {"asset": "tafsir", "version": "1.2.0", "constraint": "^1.0.0"}`); `constraint` never changes what is resolved. It is `null` for an exact pin sent without `constraint`, or with one that doesn't parse.

Both endpoints reject an asset whose category the package manager does not serve (recitations, §4.4) with `400 category_not_installable`, after the access check.

### 9.1a. Catalog (`GET /packages/`)
Lists what can be installed: READY, unrestricted assets that have at least one resolvable version, ordered by slug and paginated like the other public lists (`?page=`, `?page_size=`; response `{"results": [...], "count": N}`). Recitations are never listed (see §4.4). Filters, which can be combined:

* `?search=` — case-insensitive match on the asset's name, slug, description or publisher name.
* `?category=` — only assets of one category (`mushaf`, `tafsir`, `translation`, …); an unknown value is a `400 validation_error`.
* `?open_access=true` — only assets that need no access request (`false`: only gated ones).

Each result lists the asset's installable languages, source first, with the newest stable version in each, and what the caller can do with it. The catalog lists gated assets to every API key so they can be discovered; `access` is computed for the API key sent with the request (`X-API-Key`):

| `access` | Meaning | Installable |
|---|---|---|
| `open` | open-access asset (or access is not enforced) | yes |
| `granted` | the key's owner has an active access grant | yes |
| `pending` | their latest access request awaits the publisher | no |
| `rejected` | their latest access request was rejected | no |
| `none` | no request or an expired grant | no |

`access_request_url` is the asset's page in the CMS, where access is requested; it is `null` for open assets.

`timing_level` is the finest timing a recitation has (`ayah`, `word` or `sentence`), `null` without timings. Recitations are not listed today, so it is always `null` in practice; it is there for clients to show once they are.

`qualities` is, for recitations, their visible qualities: `name`, `slug`, `is_default`, `generated` (a lower-bitrate copy the server made), `generated_from` (the source quality's slug) and `bitrate_kbps` (generated qualities). It is `null` for every other category, so `null` in practice today too. Per-file audio fields (`bitrate_kbps`, `sha256`, `sample_rate_hz`, `channels`) are on the recitation tracks endpoint.

```json
{
  "slug": "tafsir-jalalayn",
  "name": "تفسير الجلالين",
  "category": "tafsir",
  "is_open_access": false,
  "access": "pending",
  "access_request_url": "https://fanar.itqan.dev/gallery/asset/42",
  "publisher_name": "…",
  "languages": [
    {"language": "ar", "is_source": true, "latest_version": "2.4.0"},
    {"language": "en", "is_source": false, "latest_version": "1.3.0"}
  ],
  "timing_level": null,
  "qualities": null
}
```

`quran-pm init` reads it to write a starter manifest; `quran-pm browse` reads it to search the catalog and add entries to a manifest.

### 9.1b. API key check (`GET /packages/me/`)
Returns the owner of the API key sent in `X-API-Key` (`{"name": "…", "email": "…"}`), or `401 authentication_required` when the key is missing, unknown or revoked. `quran-pm login` calls it to check a key before saving it.

### 9.1c. Request access (`POST /packages/{slug}/request-access/`)
Asks the publisher for access to a gated asset, with the caller's API key. Body: `{"intended_use": "commercial" | "non-commercial", "purpose": "…"}` (`purpose` is optional). It uses the same service and rules as the gallery's request-access endpoint, so a pending or approved request is returned as it is (`created: false`) rather than duplicated, a rejected request can be requested again, and publishers with auto-accept on approve it at once. Response: `{"slug", "request_id", "status", "created", "access_request_url"}`. Errors: `401 authentication_required` (no or bad key), `404 asset_not_found` (unknown slug, or not on the CLI channel), `409 access_not_required` (open asset). `quran-pm request-access` calls it.

### 9.1d. Release notes for an update (`POST /packages/changelog/`)
Returns what an update brings in, for an update pull request to show as Dependabot does. Body: `{"entries": [{"name": "…", "slug": "…", "language": "…", "from_version": "1.0.0", "to_version": "1.2.0"}]}` (at most 200 entries; `name` defaults to the slug, `language` to the source language, and without `from_version` only `to_version` is listed). Each result lists the versions in (`from_version`, `to_version`] that the registry serves (released or withdrawn, per §7), newest first, each with `version`, `summary_en`, `summary_ar` (empty when the publisher wrote none), `created_at` and `withdrawn`; prereleases between the two are left out, as ranges skip them. Results also carry `name`, `slug`, `language`, `asset_name` and `url` (the asset's gallery page). Access is checked as for resolve, before any version is read. Errors: `401 authentication_required` / `403 access_denied` (gated asset), `404 asset_not_found` / `language_not_found`, `400 invalid_version` (a version that isn't SemVer), `400 category_not_installable`. `quran-pm install --changelog-file` calls it once for every entry the install changed.

### 9.2. Evolution of `quran-assets.lock` (Lockfile V2 Path)
In `docs/ASSET_MANIFEST.md` §5, `quran-assets.lock` was defined with `lockfile_version: 1` without checksums because artifact identity was deferred to this specification.

With this specification established, the lockfile format advances to support checksum integrity without breaking backward compatibility:
```yaml
lockfile_version: 2
manifest_schema_version: 1

assets:
  "mushaf-madinah":
    constraint: "~1.2"
    version: "1.2.4"
    integrity: "sha256:a1b2c3d4..."
  "quran-uthmani-hafs":
    constraint: "^2.1.0"
    version: "2.4.1"
    integrity: "sha256:4a355938..."
```

---

## 10. Security and Extraction Invariants

To guarantee safe operation in developer and CI environments, consumers extracting Itqan packages must enforce the following invariants:

1. **Path-Traversal Protection (Anti-TarSlip)**:
   Extractors must validate every member in the `.tar.gz` archive before writing to disk. Any entry with:
   * Absolute paths (e.g. `/etc/passwd`, `C:\Windows\System32`), or
   * Directory traversal segments (e.g. `../../bad.txt`)  
   must immediately abort extraction with a `PathTraversalError`.
2. **Max Decompression Ratio (Anti-ZipBomb)**:
   Extractors must limit maximum uncompressed size (e.g., maximum uncompressed expansion ratio of 100:1 or 250 MB max per package) to mitigate denial-of-service attempts.
3. **No Executable Files**:
   Packages contain data, media, and metadata only. No executable bits or symlinks to system executables are permitted. Any file bearing executable permissions (`+x`) in the tar header is stripped down to `0o644`.
