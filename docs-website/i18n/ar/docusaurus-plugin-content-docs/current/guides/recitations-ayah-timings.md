---
sidebar_position: 5
title: التلاوات والتوقيتات
description: اجلب صوت التلاوة والتوقيتات التي تخبرك بالآية أو الجملة أو الكلمة المتلوّة في كل لحظة، لتبني مشغّلات متزامنة وتظليلًا للنص وقراءة كلمة بكلمة.
---

# التلاوات والتوقيتات

لكل تلاوة **توقيتات**: لكل سورة، متى تبدأ كل آية ومتى تنتهي في الملف الصوتي. وكثير من التلاوات موقّتة بدقة أكبر أيضًا، على مستوى **الجملة** (كل مقطع نَفَس: ما يتلوه القارئ بين وقفتين) وعلى مستوى **الكلمة**. استخدمها لتظليل النص أثناء التلاوة، أو الانتقال إلى آية أو كلمة، أو تكرار مقطع، أو بناء أداة للحفظ.

:::tip في طلب واحد
```bash
# سورة الملك (67) من التلاوة 7: الصوت وتوقيتات الآيات وتوقيتات الكلمات
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?surah=67&include_words=true"
```
كل توقيت **بالمللي ثانية من بداية ملف `audio_url` للمسار**، وكل قائمة **مرتّبة بترتيب التشغيل**.
:::

## نموذج البيانات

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

**التلاوة** قراءة مسجّلة كاملة لقارئ واحد برواية واحدة. لها **مسار سورة** لكل سورة تشملها: الملف الصوتي للسورة مع توقيتاته.

