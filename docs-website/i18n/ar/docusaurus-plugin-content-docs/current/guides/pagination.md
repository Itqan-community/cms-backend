---
sidebar_position: 3
title: التصفيح
description: كيفية التنقل بين مجموعات النتائج الكبيرة باستخدام معاملَي page و page_size.
---

# التصفيح

## المعاملات

| المعامل | النوع | الافتراضي | الحد الأقصى |
|---|---|---|---|
| `page` | صحيح (يبدأ من 1) | `1` | — |
| `page_size` | صحيح | `20` | `1000` |

كلا المعاملين اختياريان. حذفهما يُعيد أول 20 نتيجة. القيم التي تتجاوز 1000 لـ `page_size` تُخفَّض بصمت إلى 1000.

## التنقل بين الصفحات

استخدم `count` من [غلاف الاستجابة](/docs/guides/response-structure) لتحديد عدد الصفحات، ثم زد `page` حتى تحصل على جميع السجلات.

import Tabs from '@theme/Tabs';
import TabItem from '@theme/TabItem';

<Tabs groupId="language">
<TabItem value="curl" label="curl">

```bash
# الصفحة الأولى
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/reciters/?page=1&page_size=10"

# الصفحة الثانية
curl -H "X-API-Key: YOUR_API_KEY" "{{API_BASE}}/reciters/?page=2&page_size=10"
```

</TabItem>
<TabItem value="python" label="Python">

```python
import urllib.request, urllib.parse, json

BASE = "{{API_BASE}}"
PAGE_SIZE = 50

def fetch_all_reciters():
    results = []
    page = 1
    while True:
        params = urllib.parse.urlencode({"page": page, "page_size": PAGE_SIZE})
        url = f"{BASE}/reciters/?{params}"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"X-API-Key": "YOUR_API_KEY"})) as resp:
            body = json.load(resp)
        results.extend(body["results"])
        if len(results) >= body["count"]:
            break
        page += 1
    return results
```

</TabItem>
<TabItem value="js" label="JavaScript">

```js
const BASE = "{{API_BASE}}";
const PAGE_SIZE = 50;

async function fetchAllReciters() {
  const results = [];
  let page = 1;
  while (true) {
    const resp = await fetch(`${BASE}/reciters/?page=${page}&page_size=${PAGE_SIZE}`, { headers: { "X-API-Key": "YOUR_API_KEY" } });
    const { count, results: items } = await resp.json();
    results.push(...items);
    if (results.length >= count) break;
    page++;
  }
  return results;
}
```

</TabItem>
</Tabs>

---

**انظر أيضاً:** [هيكل الاستجابة](/docs/guides/response-structure) · [البحث والتصفية والترتيب](/docs/guides/search-filter-order) · [معالجة الأخطاء](/docs/guides/errors)
