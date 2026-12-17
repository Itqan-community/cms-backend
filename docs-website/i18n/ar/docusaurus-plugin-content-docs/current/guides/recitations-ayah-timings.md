---
sidebar_position: 5
title: التلاوات وتوقيتات الآيات
description: كيفية جلب مسارات صوت التلاوة ومزامنة توقيتات الآيات لتشغيل الوسائط.
---

# التلاوات وتوقيتات الآيات

زامن الصوت مع النص على مستوى الآية.

## نموذج البيانات

```
التلاوة (GET /recitations/)
  └─ مسارات السور (GET /recitations/{id}/)
       └─ توقيتات الآيات (مدمجة في كل مسار)
  └─ الجودة  (?quality=<slug>)
```

**التلاوة** هي قراءة مسجلة كاملة لقارئ محدد برواية/قراءة محددة. لكل تلاوة مسار سورة واحد أو أكثر — واحد لكل سورة من سور القرآن الكريم. يحمل كل مسار مصفوفة مدمجة من **توقيتات الآيات** التي تُعيّن الآيات الفردية إلى إزاحات المللي ثانية داخل الملف الصوتي.

وقد تُنشر التلاوة بأكثر من **جودة**: أداءات بديلة للقراءة نفسها، كتسجيل صافٍ وآخر بصدى، أو نسخ أخف حجمًا يصنعها فنار من التسجيل. لكل جودة مساراتها الكاملة وتوقيتاتها الخاصة. انظر [الجودات](#الجودات).

## قائمة التلاوات

`GET /recitations/` يُعيد بيانات وصفية لجميع التلاوات المتاحة.

```bash
curl {{API_BASE}}/recitations/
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
        { "name": "الافتراضية", "slug": "default", "is_default": true, "generated": false, "generated_from": null, "bitrate_kbps": null }
      ],
      "timing_level": "ayah"
    }
  ]
}
```

`surahs_count` يُخبرك بعدد مسارات السور المتاحة لهذه التلاوة، محسوبًا من جودتها الافتراضية. و`qualities` تسرد الجودات المنشورة لهذه التلاوة، والافتراضية أولًا؛ استخدم `slug` الجودة قيمةً لـ`?quality=` عند جلب المسارات (انظر [الجودات](#الجودات)). راجع [تضمين الكائنات المرتبطة](/docs/guides/related-resources) لفهم كيفية عمل كائنات `publisher` و`reciter` و`riwayah` و`qiraah` المدمجة.

`timing_level` هو أدق مستوى توقيت في التلاوة: `ayah` أو `word` أو `sentence`، أو `null` إن لم تكن لها توقيتات. لا يُعاد اليوم إلا `ayah`، أما `word` و`sentence` فمحجوزان لتوقيتات أدق.

## جلب مسارات السور وتوقيتات الآيات

`GET /recitations/{id}/` يُعيد قائمة مسارات السور لتلاوة معينة. يتضمن كل مسار URL الصوت والمصفوفة الكاملة لبيانات توقيت كل آية.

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
        { "ayah_key": "1:7", "start_ms": 36000, "end_ms": 47000, "duration_ms": 11000 }
      ]
    }
  ]
}
```

### حقول مسار السورة

| الحقل | النوع | الوصف |
|---|---|---|
| `surah_number` | صحيح | رقم السورة في القرآن (1–114) |
| `surah_name` | نص | الاسم العربي للسورة |
| `surah_name_en` | نص | الاسم المُترجَم إلى الإنجليزية |
| `audio_url` | نص | رابط مباشر لملف MP3 الصوتي |
| `duration_ms` | صحيح | مدة المسار الكاملة بالمللي ثانية |
| `size_bytes` | صحيح | حجم الملف الصوتي بالبايت |
| `revelation_order` | صحيح | ترتيب النزول (1–114) |
| `revelation_place` | نص | `"Makkah"` أو `"Madinah"` |
| `ayahs_count` | صحيح | عدد الآيات في هذه السورة |
| `generated` | منطقي | `true` إذا كان الملف نسخة أقل معدّل بت صنعها فنار من جودة أخرى. انظر [النسخ الأخف](#النسخ-الأخف) |
| `bitrate_kbps` | صحيح أو null | معدّل بت الملف بالكيلوبت في الثانية؛ `null` إلى أن يُقاس الملف |
| `sha256` | نص أو null | بصمة SHA-256 للملف (hex) للتحقق من التنزيل؛ `null` إلى أن يُقاس |
| `sample_rate_hz` | صحيح أو null | معدّل العيّنات بالهرتز؛ `null` إلى أن يُقاس |
| `channels` | صحيح أو null | عدد القنوات الصوتية؛ `null` إلى أن يُقاس |
| `ayahs_timings` | مصفوفة | إدخالات التوقيت لكل آية (انظر أدناه) |

### حقول توقيت الآية

| الحقل | النوع | الوصف |
|---|---|---|
| `ayah_key` | نص | `"سورة:آية"` — مثلاً `"2:255"` لآية الكرسي |
| `start_ms` | صحيح | إزاحة بداية الآية بالمللي ثانية من بداية المسار |
| `end_ms` | صحيح | إزاحة نهاية الآية بالمللي ثانية |
| `duration_ms` | صحيح | `end_ms - start_ms` |

التوقيتات داخل المسار مُرتَّبة حسب `ayah_key` (رقم السورة أولاً، ثم رقم الآية).

## الجودات

تُنشر بعض التلاوات بأكثر من أداء للقراءة نفسها، كتسجيل صافٍ وآخر بصدى. كل أداء **جودة** لها `slug` ومساراتها الكاملة. يُعيد `GET /recitations/` مصفوفة `qualities` لكل تلاوة:

| الحقل | النوع | الوصف |
|---|---|---|
| `name` | نص | الاسم المعروض بلغة الطلب |
| `slug` | نص | القيمة التي تُمرَّر في `?quality=` |
| `is_default` | منطقي | `true` للجودة التي تُعاد عند حذف `?quality=` |
| `generated` | منطقي | `true` لنسخة أقل معدّل بت صنعها فنار من جودة أخرى |
| `generated_from` | نص أو null | للجودات المُنشأة: `slug` الجودة التي صُنعت منها |
| `bitrate_kbps` | صحيح أو null | للجودات المُنشأة: معدّل بت ملفاتها بالكيلوبت في الثانية؛ `null` للجودات المرفوعة |

مرِّر `?quality=` إلى `GET /recitations/{id}/` لاختيار جودة، بالـ`slug` (الأفضل، لأنه فريد داخل التلاوة) أو بالاسم العربي أو الإنجليزي:

```bash
# الجودة الافتراضية
curl {{API_BASE}}/recitations/7/