وقد تُنشر التلاوة بأكثر من **جودة**: صيغ صوتية مختلفة للقراءة نفسها، كتسجيل صافٍ وآخر بصدى، أو نسخ أخف حجمًا يصنعها فنار من التسجيل. لكل جودة مساراتها وتوقيتاتها الخاصة، لأن مواضع التوقيت تختلف بين الصيغ. انظر [الجودات (الصيغ الصوتية)](#الجودات-الصيغ-الصوتية).

### مستويات التوقيت الثلاثة

| المستوى | العنصر الواحد | استخدامه | كيف تحصل عليه |
|---|---|---|---|
| `ayah` | آية واحدة | تظليل الآية الحالية، الانتقال إلى آية، تكرار آية | دائمًا في `ayahs_timings` |
| `sentence` | مقطع نَفَس: ما يُتلى بين وقفتين. غالبًا جزء من آية، وقد يمتد عبر آيات | متابعة الآيات الطويلة مقطعًا مقطعًا، تكرار مقطع أثناء الحفظ | `include_sentences=true` ← `sentences_timings` |
| `word` | كلمة متلوّة واحدة | التظليل كلمة بكلمة، الضغط على كلمة لسماعها، التدرّب على النطق | `include_words=true` ← `words_timings` |

ليست كل التلاوات موقّتة بكل المستويات. يخبرك `timing_level` في [قائمة التلاوات](#قائمة-التلاوات) بأدق مستوى في التلاوة، ويخبرك `timing_levels` في كل مسار بالمستويات المتوفرة لتلك السورة بالضبط.

## قائمة التلاوات

`GET /recitations/` يُعيد بيانات وصفية لجميع التلاوات المتاحة.

```bash
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/
```

```json
{
  "count": 38,
  "results": [
    {
      "id": 7,
      "name": "حفص عن عاصم",
      "description": "تلاوة كاملة لمشاري راشد العفاسي.",
      "publisher": { "id": 3, "name": "إتقان" },
      "reciter": { "id": 12, "name": "مشاري راشد العفاسي" },
      "riwayah": { "id": 1, "name": "حفص" },
      "qiraah": { "id": 2, "name": "عاصم", "bio": "أحد القراء السبعة المعتمدين." },
      "surahs_count": 114,
      "qualities": [
        { "name": "الافتراضية", "slug": "default", "is_default": true, "generated": false, "generated_from": null, "bitrate_kbps": null },
        { "name": "بصدى", "slug": "with-echo", "is_default": false, "generated": false, "generated_from": null, "bitrate_kbps": null }
      ],
      "timing_level": "word"
    }
  ]
}
```

`surahs_count` عدد مسارات السور المتاحة لهذه التلاوة، محسوبًا من جودتها الافتراضية.

`qualities` الصيغ الصوتية التي نُشرت بها التلاوة، والافتراضية أولًا. استخدم `slug` الجودة قيمةً لـ `?quality=` عند جلب المسارات، وانظر [الجودات (الصيغ الصوتية)](#الجودات-الصيغ-الصوتية). معظم التلاوات لها جودة افتراضية واحدة.

`timing_level` أدق مستوى توقيت في التلاوة: `word`، ثم `sentence`، ثم `ayah`، أو `null` إن لم تكن لها توقيتات. استخدمه لعرض التلاوات التي تناسب ميزتك فقط، كتلاوات `word` وحدها للتظليل كلمة بكلمة.

راجع [تضمين الكائنات المرتبطة](/docs/guides/related-resources) لفهم كائنات `publisher` و`reciter` و`riwayah` و`qiraah` المدمجة.

## جلب مسارات السور وتوقيتاتها

`GET /recitations/{id}/` يُعيد مسارات سور تلاوة واحدة: صوت كل سورة وتوقيتاته.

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
        { "ayah_key": "1:7", "start_ms": 36000, "end_ms": 47000, "duration_ms": 11000 }
      ],
      "timing_levels": ["ayah", "sentence", "word"]
    }
  ]
}
```

### معاملات الاستعلام

| المعامل | النوع | الافتراضي | الوصف |
|---|---|---|---|
| `surah` | عدد صحيح، مفصول بفواصل و/أو مكرّر | كل السور | هذه السور فقط (1–114): `surah=67` أو `surah=1,112,113,114`. يُطبَّق `count` والترقيم حينها على المسارات المطابقة. والسورة التي ليست في التلاوة لا تظهر في `results` |
| `include_words` | منطقي | `false` | يضيف `words_timings` إلى كل مسار |
| `include_sentences` | منطقي | `false` | يضيف `sentences_timings` إلى كل مسار |
| `quality` | نص | الجودة الافتراضية | `slug` [الصيغة الصوتية](#الجودات-الصيغ-الصوتية) أو اسمها |
| `version` | نص | الإصدار المنشور | [إصدار مجمّد](#الإصدارات)، مثل `1.2` |
| `page` | عدد صحيح | `1` | صفحة المسارات، مرتّبة برقم السورة |
| `page_size` | عدد صحيح | `20` | عدد المسارات في الصفحة، بحد أقصى `114` |

القيم المنطقية تقبل `true`/`false` (وكذلك `1`/`0`).

### حقول مسار السورة

| الحقل | النوع | الوصف |
|---|---|---|
| `surah_number` | عدد صحيح | رقم السورة (1–114) |
| `surah_name` | نص | الاسم العربي للسورة |
| `surah_name_en` | نص | الاسم بحروف لاتينية |
| `audio_url` | نص | رابط مباشر لملف MP3. **كل قيمة `*_ms` تُحسب من بداية هذا الملف** |
| `duration_ms` | عدد صحيح | مدة المسار بالمللي ثانية |
| `size_bytes` | عدد صحيح | حجم الملف الصوتي بالبايت |
| `revelation_order` | عدد صحيح | ترتيب النزول (1–114) |
| `revelation_place` | نص | `"Makkah"` أو `"Madinah"` |
| `ayahs_count` | عدد صحيح | عدد آيات السورة |
| `generated` | منطقي | `true` إذا كان الملف نسخة أقل معدّل بت صنعها فنار من جودة أخرى. انظر [النسخ الأخف](#النسخ-الأخف) |
| `bitrate_kbps` | عدد صحيح أو null | معدّل بت الملف بالكيلوبت في الثانية؛ `null` إلى أن يُقاس الملف |
| `sha256` | نص أو null | بصمة SHA-256 للملف (hex) للتحقق من التنزيل؛ `null` إلى أن يُقاس |
| `sample_rate_hz` | عدد صحيح أو null | معدّل العيّنات بالهرتز؛ `null` إلى أن يُقاس |
| `channels` | عدد صحيح أو null | عدد القنوات الصوتية؛ `null` إلى أن يُقاس |
| `ayahs_timings` | مصفوفة | متى تُتلى كل آية (انظر [حقول توقيت الآية](#حقول-توقيت-الآية)). موجودة دائمًا، وفارغة إن لم تكن للسورة توقيتات |
| `timing_levels` | مصفوفة نصوص | المستويات المتوفرة لهذه السورة، من الأعم إلى الأدق: `ayah`، `sentence`، `word`. فارغة إن لم يكن لها شيء |
| `sentences_timings` | مصفوفة | مع `include_sentences=true` فقط (انظر [حقول توقيت الجملة](#حقول-توقيت-الجملة)). فارغة إن لم تكن للسورة توقيتات جمل |
| `words_timings` | مصفوفة | مع `include_words=true` فقط (انظر [حقول توقيت الكلمة](#حقول-توقيت-الكلمة)). فارغة إن لم تكن للسورة توقيتات كلمات |

الحقلان `words_timings` و`sentences_timings` **غائبان** (لا `null`) إن لم تطلبهما، فلا يتغيّر شيء في استجابات التطبيقات الحالية.

### حقول توقيت الآية

| الحقل | النوع | الوصف |
|---|---|---|
| `ayah_key` | نص | `"سورة:آية"`، مثلًا `"2:255"` لآية الكرسي |
| `start_ms` | عدد صحيح | بداية الآية بالمللي ثانية من بداية `audio_url` |
| `end_ms` | عدد صحيح | نهاية الآية |
| `duration_ms` | عدد صحيح | `end_ms - start_ms` |

توقيتات الآيات مرتّبة بترتيب التشغيل (حسب `start_ms`).

## توقيتات الكلمات والجمل

اطلبها بـ `include_words=true` و/أو `include_sentences=true`. توقيتات الكلمات كبيرة (في سورة البقرة أكثر من 6,000 كلمة)، لذلك **استخدمها مع `surah=`** واجلب السورة التي سيشغّلها تطبيقك:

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

(مختصر: المسار الحقيقي فيه كل الآيات والجمل والكلمات، وحقول الصوت التي سبقت. والأزمنة للتوضيح.)

### نص قرآني واحد

حقل `text` في كل كلمة وجملة هو **نص القرآن في فنار** (بالرسم العثماني، برواية حفص)، وليس رسم ملف التوقيت أبدًا. تُوضع كل كلمة وجملة موقّتة على ذلك النص (`position` / `end_position`، و`start_position` / `end_position`)، فتعرضه كما هو، أو تطابقه مع نسختك من الرسم العثماني بـ `ayah_key` وموضع الكلمة. ولا تعيد الواجهة الآيات كاملة، فلعرضها استخدم نسختك وعُدّ الكلمات كما يعدّها فنار: المقاطع المفصولة بمسافات التي فيها حرف (فالعلامة المنفردة مثل ۞ ليست كلمة). وإن وجدت خطأ في النص فمكان إصلاحه واحد: [أبلغ عنه](/docs/guides/issue-reports).

### حقول توقيت الكلمة

| الحقل | النوع | الوصف |
|---|---|---|
| `ayah_key` | نص | الآية التي تنتمي إليها الكلمة، `"سورة:آية"` |
| `order` | عدد صحيح | موضع هذا العنصر فيما **تُلي** من الآية، بما في ذلك التكرار، بدءًا من 1. لا يتكرر داخل الآية |
| `position` | عدد صحيح أو null | موضع الكلمة (الأولى) في **نص الآية المكتوب**، بدءًا من 1. يبقى نفسه للكلمة وتكرارها، فهو ما تظلّله على الشاشة. `null` في الحالة النادرة التي لم يُطابَق فيها المدخل مع النص |
| `end_position` | عدد صحيح أو null | موضع آخر كلمة مكتوبة يشملها المدخل. يساوي `position` غالبًا، ويزيد عليه حين يصل القارئ كلمات في مقطع موقّت واحد، فظلّل من `position` إلى `end_position` |
| `text` | نص | الكلمة أو الكلمات المكتوبة من `position` إلى `end_position`، بنص القرآن في فنار. فارغ إن لم يُطابَق المدخل |
| `start_ms` | عدد صحيح | بداية الكلمة بالمللي ثانية من بداية `audio_url` |
| `end_ms` | عدد صحيح | نهاية الكلمة |
| `repetition_type` | نص أو null | سبب إعادة تلاوة الكلمة، مثل `waqf_ibtida`. و`null` لتلاوتها الأولى |

### حقول توقيت الجملة

| الحقل | النوع | الوصف |
|---|---|---|
| `index` | عدد صحيح | ترتيب الجملة في السورة، بدءًا من 1 |
| `start_ayah_key` | نص | الآية التي تبدأ فيها الجملة |
| `start_position` | عدد صحيح أو null | موضع أول كلماتها في نص تلك الآية المكتوب، بدءًا من 1 |
| `end_ayah_key` | نص | الآية التي تنتهي فيها؛ مثل `start_ayah_key` إلا إذا امتدت عبر آيات |
| `end_position` | عدد صحيح أو null | موضع آخر كلماتها في نص تلك الآية المكتوب |
| `text` | نص | كلمات الجملة المكتوبة، بنص القرآن في فنار. فارغ (والموضعان `null`) إن لم تُطابَق |
| `start_ms` | عدد صحيح | بداية الجملة بالمللي ثانية من بداية `audio_url` |
| `end_ms` | عدد صحيح | نهايتها |
| `repetition_type` | نص أو null | سبب إعادة تلاوة الجملة، مثل `waqf_ibtida`. و`null` لتلاوتها الأولى |

### التكرار

قد يقف القارئ ثم يعود فيعيد كلمات قبل أن يكمل (الوقف والابتداء). تتبع التوقيتات الصوت، فتظهر تلك الكلمات **مرة أخرى، لاحقًا في القائمة**:

```json
[
  { "ayah_key": "2:255", "order": 7, "position": 7, "end_position": 7, "text": "…", "start_ms": 41200, "end_ms": 41800, "repetition_type": null },
  { "ayah_key": "2:255", "order": 8, "position": 8, "end_position": 8, "text": "…", "start_ms": 41800, "end_ms": 42500, "repetition_type": null },
  { "ayah_key": "2:255", "order": 9, "position": 7, "end_position": 7, "text": "…", "start_ms": 43100, "end_ms": 43700, "repetition_type": "waqf_ibtida" }
]
```

- **لتظليل** الكلمة على الشاشة، ميّزها بـ `ayah_key` و`position`، وظلّل كل موضع من `position` إلى `end_position`: التكرار (order 9) يظلّل الكلمة نفسها التي ظلّلها order 7.
- **لعرض النص مرة واحدة**، اعرض الآية من نص القرآن كلمةً كلمة بترتيب كتابتها، واستعمل العناصر للتظليل والانتقال فقط. فالتكرار، والكلمة الموقّتة على أجزاء (بوقف داخلها)، يشاركان كلمتهما `position`؛ والمدخل الذي يشمل عدة كلمات يمثّل كلًّا منها، من `position` إلى `end_position`؛ وقد لا يكون لكلمة عنصر أصلًا.
- **لتشغيل** كلمة، استخدم `start_ms` و`end_ms` الخاصين بها؛ وكلتا التلاوتين صالحة.

### ما ينبغي معرفته

- **الفجوات أمر طبيعي.** قد يكون بين العناصر صمت أو استعاذة أو بسملة أو نَفَس، ولا يكون أي عنصر نشطًا في تلك اللحظة.
- **قد يشمل المدخل الواحد أكثر من كلمة.** بعض القرّاء يصلون الكلمات دون وقف، فيشملها التوقيت معًا: `position` 3 و`end_position` 4. ظلّل المدى كله.
- **نادرًا ما يبقى مدخل بلا موضع.** إن تعذّرت مطابقة كلمة أو جملة موقّتة مع النص، كان موضعاها `null` و`text` فارغًا. أبقِه للتوقيت (فهو يُتلى) ولا تظلّل له شيئًا.
- **المستوى غير المتوفر يعود فارغًا لا خطأً.** إن طلبت الكلمات لسورة بلا توقيتات كلمات فستكون `words_timings` هي `[]`. افحص `timing_levels` أولًا إن أردت إخفاء الميزة.

## متابعة الصوت

القوائم الثلاث مرتّبة بترتيب التشغيل، فالعنصر المتلوّ عند الزمن `t` (بالمللي ثانية) هو **آخر عنصر قيمة `start_ms` فيه أصغر من `t` أو تساويه، بشرط أن يكون `t < end_ms`**. والبحث الثنائي يجده في خطوات قليلة ولو كانت الكلمات بالآلاف:

```js
/** العنصر المتلوّ عند `ms`، أو null قبل أول عنصر أو في فجوة. */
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

