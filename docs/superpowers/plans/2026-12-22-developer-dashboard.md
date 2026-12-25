# B25 Developer dashboard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A developer home at `/account` showing what needs attention, a getting-started checklist,
headline numbers, their access (with rejection reasons and new versions), their issue reports
(with a reply thread: B20), their keys (with last use), usage and recent failed requests.

**Architecture:** Backend adds user-scoped cms_api endpoints (`/cms-api/developers/...`) through
Service -> Repository, one aggregate `developers/dashboard/` with a fixed query count, and list
endpoints for the full pages. No model changes, no migrations. Frontend adds a
`features/developer-dashboard` feature with four lazy pages registered in `account.routes.ts`.

**Tech Stack:** Django 5.2, django-ninja, Celery, pytest + model_bakery (`BaseTestCase`);
Angular 20 standalone components + signals, ng-zorro, ngx-translate, Jasmine/Karma.

**Spec:** `docs/superpowers/specs/2026-12-22-developer-dashboard-design.md` (backend repo). The
frontend tasks implement the same spec; frontend worktree
`/Users/Apple/Documents/projects/cms/cms-frontend-dev-dashboard`.

## Global Constraints

- Backend worktree `/Users/Apple/Documents/projects/cms/itqan-cms-backend-dev-dashboard`, scratch
  DBs already migrated: `.env` has `DB_NAME=devdash_dev`, `AUDIT_DB_NAME=devdash_audit_dev`.
  Run tests with `.venv/bin/pytest <path> -q` (pytest makes `test_devdash_dev`). Never touch other
  DB names. After any `uv run`, `git checkout uv.lock`.
- Backend rules: `/Users/Apple/Documents/projects/cms/itqan-cms-backend/.agents/rules/cms-backend.mdc`
  (read it). Tests on `apps.core.tests.base.BaseTestCase`, named
  `test_<function>_where_<criteria>_should_<result>`, `# Arrange / # Act / # Assert` comments,
  `self.authenticate_user(user)` inside the test, 4xx tests assert `error_name`. `ItqanError`
  messages via `gettext_lazy`; every new `_()` string gets an Arabic `msgstr`. Type hints on every
  non-endpoint function. `AwareDatetime` in schemas. `patch.object` with `<symbol>.__name__`.
- Pre-commit per file: `.venv/bin/pre-commit run --files <one file>`.
- Frontend rules: `cms-frontend-dev-dashboard/AGENTS.md`. Errors: `resolveApiErrorMessage(err,
  { fallbackKey }, translate)` and `context: callerShowsErrors()` when the caller shows the error.
  Every string through ngx-translate in BOTH `public/i18n/en.json` and `public/i18n/ar.json` (Arabic:
  plain Modern Standard Arabic, imperative singular on buttons, Western digits).
- Product name in copy: "Fanar" / "فنار". Surahs by name, never "67:3". No emojis.
- ITQAN DS rules on the app's current tokens (`var(--color-*)`, `var(--radius-*)`): controls
  radius-md, containers radius-xl, 4px spacing grid, status = coloured dot + word (never colour
  alone), logical properties only (`margin-inline-start`, `inset-inline-end`), no
  `letter-spacing`, no bare hex.
- Commits: conventional, one change per commit, NO Co-Authored-By / "Generated with" lines.
  Never bare `git stash`.
- Paths below: backend paths relative to the backend worktree, frontend paths relative to the
  frontend worktree.

## Review Focus

1. A user with no apps, keys, requests or reports: every endpoint returns empty lists / zeros /
   all-false checklist, and every page shows a teaching empty state (tests in Tasks 1, 2, 5, 8).
2. Another user's report id or access row: 404 `report_not_found`, never leaked in lists (Tasks 1, 2).
3. Query count stays constant as rows grow (3 requests vs 10, 2 keys vs 6) on dashboard, access
   list, report list and api-keys list (Tasks 1, 2, 4, 5).
4. Reply on a resolved/dismissed report: 409 `report_closed`, reply box hidden in the UI (Tasks 2, 10).
5. Arabic RTL: status chips, arrows and the "updated" badge mirror correctly; numbers stay Western
   (Task 11 browser check).

---

### Task 1: Developer access list (backend)

**Files:**
- Create: `apps/content/repositories/developer_access.py`, `apps/content/services/developer_access.py`,
  `apps/content/api/internal/developer_access.py`
- Test: `apps/content/tests/internal/test_developer_access.py`

