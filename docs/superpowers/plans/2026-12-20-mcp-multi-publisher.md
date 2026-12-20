# MCP: one connection, several publishers (C21) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One MCP connection covers a set of publishers chosen at consent; every tool call names its publisher with a required `publisher_id`, checked against the grant and the user's live membership.

**Architecture:** `McpConnection.publisher` (FK) becomes `McpConnection.publishers` (M2M through `McpConnectionPublisher`) plus an `all_publishers` flag. `call_tool` resolves `publisher_id` into a per-call `ToolContext` before the handler runs; `call_portal` sends that publisher as `X-Tenant`. Consent takes `publisher_ids` or `all_publishers`; the web app's consent page becomes a checkbox list.

**Tech Stack:** Django 5.2, Django Ninja, django-oauth-toolkit, pydantic v2, pytest; Angular 20 with ng-zorro and ITQAN DS.

**Spec:** `docs/superpowers/specs/2026-12-20-mcp-multi-publisher-design.md` (read it first; this plan cites its sections as §n).

## Global Constraints

- Backend worktree `itqan-cms-backend-mcp-multi`, branch `feat/mcp-multi-publisher`; frontend worktree `cms-frontend-mcp-multi`, branch `feat/mcp-multi-publisher`, both from `origin/staging` with `--no-track`.
- Backend rules: `itqan-cms-backend/.agents/rules/cms-backend.mdc`. Tests are AAA with `# Arrange / # Act / # Assert`, named `test_<function>_where<criteria>_should<result>`, subclass `BaseTestCase` (never raw `django.test.TestCase`), use `patch.object(... .__name__)`, assert `error_name` on every 4xx.
- Every new `_()` string: run `uv run manage.py extendedmakemessages --no-location --no-wrap --locale=ar --no-fuzzy-matching --keep-header`, add the Arabic `msgstr`, then `msgfmt --check --statistics locale/ar/LC_MESSAGES/django.po -o /dev/null` reports 0 untranslated.
- Revert `uv.lock` after every `uv run`. Run pre-commit per file, not on many files at once.
- Migrations are tested on a private DB pair (`DB_NAME=mcpmulti_dev AUDIT_DB_NAME=mcpmulti_audit_dev`); never the shared dev DB. Wait for other pytest runs before `--create-db`.
- "Can reach" = `portal_publisher_q(user, None, "id")` semantics: active `PublisherMember`, or any publisher for an active staff user (§4.2).
- A connection's grant: `all_publishers=True` → every publisher the user can reach **at call time** (live, no rows stored); otherwise exactly its `McpConnectionPublisher` rows, each still subject to reach.
- No legacy fields: `publisher_id` on the consent body and `publisher_name` on the connections list are removed; backend and frontend ship together.
- `MCP_MAX_PUBLISHERS_PER_CONNECTION = 1000`. Rate limits and `MCP_MAX_ACTIVE_CONNECTIONS = 10` unchanged.
- Tool-error copy (exact):
  - not in grant: `This connection does not include publisher {id}. Call list_my_publishers to see the publishers it covers.`
  - lost access: `You are no longer a member of {name}. Ask its admin, or pick another publisher from list_my_publishers.`
- `publisher_id` field description (exact): `The publisher this call acts on. Get it from list_my_publishers. Use the same one for the whole task; never change it unless the user asks.`
- Server `instructions` (exact): `Every tool except list_my_publishers acts on one publisher, named by publisher_id. Call list_my_publishers first. If the user has not said which publisher, ask them. Use the same publisher for the whole task, and say which publisher you acted on.`
- No Claude attribution in commits or PRs. Conventional commits.
- Frontend: ITQAN DS components and tokens only, EN + AR, RTL-safe (`<bdi>` for names); run `npx prettier --check .`, `npx tsc -p tsconfig.app.json --noEmit`, `ng test` and `ng build`.

## Review Focus

