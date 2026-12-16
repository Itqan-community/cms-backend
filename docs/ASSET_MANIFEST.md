# Itqan Asset Manifest and Version Pinning

**Status**: Proposed V1 — pending maintainer approval on [#416](https://github.com/Itqan-community/cms-backend/issues/416)
**Manifest schema version**: 1 · **Lockfile version**: 1

This document defines how an application declares which Itqan assets it uses and at which
versions, and how those declarations resolve to concrete `AssetVersion` records.

It is a **contract, not an implementation**. Nothing in this document ships code. The
registry API ([#417](https://github.com/Itqan-community/cms-backend/issues/417)), the CLI
installer ([#422](https://github.com/Itqan-community/cms-backend/issues/422), now [quran-pm](https://github.com/Itqan-community/itqan-cli)), artifact
packaging ([#425](https://github.com/Itqan-community/cms-backend/issues/425) / [`PACKAGE_ARTIFACT.md`](./PACKAGE_ARTIFACT.md)) and the
Dependabot-style updater ([#427](https://github.com/Itqan-community/cms-backend/issues/427))
each implement against it.

---

## Table of contents

1. [What this is and why](#1-what-this-is-and-why)
2. [The manifest: `quran-assets.yaml`](#2-the-manifest-quran-assetsyaml)
3. [Version constraints](#3-version-constraints)
4. [How a constraint resolves to a concrete version](#4-how-a-constraint-resolves-to-a-concrete-version)
5. [The lockfile: `quran-assets.lock`](#5-the-lockfile-quran-assetslock)
6. [Worked resolution walkthrough](#6-worked-resolution-walkthrough)
7. [Prereleases and "update available", in plain language](#7-prereleases-and-update-available-in-plain-language)
8. [What this specification does not cover](#8-what-this-specification-does-not-cover)
9. [Future: publisher-chosen package names](#9-future-publisher-chosen-package-names)
10. [Appendix: current backend behavior](#appendix-current-backend-behavior)

---

## 1. What this is and why

Today, an application that uses an Itqan asset bundles it once and never updates it. There is
no record of *which* assets an app depends on or *which* versions it expects, so there is
nothing to check for updates against. Two files fix that.

**`quran-assets.yaml` — the manifest.** Human-authored, committed to your repository root.
It says *what you allow*: a list of assets and, for each, the range of versions acceptable to
you. You edit this file by hand.

**`quran-assets.lock` — the lockfile.** Machine-generated, committed next to the manifest. It
says *what was actually chosen*: the exact version each of those constraints resolved to the
last time resolution ran. You never edit this file by hand; you edit the manifest and
regenerate.

The split is the whole point. The manifest expresses intent that survives new releases
("any 1.2.x is fine"); the lockfile guarantees that your teammate, your CI runner and your
production build all get the *same* bytes you got. Without the lockfile, "any 1.2.x" silently
means something different next week. This is the same manifest/lockfile split you already
know from `pubspec.yaml`/`pubspec.lock` and `package.json`/`package-lock.json`.

Both files live at the **root** of the consuming application's repository. V1 supports
exactly one manifest per repository.

> **Old file names.** The CLI was called itqan-cli (command `itqan`) before it became quran-pm
> (command `quran-pm`, alias `quran`), and its files were `itqan-assets.yaml` and `itqan-assets.lock`. Those names
> are still accepted: the CLI and Fanar Dependabot use `quran-assets.yaml` / `quran-assets.lock`
> when either exists, and otherwise the `itqan-assets.*` pair. A repository keeps the names it
> has: neither tool renames the files or adds the new pair next to the old one. New projects get
> the new names.

---

## 2. The manifest: `quran-assets.yaml`

The `quran-pm` command (also available as the shorter alias `quran`) comes from [quran-pm](https://github.com/Itqan-community/itqan-cli); see its README to install it.
`quran-pm init` creates a starter manifest in the current folder, and `quran-pm browse` lets you search
the catalog and add assets to it. `init` asks the registry's catalog
(`GET /packages/`) for a few installable assets — only open-access ones unless an API key is
given — and writes an entry for each, with a comment listing the asset's available languages
and their latest versions; for an asset with several languages it also writes a second entry
showing how to install another language. `--assets-dir` sets `assets_dir`, and `--force`
overwrites an existing file. If the registry can't be reached, it writes the same file with the
example entries commented out, which installs nothing until they are filled in.

```yaml
schema_version: 1

# Where `quran-pm install` puts downloaded files, relative to this file.
# Optional; defaults to "assets".
assets_dir: "src/assets/quran"

assets:
  quran-uthmani-hafs:
    version: "^2.1.0"

  # A book doesn't really have a "patch" number. Two numbers is fine —
  # `~1.2` is read as `~1.2.0`.
  mushaf-madinah:
    version: "~1.2"

  # Slugs may be Unicode. They are matched exactly, character for character.
  تفسير-الجلالين:
    version: "3.0"

  # `package` is reserved for future publisher-chosen names.
  # It is validated but has no effect in V1. See §9.
  tajweed-rules:
    version: "^0.4.0"
    package: "itqan/tajweed-rules"

  # A second language of an asset already listed above: give the entry its
  # own key and name the asset with `asset`. See "Languages" below.
  mushaf-madinah-en:
    asset: mushaf-madinah
    language: en
    version: "^1.0.0"
```

### Fields

| Field | Type | Required | Meaning |
|---|---|---|---|
| `schema_version` | integer | yes | Must be `1`. Identifies the manifest format. |
| `assets_dir` | string | no | Folder the installer writes into, **relative to the manifest's folder**. Defaults to `assets`. Must not be absolute or climb out of the project with `..`. The CLI's `--assets-dir` flag overrides it for one run. It does not affect resolution or the lockfile. |
| `assets` | mapping | yes | Entry name → entry. May be empty: `assets: {}`, or `assets:` followed only by comments (as a freshly generated file has). |
| `shelves` | list of strings | no | The shelves (`<owner>/<shelf>`) `quran-pm shelf add` subscribed to; see [Shelves](#shelves). It doesn't affect resolution or the lockfile. |

Each entry under `assets`:

| Field | Type | Required | Meaning |
|---|---|---|---|
| `version` | string | **yes** | A version constraint — see §3. |
| `asset` | string | no | The asset's CMS slug. Defaults to the entry's key. Non-empty string if present. |
| `language` | string | no | The language rendition to install, as a language code (`ar`, `en`, `az`, …). Defaults to the asset's **source language**. Non-empty string if present. |
| `format` | string | no | The file format to install, one of the asset's `formats` in the catalog (`csv`, `json`, `sqlite` for translations and tafsirs). Defaults to the file as stored (CSV for translations and tafsirs). Non-empty string if present. See "Formats" below. |
| `shelf` | string | no | `<owner>/<shelf>` of a **community package**. Without it the entry names an official package. See [Shelves](#shelves). |
| `package` | string | no | **Reserved.** Non-empty string if present. Inert in V1. |

No other keys are accepted anywhere in the file.

### Shelves

A shelf is a publisher's own source of packages, like a Homebrew tap or an apt PPA: the
publisher puts its assets on it in the portal and releases them without Itqan review. Its
packages are **community packages**, and every client labels them as unverified.

```yaml
schema_version: 1
shelves:
  - "tafsir-center/tafsirs"
assets:
  tafsir-muyassar:          # official: installed by its bare slug
    version: "^2.0.0"
  tafsir-notes:             # community: from the shelf tafsir-center/tafsirs
    shelf: "tafsir-center/tafsirs"
    version: "^1.0.0"
```

- An entry without `shelf` only ever resolves to an official package, so a community package
  can't pass for an official one; one with `shelf` resolves only to a package on that shelf.
  Naming a package from the wrong place fails with `asset_not_found`, and the message says
  where it lives. A missing shelf fails with `shelf_not_found`, and a shelf Itqan took down
  with `shelf_suspended` (410, with the reason).
- `quran-pm add <owner>/<shelf>/<slug>` writes such an entry and adds the shelf to `shelves`.
  A bare `quran-pm add <slug>` looks for an official package first and only then on the
  manifest's shelves, so official packages win on name clashes.
- Manifests without shelves are unchanged. A manifest or lockfile that uses them needs a
  quran-pm release that knows them; older releases reject the unknown keys.

### Asset identity

The key names the entry. Unless the entry sets `asset`, the key **is** the asset's `slug` as it
exists in the CMS — the common case, and the only one before languages existed. The key is also
the name of the folder the entry installs into (`assets/<key>/`). It must be a **string**. `SlugField`
permits slugs such as `true` or `123`, which as bare YAML keys resolve to a bool or an integer
even under the YAML 1.2 Core Schema. Such slugs must be quoted (`"true"`, `"123"`); a key that
resolves to any non-string type is rejected with a Non-String Asset Key error rather than
stringified. A slug such as `no` must be quoted only for compatibility with YAML 1.1 parsers,
which resolve that spelling as a boolean. The same rule applies to the lockfile's `assets` keys,
which §5 requires to be quoted unconditionally.

It is matched **exactly**:
case-sensitive, character-for-character, with no Unicode normalization, case folding, or
whitespace trimming. Arabic and other non-ASCII slugs work and are compared byte-for-byte.

> **A sharp edge worth knowing.** Because the comparison is byte-for-byte, a slug written in a
> different Unicode normalization form than the CMS stores (NFD rather than NFC, say) will not
> match, even though the two render identically on screen. Copy the slug from the CMS rather
> than retyping it. Deliberately normalizing on either side was rejected: it would make the
> identifier's meaning depend on which normalization library each implementation happened to
> use.

### Languages

Text assets (translations, tafsirs) come in several **language renditions**: the source
language plus any translations. Each rendition has its **own version history** — the Arabic
`1.0` and the Azerbaijani `1.0` of one tafsir are different versions with different content. So
an entry always resolves within exactly one rendition:

- `language` omitted — the asset's source language;
- `language: az` — the Azerbaijani rendition.

A rendition the publisher has not made available to consumers (a translation still in
progress, or one the publisher hid) cannot be installed: resolving it fails with Language Not
Found, exactly as if it did not exist.

To use **several languages of the same asset**, list one entry per language. The keys must
differ, so every entry after the first names its asset with `asset`:

```yaml
assets:
  tafsir-jalalayn:            # source language (Arabic)
    version: "^2.0.0"
  tafsir-jalalayn-en:         # English rendition of the same asset
    asset: tafsir-jalalayn
    language: en
    version: "^1.3.0"
  tafsir-jalalayn-az:         # Azerbaijani rendition
    asset: tafsir-jalalayn
    language: az
    version: "~1.0"
```

Each entry has its own constraint, because each language moves on its own timeline; each is
locked separately (§5) and installed into its own folder (`assets/tafsir-jalalayn-en/`, …).
Two entries naming the same asset **and** language are rejected with a Duplicate Asset Entry
error — they would always resolve to the same thing. (An entry without `language` and one with
the source language's code spelled out are not detected as duplicates by the manifest parser;
they are harmless, just redundant.)

### Formats

Translations and tafsirs are stored as CSV, and can also be installed as **JSON** or
**SQLite** with `format`. Every format holds the same rows and columns as the CSV — one row per
unit (ayah, word, …), the unit columns first, then one per text column — so switching format
never changes the content:

- `csv` — the stored file, and the default;
- `json` — an array with one object per row, keyed by the CSV header, unit columns as numbers:
  `[{"surah": 1, "ayah": 1, "text": "…"}, …]`;
- `sqlite` — a SQLite database with one `entries` table: the CSV's columns, unit columns as
  `INTEGER` (and indexed), text columns as `TEXT`.

```yaml
assets:
  tafsir-jalalayn:
    version: "^2.0.0"
    format: json
```

The registry converts a version the first time someone asks for it in a format and keeps the
result, so every later download of that version in that format is the same stored file. Other
categories (mushafs, fonts, …) are served only as uploaded: their catalog `formats` is empty,
and an entry that sets `format` for one fails with Format Not Available, as does a format the
asset doesn't list. `format` is matched case-insensitively.

### An entry must be a mapping

```yaml
# Correct
quran-uthmani-hafs:
  version: "^2.1.0"

# Rejected — scalar shorthand is not supported
quran-uthmani-hafs: "^2.1.0"
```

There is one shape for an entry, so there is one thing to validate and one thing to extend
later.

### Column comment block

A translation or tafsir can have several text columns (say `question` and `answer`), and
its CSV has one header per column. When an entry installs such an asset, `quran-pm add` (and
`quran-pm browse`) writes a comment block directly above the entry describing the file, and
`quran-pm install` and Fanar Dependabot keep it current when the resolved version's columns change
(`quran-pm init`'s commented-out examples get none; the first install adds it):

```yaml
assets:
  # quran-pm:columns CSV, one row per ayah: surah, ayah, question, answer
  # quran-pm:columns   question: Question / السؤال
  # quran-pm:columns   answer: Answer / الجواب
  ayah-qa:
    version: "^1.2.0"
```

The format is exact — the CLI and the backend must render it byte for byte the same:

- **Marker.** `# quran-pm:columns`, except in a manifest named `itqan-assets.yaml`, which gets the
  older `# itqan:columns` (teammates may still use itqan-cli, which only knows that one). Readers
  recognise both markers. The examples below use the new marker.

- Every line starts with the entry key's indentation, then `# quran-pm:columns`.
- Line 1: `# quran-pm:columns CSV, one row per <template>: <header>` — `<template>` is `surah`,
  `ayah`, `word` or `page`; `<header>` is the CSV header joined by `", "`.
- Then one line per column that has a label: `# quran-pm:columns   <key>: <label_en> / <label_ar>`
  (three spaces after the marker; only the labels that exist, joined by `" / "`).
- Every value (template, header names, keys, labels) is written on one line: each run of
  whitespace, newlines included, becomes a single space.
- The block's lines end like the manifest's other lines (CRLF or LF).
- The block is written only for assets with more than one column; a single-column asset gets
  none (and loses an existing one).
- Replacing it removes exactly the consecutive marker lines directly above the entry key,
  with either marker (`# quran-pm:columns` or the older `# itqan:columns`), so a rewrite never
  leaves both. Other comments, including ones right above the block, are never touched.
  Flow-style entries (`name: {version: ...}`) get no block.

The comment is informational: the parser ignores it like any other comment. The catalog
(`GET /packages/`) and resolve responses carry the same information as `structure`
(`template`, `header`, `columns` with `key`, `label_en`, `label_ar`).

### Strict parsing

The manifest and lockfile are both parsed under a strict YAML profile. These are **rejected**,
never coerced or silently accepted:

- UTF-8 with a byte-order mark, or any non-UTF-8 encoding
- more than one YAML document in the file (`---` separators)
- an empty or whitespace-only file
- duplicate mapping keys at any level
- YAML anchors (`&`), aliases (`*`) and merge keys (`<<`)
- custom or language-specific tags (`!custom`, `!!python/object`)
- wrong scalar types — a bool, float or list where an integer or string is required
- scalars resolved under any rules other than the **YAML 1.2 Core Schema**
- unknown fields, at the top level or inside an entry
- a sequence where a mapping or scalar is required
- any silent coercion, trimming, stringification, or normalization of a malformed value

The **single** permitted normalization anywhere in the format is two-component version
canonicalization (expanding `X.Y` to `X.Y.0` as defined in §3); no other trimming, case
folding, or coercion is allowed.

The YAML 1.2 requirement is not pedantry. Under YAML **1.1** — still the default in several
widely used parsers, including PyYAML — the unquoted scalars `on`, `no`, `y` and `off` resolve
to booleans, so an asset whose slug is `on` would be read as a mapping key of type bool by one
implementation and as the string `"on"` by another. Pinning 1.2 Core Schema means every
implementation agrees on what the file says before anyone argues about what it means.

Strictness here is deliberate. A manifest that "mostly parses" produces a build that mostly
works, and the failure shows up somewhere else entirely.

---

## 3. Version constraints

Versions follow [Semantic Versioning 2.0.0](https://semver.org/), with **one** adaptation for
text assets.

### Two numbers is enough

A book, a mushaf or a tafsir does not have "major, minor and patch" in the way software does.
So a version may be written with **two** components, and it is expanded to three by appending
a zero:

```
1.2   →  1.2.0          ^1.2  →  ^1.2.0          ~1.2  →  ~1.2.0
```

This expansion — call it *canonicalization* — happens once, when the string is read, before
any other rule applies. It applies to **both** sides: constraints you write in the manifest,
and version names published in the catalog. A version published as `1.2` **is** the version
`1.2.0`; they are not two different things.

Everything after that point is ordinary SemVer 2.0.0. Publishers who think in two numbers
simply never touch the third.

> **One consequence worth knowing.** Because `1.2` and `1.2.0` are the same version, an asset
> that somehow has two versions named `1.2` and `1.2.0` is ambiguous, and resolution fails
> with a duplicate-version error rather than guessing. See §4.

One-component versions (`2`, `^2`) are **not** accepted — two numbers is the floor as well as
the ceiling.

### Accepted forms

| You write | Read as | Matches |
|---|---|---|
| `1.2.3` | `1.2.3` | exactly `1.2.3` |
| `2.0` | `2.0.0` | exactly `2.0.0` |
| `1.2.3-beta.1` | `1.2.3-beta.1` | exactly `1.2.3-beta.1` (see §7) |
| `^1.2.3` | `^1.2.3` | `>=1.2.3 <2.0.0` |
| `^1.2` | `^1.2.0` | `>=1.2.0 <2.0.0` |
| `^0.2.3` | `^0.2.3` | `>=0.2.3 <0.3.0` |
| `^0.2` | `^0.2.0` | `>=0.2.0 <0.3.0` |
| `^0.0.1` | `^0.0.1` | `>=0.0.1 <0.0.2` |
| `^0.0.0` | `^0.0.0` | `>=0.0.0 <0.0.1` |
| `~1.2.3` | `~1.2.3` | `>=1.2.3 <1.3.0` |
| `~1.2` | `~1.2.0` | `>=1.2.0 <1.3.0` |
| `~0.2.3` | `~0.2.3` | `>=0.2.3 <0.3.0` |
| `~0.0.1` | `~0.0.1` | `>=0.0.1 <0.1.0` |

In short:

- **Exact pin** — one specific version, nothing else.
- **Caret `^`** — "anything that doesn't break me". It holds the leftmost non-zero component
  fixed, which is why `^0.2.3` stops at `0.3.0`: below `1.0.0`, the minor number is where
  breaking changes live.
- **Tilde `~`** — "corrections only". Major and minor stay fixed; only the last number moves.

### Rejected forms

| Rejected | Why |
|---|---|
| `2`, `^2`, `~2` | One component. Write `2.0` or `2.0.0`. |
| `1.2-beta.1` | A prerelease needs all three numbers: `1.2.0-beta.1`. |
| `>=1.0.0`, `<2.0.0` | Comparators are not in the V1 grammar. |
| `*`, `1.2.*` | Wildcards are not in the V1 grammar. |
| `>=1.0.0 <2.0.0` | Compound ranges. |
| `1.2.0 \|\| 1.3.0` | Alternatives. |
| `v1.2.3` | No `v` prefix. |
| `1.2.3+build1` | Build metadata is not allowed in a constraint. |
| `01.2.0` | No leading zeros. |
| `^1.2.3-beta.1`, `~1.2.3-beta.1` | Ranged prerelease constraints. `^` and `~` never select a prerelease (§7), so a prerelease lower bound would name a version its own range excludes. Pin the prerelease exactly, or widen to a stable range. |

The grammar is small on purpose. Every form listed above has to mean *exactly* the same thing
to the registry, the CLI and the updater; a form we can add later costs nothing, while a form
we accepted and got wrong is permanent. Assets do not depend on other assets, so there is no
constraint intersection to express and nothing that compound ranges would buy.

Anything rejected produces an error naming the asset and the offending constraint. There is
no "best effort" fallback.

---

## 4. How a constraint resolves to a concrete version

### Which versions are eligible

A version of an asset can be selected **only if all five** hold:

1. it belongs to the requested slug — an asset in `ready` status — **and the requested language rendition** (§2, Languages);
2. it is **published** — a `draft` version is never selected;
3. it has **content to serve**: an uploaded file, or entries or stored changes the file can be
   built from. A version with none of these is skipped;
4. its name, after canonicalization, is a valid SemVer 2.0.0 version **carrying no build
   metadata** — a version named `draft-2`, `v1.0` or `1.2.3+build1` is skipped, not repaired;
5. for a translation, tafsir, mushaf or font, the publisher has released it: it is the
   language's published version (`AssetLanguage.published_version`), or an older committed
   version (for translations and tafsirs, one whose changes are all approved). A commit newer than the published version is never
   selected, so a rollback (publishing an older version) reaches the registry too, and a
   language with no published version has no eligible versions. The catalog leaves out an
   asset with no such language, as the gallery does.

Other categories have no separate opt-in: every published version with content and a valid
name is installable. A superseded version whose stored file was pruned still qualifies — its file is
rebuilt from the stored changes the first time it is downloaded.

### Withdrawn and removed versions

On top of the conditions above, each eligible version has a package status
(`PackageRegistryService.version_statuses`):

| Status | Ranges (`^`, `~`) and the catalog's `latest_version` | Exact pin (a `FRESH` lockfile) |
|---|---|---|
| `released` | selectable | installs |
| `withdrawn` | skipped | installs, with `withdrawn: true` and the publisher's rollback `withdrawal_reason` in the resolve response; clients warn |
| `removed` | skipped | fails with `410 version_removed`; download returns 404 |
| `not_released` | skipped | fails with `404 version_not_found` (a translation, tafsir, mushaf or font version never published) |

- **Withdrawn** — the publisher rolled back past it: it was published once
  (`AssetVersion.first_published_at`) but an earlier version is published now, so it no longer satisfies
  condition 5. There is no separate withdraw action: publishing an earlier version requires a reason,
  stored on each version rolled back past as its `withdrawal_reason`; publishing that version again
  clears it. A rollback never breaks a lockfile.
- **Removed** — an Itqan admin (`PORTAL_REMOVE_PACKAGE_VERSION`) removed it
  (`POST /portal/packages/versions/{id}/remove/`, reason required) for cases such as a revoked licence or
  wrong content. It is never installed or served again: `Asset.get_published_version()` skips it, it
  can't be published, and the version consumers are currently served can't be removed. The admin can
  undo it (`POST /portal/packages/versions/{id}/reinstate/`, reason required, up to 100 characters, kept
  as the audit record's change reason): the version returns to released, withdrawn or not released by
  the rules above, so lockfiles pinned to it install again.

The portal version lists (translations, tafsirs, mushafs, fonts) return each version's
`package_status`, `withdrawal_reason` and `removal_reason`.

Two details about condition 4, since `AssetVersion.name` is a free-text field and anything can
end up in it:

- **Build metadata excludes a version entirely.** SemVer 2.0.0 permits `1.2.3+build1`, but
  ignores everything after the `+` when comparing precedence — so `1.2.3` and `1.2.3+build1`
  would be two selectable versions that are neither equal nor ordered relative to each other.
  Rather than invent a tie-breaker or a matching rule for it, V1 treats a `+` in a published
  version name the same way it treats `draft-2`: the version is not eligible. This mirrors §3,
  which rejects build metadata in constraints.
- **Two-component prereleases are skipped, not expanded.** Canonicalization adds a missing
  third component to plain versions only. A version published as `1.2-beta.1` is *not* read as
  `1.2.0-beta.1`; it is not a valid version name and is skipped. Prereleases need all three
  numbers on both sides — the same rule §3 applies to constraints.

Eligibility is a **necessary** condition, not a promise: it does not mean the archive is
built, cached, authorized for you, or downloadable. Those checks belong to the registry (#417)
and artifact packaging (#425).

### Picking a winner

1. Parse and validate the manifest. Any error stops everything.
2. Build the eligible pool for the slug.
3. If multiple eligible `AssetVersion` records **of the same language rendition** canonicalize
   to the same version
   (e.g., records named `1.2` and `1.2.0`), **fail** with a named Canonical Version Collision
   error identifying the asset and requested version. This is reachable because
   `AssetVersion.name` in the backend is an unvalidated `CharField` (see Appendix). There is
   deliberately no tie-breaker — not creation time, not database id, not row order, not
   response order, and not lexicographical sorting. Any of those would make your build depend
   on arbitrary storage or network ordering.

   This check covers the **whole eligible pool**, before the constraint narrows it. So two
   colliding records on `1.2` and `1.2.0` fail a build pinned to `~4.5.0`, which never comes
   near them. That is deliberate: a collision means the catalog contains an asset whose
   versions do not have unique identities, and resolving *around* it would mean handing out a
   lockfile whose reproducibility depends on the collision staying out of range. The fix is to
   repair the data once, not to route past it on every build.
4. Keep only versions matching the canonicalized constraint, applying the prerelease rule
   (§7).
5. If nothing is left, **fail** with an unsatisfiable-constraint error naming the asset slug,
   the requested constraint, and the available candidate versions.
6. Otherwise select the **single highest** version by SemVer 2.0.0 precedence. Build metadata
   is ignored in precedence comparisons per SemVer 2.0.0 §10. Never select by string or
   lexicographical comparison — `1.10.0` is newer than `1.9.0`, though it sorts earlier as text.

### All or nothing

Resolution is **atomic**. Either every declared asset resolves and a lockfile is written, or
one fails and **no lockfile is produced at all**. A partial lockfile is worse than none: it
looks valid, installs a subset, and the real failure surfaces later and somewhere else.

A failed resolution must neither create nor replace the lockfile: any existing
`quran-assets.lock` is left byte-for-byte untouched, so the repository keeps whatever
reproducible state it already had.

### Failure modes

| Error | When |
|---|---|
| Unsupported Schema Version | `schema_version` missing or not `1` |
| YAML Profile Violation | any strict-parsing rule in §2 |
| Scalar Shorthand Entry | an entry is a scalar instead of a mapping |
| Non-String Asset Key | an `assets` key resolves to a bool, integer, float or any non-string type |
| Unknown Field | any key outside the tables in §2 |
| Missing Required Field | an entry has no `version` |
| Invalid Constraint Syntax | `version` is not in the §3 grammar |
| Invalid Reserved Field | `package` present but not a non-empty string |
| Duplicate Asset Entry | two entries name the same asset and language |
| Unknown Asset | the slug matches no asset available to consumers — an asset the publisher keeps in `draft` status is reported exactly like a missing one |
| Category Not Installable | the asset belongs to a category the package manager does not serve (recitations) |
| Format Not Available | `format` names a format the asset isn't served in (not in its catalog `formats`) |
| Language Not Found | the asset has no consumer-available rendition in the requested language (or, with `language` omitted, no available source rendition) |
| No Eligible Package Versions | the rendition exists but has no eligible version (§4): none published, SemVer-valid and with content — or, for a translation or tafsir, none released by the publisher |
| Unsatisfiable Version Constraint | eligible versions exist, none match |
| Canonical Version Collision | multiple eligible `AssetVersion` records of one language rendition canonicalize to the same version; identifies the asset and requested version. The same version name in **different** languages is normal and never collides. |

Each is a distinct, named error. An error includes the asset slug, requested constraint, and
observed candidate versions **only when that context is applicable and available**; root-level
errors such as Unsupported Schema Version and top-level Unknown Field do not need to provide
asset-specific context that does not exist. Where two rows could describe the same input, the
**more specific** one wins: a non-string `assets` key is a Non-String Asset Key error, not the
general YAML Profile Violation for wrong scalar types.

---

## 5. The lockfile: `quran-assets.lock`

```yaml
lockfile_version: 1
manifest_schema_version: 1

assets:
  "mushaf-madinah":
    constraint: "~1.2"
    version: "1.2.4"
  "quran-uthmani-hafs":
    constraint: "^2.1.0"
    version: "2.4.1"
  "tajweed-rules":
    constraint: "^0.4.0"
    version: "0.4.7"
  "mushaf-madinah-en":
    asset: "mushaf-madinah"
    language: "en"
    constraint: "^1.0.0"
    version: "1.0.2"
  "تفسير-الجلالين":
    constraint: "3.0"
    version: "3.0.0"
```

The entries are sorted, and not in the manifest's order — see [the bytes are
specified](#the-bytes-are-specified-not-just-the-fields) below. The Arabic slug sorts last
because its UTF-8 bytes are all above the ASCII range.

| Field | Type | Meaning |
|---|---|---|
| `lockfile_version` | integer | Format version of the lockfile itself. Must be `1`. |
| `manifest_schema_version` | integer | The manifest schema this lockfile was generated against. Must be `1`. |
| `assets` | mapping | Entry name → entry, keyed exactly like the manifest. May be empty (`assets: {}`). |

Each entry has two required fields and four optional ones:

| Field | Type | Meaning |
|---|---|---|
| `asset` | string | Present only when the manifest entry sets `asset` to something other than its key; copied verbatim. |
| `language` | string | Present only when the manifest entry sets `language`; copied verbatim. An entry that follows the source language records no `language`. |
| `shelf` | string | Present only when the manifest entry sets `shelf`; copied verbatim. Written after `language`, before `format`. A different `shelf` than the manifest's makes the lockfile `STALE`. |
| `format` | string | Present only when the manifest entry sets `format`; copied verbatim. An entry that installs the stored file records no `format`, so lockfiles written before formats existed stay valid and `FRESH`. |
| `constraint` | string | The manifest's `version` value copied **verbatim** — `~1.2` stays `~1.2`. |
| `version` | string | The resolved version, recorded in **canonical three-component** form and **never carrying build metadata** — a version published as `3.0` is recorded as `3.0.0`. Two-component values and any `+build` suffix make the lockfile `INVALID`, mirroring the eligibility rule in §4. |

No other keys are accepted anywhere in the lockfile (the schema is closed).

When the registry and installer resolve this field, they canonicalize the requested version and
compare it with the canonical form of eligible versions. Equivalent forms such as
`1.2` and `1.2.0` therefore match. Resolution must return the unique matching `AssetVersion`
record; if no canonical-equivalent record exists, it fails with a named No Canonical
Version Match error identifying the asset and requested version rather than fabricating or
selecting a different record.

Two things are deliberately absent. `package` never reaches the lockfile. And there is no
`checksum` or `integrity` field in V1 — artifact identity and checksums are specified in
[`PACKAGE_ARTIFACT.md`](./PACKAGE_ARTIFACT.md) ([#425](https://github.com/Itqan-community/cms-backend/issues/425)); incorporating them into the lockfile requires a `lockfile_version: 2` bump.

The two version numbers are **decoupled** on purpose: the lockfile format can gain a field
without disturbing the manifest schema, and vice versa.

### The bytes are specified, not just the fields

The lockfile is generated by more than one program — the registry (#417) and the CLI (#422)
both write it, and the updater (#427) puts the result in a pull request for a human to read.
If those programs agree on the resolution but disagree on how to spell it, every PR carries
reformatting noise and the diff stops being reviewable, which is most of what the lockfile is
for. So the serialization is fixed:

| | |
|---|---|
| Encoding | UTF-8, no BOM |
| Line endings | `LF`, with exactly one newline at end of file |
| Indentation | 2 spaces, never tabs |
| Trailing whitespace | none |
| Top-level key order | `lockfile_version`, `manifest_schema_version`, `assets` |
| Asset order | ascending by the entry name's UTF-8 **byte** sequence |
| Entry field order | `asset`, `language`, `shelf`, `format` (each only when present), `constraint`, `version` |
| Collection style | block mappings; `{}` only for an empty `assets` |
| Blank lines | exactly one after `manifest_schema_version`; none between asset entries |
| Quoting | asset keys and all string values use the canonical double-quoted escaping policy below; the four fixed schema keys plain |
| Comments | never emitted |

Two of those rows are load-bearing beyond tidiness. Asset ordering is by byte sequence, not by
any locale's collation — a locale-aware sort would order `تفسير-الجلالين` differently on
different machines. Asset keys and string values are **always** double-quoted and use one
canonical escaping policy: emit every non-ASCII Unicode scalar literally as UTF-8; escape `"` as
`\"` and `\` as `\\`; escape U+0008, U+0009, U+000A, U+000C and U+000D as `\b`, `\t`, `\n`,
`\f` and `\r`, respectively; and escape every other control character in U+0000–U+001F or
U+007F–U+009F as lowercase `\u` followed by four lowercase hexadecimal digits. No other
characters are escaped. The four fixed schema keys remain plain. This policy makes independent
writers produce byte-identical YAML rather than relying on a "when necessary" judgement call.

Nothing that varies between runs, machines or users belongs in the file: no `generated_at`, no
tool version, no hostname, no absolute paths. A timestamp alone would mean every `install`
produces a diff even when no dependency moved, which is precisely the noise this section
exists to prevent.

The practical test: resolving the same manifest against the same catalog twice, with two
different implementations, must produce byte-identical files.

### Lockfile states

Any tool inspecting the pair reports exactly one of six states. It evaluates them in this order:

| Order | State | Meaning |
|---|---|---|
| 1 | `ABSENT` | Neither file present — the repository declares no Itqan assets. Not an error. |
| 2 | `INVALID` | The manifest is present but fails §2/§3 validation; **or** the lockfile is present but malformed YAML, violates the strict profile, carries an unsupported `lockfile_version` or `manifest_schema_version`, has a missing/extra/wrong-typed field, or records a `version` that is not a canonical three-component SemVer version without build metadata. Lockfile validation occurs before assigning `ORPHAN`. |
| 3 | `ORPHAN` | Lockfile is valid and present, manifest absent. |
| 4 | `MISSING` | Manifest present **and valid**, lockfile absent — resolution has never run. |
| 5 | `STALE` | Structurally fine, but no longer matches the manifest. |
| 6 | `FRESH` | Structurally fine and fully matching. |

The order matters three times. **An unsupported version is `INVALID`, never `STALE`** — a
lockfile written by a newer version of the tooling is not "out of date", it is unreadable, and
guessing at it is worse than refusing it. **Lockfile validation precedes `ORPHAN`**, so a
malformed lockfile with no manifest is `INVALID`, not `ORPHAN`. Finally, **`INVALID` precedes
`MISSING`**: a manifest that does not parse or validate is reported as a manifest problem, not
as "resolution has never run", which would send the user off to run a resolution that cannot
succeed.

A lockfile becomes `STALE` when:

| Sub-state | Condition |
|---|---|
| Schema Version Mismatch | `manifest_schema_version` ≠ the manifest's `schema_version` |
| Asset Key-Set Mismatch | an entry was added to or removed from the manifest |
| Constraint Mismatch | some `constraint` no longer matches the manifest's `version` **text** |
| Target Mismatch | some entry's `asset`, `language`, `shelf` or `format` no longer matches the manifest's |
| Constraint Not Satisfied | a locked `version` no longer satisfies its recorded constraint, or violates prerelease isolation |

### What does and does not make a lockfile stale

Freshness **ignores**: comments, whitespace and indentation, quote style, key ordering, and
the presence, absence, or value of the reserved `package` field. Reformatting your manifest or
adding/removing `package` does not invalidate your lockfile.

Freshness **does** compare each `version` constraint as literal text. This is the only string
compared literally, and it has one visible consequence:

> Rewriting `version: "~1.2"` as the equivalent `version: "~1.2.0"` makes the lockfile
> `STALE`, even though the two mean exactly the same range.

That is an accepted trade. Comparing decoded ranges instead would require specifying a
canonical form for ranges and proving that every implementation decodes identically — a lot
of specification to make a cosmetic edit non-staling. And being `STALE` is cheap: it triggers
a re-resolve that produces the identical `version`. Nothing breaks; the file is rewritten.

(Hashing the whole manifest was rejected for the opposite reason: a new comment would stale
the lockfile and generate noisy update PRs.)

### What `FRESH` authorizes

A `FRESH` lockfile means installation tooling **must skip** version resolution entirely and
use the exact locked versions.

It does **not** mean the artifacts exist, are built, are authorized for you, or can be
downloaded. `FRESH` is a statement about your *dependency declaration*, not about the
*artifacts*. Availability, authorization and integrity stay with #417, #422 and #425.

### When a locked version is no longer there

A `FRESH` lockfile names an exact version. If that version was **withdrawn** (see §4), it still
installs and the client warns, so a publisher's rollback never breaks a build. If it
has stopped being eligible — the record was deleted, the name was edited into something that is no
longer valid SemVer, or an Itqan admin **removed** it (`410 version_removed`) — installation
**fails, naming the asset and the missing version**.

It does not quietly install the next patch, the previous patch, or the highest version still
matching the constraint. Any of those would mean the lockfile silently stopped describing what
you get, which makes it worse than not having one: a lockfile that lies is discovered in
production, and one that fails is discovered in CI. Recovering is a deliberate act — broaden or
change the constraint in the manifest and re-resolve.

### Newer versions of locked assets

A `FRESH` install keeps the locked versions even when newer ones exist. To let the client say so,
it sends each entry's manifest range as `constraint` next to the locked `version`, and the resolve
response reports `latest_in_range` and `latest_version` (see PACKAGE_ARTIFACT.md §9.1). The client
only reports them; it never installs them without a re-resolve (`quran-pm install --force`, or a
manifest change).

### Published versions do not change underneath you

Everything above rests on one assumption, so it is stated as a rule: once a version of an asset
is published, the pair `(slug, version)` is **immutable** — it keeps
identifying the same content forever.

A correction to a published version ships as a **new** version. Replacing the content behind
`2.4.1` would mean two developers, both holding a `FRESH` lockfile pinning `2.4.1`, end up with
different bytes — and neither has any way to notice. Version numbers are how the lockfile
identifies content; if they are reused, it identifies nothing.

This is a publishing-workflow rule rather than something the resolver can check, and nothing in
the backend enforces it today. Enforcing it belongs with artifact identity in #425.

---

## 6. Worked resolution walkthrough

### The catalog

Versions available in the CMS for four assets, with each version's state:

| Asset slug | Version name | State |
|---|---|---|
| `quran-uthmani-hafs` | `2.0.0` | published |
| `quran-uthmani-hafs` | `2.1.0` | published |
| `quran-uthmani-hafs` | `2.4.1` | published |
| `quran-uthmani-hafs` | `2.5.0-rc.1` | published |
| `quran-uthmani-hafs` | `3.0.0` | **draft** |
| `mushaf-madinah` | `1.1.0` | published |
| `mushaf-madinah` | `1.2.0` | published |
| `mushaf-madinah` | `1.2.4` | published |
| `mushaf-madinah` | `1.3.0` | published |
| `تفسير-الجلالين` | `2.9` | published |
| `تفسير-الجلالين` | `3.0` | published |
| `tajweed-rules` | `0.4.0` | published |
| `tajweed-rules` | `0.4.7` | published |
| `tajweed-rules` | `0.5.0` | published |
| `tajweed-rules` | `draft-2` | published |

### The manifest

The example from §2.

### Entry 1 — `quran-uthmani-hafs: "^2.1.0"`

Constraint is already three-component: `^2.1.0` → `>=2.1.0 <3.0.0`.

| Candidate | Verdict |
|---|---|
| `2.0.0` | eligible, but below `2.1.0` |
| `2.1.0` | **matches** |
| `2.4.1` | **matches** |
| `2.5.0-rc.1` | eligible, in range numerically, but excluded — a stable range never selects a prerelease (§7) |
| `3.0.0` | **not eligible**: still a draft. (Even if it were published, `<3.0.0` excludes it.) |

Matching: `2.1.0`, `2.4.1`. Highest precedence → **`2.4.1`**.

### Entry 2 — `mushaf-madinah: "~1.2"`

Canonicalize: `~1.2` → `~1.2.0` → `>=1.2.0 <1.3.0`.

| Candidate | Verdict |
|---|---|
| `1.1.0` | below range |
| `1.2.0` | **matches** |
| `1.2.4` | **matches** |
| `1.3.0` | at the upper bound, excluded — tilde holds the minor fixed |

Highest matching → **`1.2.4`**.

Note `1.3.0` exists and is newer. That is not an error; it is an *out-of-range update*, and
§7 explains what happens next.

### Entry 3 — `تفسير-الجلالين: "3.0"`

Both sides canonicalize. The constraint `3.0` → `3.0.0`, an exact pin. The published version
name `3.0` → `3.0.0` as well.

| Candidate | Canonical | Verdict |
|---|---|---|
| `2.9` | `2.9.0` | not the pinned version |
| `3.0` | `3.0.0` | **matches the pin exactly** |

Selected → **`3.0.0`**. The Unicode slug matched exactly, with no normalization.

The lockfile records `constraint: "3.0"` (what was written) and `version: "3.0.0"` (canonical).

### Entry 4 — `tajweed-rules: "^0.4.0"`

`^0.4.0` → `>=0.4.0 <0.5.0`. Zero-major caret holds the *minor* fixed, because below `1.0.0`
that is where breaking changes live.

| Candidate | Verdict |
|---|---|
| `draft-2` | **not eligible**: not a valid version name, skipped |
| `0.4.0` | **matches** |
| `0.4.7` | **matches** |
| `0.5.0` | excluded — `^0.4.0` stops at `0.5.0` |

Highest matching → **`0.4.7`**.

The entry also carries `package: "itqan/tajweed-rules"`. It was validated as a non-empty
string and then ignored: it did not affect eligibility, selection, or the lockfile.

### Result

All four resolved, so the lockfile in §5 is written. Had any one failed, none of it would
have been.

### The failure case

Add a fifth entry to the same manifest:

```yaml
  hadith-core:
    version: "^3.0.0"
```

with only `2.5.0` published:

```
error: unsatisfiable version constraint
  asset:      hadith-core
  constraint: ^3.0.0  (>=3.0.0 <4.0.0)
  available:  2.5.0
  no eligible PACKAGE version satisfies this constraint
```

The other four assets resolved perfectly — and it does not matter. **No lockfile is written,
and any existing lockfile is left untouched.** Fix the constraint, or publish the version, and
re-run.

---

## 7. Prereleases and "update available", in plain language

### What a prerelease is

Sometimes a version is published before it is really finished — a draft for review, a beta for
early testers. SemVer 2.0.0 marks these with an alphanumeric suffix separated by a hyphen:

```
1.0.0-alpha < 1.0.0-alpha.1 < 1.0.0-beta < 1.0.0-rc.1 < 1.0.0
```

Everything with a hyphen has lower precedence than the plain release version without a suffix.
Prereleases are "on the way to" the stable release without being it.

### Why ranges never pick one up

If you write `^2.0.0`, you are saying "any 2.x is fine". You mean any *finished* 2.x. You did
not ask to be handed a draft that happens to be numerically in range.

So the rule is: **`^` and `~` never select a prerelease version, ever.** Neither does an exact
stable pin — `2.0.0` matches `2.0.0` and not `2.0.0-beta.1`. There is no flag to turn this on.

If you genuinely want a draft, you name it exactly with a three-component core:

```yaml
app-theme:
  version: "2.0.0-beta.1"    # this exact draft, nothing else
```

If your publishers never publish drafts, this rule simply never comes up. It costs nothing,
and it prevents a draft reaching production on the day someone does publish one.

### What "update available" means

You have two pieces of information: the constraint you *declared* in `quran-assets.yaml`, and
the version you currently have *locked* in `quran-assets.lock`. When new versions appear in
the catalog, automated tooling (such as `quran-pm outdated` or the updater in #427) classifies
the state into one of three discrete categories:

1. **Up to date**: No visible candidate version has higher SemVer precedence than the
   currently locked version.
2. **In-Range Update**: The **highest visible candidate** has higher SemVer precedence than the
   currently locked version and **satisfies** the existing manifest constraint. This can be
   applied automatically by regenerating `quran-assets.lock` alone, leaving `quran-assets.yaml`
   untouched.
3. **Out-of-Range Update**: The **highest visible candidate** has higher SemVer precedence than
   the currently locked version but **does not satisfy** the existing manifest constraint.
   Applying this update requires a human decision to edit `quran-assets.yaml` and broaden or
   bump the constraint.

If higher candidates exist in both categories, the highest visible candidate determines the
single result: its constraint membership selects In-Range Update or Out-of-Range Update. The
highest in-range candidate is not reported separately, and the tool never reports both update
categories.

### Which versions are even visible to an update check

"Candidate version" above means a version that is eligible per §4 **and** visible under the
prerelease rule, which mirrors resolution:

- **A stable declaration** — an exact stable pin, `^`, or `~` — never sees prereleases. A
  project on `^1.0.0` is not told about `1.5.0-alpha.1`, ever.
- **An exact prerelease pin** sees prereleases sharing its own `X.Y.Z` release core, and all
  stable versions.

So a project pinned to `1.3.0-beta.1` is shown `1.3.0-beta.2` and `1.3.0-rc.1` (its own draft
series progressing), `1.3.0` (the release it is waiting for), and `1.4.0` — but **not**
`2.0.0-alpha.1`. Asking for one specific draft is not a standing subscription to every future
draft series; opting into the beta of the release you are tracking says nothing about wanting
alphas of the next major. Suggesting a jump across prerelease series is a policy #427 may
choose to add on top of this; it is not something V1 does by default.

Note that every update to an exact pin — prerelease or stable — is out-of-range by
construction, since an exact pin matches exactly one version. Visibility decides what gets
*reported*, not what gets applied automatically.

### The update baseline has to be trustworthy

Both classifications compare against "the currently locked version", which presumes there is
one. **Update classification requires a `FRESH` lockfile, and a `FRESH` lockfile must first be
checked against the current catalog of eligible versions.** The locked version must still be eligible for
that asset. If it is unavailable, update checking fails with a named Locked Version Unavailable
error that identifies the asset and locked version; it must not be reported as Up to date,
In-Range Update, or Out-of-Range Update. In the other five states there is no authoritative
answer to "what am I on right now":

| State | Why there is no baseline |
|---|---|
| `ABSENT` | There are no dependency files at all; there is nothing to check. |
| `MISSING` | Resolution has never run; nothing is locked. |
| `STALE` | The locked versions answer a question the manifest no longer asks. |
| `INVALID` | The manifest or the lockfile fails validation, so neither the declaration nor the baseline can be trusted. |
| `ORPHAN` | There is no manifest, so there is no declared intent to compare against. |

Reporting an update from a `STALE` lockfile means computing a diff against a version the
project may already have moved off. What tooling should *do* about a repository in one of these
states — skip it, open a PR that regenerates the lockfile, or report a configuration problem —
is #427's call. What it must not do is treat a non-`FRESH` lockfile as the current state.

### Access does not change the answer

Whether a caller is entitled to a given asset is enforced by the registry (#417) and is
deliberately **not** part of version selection. If resolution selects `2.4.1` and the caller has
no access to it, the request fails; the registry does not filter out the versions you cannot
reach and hand back the highest one you can.

Otherwise the same manifest would resolve differently for different people, and a lockfile
would record which developer's credentials happened to generate it. Access controls what you
may fetch, never which version the constraint means.

### Worked update examples

| Case | Declared manifest `version` | Locked `version` | New catalog version | Classification & Action |
|---|---|---|---|---|
| **Caret in-range** | `^1.2.0` (`>=1.2.0 <2.0.0`) | `1.2.3` | `1.3.0` | **In-Range Update to `1.3.0`**<br>Regenerate `quran-assets.lock` only; `quran-assets.yaml` is untouched. |
| **Tilde out-of-range** | `~1.2.0` (`>=1.2.0 <1.3.0`) | `1.2.5` | `1.3.0` | **Out-of-Range Update to `1.3.0`**<br>Requires editing `quran-assets.yaml` (e.g. to `~1.3.0` or `^1.2.0`) and updating the lockfile. |
| **Exact pin out-of-range** | `1.2.3` (exact `1.2.3`) | `1.2.3` | `1.2.4` | **Out-of-Range Update to `1.2.4`**<br>Exact pins are always out-of-range for newer versions; requires editing `quran-assets.yaml` to pin `1.2.4`. |
| **Prerelease ignored** | `^1.0.0` (`>=1.0.0 <2.0.0`) | `1.4.0` | `2.0.0-beta.1`, `1.5.0-alpha.1` | **Up to date (No update reported)**<br>Prereleases are excluded by range constraints; no update action is taken. |

This split is exactly what the updater (#427) acts on. An in-range update is a small,
low-risk PR that touches one line of the lockfile. An out-of-range update is a PR that changes
your declared intent, and deserves a real look.

---

## 8. What this specification does not cover

This document defines two file formats and the rules for turning one into the other. It
deliberately says nothing about:

| Concern | Owner |
|---|---|
| Registry HTTP API — endpoints, auth, payload shapes | [#417](https://github.com/Itqan-community/cms-backend/issues/417) |
| `quran-pm install` — CLI behavior, unpacking, writing files to disk | [#422](https://github.com/Itqan-community/cms-backend/issues/422) |
| Archive packaging, checksums, artifact identity | [#425](https://github.com/Itqan-community/cms-backend/issues/425) / [`PACKAGE_ARTIFACT.md`](./PACKAGE_ARTIFACT.md) |
| GitHub App discovery of repositories | [#426](https://github.com/Itqan-community/cms-backend/issues/426) |
| Opening and refreshing update PRs | [#427](https://github.com/Itqan-community/cms-backend/issues/427) |

It also ships no code. There is no resolver, no validator, no model change and no migration in
this specification — those are consumers of the contract, not part of it.

---

## 9. Future: publisher-chosen package names

V1 identifies an asset by its `slug`. This works today, and it has a known expiry date.

`Asset.slug` is **generated by the CMS** when the asset is created, from a fixed template per
category and the asset's name (`tafsir-ibn-kathir`, `translation-en-sahih-international`,
`recitation-<reciter>-<riwayah>`; see `docs/ARCHITECTURE.md`), with a numeric suffix on
collision. The publisher does not choose it. A real package ecosystem needs the publisher
to own their package's name.

### A published slug is frozen

Until that day, one rule keeps the identifier usable: **once an asset has a published
version, its slug must not change.**

The slug is generated only at creation (the create services, with `Asset.save()` as the fallback
when it is empty), so renaming an asset does not regenerate it — but nothing stops the field being edited directly. Doing so is invisible from
the CMS and total from outside it: every manifest naming the old slug starts failing with
Unknown Asset, with nothing to indicate the asset still exists under a new name. Renaming a
published asset needs an alias or redirect mechanism, which is a separate piece of work; it is
not something to do by editing the field.

There is no publisher-owned name field on `Asset` today, so V1 cannot use one. What V1 does
instead is reserve the key:

```yaml
tajweed-rules:
  version: "^0.4.0"
  package: "itqan/tajweed-rules"    # accepted, validated, ignored
```

`package` is validated as a non-empty string and has **no** effect on anything — not
eligibility, not selection, not the lockfile, not freshness. Adding, changing or removing it
never makes a lockfile stale.

The migration, when it happens:

1. The backend gains a publisher-owned, immutable, unique package-name field on `Asset` — a
   separate piece of work, not part of this specification.
2. Manifests key entries by that name under `schema_version: 2`, with `package` serving as the
   bridge for manifests written before the change.
3. Until then, `slug` remains the sole resolution identifier.

Reserving the key now costs one validation rule and means the manifest grammar does not have
to break when that day comes.

Extending the constraint grammar, adding manifest fields, or supporting several manifests in a
monorepo would likewise each require a `schema_version` increment.

---

## Appendix: current backend behavior

Verified against `apps/content/models.py`. **This specification changes none of it.**

| Concept here | Backend today |
|---|---|
| Asset identity | `Asset.slug` — `SlugField(allow_unicode=True, unique=True, db_index=True)`, set at creation by the category create services through `AssetSlugService`: the validated slug the portal sends, else a per-category template from the names; `Asset.save()` fills it only when empty (other callers). Numeric suffix on collision. |
| Version string | `AssetVersion.name` — `CharField(max_length=255)`. |
| Package eligibility | `AssetVersion.state == "published"` with an uploaded `file_url`, entries, or stored changes. There is no per-channel opt-in; the former `Distribution` model was removed. |
| Language rendition | `AssetVersion.asset_language` → `AssetLanguage(language, is_source, status)`. Version names are sequenced per rendition; only `status = "ready"` renditions are installable. |
| Format | A text version's stored file is CSV. Other formats are `PackageExport` rows (`apps/package_manager/models.py`): one converted file per (version, format), built on the first request and stored next to the version's file. |
| Publisher-chosen name | Does not exist. |

**One correction worth stating plainly.** Issue #416 describes `AssetVersion` as already using
SemVer. It does not: `AssetVersion.name` is an unvalidated `CharField` with no SemVer
validator, no normalization and no uniqueness constraint. Nothing currently prevents a version
named `draft-2`, or two versions of one asset named `1.2` and `1.2.0`.

That is why this specification treats SemVer conformance as a **filter the resolver applies**
rather than a guarantee the database provides — non-conforming names are skipped (§4), and
two names that mean the same version are a hard error rather than a coin flip.

Adding a SemVer validator and a canonical-uniqueness constraint to `AssetVersion.name` would
make that error unreachable. It is a sensible follow-up and a separate issue; #416 ships
documentation only.