# بالـ slug
curl {{API_BASE}}/recitations/7/?quality=with-echo
```

| الحالة | النتيجة |
|---|---|
| حذف `quality` | مسارات الجودة **الافتراضية**، فلا تحتاج التكاملات القائمة إلى أي تغيير. |
| `quality` يطابق slug أو اسمًا | مسارات تلك الجودة بتوقيتاتها. |
| `quality` لا يطابق شيئًا | `404` مع `error_name: "quality_not_found"`. |
| إرسال المعامل القديم `?folder=` | `400` مع `error_name: "folder_param_renamed"`. استخدم `?quality=`. |
| الجودة موجودة بلا مسارات بعد | `200` مع `results` فارغة. |

التوقيتات تتبع المسار، فلا تستخدم توقيتات جودة مع صوت جودة أخرى، إلا النسخ الأخف أدناه.

### النسخ الأخف

يستطيع الناشر أن يطلب من فنار صنع نسخ أصغر من ملفات جودة مرفوعة، بمعدّل 64 و32 كيلوبت في الثانية. كل نسخة جودة مستقلة فيها `generated: true`، و`slug` مثل `64-kbps`، و`slug` المصدر في `generated_from`، ومعدّل البت في `bitrate_kbps`:

```json
"qualities": [
  { "name": "Default", "slug": "default", "is_default": true,  "generated": false, "generated_from": null,      "bitrate_kbps": null },
  { "name": "32 kbps", "slug": "32-kbps", "is_default": false, "generated": true,  "generated_from": "default", "bitrate_kbps": 32 },
  { "name": "64 kbps", "slug": "64-kbps", "is_default": false, "generated": true,  "generated_from": "default", "bitrate_kbps": 64 }
]
```

```bash
curl "{{API_BASE}}/recitations/7/?quality=64-kbps"
```

- النسخ مُعاد ترميزها من التسجيل نفسه، فتوقيتات آياتها هي توقيتات المصدر وتطابق صوتها.
- تتبع النسخ مصدرها: كل إصدار يُنشر للمصدر ينشر نسخًا جديدة بالرقم نفسه، وإذا أُخفي المصدر أو أُلغي نشره أُخفيت نسخه كذلك.
- استعملها للاتصالات البطيئة أو المحدودة وللتنزيل دون اتصال، حين يهمّ صغر الملف أكثر من جودة الصوت.
- التلاوات التي ليست لها نسخ لا تظهر فيها جودات مُنشأة في `qualities`؛ تحقّق من وجودها قبل أن تعرض خيار "تنزيل أصغر".

## الإصدارات

لكل جودة إصدارات مرقّمة (`1.0` و`1.1` و`2.0`…). الإصدار نسخة مجمّدة من ملفات الجودة الصوتية وتوقيتات آياتها. يصحّح الناشر التوقيتات ويستبدل الملفات في مسودة لا تراها التطبيقات، ولا يصل الإصدار إلى التطبيقات إلا بعد مراجعته ونشره. يُعيد `GET /recitations/{id}/` الإصدار المنشور. ثبّت إصدارًا إذا كان تطبيقك يجب ألا يتغير حتى تقرر التحديث.

```bash
# إصدارات الجودة الافتراضية، الأحدث أولًا
curl {{API_BASE}}/recitations/7/versions/