1. **One connection, two chats, two publishers at once.** Calls alternate between publisher A and B on the same token; each must reach only its own publisher (X-Tenant per call, no leftover state). → Task 3 test `test_call_tool_where_calls_alternate_publishers_should_send_each_x_tenant`.
2. **`publisher_id` sent as a string ("12") or a bool.** pydantic lax mode would coerce "12"; `true` must not become publisher 1. → Task 3 test `test_call_tool_where_publisher_id_is_bool_should_be_validation_error` (strict int: `Field(..., ge=1, strict=True)`; "12" is also refused, the message names the field).
3. **Publisher deleted after approval.** The grant row cascades away; calls naming it get the "not in grant" refusal, not a 500, and the audit row keeps `requested_publisher_id`. → Task 3 test `test_call_tool_where_granted_publisher_was_deleted_should_be_not_in_grant`.
4. **Deny on the consent page sends no publishers.** The web app sends `publisher_ids: []` with `allow: false`; that must still redirect with `access_denied`, not 400. → Task 5 test `test_decide_where_denied_without_publishers_should_redirect_access_denied`.
5. **Staff demoted after an "all" approval.** They keep only publishers where they have an active membership; others refused per call, and the token refused if none. → Task 3 test `test_call_tool_where_staff_lost_staff_status_should_refuse_non_member_publisher` and Task 4 test `test_authenticate_where_no_granted_publisher_is_reachable_should_be_invalid_token`.

---

### Task 1: Grant model, data migration and test helper

**Files:**
- Modify: `apps/mcp/models.py` (McpConnection, McpToolCall; new McpConnectionPublisher)
- Create: `apps/mcp/migrations/0004_connection_publishers.py`, `apps/mcp/migrations/0005_copy_connection_publisher.py`
- Modify: `apps/mcp/tests/oauth_helpers.py` (new helper), `apps/mcp/tests/test_models.py`
- Modify: `apps/mcp/repositories/connection.py` (`create` takes `publishers`)

**Interfaces:**
- Produces:
  - `McpConnectionPublisher(connection: FK McpConnection CASCADE related_name="publisher_links", publisher: FK Publisher CASCADE related_name="mcp_connection_links")`, `UniqueConstraint(fields=["connection","publisher"], name="mcp_conn_publisher_unique")`.
  - `McpConnection.publishers = ManyToManyField(Publisher, through=McpConnectionPublisher, related_name="mcp_granted_connections")`, `McpConnection.all_publishers = BooleanField(default=False)`.
  - `McpConnection.publisher` kept for now but `null=True, blank=True` (removed in Task 6).
  - `McpToolCall.requested_publisher_id = PositiveIntegerField(null=True, blank=True)`.
  - `McpConnectionRepository.create(*, user, application, publishers: list[Publisher], all_publishers: bool, scope: str, grant: Grant) -> McpConnection` (bulk-creates the links; `publishers` is empty when `all_publishers`; still sets `publisher=publishers[0] if publishers else None` until Task 6).
  - `oauth_helpers.make_connection(*, user, application, publishers: list[Publisher], scope: str = "mcp:read", all_publishers: bool = False) -> McpConnection` — every test fixture uses this from now on.

