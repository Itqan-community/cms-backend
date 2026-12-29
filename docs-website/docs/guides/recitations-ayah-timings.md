---
sidebar_position: 5
title: Recitations & Timings
description: Fetch recitation audio and the timings that tell you which ayah, sentence or word is being recited at every moment, to build synchronized players, highlighting and karaoke-style reading.
---

# Recitations & Timings

Every recitation comes with **timings**: for each surah, when each ayah starts and ends in the audio file. Many recitations are timed more finely too, by **sentence** (each breath group, what the reciter says between two pauses) and by **word**. Use them to highlight the text as it is recited, jump to an ayah or a word, repeat a passage, or build a memorization tool.

:::tip In one request
```bash
# Al-Mulk (surah 67) of recitation 7: audio, ayah timings and word timings
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?surah=67&include_words=true"
```
Every timing is in **milliseconds from the start of the track's `audio_url`**, and every list is in **play order**.
:::

## Data Model

```
Recitation                       GET /recitations/
  └─ Quality (audio variant)     ?quality=<slug>
       └─ Version                ?version=<n.n>   (optional, frozen copy)
            └─ Surah Track       GET /recitations/{id}/        ?surah=<n>
                 ├─ audio_url        the surah's MP3
                 ├─ timing_levels    which levels below exist: ayah, sentence, word
                 ├─ ayahs_timings    always included
                 ├─ sentences_timings    with ?include_sentences=true
                 └─ words_timings        with ?include_words=true
```

A **Recitation** is a complete recorded reading by one reciter in one narration (riwayah/qiraah). It has one **Surah Track** per surah it covers: the surah's audio file plus its timings.