**Interfaces:**
- Produces:
  - `DeveloperAccessRepository.list_for_user(user: User, status: str | None) -> QuerySet[AssetAccessRequest]`
    (select_related asset, asset.publisher, `assetaccess` grant via the 1:1; newest first).
  - `DeveloperAccessService.list(user, status) -> QuerySet` and
    `DeveloperAccessService.latest_versions(asset_ids: list[int]) -> dict[int, AssetVersion]`:
    published version per asset for the page, computed in a fixed number of queries
    (do not call `Asset.get_published_version()` per row; mirror its rule:
    `PUBLISHED_VERSION_CATEGORIES` use `AssetLanguage.published_version` of the asset's default
    language, other categories newest non-removed version).
  - Schema `DeveloperAccessOut` (used again by Task 5): `id, status, intended_use, purpose,
    created_at, decided_at (approved_at or rejected_at), rejection_reason (None unless rejected),
    asset {id, name, category, publisher_name, thumbnail_url}, access {granted_at, expires_at,
    is_active, is_expired, effective_license} | None, latest_version {name, published_at} | None,
    updated_since_grant: bool` (latest_version.published_at > access.granted_at).
  - `GET /cms-api/developers/access/?status=pending|approved|rejected` `@paginate` (NinjaPagination:
    `{results, count}`), auth required.