### مثال عملي: التظليل كلمة بكلمة

```js
const BASE = "{{API_BASE}}";

// `ayahTexts` يربط كل "سورة:آية" من السورة بنصها بالرسم العثماني (من نسختك).
async function playWithWords(recitationId, surahNumber, ayahTexts, container) {
  const url = `${BASE}/recitations/${recitationId}/?surah=${surahNumber}&include_words=true`;
  const { results } = await (await fetch(url, { headers: { "X-API-Key": "YOUR_API_KEY" } })).json();
  const track = results[0];
  if (!track) throw new Error("هذه السورة ليست في التلاوة");
  if (!track.timing_levels.includes("word")) throw new Error("لا توجد توقيتات كلمات لهذه السورة");

  const words = track.words_timings;
  const audio = new Audio(track.audio_url);

  // اعرض الآيات من النص بترتيب كتابتها، مميّزة بالآية والموضع. التوقيتات للتظليل والانتقال
  // فقط، فتظهر الكلمة ولو لم يكن لها توقيت.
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
        // اضغط على كلمة لتشغيلها من أول تلاوة لها.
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

يُطلَق الحدث `timeupdate` نحو أربع مرات في الثانية. لتظليل أنعم للكلمات، نفّذ البحث نفسه داخل حلقة `requestAnimationFrame` أثناء التشغيل.

### مثال عملي: مشغّل متزامن مع الآيات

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

**لتكرار آية** (للحفظ)، انتقل إلى `start_ms` الخاص بها وعد إليه كلما بلغت `currentTime * 1000` قيمة `end_ms`. والطريقة نفسها تصلح للجملة والكلمة.

## الجودات (الصيغ الصوتية)

تُنشر بعض التلاوات بأكثر من صيغة للقراءة نفسها، كتسجيل صافٍ وآخر بصدى. كل صيغة **جودة** لها `slug` ومساراتها الكاملة.

يُعيد `GET /recitations/` مصفوفة `qualities` لكل تلاوة، فتعرف القيم المتاحة قبل جلب المسارات:

```json
"qualities": [
  { "name": "الافتراضية", "slug": "default",   "is_default": true, "generated": false, "generated_from": null, "bitrate_kbps": null },
  { "name": "بصدى",       "slug": "with-echo", "is_default": false, "generated": false, "generated_from": null, "bitrate_kbps": null }
]
```

| الحقل | النوع | الوصف |
|---|---|---|
| `name` | نص | الاسم المعروض بلغة الطلب |
| `slug` | نص | القيمة التي تُمرَّر في `?quality=` |
| `is_default` | منطقي | `true` للجودة التي تُعاد عند حذف `?quality=` |
| `generated` | منطقي | `true` لنسخة أقل معدّل بت صنعها فنار من جودة أخرى |
| `generated_from` | نص أو null | للجودات المُنشأة: `slug` الجودة التي صُنعت منها |
| `bitrate_kbps` | عدد صحيح أو null | للجودات المُنشأة: معدّل بت ملفاتها بالكيلوبت في الثانية؛ `null` للجودات المرفوعة |

مرّر `?quality=` إلى `GET /recitations/{id}/` لتختار واحدة. تقبل القيمة `slug` الجودة أو **اسمها**:

```bash
# الصيغة الافتراضية للتلاوة
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/