# إصدارات جودة أخرى
curl "{{API_BASE}}/recitations/7/versions/?quality=with-echo"

# المسارات والتوقيتات كما كانت في الإصدار 1.2
curl "{{API_BASE}}/recitations/7/?version=1.2"
```

تسرد `/versions/` الإصدارات المنشورة. لكل إدخال `name` (الرقم الذي يُمرَّر في `?version=`) و`label` و`summary` (ما تغيّر، بلغة الطلب) و`tracks_count` و`created_at`. ومع `?version=` تأتي الاستجابة بالشكل نفسه، وتشير روابط `audio_url` فيها إلى ملفات ثابتة لذلك الإصدار.

| الحالة | النتيجة |
|---|---|
| حذف `version` | مسارات الإصدار المنشور وتوقيتاته. |
| `version` يطابق إصدارًا منشورًا للجودة | مسارات ذلك الإصدار وتوقيتاته. |
| `version` لا يطابق شيئًا | `404` مع `error_name: "version_not_found"`. |

## مثال عملي: مشغّل متزامن مع الآيات

الكود الوهمي التالي يُظهر كيفية بناء مشغّل تلاوة يُبرز الآية النشطة أثناء التشغيل.

```js
const BASE = "{{API_BASE}}";

async function buildPlayer(recitationId, surahNumber) {
  // 1. جلب مسارات السور
  const resp = await fetch(`${BASE}/recitations/${recitationId}/`);
  const { results: tracks } = await resp.json();

  const track = tracks.find(t => t.surah_number === surahNumber);
  if (!track) throw new Error("السورة غير موجودة في هذه التلاوة");

  // 2. تحميل الصوت
  const audio = new Audio(track.audio_url);
  const timings = track.ayahs_timings; // مُرتَّبة مسبقاً

  // 3. عند كل تحديث للوقت، ابحث عن الآية النشطة
  audio.addEventListener("timeupdate", () => {
    const posMs = audio.currentTime * 1000;
    const active = timings.findLast(t => t.start_ms <= posMs);
    if (!active) return;

    // 4. أبرز الآية النشطة في واجهتك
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

**انظر أيضاً:** [تضمين الكائنات المرتبطة](/docs/guides/related-resources) · [البحث والتصفية والترتيب](/docs/guides/search-filter-order) · [مرجع الـ API](/docs/reference/api/)
