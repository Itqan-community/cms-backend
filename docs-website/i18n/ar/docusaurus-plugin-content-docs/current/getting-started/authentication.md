---
sidebar_position: 2
---

# المصادقة

كل طلب إلى واجهات فنار يحتاج **مفتاح API** يُعرّف بتطبيقك. الطلب دون مفتاح يُرفض بـ `401 authentication_required`.

> **تتصل الآن دون مفتاح؟** عدد قليل من التطبيقات التي كانت تفعل ذلك قبل أن يصبح المفتاح إلزاميًا يمكنها الاستمرار حتى **28 فبراير 2027** (بالتوقيت العالمي). ومن 1 مارس 2027 يحتاج كل طلب مفتاحًا، فأنشئ مفتاحك وحدّث تطبيقك قبل ذلك.

## احصل على مفتاح API

1. سجّل الدخول إلى مكتبة الأصول على **[fanar.itqan.dev](https://fanar.itqan.dev)**.
2. افتح إعدادات حسابك وانتقل إلى **مفاتيح API**.
3. أنشئ مفتاحًا، وأعطه اسمًا وصفيًا (مثل `my-recitation-app`)، وانسخه.

> **خزّنه بأمان.** تعامل مع المفتاح كأنه كلمة مرور — احفظه في متغيّر بيئة أو مدير أسرار، ولا تضعه أبدًا في نظام التحكم بالمصادر أو في كود يعمل على جهة العميل.

## أرسل المفتاح

مرّر مفتاحك في كل طلب عبر ترويسة `X-API-Key`:

import Tabs from '@theme/Tabs';
import TabItem from '@theme/TabItem';

<Tabs groupId="language">
<TabItem value="curl" label="curl">

```bash
curl {{API_BASE}}/reciters/ \
  -H "X-API-Key: YOUR_API_KEY"
```

</TabItem>
<TabItem value="python" label="Python">

```python
import urllib.request
import json

req = urllib.request.Request(
    "{{API_BASE}}/reciters/",
    headers={"X-API-Key": "YOUR_API_KEY"},
)
with urllib.request.urlopen(req) as resp:
    data = json.load(resp)

print(f"إجمالي القراء: {data['count']}")
```

</TabItem>
<TabItem value="js" label="JavaScript">

```js
const resp = await fetch("{{API_BASE}}/reciters/", {
  headers: { "X-API-Key": "YOUR_API_KEY" },
});
const { count, results } = await resp.json();

console.log(`إجمالي القراء: ${count}`);
```

</TabItem>
</Tabs>

## تطبيقك في الاستجابات

تحمل الاستجابات للطلبات المرسلة بمفتاح API ترويسة `X-Fanar-App` فيها الاسم المختصر العام لتطبيقك، وتُضاف إلى روابط الصوت والملفات المعاملة `c=<slug>`. أبقِ هذه المعاملة عند تشغيل الملفات أو تنزيلها: فبها يرى الناشرون أن محتواهم مستخدم في تطبيقك. ويمكنك تغيير الاسم المختصر من صفحة **مفاتيح API**.

كان اسم `X-Fanar-App` من قبل `X-Itqan-App`. وما زالت الاستجابات تحمل `X-Itqan-App` بالقيمة نفسها حالياً، لكنها مُهمَلة: اقرأ `X-Fanar-App`.

## الأخطاء

أخطاء المفتاح تأتي بـ[صيغة الأخطاء الموحدة](/docs/guides/errors):

| الحالة | `error_name` | المعنى | الحل |
|--------|--------------|--------|------|
| `401 Unauthorized` | `invalid_api_key` | ترويسة `X-API-Key` موجودة، لكن المفتاح غير موجود أو أُلغي أو انتهت صلاحيته | أنشئ مفتاحاً جديداً في مكتبة الأصول |
| `401 Unauthorized` | `authentication_required` | لم يُرسل أي مفتاح | أضف ترويسة `X-API-Key` صالحة |
| `403 Forbidden` | `access_denied` | المفتاح صالح لكن حسابه لا يملك صلاحية الوصول إلى هذا المورد | اطلب الوصول إلى الأصل من مكتبة الأصول |

المفتاح المُرسل يُتحقق منه دائماً، حتى للتطبيقات التي ما زال يُسمح لها بالاتصال دون مفتاح.

الاستثناء الوحيد هو رابط `download_url` الذي تعيده `/packages/resolve/…`: يعمل دون الترويسة لمدة ساعة. اطلب الحزمة مجدداً للحصول على رابط جديد.

---

**انظر أيضاً:** [البداية السريعة](/docs/getting-started/quickstart) · [معالجة الأخطاء](/docs/guides/errors)