- [ ] **Step 1: Write failing tests**: `test_list_developer_access_where_user_has_requests_should_return_only_own_newest_first`
  (two users, assert other's ids absent, order by created_at desc);
  `..._where_rejected_should_include_rejection_reason` (reason "Commercial use is not allowed");
  `..._where_approved_should_not_include_rejection_reason`;
  `..._where_new_version_published_after_grant_should_flag_updated_since_grant` (version
  `first_published_at` = granted_at + 1 day -> true; before grant -> false);
  `..._where_status_filter_pending_should_return_pending_only`;
  `..._where_no_requests_should_return_empty_page` (`{"results": [], "count": 0}`);
  `..._where_anonymous_should_return_401`;
  `..._where_rows_grow_should_keep_query_count_constant` (3 vs 10 requests across categories,
  equal `CaptureQueriesContext` counts).
- [ ] **Step 2: Run** `.venv/bin/pytest apps/content/tests/internal/test_developer_access.py -q` -> FAIL (404 route).
- [ ] **Step 3: Implement** repository, service, endpoint (router auto-discovered from `api/internal`,
  `ItqanRouter(tags=[NinjaTag.ASSETS])`).
- [ ] **Step 4: Run** tests -> PASS.
- [ ] **Step 5: Commit** `feat(access): list the signed-in developer's access requests and grants`

### Task 2: Developer issue reports: list, thread, reply (backend, B20)

**Files:**
- Create: `apps/content/repositories/developer_issue_reports.py`,
  `apps/content/services/developer_issue_reports.py`,
  `apps/content/api/internal/developer_issue_reports.py`,
  `templates/emails/issue_reporter_reply.html` (follow `issue_comment.html` layout/i18n)
- Modify: `apps/content/services/issue_report_notifications.py` (add `notify_reporter_replied`),
  `apps/content/tasks.py` (add `send_issue_reporter_reply_email`, same retry style as
  `send_issue_comment_email`)
- Test: `apps/content/tests/internal/test_developer_issue_reports.py`,
  `apps/content/tests/services/test_issue_reporter_reply_notification.py`

**Interfaces:**
- Consumes: `IssueReportService.add_comment(report_id, author, body, *, may_view=False, may_reply=False)`
  (existing; enforces reporter-only and `comment_empty` / `comment_too_long`).
- Produces:
  - `DeveloperIssueReportRepository.list_for_user(user, status: str | None) -> QuerySet[ContentIssueReport]`
    annotated with `comment_count`, `last_activity_at` (Greatest(created_at, Max(comments.created_at))),
    `last_comment_author_id` (Subquery), ordered by `-last_activity_at`.
  - Schema `DeveloperIssueReportOut` (used by Task 5): `id, status, description (first 200 chars),
    context_label (format_issue_context), created_at, last_activity_at, comment_count,
    awaiting_reply: bool (status open AND last comment author != reporter), asset {id, name, category,
    publisher_name} | None`.
  - `GET /cms-api/developers/issue-reports/?status=` paginated.
  - `GET /cms-api/developers/issue-reports/{id}/` -> `DeveloperIssueReportDetailOut` = list fields +
    full `description` + `comments [{id, body, created_at, is_mine, author_label}]`; `author_label`:
    `None` when mine (UI says "You"), the asset publisher's name when the author is a member of
    that publisher, `"Fanar"` otherwise (staff). 404 `report_not_found` if not the caller's report.
  - `POST /cms-api/developers/issue-reports/{id}/comments/` `{body}` -> 201 comment;
    409 `report_closed` ("This report is closed. Report a new issue from the asset page.") when
    status is resolved or dismissed; 400 `comment_empty` / `comment_too_long`; 404 `report_not_found`.
    On success `transaction.on_commit(send_issue_reporter_reply_email.delay(comment_id))`.
  - `IssueReportNotificationService.notify_reporter_replied(comment_id: int) -> None`: recipients =
    emails of active `PublisherMember`s of the asset's publisher whose effective permissions
    (`apps.publishers.services.effective_permissions.effective_permissions_by_publisher` or the
    membership/role lookup it uses) include `portal_reply_issue_reports`; if none, the publisher's
    `contact_email`; if still none, log and return. Link `{FRONTEND_BASE_URL}/admin/issues/{id}`.
    Never the reporter's email in the body.

- [ ] **Step 1: Write failing tests**: list scoping (other user's reports absent), `awaiting_reply`
  true when the last comment is the publisher's and false after the reporter replies, status
  filter, empty list, constant query count (3 vs 10 reports with comments); detail 404 for
  another user's report (`report_not_found`); `author_label` is None / publisher name / "Fanar";
  reply 201 and comment stored; reply on resolved -> 409 `report_closed`; empty body -> 400
  `comment_empty`; reply enqueues the task (patch.object on the module's task `.delay`);
  notification sends to members with `portal_reply_issue_reports` only, falls back to
  `contact_email`, link contains `/admin/issues/<id>`.
- [ ] **Step 2: Run** -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** both test files -> PASS; also `.venv/bin/pytest apps/content/tests/test_issue_report.py -q` (no regression).
- [ ] **Step 5: Commit** in two commits: `feat(issues): let reporters list and read their issue reports`
  and `feat(issues): let reporters reply and email the publisher`.

### Task 3: Reporter email links (backend, B21)

**Files:**
- Modify: `apps/content/services/issue_report_notifications.py`, `templates/emails/issue_comment.html`
  (add the report link button when `report_url` is set; keep `asset_url`)
- Test: the existing notification tests (find with `grep -rln notify_status_changed apps/content/tests`)

**Interfaces:**
- Produces: helper `reporter_report_url(report: ContentIssueReport) -> str` = 
  `{FRONTEND_BASE_URL}/account/reports/{id}` when `report.reporter_id` else `""`.
  `notify_status_changed` uses it for `issue_url`; `notify_comment_added` passes it as `report_url`.

- [ ] **Step 1: Update/add tests**: status email `issue_url` == `.../account/reports/<id>` for an
  account reporter and `""` for an app end user; comment email context has `report_url`.
- [ ] **Step 2: Run** -> FAIL. **Step 3: Implement.** **Step 4: Run** -> PASS.
- [ ] **Step 5: Commit** `fix(issues): link reporters to their report page in issue emails`

### Task 4: API keys: last used, and one query for app slugs (backend)

**Files:**
- Modify: `apps/users/services/api_key.py` (or its repository), `apps/users/api/internal/api_keys.py`
- Test: `apps/users/tests/test_api_keys_last_used.py`

**Interfaces:**
- Produces: `ApiKeyService.list(user)` returns keys annotated with `app_slug_value` and
  `last_used_at` (Subquery: Max `TrafficHourly.hour` for the key's `UsageApp`, coalesced with
  Max `TrafficDaily.day` as midnight UTC). `ApiKeyOutSchema` gains `last_used_at: AwareDatetime | None`;
  `resolve_app_slug` / `resolve_last_used_at` read the annotation when present (fall back to one
  query for single-key endpoints). Function `last_used_by_app(app_ids: list[int]) -> dict[int, datetime]`
  in `apps/usage_tracking/services/usage_apps.py` for Task 5.
- [ ] **Step 1: Tests**: key with hourly traffic -> `last_used_at` == latest hour; with only daily
  rows -> that day 00:00Z; none -> null; list query count equal for 2 vs 6 keys (today it grows:
  N+1 on `app_slug`).
- [ ] **Step 2-4: Run fail, implement, run pass.**
- [ ] **Step 5: Commit** `feat(api-keys): return when each key was last used` (and a separate
  `perf(api-keys): read app slugs in the list query` if the slug change is separable).

### Task 5: Dashboard aggregate endpoint (backend)

**Files:**
- Create: `apps/users/services/developer_dashboard.py`, `apps/users/api/internal/developer_dashboard.py`,
  `apps/usage_tracking/repositories/failed_requests.py`
- Test: `apps/users/tests/test_developer_dashboard.py`

**Interfaces:**
- Consumes: Task 1 `DeveloperAccessService` + `DeveloperAccessOut`, Task 2 repository +
  `DeveloperIssueReportOut`, Task 4 `last_used_by_app`, `ApiKeyOutSchema`.
- Produces: `GET /cms-api/developers/dashboard/` -> `DeveloperDashboardOut`:
  - `counts {assets_with_access, pending_requests, open_reports, active_keys}`
  - `checklist {profile_completed, has_api_key, has_access, made_api_call, installed_with_cli}`
    (`profile_completed` = `Developer.profile_completed`, False when no Developer row;
    `made_api_call` = exists `TrafficDaily` for user's apps with kind api_call;
    `installed_with_cli` = exists `TrafficDaily` kind in cli_install/cli_update)
  - `attention: list[AttentionItemOut]`, max 10, newest first, `type` in
    `access_rejected | report_reply | key_expiring | key_expired | asset_updated`, with
    `created_at` and optional `asset {id, name}`, `report_id`, `key {id, name}`,
    `rejection_reason`, `version_name`, `expires_at`. Rules from the spec ("Settled" section):
    rejection within 30 days and still the latest request for that asset; open report with
    `awaiting_reply`; key expiring within 14 days / expired and not revoked; held asset with
    `updated_since_grant` and version published within 30 days.
  - `recent_access` (5, `DeveloperAccessOut`), `recent_reports` (5, `DeveloperIssueReportOut`)
  - `keys: list[ApiKeyOutSchema]`
  - `failed_requests {total, top: [{endpoint, status_class, count, last_seen_at}]}`: `TrafficEvent`
    for `UsageApp.objects.filter(user=user)` ids, `occurred_at >= now - 7 days`,
    `status_class in (client_error, server_error)`, `is_bot=False` if the field exists; top 5 by
    count; use `TrafficStatusClass` values. Skip the query when the user has no apps.
- [ ] **Step 1: Tests**: brand-new user -> zeros, empty lists, all-false checklist; each attention
  type appears with its fields and a later request clears `access_rejected`; failed requests count
  only the user's apps and the last 7 days; checklist flips with fixtures; constant query count
  (small fixture set vs 3x larger); 401 anonymous.
- [ ] **Step 2-4: Run fail, implement, run pass.**
- [ ] **Step 5: Commit** `feat(developers): add the developer dashboard endpoint`

### Task 6: Backend docs, translations, perf report (backend)

**Files:** `docs/ARCHITECTURE.md` (cms_api surface: developer endpoints, reporter reply flow),
`locale/ar/LC_MESSAGES/django.po`.
- [ ] **Step 1:** `.venv/bin/python manage.py extendedmakemessages --no-location --no-wrap --locale=ar --no-fuzzy-matching --keep-header`; fill every new `msgstr`; `msgfmt --check --statistics locale/ar/LC_MESSAGES/django.po -o /dev/null` -> 0 untranslated; `compilemessages -l ar`.
- [ ] **Step 2:** Update ARCHITECTURE.md (no restructure).
- [ ] **Step 3:** Full suites: `.venv/bin/pytest apps/content apps/users apps/usage_tracking -q -p no:cacheprovider` -> all pass. Record query counts per new endpoint and api-keys list before/after for the PR body.
- [ ] **Step 4: Commit** `docs: describe the developer dashboard endpoints` and `chore(i18n): translate the developer dashboard messages`.

### Task 7: Frontend data layer, routes and entry points

**Files:**
- Create: `src/app/features/developer-dashboard/models/developer-dashboard.models.ts`,
  `src/app/features/developer-dashboard/services/developer-dashboard-api.service.ts` (+ `.spec.ts`)
- Modify: `src/app/core/auth/account.routes.ts` (add `account` (pathMatch full), `account/access`,
  `account/reports`, `account/reports/:id`, all `canActivate: [authGuard]`, lazy `loadComponent`),
  `src/app/shared/components/user-actions/user-actions.component.ts` (avatar -> `/account`),
  `src/app/core/auth/pages/profile/profile.page.html` (first link card "Developer dashboard" -> `/account`),
  `src/app/core/auth/models/api-keys.model.ts` only if `last_used_at` parsing needs it.
- Produces: `DeveloperDashboardApiService` with `dashboard(): Observable<DeveloperDashboard>`,
  `access(params: {status?: AccessStatus; page: number; pageSize: number}): Observable<Page<DeveloperAccess>>`,
  `reports(params: {status?: ReportStatus; page; pageSize}): Observable<Page<DeveloperReport>>`,
  `report(id: number): Observable<DeveloperReportDetail>`,
  `reply(id: number, body: string): Observable<DeveloperReportComment>` (sent with
  `context: callerShowsErrors()`), base `${environment.API_BASE_URL}/developers/...`. TS interfaces
  mirror the backend schemas in Tasks 1, 2, 5 (snake_case fields as the API returns them).
- [ ] Spec with `HttpTestingController`: each method hits the right URL/params; reply sets the context.
- [ ] Commit `feat(account): add the developer dashboard data service and routes` (routes point at
  the pages of Tasks 8-10; add them in the same commit only if the pages exist, else register the
  routes in each page's task).

### Task 8: Dashboard page `/account`

**Files:** `src/app/features/developer-dashboard/pages/dashboard/dashboard.page.{ts,html,less,spec.ts}`
plus small presentational components under `features/developer-dashboard/components/` where a
block is reused by Tasks 9-10: `access-status-chip`, `report-status-chip` (dot + word).
- Layout and order exactly as the spec's sketch: header (title, greeting with user name, buttons
  "Browse assets" -> `/gallery`, "Create API key" -> `/account/api-keys`); "Needs your attention"
  (only if items; each row has its action link: rejected -> `/account/access?status=rejected`,
  report -> `/account/reports/:id`, keys -> `/account/api-keys`, updated -> `/gallery/asset/:id`);
  "Get started" checklist (hidden when all true; each undone item links to where to do it:
  profile, api-keys, gallery, for-developers docs, for-developers CLI section); four stat tiles
  (calls last 30 days from `UsageApiService.summary('developer', last-30-days filters)` with its
  previous-period change, plus `counts`); two columns "My access" / "My reports" (5 rows, "View
  all"); "API keys" (name, relative last used or "Never used", expiry, "Manage"); "Usage, last 30
  days" (reuse `app-usage-chart` with the developer timeseries, granularity day; link "Full
  report" -> `/account/usage`); "Failed requests, last 7 days" (total + top rows; hint line
  "Counts requests made with your API keys."); "Account security" (2FA state if the auth service
  exposes it, links to `/account/2fa` and `/account/sessions`).
- One loading skeleton, one inline error with the backend message and a Retry button. Responsive:
  two columns >= 992px, one below.
- [ ] Spec: renders attention items and hides the section when empty; hides checklist when all done;
  shows empty states for a brand-new user; error path shows the resolved backend message once.
- [ ] Commit `feat(account): add the developer dashboard page`

### Task 9: Access page `/account/access`

**Files:** `features/developer-dashboard/pages/access/access.page.{ts,html,less,spec.ts}`
- Status filter (All / Pending / Approved / Rejected) bound to `?status=`; paginated list rows: asset
  name (link to `/gallery/asset/:id`), publisher, category, status chip, requested date, decided
  date, rejection reason block for rejected + "Request again" link to the asset page, licence +
  `quran-pm install <asset slug or id>` copy box for approved (use the same identifier the asset
  page's CLI snippet uses), "New version {name}" badge when `updated_since_grant`, "Expired" chip
  when `access.is_expired`. Empty state -> "Browse the catalog".
- [ ] Spec: filter updates the query param and refetches; rejected row shows the reason; empty state.
- [ ] Commit `feat(account): add the my access page`

### Task 10: Reports pages `/account/reports` and `/account/reports/:id` (B20)

**Files:** `features/developer-dashboard/pages/reports/reports.page.*`,
`features/developer-dashboard/pages/report-detail/report-detail.page.*`
- List: status filter, rows (asset, context label, status chip, created, last activity, replies count,
  "Awaiting your reply" tag). Empty state explains reports are filed from an asset page.
- Detail: asset link, context label, status, description (`dir="auto"`), thread oldest first
  ("You" vs `author_label`), reply textarea (max 2000, counter) with Send; hidden with a note
  "This report is closed." when resolved/dismissed; on 409/400 show the backend message inline once.
- [ ] Specs: thread renders labels; reply appends the comment and clears the box; closed hides the
  box; error shows backend message.
- [ ] Commit `feat(account): add the my reports pages`

### Task 11: Frontend checks, map, browser check

- [ ] `npx tsc -p tsconfig.app.json --noEmit`, `npx tsc -p tsconfig.spec.json --noEmit`,
  `npx ng build`, `npx prettier --check .`, `npm run lint`, `npm run check:i18n`,
  `npx ng test --watch=false` -> all clean.
- [ ] Update `PROJECT_MAP.md` (routes, feature folder, service) and run prettier on it.
- [ ] Browser check (sonnet subagent, user's Chrome) against local BE (scratch DB, port 8291) and
  FE (port 4491): EN + AR, light + dark, desktop + phone width; brand-new user and a seeded user.
- [ ] Commit `docs: map the developer dashboard`.