A recitation may also be published in more than one **quality**: alternative renderings of the same reading, such as clear sound versus a version with echo. Each quality has its own tracks and its own timings, because the offsets differ between renderings. See [Qualities (Audio Variants)](#qualities-audio-variants).

### The three timing levels

| Level | One entry is | Use it for | How to get it |
|---|---|---|---|
| `ayah` | One ayah | Highlight the current ayah, jump to an ayah, repeat an ayah | Always in `ayahs_timings` |
| `sentence` | One breath group: what is recited between two pauses. Usually part of an ayah; it can run across ayahs | Follow long ayahs phrase by phrase, repeat a phrase while memorizing | `include_sentences=true` → `sentences_timings` |
| `word` | One recited word | Word-by-word highlighting (karaoke), tap a word to hear it, pronunciation practice | `include_words=true` → `words_timings` |

Not every recitation has every level. `timing_level` on the [recitation list](#listing-recitations) tells you the finest level a recitation has, and `timing_levels` on each track tells you exactly which levels that surah has.

## Listing Recitations

`GET /recitations/` returns metadata for all available recitations.

```bash
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/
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
      "timing_level": "word"
    }
  ]
}
```

`surahs_count` tells you how many surah tracks are available for this recitation, counted from its default quality.

`qualities` lists the audio variants this recitation is published in, default first. Use a quality's `slug` as the `?quality=` value when fetching tracks — see [Qualities (Audio Variants)](#qualities-audio-variants). Most recitations return a single default quality.

`timing_level` is the finest timing the recitation has: `word`, then `sentence`, then `ayah`, or `null` when it has no timings. Use it to show only the recitations your feature can use, for example only `word` recitations for word-by-word highlighting.

See [Related Object Embeds](/docs/guides/related-resources) for how the embedded `publisher`, `reciter`, `riwayah`, and `qiraah` objects work.

## Fetching Surah Tracks and Timings

`GET /recitations/{id}/` returns the surah tracks of one recitation: each surah's audio and its timings.

```bash
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/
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
      ],
      "timing_levels": ["ayah", "sentence", "word"]
    }
  ]
}
```

### Query parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `surah` | integer, comma-separated and/or repeated | all | Only these surahs (1–114): `surah=67` or `surah=1,112,113,114`. `count` and pagination then apply to the matching tracks. A surah the recitation doesn't have is simply absent from `results` |
| `include_words` | boolean | `false` | Add `words_timings` to each track |
| `include_sentences` | boolean | `false` | Add `sentences_timings` to each track |
| `quality` | string | default quality | Slug or name of an [audio variant](#qualities-audio-variants) |
| `version` | string | published version | A [frozen version](#versions), e.g. `1.2` |
| `page` | integer | `1` | Page of tracks, ordered by surah number |
| `page_size` | integer | `20` | Tracks per page, at most `114` |

Booleans accept `true`/`false` (also `1`/`0`).

### Surah Track Fields

| Field | Type | Description |
|---|---|---|
| `surah_number` | integer | Quran surah number (1–114) |
| `surah_name` | string | Arabic name of the surah |
| `surah_name_en` | string | Transliterated English name |
| `audio_url` | string | Direct URL to the MP3 audio file. **Every `*_ms` value counts from the start of this file** |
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
| `ayahs_timings` | array | When each ayah is recited (see [Ayah timing fields](#ayah-timing-fields)). Always present; empty when the surah has no timings |
| `timing_levels` | array of strings | Which levels this surah has, coarsest first: `ayah`, `sentence`, `word`. Empty when it has none |
| `sentences_timings` | array | Only with `include_sentences=true` (see [Sentence timing fields](#sentence-timing-fields)). Empty when the surah has no sentence timings |
| `words_timings` | array | Only with `include_words=true` (see [Word timing fields](#word-timing-fields)). Empty when the surah has no word timings |

`words_timings` and `sentences_timings` are **absent** (not `null`) when you don't ask for them, so responses for existing integrations are unchanged.

### Ayah Timing Fields

| Field | Type | Description |
|---|---|---|
| `ayah_key` | string | `"surah:ayah"` — e.g. `"2:255"` for Ayat al-Kursi |
| `start_ms` | integer | Where the ayah starts, in ms from the start of `audio_url` |
| `end_ms` | integer | Where the ayah ends |
| `duration_ms` | integer | `end_ms - start_ms` |

Ayah timings are in play order (by `start_ms`).

## Word and Sentence Timings

Ask for them with `include_words=true` and/or `include_sentences=true`. Word timings are large (Al-Baqarah has over 6,000 words), so **combine them with `surah=`** and fetch the surah your app is about to play:

```bash
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?surah=67&include_words=true&include_sentences=true"
```

```json
{
  "count": 1,
  "results": [
    {
      "surah_number": 67,
      "surah_name": "الملك",
      "surah_name_en": "Al-Mulk",
      "audio_url": "https://cdn.example.com/media/recitations/7/067.mp3",
      "ayahs_timings": [
        { "ayah_key": "67:1", "start_ms": 5120, "end_ms": 11840, "duration_ms": 6720 }
      ],
      "timing_levels": ["ayah", "sentence", "word"],
      "sentences_timings": [
        {
          "index": 1,
          "start_ayah_key": "67:1",
          "start_position": 1,
          "end_ayah_key": "67:1",
          "end_position": 4,
          "text": "تَبَٰرَكَ ٱلَّذِي بِيَدِهِ ٱلۡمُلۡكُ",
          "start_ms": 5120,
          "end_ms": 8010,
          "repetition_type": null
        }
      ],
      "words_timings": [
        { "ayah_key": "67:1", "order": 1, "position": 1, "end_position": 1, "text": "تَبَٰرَكَ", "start_ms": 5120, "end_ms": 5790, "repetition_type": null },
        { "ayah_key": "67:1", "order": 2, "position": 2, "end_position": 2, "text": "ٱلَّذِي",  "start_ms": 5790, "end_ms": 6210, "repetition_type": null }
      ]
    }
  ]
}
```

(Shortened: a real track has every ayah, sentence and word, plus the audio fields shown earlier. The times are illustrative.)

### One Quran text

The `text` of every word and sentence is **Fanar's Quran text** (Uthmani script, Hafs), never the timing file's own spelling. Each timed word and sentence is placed on that text (`position` / `end_position`, `start_position` / `end_position`), so you can show it as it is, or match it to your own copy of the Uthmani text by `ayah_key` and word position. The API doesn't serve whole ayahs, so to show them use your own copy and count words as Fanar does: the space-separated tokens that hold a letter (a lone mark such as ۞ is not a word). If you spot an error in the text, there is one place to fix it: [report it](/docs/guides/issue-reports).

### Word Timing Fields

| Field | Type | Description |
|---|---|---|
| `ayah_key` | string | The ayah the word belongs to, `"surah:ayah"` |
| `order` | integer | 1-based place of this entry in what was **recited** of the ayah, repetitions included. Unique within an ayah |
| `position` | integer or null | 1-based place of the (first) word in the ayah's **written text**. The same for a word and its repetitions, so it is what you highlight on screen. `null` in the rare case the entry could not be placed on the text |
| `end_position` | integer or null | 1-based place of the last written word this entry covers. Usually equal to `position`; larger when the reciter joins words into one timed segment, so highlight `position` through `end_position` |
| `text` | string | The written word(s) from `position` to `end_position`, in Fanar's Quran text. Empty when the entry could not be placed |
| `start_ms` | integer | Where the word starts, in ms from the start of `audio_url` |
| `end_ms` | integer | Where the word ends |
| `repetition_type` | string or null | Why the word is recited again, e.g. `waqf_ibtida`. `null` for its first recitation |

### Sentence Timing Fields

| Field | Type | Description |
|---|---|---|
| `index` | integer | 1-based order of the sentence in the surah |
| `start_ayah_key` | string | The ayah the sentence starts in |
| `start_position` | integer or null | 1-based place of its first word in that ayah's written text |
| `end_ayah_key` | string | The ayah it ends in; the same as `start_ayah_key` unless it runs across ayahs |
| `end_position` | integer or null | 1-based place of its last word in that ayah's written text |
| `text` | string | The sentence's written words, in Fanar's Quran text. Empty (and both positions `null`) when it could not be placed |
| `start_ms` | integer | Where the sentence starts, in ms from the start of `audio_url` |
| `end_ms` | integer | Where it ends |
| `repetition_type` | string or null | Why the sentence is recited again, e.g. `waqf_ibtida`. `null` for its first recitation |

### Repetitions

A reciter sometimes stops, then goes back and recites a few words again before continuing (*waqf* and *ibtida'*). Timings follow the audio, so those words appear **again, later in the list**:

```json
[
  { "ayah_key": "2:255", "order": 7, "position": 7, "end_position": 7, "text": "…", "start_ms": 41200, "end_ms": 41800, "repetition_type": null },
  { "ayah_key": "2:255", "order": 8, "position": 8, "end_position": 8, "text": "…", "start_ms": 41800, "end_ms": 42500, "repetition_type": null },
  { "ayah_key": "2:255", "order": 9, "position": 7, "end_position": 7, "text": "…", "start_ms": 43100, "end_ms": 43700, "repetition_type": "waqf_ibtida" }
]
```

- To **highlight** the word on screen, key it by `ayah_key` + `position`, and light every position from `position` to `end_position`: the repetition (order 9) lights up the same word as order 7.
- To **show the text once**, render the ayah from the Quran text, word by word in written order, and use the entries only to highlight and seek. A repetition, and a word timed in parts (a pause inside it), share their word's `position`; an entry that covers several words stands for each of them, `position` to `end_position`; and a word can have no entry at all.
- To **play** a word, use its own `start_ms` and `end_ms`; both recitations of it are valid.

### Things to know

- **Gaps are normal.** Between entries there can be silence, the *isti'adha*, the *basmala* or a breath. At such a moment no entry is active.
- **One entry can cover several words.** Some reciters join words without a pause, and the timing then covers them together: `position` 3, `end_position` 4. Highlight the whole range.
- **Rarely, an entry has no place.** When a timed word or sentence can't be matched to the text, its positions are `null` and its `text` is empty. Keep it for timing (it is still being recited) and just don't highlight anything for it.
- **Missing levels are empty, not errors.** If you ask for words on a surah without word timings, `words_timings` is `[]`. Check `timing_levels` first if you want to hide a feature.

## Following the Audio

All three lists are in play order, so the entry being recited at time `t` (in ms) is **the last entry with `start_ms <= t`, provided `t < end_ms`**. A binary search finds it in a few steps, even for thousands of words:

```js
/** The entry being recited at `ms`, or null before the first one or in a gap. */
function activeEntry(entries, ms) {
  let lo = 0, hi = entries.length - 1, found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (entries[mid].start_ms <= ms) { found = mid; lo = mid + 1; } else { hi = mid - 1; }
  }
  const entry = found >= 0 ? entries[found] : null;
  return entry && ms < entry.end_ms ? entry : null;
}
```

### Worked example: word-by-word highlighting

```js
const BASE = "{{API_BASE}}";

// `ayahTexts` maps each "surah:ayah" of the surah to its Uthmani text (your own copy).
async function playWithWords(recitationId, surahNumber, ayahTexts, container) {
  const url = `${BASE}/recitations/${recitationId}/?surah=${surahNumber}&include_words=true`;
  const { results } = await (await fetch(url, { headers: { "X-API-Key": "YOUR_API_KEY" } })).json();
  const track = results[0];
  if (!track) throw new Error("This recitation doesn't have that surah");
  if (!track.timing_levels.includes("word")) throw new Error("No word timings for this surah");

  const words = track.words_timings;
  const audio = new Audio(track.audio_url);

  // Render the ayahs from the text, in written order, keyed by ayah + position. The timings
  // only highlight and seek, so a word without one still shows.
  const order = key => key.split(":").map(Number);
  const ayahs = Object.entries(ayahTexts).sort(([a], [b]) => {
    const [sa, aa] = order(a), [sb, ab] = order(b);
    return sa - sb || aa - ab;
  });
  for (const [ayahKey, text] of ayahs) {
    let position = 0;
    for (const token of text.split(/\s+/)) {
      const span = document.createElement("span");
      span.textContent = token + " ";
      if (/\p{L}/u.test(token)) {
        position += 1;
        span.dataset.ayah = ayahKey;
        span.dataset.position = position;
        // Tap a word to play from its first recitation.
        const at = position;
        const first = words.find(w => w.ayah_key === ayahKey && w.position !== null
          && w.position <= at && at <= w.end_position);
        if (first) span.addEventListener("click", () => { audio.currentTime = first.start_ms / 1000; audio.play(); });
      }
      container.append(span);
    }
  }

  audio.addEventListener("timeupdate", () => {
    const active = activeEntry(words, audio.currentTime * 1000);
    container.querySelectorAll("[data-position]").forEach(el => {
      const position = Number(el.dataset.position);
      const lit = active !== null && active.position !== null && el.dataset.ayah === active.ayah_key
        && position >= active.position && position <= active.end_position;
      el.classList.toggle("active", lit);
    });
  });

  return audio;
}
```

`timeupdate` fires about four times a second. For smoother word highlighting, run the same lookup in a `requestAnimationFrame` loop while the audio plays.

### Worked example: ayah-synchronized player

```js
async function playWithAyahs(recitationId, surahNumber) {
  const { results } = await (await fetch(`${BASE}/recitations/${recitationId}/?surah=${surahNumber}`, { headers: { "X-API-Key": "YOUR_API_KEY" } })).json();
  const track = results[0];
  const audio = new Audio(track.audio_url);

  audio.addEventListener("timeupdate", () => {
    const active = activeEntry(track.ayahs_timings, audio.currentTime * 1000);
    document.querySelectorAll("[data-ayah]").forEach(el => {
      el.classList.toggle("active", active !== null && el.dataset.ayah === active.ayah_key);
    });
  });

  return audio;
}
```

To **repeat an ayah** (for memorization), seek to its `start_ms` and seek back whenever `currentTime * 1000` reaches its `end_ms`. The same works for a sentence or a word.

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
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/

# By slug
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/?quality=with-echo

# By name (URL-encoded); Arabic names work too
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/?quality=With%20echo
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

Because timings belong to the track, a variant's timings (ayah, sentence and word) reflect **that** rendering's offsets. Do not reuse timings fetched from one quality against another quality's audio.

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
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?quality=64-kbps"
```

- The copies are re-encoded from the same recording, so their `ayahs_timings` are the source's timings and line up with their audio.
- They follow their source: a new published version of the source publishes new copies with the same version number, and when the source is hidden or unpublished its copies are too.
- Use them for slow or metered connections and offline downloads, where a much smaller file matters more than audio quality.
- Recitations without copies have no generated entries in `qualities`; check for one before offering a "smaller download" option.

## Versions

Each quality of a recitation has numbered versions (`1.0`, `1.1`, `2.0`, …). A version is a frozen copy of that quality's audio files and timings (ayah, sentence and word). Publishers fix timings and replace files in a draft that apps never see. A version reaches apps only after it is reviewed and published. `GET /recitations/{id}/` returns the published version. Pin a version when your app must not change until you decide to update.

```bash
# The versions of the default quality, newest first
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/versions/

# The versions of another quality
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/versions/?quality=with-echo"

# Tracks and ayah timings exactly as they were in version 1.2
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?version=1.2"

# Al-Mulk's word timings as they were in version 1.2
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?version=1.2&surah=67&include_words=true"
```

`/versions/` lists the versions that were published. Each entry has `name` (the number to pass as `?version=`), `label`, `summary` (what changed, in the request language), `tracks_count` and `created_at`. With `?version=` the response has the same shape as without it, and its `audio_url`s point at files that stay the same for that version.

| Behaviour | Result |
|---|---|
| `version` omitted | The published version's tracks and timings. |
| `version` matches a published version of the quality | That version's tracks and timings. `surah`, `include_words` and `include_sentences` work the same way. |
| `version` matches nothing | `404` with `error_name: "version_not_found"`. |

## Errors

| HTTP | `error_name` | When |
|---|---|---|
| 400 | `validation_error` | `surah` is not a number from 1 to 114, a boolean isn't `true`/`false`, or `page`/`page_size` is out of range |
| 400 | `folder_param_renamed` | The old `?folder=` parameter was sent; use `?quality=` |
| 401 | `authentication_required` | No API key was sent |
| 403 | `access_denied` | The API key's application has no approved access to this restricted recitation |
| 404 | `asset_not_found` | No published recitation has this id |
| 404 | `quality_not_found` | `quality` matches no visible quality |
| 404 | `version_not_found` | `version` matches no published version of the quality |

Every error uses the [standard error envelope](/docs/guides/errors). Switch on `error_name`, not on the message.

## Caching and Performance

- Responses are sent with `Cache-Control: private, max-age=300` for open recitations and `private, no-cache` for restricted ones. Cache them in your app too: a track's timings change only when the publisher publishes a new version.
- To never see a change you didn't choose, pin a [`version`](#versions).
- Ask only for what you show: `surah=` for the surah being played, and `include_words` / `include_sentences` only for the level your screen uses.
- Every `*_ms` value is relative to that track's own `audio_url`. Don't mix timings from one [quality](#qualities-audio-variants) or version with another's audio.

## Quick Reference

For code generators and AI assistants: the complete request and response shape of `GET /recitations/{id}/`.

```ts
// GET /recitations/{id}/?surah=<n[,n…]>&include_words=<bool>&include_sentences=<bool>
//                       &quality=<slug>&version=<n.n>&page=<int>&page_size=<int ≤ 114>
interface TrackPage {
  count: number;              // tracks matching the filters, across all pages
  results: SurahTrack[];      // ordered by surah_number
}

interface SurahTrack {
  surah_number: number;       // 1–114
  surah_name: string;         // Arabic
  surah_name_en: string;
  audio_url: string;          // every *_ms value counts from the start of this file
  duration_ms: number;
  size_bytes: number;
  revelation_order: number;
  revelation_place: "Makkah" | "Madinah";
  ayahs_count: number;
  ayahs_timings: AyahTiming[];                        // always present, play order
  timing_levels: ("ayah" | "sentence" | "word")[];    // coarsest first
  sentences_timings?: SentenceTiming[];               // only with include_sentences=true
  words_timings?: WordTiming[];                       // only with include_words=true
}

interface AyahTiming { ayah_key: string; start_ms: number; end_ms: number; duration_ms: number }

interface WordTiming {
  ayah_key: string;               // "67:1"
  order: number;                  // place in what was recited of the ayah (repetitions included)
  position: number | null;        // first written word covered (1-based); same for repetitions; null if unplaced
  end_position: number | null;    // last written word covered; usually === position
  text: string;                   // Fanar's Quran text of position..end_position; "" if unplaced
  start_ms: number;
  end_ms: number;
  repetition_type: string | null; // e.g. "waqf_ibtida"; null for the first recitation
}

interface SentenceTiming {
  index: number;                  // order in the surah
  start_ayah_key: string;
  start_position: number | null;  // first word, in start_ayah_key's written text; null if unplaced
  end_ayah_key: string;
  end_position: number | null;    // last word, in end_ayah_key's written text
  text: string;                   // Fanar's Quran text of the sentence; "" if unplaced
  start_ms: number;
  end_ms: number;
  repetition_type: string | null;
}
```

---

**See also:** [Related Object Embeds](/docs/guides/related-resources) · [Searching, Filtering, Ordering](/docs/guides/search-filter-order) · [Error Handling](/docs/guides/errors) · [API Reference](/docs/reference/api/)
