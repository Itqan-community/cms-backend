# B25 Developer dashboard: design

Date: 2026-12-22. Roadmap item B25 (workspace `TODO.md`), absorbing B20 ("My reports") and B21
(issue email links). Backend `feat/developer-dashboard`, frontend `feat/developer-dashboard`.

## Intent

A developer (any signed-in Fanar user who consumes content) has their account spread over
`/account/profile`, `/account/api-keys`, `/account/usage`, per-asset access hints on the gallery and
issue-report emails they cannot answer. They cannot see in one place what they have access to, what
is waiting on a publisher, why a request was rejected, what happened to the reports they filed,
whether their integration is healthy, or what to do next when they are new.

The dashboard is the developer's home: it answers "where do I stand, and is anything waiting for
me?" at a glance, and links to the full pages for each area.

## Research summary

Comparable services (research 2026-12-22): Hugging Face gated access (pending / accepted / rejected
with a reason, auto or manual approval: the closest match to our model), Mapbox (tokens + usage per
token), Stripe Workbench (overview, API keys widget, errors with links to failing requests), Twilio
(debugger of recent errors), Anthropic/OpenAI consoles (usage by key, limits), Unsplash/Spotify
(demo-to-production approval), Quran Foundation (developer console, permission requests with
review). Quran-domain APIs offer little beyond credentials; a usage and health view is a
differentiator, and so are alerts about assets you depend on and your own issue reports, which no
service surveyed shows prominently.

Anti-patterns we avoid: opaque approvals (no status or reason), silent changes to what you depend
on, key lists without created / last-used dates, and one long scroll of equal-weight widgets
(things that need action go first).

## Goals

1. One page, `/account`, that shows first what needs the developer's attention, then a getting
   started checklist (until done), headline numbers, their access, their reports, their keys,
   their usage and their recent failed requests.
2. Their access requests and grants, with the publisher's rejection reason (stored today, never
   shown) and "a new version came out" for assets they hold.
3. Their issue reports with the thread, and a reply box (B20). The reply emails the publisher's
   members who may answer reports. Report emails link to the report page (B21).
4. API keys show when each was last used (the page already has the column; the API never filled
   it).
5. Failed requests from their apps in the last 7 days (recorded today, never reported).

## Non-goals

- Notification inbox / email preferences, webhooks, quotas or rate-limit meters, billing, teams,
  per-key permissions, data export. Logged as follow-ups.
- No change to how access is requested or decided. A rejected developer can already request again
  from the asset page; the dashboard links there.
- No new usage charts: the dashboard reuses the existing developer usage endpoints and links to
  `/account/usage` for the full report.

## Anti-goals

- Leaking publisher-side data: the reporter sees the publisher's name on replies, never a member's
  name or email; a developer never sees another user's requests or reports.
- A slow home page: the dashboard's own endpoint runs a fixed number of queries, whatever the
  number of keys, requests or reports.
- Reading raw traffic events without a bound: the failed-requests card reads 7 days through the
  `(app_id, occurred_at)` index.

## Constraints

- Backend rules (`.agents/rules/cms-backend.mdc`): cms_api (`apps/*/api/internal/`) reads go
  Service -> Repository; `ItqanError` with localized messages and typed `NinjaErrorResponse`;
  Arabic translations complete; AAA tests on `BaseTestCase`; docs updated (`docs/ARCHITECTURE.md`).
- Consumer availability rules: the access list shows assets the developer holds even if the asset
  later left the gallery (it is their history), but "new version" uses `Asset.get_published_version`
  so it never announces an unpublished version.
- Frontend: ITQAN DS is not in the Angular app yet (B37 is planned, not merged). Like B38/B39
  (question 193), the new pages use the app's current tokens and follow the DS rules: radius-md for
  controls, radius-xl for containers, the 4px spacing grid, a status is a dot plus a word, logical
  CSS properties, Western digits, no letter-spacing. Built so B37 can swap classes without
  restructuring. Backend error messages shown (one toast). EN + AR, light + dark, RTL.

## Approaches considered

1. **One aggregate endpoint for the dashboard + list endpoints for the full pages (chosen).**
   `GET developers/dashboard/` returns everything above the fold in one response with a fixed
   query count; `developers/access/` and `developers/issue-reports/` serve the full pages.
   The usage sparkline calls the existing `developers/usage/timeseries/`. Fast first paint, one
   loading state, and each full page stays a plain paginated list.