# بالـ slug
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/?quality=with-echo

# بالاسم (مرمّزًا للرابط)؛ الأسماء العربية تعمل أيضًا
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/?quality=With%20echo
```

| الحالة | النتيجة |
|---|---|
| بلا `quality` | الجودة **الافتراضية** للتلاوة، وهي ما كانت تُعيده كل تلاوة قبل وجود الجودات، فلا تحتاج التطبيقات الحالية إلى أي تغيير. |
| `quality` يطابق `slug` | مسارات تلك الجودة وحدها بتوقيتاتها. |
| `quality` يطابق اسمًا | مثل ذلك، والمطابقة مع الاسمين العربي والإنجليزي دون تمييز حالة الأحرف. |
| `quality` لا يطابق شيئًا | `404` مع `error_name: "quality_not_found"`. |
| أُرسل المعامل القديم `?folder=` | `400` مع `error_name: "folder_param_renamed"`. استخدم `?quality=`. |
| الجودة موجودة بلا مسارات بعد | `200` مع مصفوفة `results` فارغة. |

:::tip
**فضّل الـ slug.** فهو فريد داخل التلاوة ويحدد جودة واحدة دائمًا. أما الأسماء فقد تتكرر، وعندها تُختار الافتراضية، أو الأقدم إن لم تكن إحداهما افتراضية. والـ slug موجود في مصفوفة `qualities` فلا حاجة إلى تخمينه.
:::

لأن التوقيتات تابعة للمسار، فتوقيتات كل صيغة (آيات وجمل وكلمات) تخص **تلك** الصيغة. لا تستخدم توقيتات جودة مع صوت جودة أخرى، إلا [النسخ الأخف](#النسخ-الأخف).

:::warning تغيير غير متوافق: `folder` أصبح `quality`
كان هذا المفهوم يسمى **folder**، وأُعيدت تسميته دون أسماء بديلة متوافقة، فعلى التطبيقات المكتوبة بالأسماء القديمة أن تُحدَّث:

| قبل | الآن |
|---|---|
| معامل الاستعلام `?folder=` | `?quality=` |
| مصفوفة `folders` في كل تلاوة | `qualities` |
| `error_name: "folder_not_found"` | `error_name: "quality_not_found"` |

تُرفض الطلبات التي ما زالت ترسل `?folder=` بالرمز `400` و`error_name: "folder_param_renamed"`، فيفشل التطبيق القديم بوضوح بدل أن يحصل على الجودة الافتراضية دون أن يدري.
:::

:::note
لمعظم التلاوات جودة افتراضية واحدة. ما لم تحتج صيغة بعينها، يمكنك تجاهل `quality` تمامًا.
:::

### النسخ الأخف

يستطيع الناشر أن يطلب من فنار صنع نسخ أصغر من ملفات جودة مرفوعة، بمعدّل 64 و32 كيلوبت في الثانية. كل نسخة جودة مستقلة فيها `generated: true`، و`slug` مثل `64-kbps`، و`slug` المصدر في `generated_from`، ومعدّل البت في `bitrate_kbps`:

```json
"qualities": [
  { "name": "Default", "slug": "default", "is_default": true,  "generated": false, "generated_from": null,      "bitrate_kbps": null },
  { "name": "32 kbps", "slug": "32-kbps", "is_default": false, "generated": true,  "generated_from": "default", "bitrate_kbps": 32 },
  { "name": "64 kbps", "slug": "64-kbps", "is_default": false, "generated": true,  "generated_from": "default", "bitrate_kbps": 64 }
]
```

اجلبها كأي جودة أخرى:

```bash
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?quality=64-kbps"
```

- النسخ مُعاد ترميزها من التسجيل نفسه، فتوقيتات آياتها `ayahs_timings` هي توقيتات المصدر وتطابق صوتها.
- تتبع النسخ مصدرها: كل إصدار يُنشر للمصدر ينشر نسخًا جديدة بالرقم نفسه، وإذا أُخفي المصدر أو أُلغي نشره أُخفيت نسخه كذلك.
- استعملها للاتصالات البطيئة أو المحدودة وللتنزيل دون اتصال، حين يهمّ صغر الملف أكثر من جودة الصوت.
- التلاوات التي ليست لها نسخ لا تظهر فيها جودات مُنشأة في `qualities`؛ تحقّق من وجودها قبل أن تعرض خيار "تنزيل أصغر".

## الإصدارات

لكل جودة من التلاوة إصدارات مرقّمة (`1.0`، `1.1`، `2.0`، …). الإصدار نسخة مجمّدة من ملفات الجودة الصوتية وتوقيتاتها (آيات وجمل وكلمات). يصحح الناشرون التوقيتات ويستبدلون الملفات في مسودة لا تراها التطبيقات، ولا يصل الإصدار إلى التطبيقات إلا بعد مراجعتها ونشرها. يُعيد `GET /recitations/{id}/` الإصدار المنشور. ثبّت إصدارًا إن كان تطبيقك لا يجوز أن يتغيّر حتى تقرر التحديث.

```bash
# إصدارات الجودة الافتراضية، الأحدث أولًا
curl -H "X-API-Key: YOUR_API_KEY" {{API_BASE}}/recitations/7/versions/