- [ ] **Step 1: Write failing tests** in `test_models.py`:
  - `test_connection_publishers_where_created_with_two_should_list_both` — `make_connection(..., publishers=[a, b])`; assert `set(conn.publishers.values_list("id", flat=True)) == {a.id, b.id}`.
  - `test_connection_publisher_where_duplicate_should_raise_integrity_error`.
  - `test_copy_connection_publisher_migration_where_connection_has_publisher_should_create_link` — use `django_test_migrations` style `MigrationExecutor` (or the project's existing migration-test helper if present: grep `MigrationExecutor` in `apps/`) migrating 0004 → 0005; assert one link per connection with the same publisher id.
- [ ] **Step 2: Run** `uv run pytest apps/mcp/tests/test_models.py -q` → FAIL (no `publishers`).
- [ ] **Step 3: Implement** the model fields, `make_connection`, repository `create`; `makemigrations mcp` against the scratch DB pair, then hand-write `0005` as a `RunPython` that bulk-creates `McpConnectionPublisher(connection_id=c.id, publisher_id=c.publisher_id)` for every row with a publisher (reverse: noop).
- [ ] **Step 4: Switch every test fixture** that does `McpConnection.objects.create(..., publisher=...)` (11 files under `apps/mcp/tests/`, see `grep -rn "McpConnection.objects.create" apps/mcp/tests`) to `make_connection(..., publishers=[...])`.
- [ ] **Step 5: Run** `uv run pytest apps/mcp -q` → all PASS (behavior unchanged; code still reads `connection.publisher`).
- [ ] **Step 6: Commit** `feat(mcp): store the publishers a connection covers`

### Task 2: Reach and resolve services

**Files:**
- Create: `apps/mcp/services/publishers.py`
- Test: `apps/mcp/tests/test_publishers_service.py`

**Interfaces:**
- Produces:
  - `reachable_q(user: User, lookup: str = "id") -> Q` — the "can reach" rule, built on `portal_publisher_q(user, None, lookup)`; refuses an inactive user.
  - `granted_reachable_publishers(connection: McpConnection) -> QuerySet[Publisher]` — what the connection reaches now, ordered by name: `all_publishers` → `Publisher.objects.filter(reachable_q(user))`; else its rows filtered by `reachable_q(user)`.
  - `resolve_call_publisher(connection: McpConnection, publisher_id: int) -> Publisher` — one query (`Publisher` by id, annotated `in_grant` = `Exists(link)` and `reachable` = `Exists(reach)`); raises `ToolError(..., 403)` with the two exact messages from Global Constraints. Unknown id and id outside the grant get the "not in grant" message. On an `all_publishers` connection, `in_grant` is ignored and an unreachable publisher gets the "not in grant" message (never its name); the "lost access" message is only for a list connection's own row.

- [ ] **Step 1: Write failing tests:**
  - `test_resolve_call_publisher_where_in_grant_and_member_should_return_it`
  - `test_resolve_call_publisher_where_not_in_grant_should_raise_not_in_grant` (assert exact message, status 403)
  - `test_resolve_call_publisher_where_id_does_not_exist_should_raise_same_message`
  - `test_resolve_call_publisher_where_membership_removed_should_raise_lost_access` (message contains the publisher's name)
  - `test_resolve_call_publisher_where_staff_without_membership_should_return_it`
  - `test_resolve_call_publisher_should_use_one_query` (`assertNumQueries(1)`)
  - `test_granted_reachable_publishers_where_one_membership_removed_should_leave_it_out`
  - `test_resolve_call_publisher_where_all_and_publisher_joined_after_approval_should_return_it`
  - `test_resolve_call_publisher_where_all_and_staff_and_publisher_created_after_approval_should_return_it`
  - `test_resolve_call_publisher_where_all_and_not_member_should_raise_not_in_grant_without_name`
  - `test_resolve_call_publisher_where_list_and_publisher_joined_after_approval_should_raise_not_in_grant`
- [ ] **Step 2: Run** `uv run pytest apps/mcp/tests/test_publishers_service.py -q` → FAIL (import error).
- [ ] **Step 3: Implement** the three functions in `apps/mcp/services/publishers.py`; strings through `gettext_lazy` with `%(id)s` / `%(name)s` placeholders.
- [ ] **Step 4: Run** the file → PASS. Add Arabic translations; localization check → 0 untranslated.
- [ ] **Step 5: Commit** `feat(mcp): resolve a tool call's publisher from the connection's grant`

### Task 3: Per-call publisher in tools, dispatch and audit

**Files:**
- Modify: `apps/mcp/tools/base.py`, `apps/mcp/tools/__init__.py`, `apps/mcp/tools/read.py`, `apps/mcp/tools/write.py`, `apps/mcp/tools/recitation_upload.py`, `apps/mcp/dispatch.py`, `apps/mcp/views.py` (`_record_tool_call`), `apps/mcp/protocol.py` (pass-through only)
- Test: `apps/mcp/tests/test_read_tools.py`, `test_write_tools.py`, `test_recitation_upload_tools.py`, `test_dispatch.py`, `test_endpoint.py`, new `apps/mcp/tests/test_multi_publisher.py`

**Interfaces:**
- Consumes: `resolve_call_publisher` (Task 2).
- Produces:
  - `ToolContext` (frozen dataclass in `tools/base.py`): `user: User`, `connection: McpConnection`, `publisher: Publisher`, `scopes: frozenset[str]`.
  - `PublisherInput(ToolInput)`: `publisher_id: int = Field(..., ge=1, strict=True, description=<exact copy>)`; `PageInput(PublisherInput)`; every tool input model derives from `PublisherInput` (a tool with no other args uses `PublisherInput` directly instead of `NoInput`).
  - `Tool.needs_publisher: bool = True`.
  - Handlers' signature: `(ctx: ToolContext, args) -> dict` for publisher tools; `(ctx: McpContext, args)` when `needs_publisher=False` (only `list_my_publishers`, Task 4).
  - `call_portal(ctx: ToolContext, ...)`: `HTTP_X_TENANT=str(ctx.publisher.id)`.
  - `ToolResult` gains `publisher_id: int | None` and `requested_publisher_id: int | None` (audit only, never sent).
  - Success `structured` always has top-level `"publisher": {"id", "name"}`, added by `call_tool` (a tool's own `publisher` key, e.g. `get_publisher_overview`, is replaced by it).

- [ ] **Step 1: Write failing tests** in `test_multi_publisher.py` (connection granted publishers A and B; user is a member of both; a third publisher C the user belongs to but not in the grant):
  - `test_call_tool_where_calls_alternate_publishers_should_send_each_x_tenant` — patch `call_portal` at the tools' call site via `patch.object(read, call_portal.__name__, wraps=call_portal)`; call `list_recitations` with A, B, A; assert X-Tenant sequence `[A, B, A]` and each result's `publisher.id`.
  - `test_call_tool_where_publisher_id_missing_should_be_validation_error_naming_it` (422 status in the ToolResult, text contains `publisher_id`).
  - `test_call_tool_where_publisher_id_is_bool_should_be_validation_error`.
  - `test_call_tool_where_publisher_not_in_grant_should_refuse_and_audit_requested_id` — C; assert `isError`, exact message, audit row `publisher=None`, `requested_publisher_id=C.id`, `status=403`.
  - `test_call_tool_where_granted_publisher_was_deleted_should_be_not_in_grant`.
  - `test_call_tool_where_membership_removed_should_refuse_that_publisher_only` — remove B membership; B refused with lost-access text, A still works.
  - `test_call_tool_where_staff_lost_staff_status_should_refuse_non_member_publisher`.
  - `test_call_tool_where_success_should_echo_publisher_and_audit_it`.
  - `test_finish_track_upload_where_started_at_a_and_finished_naming_b_should_be_portal_error` (upload tools; the portal's own 403/404 surfaces as `isError`).
  - `test_tool_call_query_count_should_add_one_query_over_staging` — record the current count for `list_reciters` on staging first (`git stash`-free: run the test on `origin/staging` in a scratch checkout or read it from an existing count test) and assert `baseline + 1`.
- [ ] **Step 2: Update existing tests**: `test_invalid_args_is_error_with_field_message` (read tools) now asserts `publisher_id` is accepted and only `status` is reported; every `_call(...)` helper passes `publisher_id=self.publisher.id`; `_ctx()` helpers build a `ToolContext`; the tools/list schema test expects `publisher_id` in `required` for every tool except `list_my_publishers`.
- [ ] **Step 3: Run** `uv run pytest apps/mcp -q` → new tests FAIL.
- [ ] **Step 4: Implement** `ToolContext`, `PublisherInput`, `call_tool` (validate → if `needs_publisher`: `resolve_call_publisher` → build `ToolContext` → handler → add `publisher` block), `call_portal` on `ToolContext`, and switch every `ctx.connection.publisher` / `ctx.connection.publisher_id` in the three tool modules to `ctx.publisher` / `ctx.publisher.id` (`get_publisher_overview`, `list_access_requests`, `_may_reply`, `decide_access_request`, `create_recitation`, the upload tools). `_record_tool_call` writes `publisher_id=result.publisher_id`, `requested_publisher_id=result.requested_publisher_id` (an int from the raw args only when `type(v) is int`).
- [ ] **Step 5: Run** `uv run pytest apps/mcp -q` → PASS.
- [ ] **Step 6: Commit** `feat(mcp): every tool names its publisher`

### Task 4: `list_my_publishers`, server instructions, and auth

**Files:**
- Modify: `apps/mcp/tools/read.py` (new tool, first in `READ_TOOLS`), `apps/mcp/protocol.py` (`_initialize`), `apps/mcp/auth.py`
- Test: `apps/mcp/tests/test_read_tools.py`, `test_endpoint.py`

**Interfaces:**
- Consumes: `granted_reachable_publishers`, `reachable_q` (Task 2); `Tool.needs_publisher` (Task 3).
- Produces: tool `list_my_publishers` (read scope, `needs_publisher=False`, input `NoInput`) returning `{"publishers": [{"id", "name"}], "all_publishers": bool}`; description: `List the publishers this connection can work in. Call this first. If there is more than one and the user has not said which, ask them.`

- [ ] **Step 1: Write failing tests:**
  - `test_list_my_publishers_where_one_membership_removed_should_list_only_reachable` (and one query: `assertNumQueries(1)` around the handler).
  - `test_list_my_publishers_where_called_should_not_carry_publisher_block_or_audit_publisher`.
  - `test_initialize_should_return_instructions` (exact copy).
  - `test_authenticate_where_no_granted_publisher_is_reachable_should_be_invalid_token` (401, `error="invalid_token"` in `WWW-Authenticate`).
  - `test_authenticate_where_one_of_two_publishers_reachable_should_accept`.
  - `test_authenticate_where_all_and_member_of_a_new_publisher_only_should_accept`.
  - `test_list_my_publishers_where_all_should_include_publisher_joined_after_approval`.
  - Keep `test_auth_query_count` at 2 and `test_auth_query_count_when_last_used_at_is_bumped` at 3 (unchanged).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement**: the tool; `instructions` key in `_initialize`'s result; in `authenticate_mcp_request` replace the `user_is_member` annotation with `any_reachable = Exists(McpConnectionPublisher.objects.filter(connection_id=OuterRef("connection_id")).filter(<reach on publisher_id>))` so staff (active, `is_staff`) pass when any granted publisher still exists, others need an active membership in one of them. For `all_publishers` connections: staff pass, others need any active membership. Keep it a single annotated query (OR the two branches on `connection__all_publishers`). Drop the `not token.user.is_staff and not link.user_is_member` branch for `if not link.any_reachable`.
- [ ] **Step 4: Run** `uv run pytest apps/mcp -q` → PASS.
- [ ] **Step 5: Commit** `feat(mcp): list a connection's publishers and refuse a token that reaches none`

### Task 5: Consent and connections API

**Files:**
- Modify: `apps/mcp/services/consent.py`, `apps/mcp/api/portal/oauth_consent.py`, `apps/mcp/schemas.py`, `apps/mcp/constants.py` (`MCP_MAX_PUBLISHERS_PER_CONNECTION = 1000`)
- Test: `apps/mcp/tests/test_consent.py`, `test_connection_per_signin.py`

**Interfaces:**
- Consumes: `McpConnectionRepository.create(publishers=..., all_publishers=...)` (Task 1), `reachable_q` (Task 2).
- Produces:
  - `AuthorizationSummaryOut.is_staff: bool`.
  - `AuthorizationDecisionIn`: `publisher_ids: list[int] = []`, `all_publishers: bool = False`, `scopes`, `allow`, `query` (`publisher_id` removed).
  - `decide_authorization(user, query, publisher_ids: list[int], all_publishers: bool, scopes, allow, http_request=None) -> str`.
  - New error names: 400 `no_publishers` ("Pick at least one publisher."), 400 `too_many_publishers`; existing 403 `permission_denied`, 404 `publisher_not_found`.
  - `McpConnectionOut`: `publishers: list[PublisherChoiceOut]` (empty for "all"), `all_publishers: bool`; `publisher_name` removed.
  - `list_mcp_connections` prefetches `publishers` (ordered by name): one query for the list's publishers.

- [ ] **Step 1: Write failing tests:**
  - `test_decide_where_two_publisher_ids_should_create_connection_with_both`
  - `test_decide_where_all_publishers_should_store_flag_and_no_rows`
  - `test_decide_where_one_id_not_accessible_should_be_permission_denied_and_create_nothing`
  - `test_decide_where_unknown_id_should_be_publisher_not_found`
  - `test_decide_where_no_ids_and_not_all_should_be_no_publishers`
  - `test_decide_where_all_and_user_has_no_publishers_should_be_no_publishers`
  - `test_decide_where_more_than_cap_ids_should_be_too_many_publishers` (patch the constant to 2 via `override`/`patch.object(consent, "MCP_MAX_PUBLISHERS_PER_CONNECTION", 2)`)
  - `test_decide_where_duplicate_ids_should_store_each_once`
  - `test_decide_where_denied_without_publishers_should_redirect_access_denied`
  - `test_describe_should_report_is_staff`
  - `test_list_connections_should_return_publishers_by_name` (and `all_publishers` with empty `publishers`), with `assertNumQueries` equal to the current count + 1.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement**: dedupe `publisher_ids` keeping order; on `allow`: empty and not all → `no_publishers`; `all_publishers` → no rows, but `no_publishers` when `accessible_publishers(user)` is empty; else check count ≤ cap, then each id with `enforce_publisher_membership` and one `Publisher.objects.in_bulk(ids)` (missing → `publisher_not_found`). Validation happens before the transaction, the connection write stays inside DOT's grant callback. Update the endpoint's `response` error unions and docstrings.
- [ ] **Step 4: Run** `uv run pytest apps/mcp -q` → PASS; localization check.
- [ ] **Step 5: Commit** `feat(mcp): approve a connection for several publishers or all of them`

### Task 6: Drop the old FK, admin, docs

**Files:**
- Modify: `apps/mcp/models.py` (remove `publisher`), `apps/mcp/repositories/connection.py`, `apps/mcp/admin.py`
- Create: `apps/mcp/migrations/0006_remove_mcpconnection_publisher.py`
- Modify: `docs/MCP.md`, `docs/ARCHITECTURE.md`, `docs/AUTHENTICATION.md`, `docs/superpowers/specs/2026-12-09-admin-mcp-design.md` (S8 row: "superseded by 2026-12-20-mcp-multi-publisher-design.md")

- [ ] **Step 1: Remove** the field and every remaining `connection.publisher` reference (`grep -rn "connection.publisher\b\|\.publisher_id" apps/mcp --include=*.py` must show only `ctx.publisher`/`McpToolCall` uses). Admin: `McpConnectionAdmin` shows `all_publishers` and a `publisher_names` column; `filter_horizontal`-free read-only inline `McpConnectionPublisherInline`; search `publishers__name`.
- [ ] **Step 2: makemigrations** on the scratch DB pair; then `uv run manage.py migrate` and `migrate --database=audit` on the scratch pair from `origin/staging`'s schema to confirm 0004–0006 apply and reverse cleanly (`migrate mcp 0003`).
- [ ] **Step 3: Run** the full backend suite `uv run pytest -q -p no:randomly` → PASS.
- [ ] **Step 4: Update docs** per §4.9 (connection model, `list_my_publishers`, `publisher_id`, refusal messages, consent body and the two new error names, mermaid ER diagram in ARCHITECTURE.md).
- [ ] **Step 5: Commit** `refactor(mcp): drop the single-publisher field` and `docs(mcp): one connection, several publishers`

### Task 7: Frontend consent page and service

**Files (cms-frontend):**
- Modify: `src/app/core/services/mcp-consent.service.ts` (+ spec), `src/app/features/oauth/authorize/oauth-authorize.component.{ts,html,less,spec.ts}`, `public/i18n/en.json`, `public/i18n/ar.json`

**Interfaces:**
- Consumes: Task 5's API.
- Produces: `McpAuthorizationSummary.is_staff: boolean`; `McpAuthorizationDecision { query; publisher_ids: number[]; all_publishers: boolean; scopes; allow }` (no `publisher_id`); `McpConnection { publishers: McpPublisherChoice[]; all_publishers: boolean }` (no `publisher_name`).
- Component signals: `selectedIds = signal<ReadonlySet<number>>(new Set())`, `allPublishers = signal(false)`, `search = signal('')`, `filteredPublishers = computed(...)`, `canAllow = computed(() => (this.allPublishers() || this.selectedIds().size > 0) && !this.submitting())`.

- [ ] **Step 1: Write failing specs:**
  - one publisher → it is ticked, no "all" option shown, Allow enabled;
  - several → none ticked, Allow disabled until one is ticked;
  - ticking "All my publishers" disables the list, shows the warning alert (`data-testid="oauth-all-warning"`), sends `{publisher_ids: [], all_publishers: true}`;
  - staff (`is_staff: true`) → label key `OAUTH.ALL_PUBLISHERS_STAFF`;
  - search box shown only above 8 publishers and filters by name (Arabic and Latin, case-insensitive);
  - deny sends `publisher_ids: []`, `all_publishers: false`;
  - backend error message shown in one toast (`callerShowsErrors`), not a generic one.
- [ ] **Step 2: Run** `npx ng test --include='**/oauth-authorize*' --include='**/mcp-consent*' --watch=false` → FAIL.
- [ ] **Step 3: Implement** with ITQAN DS checkbox, alert and input (read `components/index.d.ts` of the DS artifact first), keeping the page's existing layout; i18n keys `OAUTH.PUBLISHERS_LABEL`, `OAUTH.ALL_PUBLISHERS`, `OAUTH.ALL_PUBLISHERS_STAFF`, `OAUTH.ALL_WARNING` ("The app can act in every publisher you can reach, including publishers you join later. With write access it can change things in each of them, within your role there.") and `OAUTH.ALL_WARNING_STAFF` ("The app can act in every publisher on Fanar, including new ones. With write access it can change things in each of them."), `OAUTH.SEARCH_PUBLISHERS`, `OAUTH.PICK_ONE` in EN and AR; publisher names in `<bdi>`.
- [ ] **Step 4: Run** the specs → PASS; `npx tsc -p tsconfig.app.json --noEmit`; `npx ng build`; `npx prettier --check .`.
- [ ] **Step 5: Commit** `feat(oauth): connect an app to several publishers`

### Task 8: Frontend connected apps

**Files:** `src/app/core/auth/pages/profile/connected-apps/connected-apps.component.{ts,html,spec.ts}`, `public/i18n/{en,ar}.json`

- [ ] **Step 1: Write failing specs:** `all_publishers` → "All publishers"; 2 publishers → both names; 5 → first 3 then "+2 more" with all names in the tooltip (`nz-tooltip`).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement** a `publishersLabel(c: McpConnection)` helper (pure, in the component) and the template; keys `PROFILE.CONNECTED_APPS.PUBLISHERS`, `PROFILE.CONNECTED_APPS.ALL_PUBLISHERS`, `PROFILE.CONNECTED_APPS.MORE`.
- [ ] **Step 4: Run** specs, `ng build`, prettier → PASS.
- [ ] **Step 5: Commit** `feat(profile): show every publisher a connected app covers`

### Task 9: End-to-end check and PRs

- [ ] **Step 1:** Run the backend (`:8291`) and frontend (`:4491`) review servers from the worktrees against the scratch DB. A sonnet subagent in Chrome checks the consent page in EN and AR (one publisher, several, "all", staff wording, deny) and the connected-apps list, with screenshots.
- [ ] **Step 2:** Claude Code live test against the review server: `claude mcp add --transport http fanar-local http://localhost:8291/mcp/`, approve two publishers, call `list_my_publishers`, list recitations in each, try a publisher outside the grant, remove one membership in the admin and confirm only that publisher is refused. Check the `McpToolCall` rows.
- [ ] **Step 3:** Performance: compare query counts with `origin/staging` (auth 2/3 unchanged, tool call +1, connections list +1) and note them in the PR.
- [ ] **Step 4:** Push both branches, open PRs to `staging` (merge and release together: the consent body and connections list change shape), and update `cms/TODO.md` C21 with the PR numbers.