2. A widget per endpoint (6-7 calls on load). Simpler endpoints, but many round-trips at ~300 ms
   each on staging/prod (see staging latency profile) and many loading states.
3. Frontend-only dashboard over existing endpoints. Not possible: there is no endpoint for "my
   requests", "my reports", rejection reasons, last-used or failed requests.

## Design

### Backend (cms_api, mounted at `/cms-api/`, signed-in user only)

All under a new module in `apps/users/api/internal/` (dashboard) and `apps/content/api/internal/`
(access, issue reports), each with a Service and Repository.

`GET developers/dashboard/`
- `counts`: `assets_with_access` (active grants), `pending_requests`, `open_reports`
  (pending + under_review), `active_keys` (not revoked, not expired).
- `checklist`: `profile_completed`, `has_api_key`, `has_access` (any approved request),
  `made_api_call` (any counted traffic from the user's apps, ever, via `TrafficDaily`),
  `installed_with_cli` (any `cli_install`/`cli_update` from the user's apps).
- `attention`: up to 10 items, newest first, each `{type, created_at, ...}`:
  - `access_rejected`: rejected in the last 30 days, with asset and `rejection_reason`.
  - `report_reply`: an open report whose latest comment is not the reporter's.
  - `key_expiring`: an active key expiring within 14 days; `key_expired`: expired, not revoked.
  - `asset_updated`: an asset the user holds whose published version was published after the
    grant and within the last 30 days (from `AssetVersion` publish dates). Open-access assets need
    no grant: one the user's apps requested through their key (API calls or quran-pm installs, from
    the hourly rollup; tagged file downloads don't count, as anyone can set the tag) counts from the end of that first request's hour (the rollup keeps no finer time); with
    both, the earlier date wins. The new-version email goes to the same people: grant holders,
    plus, on open assets, owners of apps that used it while the version is still the one served.
- `recent_access`: latest 5 requests (same shape as the access list). Each access row carries
  `install_name`, so an approved row shows `quran-pm add <install_name>` when the CLI can install it
  (null when the asset has no SemVer-named version, which quran-pm cannot resolve).
- `recent_reports`: latest 5 reports (same shape as the report list).
- `keys`: the user's keys `{id, name, revoked, expiry_date, created, app_slug, last_used_at}`.
- `failed_requests`: last 7 days from `TrafficEvent` for the user's apps, `status_class` in
  client_error / server_error, not bots, API calls and quran-pm installs only (file requests name
  their app by a public tag): `total` and top 5 `{endpoint, status_class, count,
  last_seen_at}`.

`GET developers/access/?status=` (paginated, newest first): `{id, status, intended_use, purpose,
created_at, decided_at, rejection_reason (rejected only), asset {id, name, category, publisher
name, thumbnail}, access {granted_at, expires_at, is_active, effective_license} | null,
latest_version {name, published_at} | null, updated_since_grant}`.

`GET developers/issue-reports/?status=` (paginated, newest activity first): `{id, status,
description (truncated), context_label, created_at, last_activity_at, comment_count,
awaiting_reply, asset {id, name, category, publisher name}}`.

`GET developers/issue-reports/{id}/`: the report plus `comments [{id, body, created_at,
is_mine, author_label}]`. `author_label` is nullable: `null` for the reporter's own comments
(`is_mine` true; the UI shows "You"), "Fanar" (translated, "فنار") for staff who are not members
of the asset's publisher in any status, and the publisher's name for everyone else, staff members
of the publisher included. A staff account that has left the publisher shows "Fanar", since
removal deletes the membership. 404 `report_not_found` for anyone else's report.

`POST developers/issue-reports/{id}/comments/` `{body}`: reuses `IssueReportService.add_comment`
(same `comment_empty` / `comment_too_long` errors); 409 `report_closed` when the report is
resolved or dismissed, checked under a row lock with the insert. After commit, emails the active
members of the asset's publisher who hold `portal_reply_issue_reports` by any grant, one task per
address with its own retries (falls back to the publisher's `contact_email` when none, unless that is
the reporter's address), with a link to `/admin/issues/{id}`. Each send checks the address is still a
recipient. Never emails the reporter about their own reply (already the case).

`GET api-keys/` gains `last_used_at` (latest `TrafficHourly.hour` per key's app, falling back to
`TrafficDaily.day`), one query for all keys.

Email links (B21): the status-change and comment emails to a reporter with an account link to
`FRONTEND_BASE_URL/account/reports/{id}`. App end users (no account) get no link, as today.

### Frontend

Routes (lazy, `authGuard`): `/account` (dashboard), `/account/access`, `/account/reports`,
`/account/reports/:id`. The header avatar and the profile page link to `/account`; the dashboard
links to profile, keys, usage, security.

Dashboard layout, top to bottom:

```
Developer dashboard                         [Browse assets] [Create API key]
Welcome back, Abdullah

Needs your attention (only when there is something)
  * Rejected: Mushaf Madinah - "Commercial use is not allowed"   [See request]
  * New reply on your report for Tafsir Al-Sa'di                 [Open report]
  * Key "prod-app" expires in 5 days                             [Manage keys]

Get started (until all done)   [x] Complete your profile  [x] Create an API key
                               [ ] Get access to an asset [ ] Make your first API call
                               [ ] Install an asset with quran-pm

[Calls, last 30 days 12,430 +8%] [Assets you can use 6] [Pending requests 1] [Open reports 2]

My access (5 latest)            View all  | My reports (5 latest)           View all
  * Approved  Mushaf Hafs  v2.1 new       |   * Under review  Tafsir ... 2 replies
  * Pending   Recitation Alafasy          |   * Resolved      Translation ...

API keys                    Manage      | Usage, last 30 days            Full report
  prod-app  last used 2 hours ago       |   sparkline + top 3 assets
  test      never used                  |
Failed requests, last 7 days: 23  (top endpoints with status class and last seen)
Account security: two-factor on/off, link to sessions
```

Full pages: `/account/access` (status filter, list rows with status chip, reason, license, CLI
install command `quran-pm install <slug>` for approved assets, "Request again" link to the asset
page for rejected), `/account/reports` (status filter, list), `/account/reports/:id` (report,
context, status, thread, reply box hidden when closed).

Empty states teach: no access -> "Browse the catalog", no keys -> "Create a key", no reports ->
explain that reports are filed from an asset page.

## Calls made (for review)

- The dashboard lives at `/account` and becomes the avatar's target; profile stays at
  `/account/profile`.
- B20 and B21 are delivered here, since "my reports" is half of B25.
- Reporter's view shows the publisher's name, not member names.
- Replies are blocked on resolved/dismissed reports (409 `report_closed`).
- Reply emails go to publisher members with `portal_reply_issue_reports`, fallback contact email.
- At most one reply email per report every 10 minutes; later replies in that window are only shown in the portal.
- "Last used" is hourly precision from rollups, not exact.
- Failed requests use the raw events, 7 days, top 5 endpoints; status class only (the events do
  not keep the exact code).
- The design follows ITQAN DS rules on the app's current tokens until B37 lands.

Settled after the builder check (2026-12-22):

- "New version" = `asset.get_published_version()` (default language) has `first_published_at`
  after the grant's `granted_at` and within 30 days. Rolling back to an older version does not
  announce anything (its `first_published_at` is older); accepted.
- "The user's apps" = `UsageApp.user == user`, so apps whose key was deleted keep their history.
- Last used, first API call and failed requests only see requests that carry the app's slug
  (`?c=` on files, the app header on API calls). The UI says so in one line under the cards:
  "Counts requests made with your API keys."
- `made_api_call` counts successful calls only (rollups), like the usage report.
- Reporter links: today the status email links to `/issues/{id}`, which is the publisher's admin
  route (`/admin/issues/:id`) and a reporter cannot open it. Reporters with an account now get
  `/account/reports/{id}` in both the status and comment emails. Publisher members get
  `/admin/issues/{id}` in the new "the reporter replied" email.
- `report_closed` is checked only on the developer endpoint; the portal keeps letting publishers
  comment on closed reports.
- A rejection shows under "Needs your attention" only while it is the latest request for that
  asset (a later request clears it).
- Grants with `expires_at` in the past show as "Expired" in the access list (nothing sets
  `expires_at` today, so this is future-proofing only); no attention item.
- `profile_completed` = the existing `Developer.profile_completed` flag.

## Left to the builder

Component split, exact copy (EN + AR), file layout inside the existing feature folders, test
fixtures, and whether the sparkline reuses `app-usage-chart` or a lighter inline SVG.
