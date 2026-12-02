---
sidebar_position: 9
title: Reporting Issues
description: Add a "report a mistake" button to your app; reports reach the asset's publisher.
---

# Reporting Issues

When your users spot a mistake in an asset (a recitation that cuts off, a typo in a translation, a misprinted mushaf page), you can send it to the asset's publisher with `POST /issue-reports/`. The report shows up in the publisher's portal, marked as sent by your app, next to the reports made on Fanar.

Your users don't need a Fanar account. Your app is the sender, so the call needs your **API key** (`X-API-Key`); without one it returns `401 authentication_required`.

## Sending a report

```bash
curl -X POST {{API_BASE}}/issue-reports/ \
  -H "X-API-Key: $ITQAN_API_KEY" \
  -H "X-External-User-Id: user-8f3a" \
  -H "Content-Type: application/json" \
  -d '{
    "asset_slug": "mishari-alafasy-hafs",
    "description": "The recitation of this ayah stops before its last word.",
    "context": {"surah": 2, "ayah": 255},
    "contact_email": "listener@example.com"
  }'
```

| Field | Required | Description |
|---|---|---|
| `asset_id` or `asset_slug` | one of them | The asset, by its id (as the recitations API returns it) or its slug (as the package registry names it). Send exactly one. |
| `description` | yes | What is wrong, 10–2000 characters. HTML tags are removed. |
| `context` | depends on the asset | Where the mistake is. See [Locations](#locations). |
| `contact_email` | no | An address your user chose to leave for replies. See [Replies](#replies). |

The answer is `201` with the stored report:

```json
{
  "id": 412,
  "asset_id": 31,
  "asset_slug": "mishari-alafasy-hafs",
  "description": "The recitation of this ayah stops before its last word.",
  "context": {"surah": 2, "ayah": 255},
  "context_label": "Al-Baqarah 2:255",
  "status": "pending",
  "created": true,
  "created_at": "2026-12-02T10:15:00Z"
}
```

`context_label` follows `Accept-Language`, so you can show it back to your user.

### Resends

If your app sends the same report again (same asset, description, location and contact address) within a day while the first is still pending, you get that first report back with `200` and `"created": false`. A retried request or a double tap won't reach the publisher as two issues.

## Locations

The `context` your report needs depends on the asset's category:

| Asset | `context` |
|---|---|
| Recitation | `{"surah": 2, "ayah": 255}` |
| Tafsir or translation by ayah | `{"surah": 2, "ayah": 255}` |
| Text by word | `{"surah": 2, "ayah": 255, "word": 3}`, where `word` is the word's position in the ayah, from 1 |
| Text by page, mushaf | `{"page": 12}` |
| Font | `{"page": 12}`, `{"glyph": "ﭑ"}` or both |
| Anything else | none (leave it out or send `null`) |

A missing or out-of-range location returns `400 invalid_issue_context`, with a message you can show your user.

## Replies

The publisher may reply to a report or change its status. When your user left a `contact_email`, those replies and status changes are emailed to that address, in a message that names your app. The publisher never sees the address. Without one, the report still reaches the publisher, but your user hears nothing back.

Only send an address your user typed in for this purpose, with their consent. An address that isn't valid returns `400 invalid_contact_email`.

## Access

Reports follow the same access rules as the asset's content. For a restricted asset, your app needs an approved access request (`403 access_denied` otherwise). An asset that doesn't exist or isn't offered to consumers returns `404 asset_not_found`.

## Rate limits

Besides the API-wide limits, reports have two budgets of their own. Going over either returns `429 throttled`:

- **Per app:** 300 reports an hour.
- **Per user of your app:** 10 reports an hour. Your user is the [`X-External-User-Id`](/docs/getting-started/authentication) header when you send it, else the caller's IP address. If you relay reports from your own server, send `X-External-User-Id` with each one, or all your users share one budget.

## Errors

| HTTP | `error_name` | When |
|---|---|---|
| 400 | `validation_error` | Both or neither of `asset_id` and `asset_slug`, or a field of the wrong type |
| 400 | `description_too_short` / `description_too_long` | The description is under 10 or over 2000 characters after removing HTML |
| 400 | `invalid_issue_context` | The location is missing, incomplete or doesn't fit the asset |
| 400 | `invalid_contact_email` | `contact_email` isn't a valid address |
| 401 | `authentication_required` | No API key |
| 401 | `invalid_api_key` | The key doesn't exist, was revoked or has expired |
| 403 | `access_denied` | A restricted asset without approved access |
| 404 | `asset_not_found` | No such asset, or it isn't offered to consumers |
| 429 | `throttled` | Over a rate limit |
