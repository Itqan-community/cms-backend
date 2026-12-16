---
sidebar_position: 5
title: Recitations & Ayah Timings
description: How to fetch recitation audio tracks and synchronize ayah-level timings for media playback.
---

# Recitations & Ayah Timings

Sync audio to text at ayah resolution.

## Data Model

```
Recitation (GET /recitations/)
  └─ Quality / variant  (?quality=<slug>)
       └─ Surah Tracks (GET /recitations/{id}/)
            └─ Ayah Timings (embedded in each track)
```

A **Recitation** is a complete recorded reading by a specific reciter in a specific narration (riwayah/qiraah). Each recitation has one or more **Surah Tracks** — one per chapter of the Quran. Each track carries an embedded array of **Ayah Timings** that map individual verses to millisecond offsets within the audio file.

A recitation may also be published in more than one **quality** — alternative renderings of the same reading, such as clear sound versus a version with echo and delay. Each quality holds its own complete set of surah tracks and its own ayah timings, since the offsets differ between renderings. See [Qualities (Audio Variants)](#qualities-audio-variants).

## Listing Recitations

`GET /recitations/` returns metadata for all available recitations.

```bash
curl {{API_BASE}}/recitations/
```

```json
{
  "count": 38,
  "results": [
    {
      "id": 7,
      "name": "Hafs an Asim",
      "description": "Complete recitation by Mishary Rashid Alafasy.",
      "publisher": { "id": 3, "name": "Itqan" },
      "reciter": { "id": 12, "name": "Mishary Rashid Alafasy" },
      "riwayah": { "id": 1, "name": "Hafs" },
      "qiraah": { "id": 2, "name": "Asim", "bio": "One of the seven canonical readers." },
      "surahs_count": 114,
      "qualities": [
        { "name": "Default", "slug": "default", "is_default": true, "generated": false, "generated_from": null, "bitrate_kbps": null },
        { "name": "With echo", "slug": "with-echo", "is_default": false, "generated": false, "generated_from": null, "bitrate_kbps": null }
      ],
      "timing_level": "ayah"
    }
  ]
}
```

`surahs_count` tells you how many surah tracks are available for this recitation, counted from its default quality.

`qualities` lists the audio variants this recitation is published in, default first. Use a quality's `slug` as the `?quality=` value when fetching tracks — see [Qualities (Audio Variants)](#qualities-audio-variants). Most recitations return a single default quality.

`timing_level` is the finest timing the recitation has: `ayah`, `word` or `sentence`, or `null` when it has no timings. Only `ayah` is returned today; `word` and `sentence` are reserved for finer timings.

See [Related Object Embeds](/docs/guides/related-resources) for how the embedded `publisher`, `reciter`, `riwayah`, and `qiraah` objects work.

## Fetching Surah Tracks and Ayah Timings

`GET /recitations/{id}/` returns the list of surah tracks for a given recitation. Each track includes the audio URL and the full array of per-ayah timing data.

```bash
curl {{API_BASE}}/recitations/7/
```

```json
{
  "count": 114,
  "results": [
    {
      "surah_number": 1,
      "surah_name": "الفاتحة",
      "surah_name_en": "Al-Fatihah",
      "audio_url": "https://cdn.example.com/media/recitations/7/001.mp3",
      "duration_ms": 47000,
      "size_bytes": 752640,
      "revelation_order": 5,
      "revelation_place": "Makkah",
      "ayahs_count": 7,
      "generated": false,
      "bitrate_kbps": 128,
      "sha256": "1e82007d1dc37fa879c217db756c379f348e8414a4749b07eddac14b007394d2",
      "sample_rate_hz": 44100,
      "channels": 2,
      "ayahs_timings": [
        { "ayah_key": "1:1", "start_ms": 0,     "end_ms": 4200,  "duration_ms": 4200 },
        { "ayah_key": "1:2", "start_ms": 4200,  "end_ms": 9800,  "duration_ms": 5600 },
        { "ayah_key": "1:3", "start_ms": 9800,  "end_ms": 15100, "duration_ms": 5300 },
        { "ayah_key": "1:4", "start_ms": 15100, "end_ms": 20400, "duration_ms": 5300 },
        { "ayah_key": "1:5", "start_ms": 20400, "end_ms": 28500, "duration_ms": 8100 },
        { "ayah_key": "1:6", "start_ms": 28500, "end_ms": 36000, "duration_ms": 7500 },
        { "ayah_key": "1:7", "start_ms": 36000, "end_ms": 47000, "duration_ms": 11000 }
      ]
    }
  ]
}
```

### Surah Track Fields

| Field | Type | Description |
|---|---|---|
| `surah_number` | integer | Quran surah number (1–114) |
| `surah_name` | string | Arabic name of the surah |
| `surah_name_en` | string | Transliterated English name |
| `audio_url` | string | Direct URL to the MP3 audio file |
| `duration_ms` | integer | Total track duration in milliseconds |
| `size_bytes` | integer | Audio file size in bytes |
| `revelation_order` | integer | Order of revelation (1–114) |
| `revelation_place` | string | `"Makkah"` or `"Madinah"` |
| `ayahs_count` | integer | Number of ayat in this surah |
| `generated` | boolean | `true` when the file is a lower-bitrate copy Fanar made from another quality. See [Lower-bitrate copies](#lower-bitrate-copies) |
| `bitrate_kbps` | integer or null | Bitrate of the file in kbps; `null` until the file is measured |
| `sha256` | string or null | SHA-256 of the file (hex), to check a download; `null` until measured |
| `sample_rate_hz` | integer or null | Sample rate in Hz; `null` until measured |
| `channels` | integer or null | Number of audio channels; `null` until measured |
| `ayahs_timings` | array | Per-ayah timing entries (see below) |

### Ayah Timing Fields

| Field | Type | Description |
|---|---|---|
| `ayah_key` | string | `"surah:ayah"` — e.g. `"2:255"` for Ayat al-Kursi |
| `start_ms` | integer | Ayah start offset in milliseconds from track beginning |
| `end_ms` | integer | Ayah end offset in milliseconds |
| `duration_ms` | integer | `end_ms - start_ms` |

Timings within a track are sorted by `ayah_key` (surah number first, then ayah number).

## Qualities (Audio Variants)

Some recitations are published in several renderings of the same reading — for example a clear recording and one with echo and delay. Each rendering is a **quality**, identified by a slug, and holds its own full set of surah tracks.

`GET /recitations/` returns a `qualities` array on every recitation, so you can discover which slugs are available before fetching tracks:

```json
"qualities": [
  { "name": "Default",   "slug": "default",   "is_default": true,  "generated": false, "generated_from": null, "bitrate_kbps": null },
  { "name": "With echo", "slug": "with-echo", "is_default": false, "generated": false, "generated_from": null, "bitrate_kbps": null }
]
```

| Field | Type | Description |
|---|---|---|
| `name` | string | Display name, in the request language |
| `slug` | string | The value to pass as `?quality=` |
| `is_default` | boolean | `true` for the quality returned when `?quality=` is omitted |
| `generated` | boolean | `true` for a lower-bitrate copy Fanar made from another quality |
| `generated_from` | string or null | Generated qualities: the slug of the quality they were made from |
| `bitrate_kbps` | integer or null | Generated qualities: the bitrate of their files in kbps; `null` for uploaded qualities |

Pass `?quality=` to `GET /recitations/{id}/` to choose one. The value accepts either the quality's **slug** or its **name**:

```bash
# The recitation's default rendering
curl {{API_BASE}}/recitations/7/

# By slug
curl {{API_BASE}}/recitations/7/?quality=with-echo

# By name (URL-encoded); Arabic names work too
curl {{API_BASE}}/recitations/7/?quality=With%20echo
```

| Behaviour | Result |
|---|---|
| `quality` omitted | Returns the recitation's **default** quality. This is what every recitation returned before qualities existed, so existing integrations need no change. |
| `quality` matches a slug | Returns only that quality's tracks, with that quality's ayah timings. |
| `quality` matches a name | Same, matched case-insensitively against the Arabic and English names. |
| `quality` matches nothing | `404` with `error_name: "quality_not_found"`. |
| Old `?folder=` parameter sent | `400` with `error_name: "folder_param_renamed"`. Use `?quality=`. |
| Quality exists but has no tracks yet | `200` with an empty `results` array. |

:::tip
**Prefer the slug.** It is unique within a recitation, so it always identifies exactly one quality. Names are not guaranteed unique — if two qualities share a name, the value resolves to the default one, or the oldest when neither is default. Slugs are returned in the `qualities` array, so you never need to guess one.
:::

Because timings belong to the track, a variant's `ayahs_timings` reflect **that** rendering's offsets. Do not reuse timings fetched from one quality against another quality's audio.

:::warning Breaking change: `folder` is now `quality`
This concept used to be called a **folder**. It was renamed with no backwards-compatible aliases, so integrations written against the old names must update:

| Before | Now |
|---|---|
| `?folder=` query parameter | `?quality=` |
| `folders` array on each recitation | `qualities` |
| `error_name: "folder_not_found"` | `error_name: "quality_not_found"` |

Requests that still send `?folder=` are rejected with `400` and `error_name: "folder_param_renamed"`, so an old integration fails loudly instead of silently getting the default quality.
:::

:::note
Most recitations have only a default quality. Unless you specifically need an alternative rendering, you can ignore the `quality` parameter entirely.
:::

### Lower-bitrate copies

A publisher can ask Fanar to make smaller copies of a quality's uploaded files, at 64 kbps and 32 kbps. Each copy is a quality of its own with `generated: true`, a slug such as `64-kbps`, the slug of its source in `generated_from` and its bitrate in `bitrate_kbps`:

```json
"qualities": [
  { "name": "Default", "slug": "default", "is_default": true,  "generated": false, "generated_from": null,      "bitrate_kbps": null },
  { "name": "32 kbps", "slug": "32-kbps", "is_default": false, "generated": true,  "generated_from": "default", "bitrate_kbps": 32 },
  { "name": "64 kbps", "slug": "64-kbps", "is_default": false, "generated": true,  "generated_from": "default", "bitrate_kbps": 64 }
]
```

Fetch one like any other quality:

```bash
curl "{{API_BASE}}/recitations/7/?quality=64-kbps"
```

- The copies are re-encoded from the same recording, so their `ayahs_timings` are the source's timings and line up with their audio.
- They follow their source: a new published version of the source publishes new copies with the same version number, and when the source is hidden or unpublished its copies are too.
- Use them for slow or metered connections and offline downloads, where a much smaller file matters more than audio quality.
- Recitations without copies have no generated entries in `qualities`; check for one before offering a "smaller download" option.

## Versions

Each quality of a recitation has numbered versions (`1.0`, `1.1`, `2.0`, …). A version is a frozen copy of that quality's audio files and ayah timings. Publishers fix timings and replace files in a draft that apps never see. A version reaches apps only after it is reviewed and published. `GET /recitations/{id}/` returns the published version. Pin a version when your app must not change until you decide to update.

```bash
# The versions of the default quality, newest first
curl {{API_BASE}}/recitations/7/versions/

# The versions of another quality
curl "{{API_BASE}}/recitations/7/versions/?quality=with-echo"

# Tracks and ayah timings exactly as they were in version 1.2
curl "{{API_BASE}}/recitations/7/?version=1.2"
```

`/versions/` lists the versions that were published. Each entry has `name` (the number to pass as `?version=`), `label`, `summary` (what changed, in the request language), `tracks_count` and `created_at`. With `?version=` the response has the same shape as without it, and its `audio_url`s point at files that stay the same for that version.

| Behaviour | Result |
|---|---|
| `version` omitted | The published version's tracks and timings. |
| `version` matches a published version of the quality | That version's tracks and ayah timings. |
| `version` matches nothing | `404` with `error_name: "version_not_found"`. |

## Worked Example: Ayah-Synchronized Player

The following pseudocode shows how to build a karaoke-style recitation player that highlights the active ayah during playback.

```js
const BASE = "{{API_BASE}}";

async function buildPlayer(recitationId, surahNumber) {
  // 1. Fetch surah tracks (page through if needed)
  const resp = await fetch(`${BASE}/recitations/${recitationId}/`);
  const { results: tracks } = await resp.json();

  const track = tracks.find(t => t.surah_number === surahNumber);
  if (!track) throw new Error("Surah not found in this recitation");

  // 2. Load the audio
  const audio = new Audio(track.audio_url);
  const timings = track.ayahs_timings; // already sorted

  // 3. On each timeupdate, find the active ayah
  audio.addEventListener("timeupdate", () => {
    const posMs = audio.currentTime * 1000;

    const active = timings.findLast(t => t.start_ms <= posMs);
    if (!active) return;

    // 4. Highlight the active ayah in your UI
    highlightAyah(active.ayah_key);
  });

  return audio;
}

function highlightAyah(ayahKey) {
  document.querySelectorAll("[data-ayah]").forEach(el => {
    el.classList.toggle("active", el.dataset.ayah === ayahKey);
  });
}
```

---

**See also:** [Related Object Embeds](/docs/guides/related-resources) · [Searching, Filtering, Ordering](/docs/guides/search-filter-order) · [API Reference](/docs/reference/api/)