# إصدارات جودة أخرى
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/versions/?quality=with-echo"

# المسارات وتوقيتات الآيات كما كانت في الإصدار 1.2
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?version=1.2"

# توقيتات كلمات سورة الملك كما كانت في الإصدار 1.2
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/recitations/7/?version=1.2&surah=67&include_words=true"
```

يعرض `/versions/` الإصدارات التي نُشرت. لكل عنصر `name` (الرقم الذي تمرّره في `?version=`) و`label` و`summary` (ما تغيّر، بلغة الطلب) و`tracks_count` و`created_at`. ومع `?version=` تبقى الاستجابة بالشكل نفسه، وتشير روابط `audio_url` فيها إلى ملفات ثابتة لذلك الإصدار.

| الحالة | النتيجة |
|---|---|
| بلا `version` | مسارات الإصدار المنشور وتوقيتاتها. |
| `version` يطابق إصدارًا منشورًا من الجودة | مسارات ذلك الإصدار وتوقيتاتها. ويعمل `surah` و`include_words` و`include_sentences` بالطريقة نفسها. |
| `version` لا يطابق شيئًا | `404` مع `error_name: "version_not_found"`. |

## الأخطاء

| HTTP | `error_name` | متى |
|---|---|---|
| 400 | `validation_error` | `surah` ليس رقمًا من 1 إلى 114، أو قيمة منطقية ليست `true`/`false`، أو `page`/`page_size` خارج المدى |
| 400 | `folder_param_renamed` | أُرسل المعامل القديم `?folder=`؛ استخدم `?quality=` |
| 401 | `authentication_required` | لم يُرسَل أي مفتاح API |
| 403 | `access_denied` | تطبيق مفتاح الـ API ليس له وصول معتمد إلى هذه التلاوة المقيّدة |
| 404 | `asset_not_found` | لا توجد تلاوة منشورة بهذا المعرّف |
| 404 | `quality_not_found` | `quality` لا يطابق جودة ظاهرة |
| 404 | `version_not_found` | `version` لا يطابق إصدارًا منشورًا من الجودة |

كل خطأ يستخدم [غلاف الأخطاء الموحّد](/docs/guides/errors). اعتمد على `error_name` لا على نص الرسالة.

## التخزين المؤقت والأداء

- تُرسَل الاستجابات مع `Cache-Control: private, max-age=300` للتلاوات المفتوحة و`private, no-cache` للمقيّدة. خزّنها في تطبيقك أيضًا: لا تتغير توقيتات المسار إلا حين ينشر الناشر إصدارًا جديدًا.
- لكيلا ترى تغييرًا لم تختره، ثبّت [`version`](#الإصدارات).
- اطلب ما تعرضه فقط: `surah=` للسورة التي تُشغَّل، و`include_words` أو `include_sentences` للمستوى الذي تستخدمه شاشتك فقط.
- كل قيمة `*_ms` منسوبة إلى `audio_url` لمسارها. لا تخلط توقيتات [جودة](#الجودات-الصيغ-الصوتية) أو إصدار بصوت آخر.

## مرجع سريع

لمولّدات الشيفرة والمساعدات الذكية: الشكل الكامل لطلب `GET /recitations/{id}/` واستجابته.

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

**انظر أيضًا:** [تضمين الكائنات المرتبطة](/docs/guides/related-resources) · [البحث والتصفية والترتيب](/docs/guides/search-filter-order) · [معالجة الأخطاء](/docs/guides/errors) · [مرجع الـ API](/docs/reference/api/)
