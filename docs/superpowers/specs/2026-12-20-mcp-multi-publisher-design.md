# MCP: one connection, several publishers (C21): design and security review

Status: design, 2026-12-20. Follows the admin MCP server (C8, `2026-12-09-admin-mcp-design.md`) and changes its
S8 rule ("one connection = one publisher").

## 1. Why

Itqan staff, and anyone else who belongs to several publishers, work in one publisher at a time but move between
publishers during the day. Today every connection is fixed to the one publisher picked on the consent page, so
each publisher needs its own approval, takes one of the 10 connection slots, and shows up in Claude as a separate
server with its own copy of every tool. That does not scale. The user wants **one connection that reaches all of
their publishers**, still working in one publisher at a time.

## 2. Goals, non-goals, anti-goals

Goals
- One approval covers a set of publishers the user picks on the consent page (or "all my publishers").
- Every tool call names its publisher; the server checks it against the connection's grant and the user's live
  membership on every call.
- Every answer and every audit row says which publisher the call acted on.

Non-goals
- Tools that read or write several publishers in one call (staff dashboards across publishers). Work stays one
  publisher per call.
- Dropping a single publisher from an existing connection. Revoke the connection and approve again.
- Per-publisher rate limits.
- Any change to the portal endpoints the tools call.

Anti-goals (a failure even if it works)
- A call that acts on a publisher the user did not name in that call: no default, no "last used" publisher.
- A list grant that grows on its own: a connection approved for named publishers never reaches another one.
  ("All publishers" is different by design: it follows the user's access, see §4.1.)
- State shared between chats: two chats on one connection must never affect each other.

## 3. Approaches

| | How | Trade-off |
|---|---|---|
| A. Active publisher on the connection | A `switch_publisher` tool stores the current publisher on `McpConnection`; tools read it. | Smallest change, but the server keeps no per-chat state (no MCP sessions), so all chats and Claude Code sessions on one connection share it: switching in one chat silently moves another chat's next write. That is the wrong-publisher risk the TODO warns about. |
| **B. Publisher on every call (chosen)** | Every tool takes a required `publisher_id`; a new `list_my_publishers` tool lists the grant. | Nothing is shared between chats and every call is explicit. One more argument per tool; the model must carry it, and a wrong or missing one is refused with a clear message. |
| C. Keep one publisher per connection, make connecting easier | Unchanged server. | Each connection still takes a slot and duplicates every tool in Claude; does not reach "all publishers" for staff. |

**Picked: B** (user, 2026-12-20), because A's shared state is the mix-up the security checklist exists to prevent,
and C does not meet the goal.

## 4. Design

### 4.1 Data model (`apps/mcp/models.py`)

- New through model `McpConnectionPublisher(connection FK CASCADE, publisher FK CASCADE)`, unique on
  `(connection, publisher)`, exposed as `McpConnection.publishers` (M2M, `related_name="mcp_connections"` on
  Publisher moves to this M2M).
- New field `McpConnection.all_publishers: bool` (default False): the user ticked "all" at consent. Decided by the
  user (2026-12-20): **"all" is live, not a snapshot.** Such a connection stores no publisher rows and reaches
  every publisher the user can reach at the moment of each call, including publishers they join (members) or that
  are created (staff) after approval. A list connection reaches exactly its rows.
- `McpConnection.publisher` is removed in three migrations:
  1. add the through model and `all_publishers`;
  2. data migration: one `McpConnectionPublisher` row per existing connection from its `publisher_id`
     (existing connections keep working with their one publisher);
  3. drop the `publisher` FK.
- `McpToolCall` lives in the main DB. Its `publisher` FK is already `SET_NULL` (audit rows outlive a deleted
  publisher) and stays; it now records the publisher of that call (null when the call was refused before
  a publisher was resolved, e.g. `publisher_id` missing or not in the grant). Add `requested_publisher_id`
  (nullable integer, not an FK) so a refused cross-publisher attempt is visible in the audit even though it
  resolved nothing.
- Not history-tracked today; nothing to do in the audit DB.

### 4.2 Consent (`apps/mcp/services/consent.py`, `api/portal/oauth_consent.py`, `schemas.py`)

- "Can reach" means exactly what the consent list and the portal use today (`accessible_publishers` /
  `portal_publisher_q`): an active `PublisherMember` row, or any publisher for an active staff user. The same
  definition is used at consent, in auth (§4.3), in the per-call check (§4.4) and in `list_my_publishers`.
- `GET mcp/authorize/` (describe): unchanged list of `publishers` (the user's active memberships; staff: every
  publisher), plus `is_staff: bool` so the page can word the "all" option.
- `POST mcp/authorize/` (decide): body takes `publisher_ids: list[int]` (1 to `MCP_MAX_PUBLISHERS_PER_CONNECTION`,
  no duplicates) **or** `all_publishers: true`. The old `publisher_id` field is removed (backend and web app ship
  together, user 2026-12-20).
  - Each id is checked with `enforce_publisher_membership` (staff: any existing publisher); 404
    `publisher_not_found` for an unknown id, 403 `permission_denied` for one the user may not access.
  - `all_publishers: true` stores no rows. Errors with 400 `no_publishers` when the user can reach no publisher
    at approval time.
  - 400 `too_many_publishers` above the cap (`MCP_MAX_PUBLISHERS_PER_CONNECTION = 1000`). It only bounds the
    request body; Fanar has far fewer publishers, so staff "all" always fits. `all_publishers: true` is not
    subject to it.
  - With `allow: false` the publisher fields are ignored (the page sends none).
  - The connection and its publisher rows are written in the same transaction as today (inside DOT's grant
    callback). The 10-connection cap is unchanged.
- `GET mcp/connections/`: `publisher_name` is replaced by `publishers: [{id, name}]` (by name; empty for an "all"
  connection) and `all_publishers: bool`. Prefetch publishers (one extra query for the whole list, not per row).

### 4.3 Authentication (`apps/mcp/auth.py`)

- The per-request membership check on the connection's single publisher goes away. In its place: the token is
  refused (`invalid_token`) when the user can no longer reach **any** of the connection's publishers. List
  connection: staff and one granted publisher still exists, or an active membership in a granted publisher. "All"
  connection: staff, or an active membership anywhere. One `Exists` subquery on the link lookup, as today. This keeps "removed from everything" a clean
  re-auth rather than a connection whose every call fails.
- `McpContext` keeps `user`, `connection`, `scopes`. No publisher on it.

### 4.4 Per-call publisher (`apps/mcp/tools/__init__.py`, `tools/base.py`, `dispatch.py`)

- New `PublisherInput(ToolInput)` with `publisher_id: int` (required, `ge=1`, described as "The publisher this
  call acts on. Get it from list_my_publishers. Use the same one for the whole task; never change it unless the
  user asks."). `PageInput` and every tool's input model derive from it, except `list_my_publishers`.
  This includes the global lookups `list_reciters` and `list_riwayahs`: they list every publisher's reciters and
  riwayahs, but they are only used to pick ids for `create_recitation` at a publisher, the model already holds
  that publisher, and their portal endpoints apply the user's permission at `X-Tenant`. One shape for every tool
  is simpler than a split.
- Multi-step uploads (`start`/`finish`/`abort_recitation_track_upload`, `upload_recitation_timings`) take
  `publisher_id` on every call like any tool. No extra MCP-side binding of an upload to its start publisher: the
  portal scopes the upload key, the recitation and the user's permission to `X-Tenant`, so a later call naming
  another publisher gets the portal's own 403/404 back as the tool error. A test pins this (§7).
- `call_tool` resolves the publisher **after** argument validation and **before** the handler:
  1. `publisher_id` must be in the connection's grant (for an "all" connection: any publisher the user can reach),
     else `ToolError` 403: "This connection does not include
     publisher {id}. Call list_my_publishers to see the publishers it covers." (no publisher name: the user may
     not belong to it).
  2. The user must still reach it: staff, or an active `PublisherMember`. Else `ToolError` 403: "You are no longer
     a member of {name}. Ask its admin, or pick another publisher from list_my_publishers."
  3. One query does both (the publisher, annotated with "has a grant row" and the membership `Exists`). On an
     "all" connection an unreachable publisher gets the message of step 1, never its name.
- Handlers receive a `ToolContext(user, connection, publisher, scopes)` (frozen dataclass) instead of
  `McpContext`. Every `ctx.connection.publisher` / `publisher_id` in the tools becomes `ctx.publisher`:
  `get_publisher_overview`, `list_access_requests` (the second guard), `_may_reply`, `decide_access_request`'s
  `belongs_to_publisher`, `create_recitation`'s `publisher_id`, and the upload tools.
- `call_portal` takes the `ToolContext` and sends `X-Tenant = ctx.publisher.id`. Its rule stays: tool arguments
  never set `X-Tenant` directly; only the resolved, checked publisher does.
- Every successful structured result gets a top-level `"publisher": {"id", "name"}` (added in `call_tool`, so no
  tool can forget it); every error message for a resolved publisher starts with its name.
- The audit row records the resolved publisher, and `requested_publisher_id` from the raw arguments when it was an
  integer.

### 4.5 New tool `list_my_publishers` (read scope)

Returns the publishers the connection reaches right now, by name: `[{id, name}]`, plus `all_publishers`. For a
list connection, its rows the user can still reach; for an "all" connection, every publisher the user can reach
now (staff: every publisher). One query. Its description tells
the model to call it first, and to ask the user which publisher to work in when the task does not say and there
is more than one.

### 4.6 Server instructions (`protocol.py`)

`initialize` returns `instructions` (supported by every protocol version we serve): "Every tool except
list_my_publishers acts on one publisher, named by publisher_id. Call list_my_publishers first. If the user has
not said which publisher, ask them. Use the same publisher for the whole task, and say which publisher you acted
on." Clients that ignore `instructions` still get the same guidance from the tool descriptions.

### 4.7 Rate limits

Unchanged: per connection (120 calls, 20 writes, 600 protocol messages per minute). A user works in one
publisher at a time, so per-publisher buckets add nothing.

### 4.8 Web app (cms-frontend)

- Consent page (`features/oauth/authorize`): the single-publisher select becomes a checkbox list with an "All my
  publishers" option at the top (staff: "All publishers"). Ticking "all" disables the list. With "all", an
  alert explains that the app can act in every publisher you can reach, now and later (publishers you join, and
  for staff every new publisher), and that with write access the app can change things in each of them, within
  your role in each. A search box appears once the list has more than 8 entries. Nothing is
  pre-selected when there is more than one publisher; with exactly one, it is ticked. Approve is disabled until at
  least one is ticked. ITQAN DS components and tokens (checkbox, alert, input), EN + AR, RTL.
- Connected apps (`profile/connected-apps`): show "All publishers (12)" or the names, the first 3 then "+N more"
  with the full list in a tooltip.
- `mcp-consent.service.ts`: send `publisher_ids` / `all_publishers`; read `publishers` / `all_publishers`.

### 4.9 Docs

`docs/MCP.md` (connection model, new tool, `publisher_id`, errors), `docs/ARCHITECTURE.md` (model change),
`docs/AUTHENTICATION.md` (consent body and new error names), and S8 in the C8 spec marked as superseded by this one.
The public API docs site is not affected (MCP is not `developers_api`).

## 5. Security review

| # | Risk | Mitigation |
|---|---|---|
| M1 | Grant wider than intended | A list grant is explicit rows chosen at approval and never grows. "All" follows the user's access by the user's decision; the consent page says so plainly, and it can never exceed what the user reaches in the portal at that moment. |
| M2 | Removed membership keeps access | Checked per call for the named publisher (§4.4), not taken from the token. Staff rights come from `is_staff` at call time. |
| M3 | Model acts on the wrong publisher | No default publisher, no server-side "current" one, `publisher_id` required on writes and reads alike, echoed in every result and error. Server instructions and descriptions tell the model to ask when unsure. |
| M4 | Mixed results | Each call reaches one publisher (one `X-Tenant`); no tool merges publishers. |
| M5 | Probing other publishers' ids | A `publisher_id` outside the grant gets the same refusal whether the publisher exists or not, with no name; the attempt is audited (`requested_publisher_id`). |
| M6 | Tool argument reaching `X-Tenant` unchecked | Only the resolved `ToolContext.publisher` sets `X-Tenant`; the portal's own permission checks still run on every inner call. |
| M7 | Old tokens after the migration | Existing connections get one publisher row each and keep working; their tools now need `publisher_id`, and the validation error tells the model to call `list_my_publishers`. |
| M8 | Revoking | Whole-connection revoke as today; to narrow a grant, revoke and approve again. |

## 6. Performance

- `/mcp/` auth: same query count as today (the membership `Exists` changes shape, not count).
- Each tool call: +1 query to resolve the publisher. `get_publisher_overview` and others that read the publisher
  name get it from that query, so no further reads.
- `tools/list`: `publisher_id` on every tool adds about 170 bytes per tool; the size budget in the tool tests moves from 20 KiB to 26 KiB (about 24 KB today).
- `list_my_publishers`: 1 query. `mcp/connections/`: +1 prefetch query for the whole list.
- Measure against `origin/staging` with the existing query-count tests (and add one for a tool call and for
  `list_my_publishers`); no regression beyond the +1 per tool call.

## 7. Tests (backend, AAA, `BaseTestCase`)

- Consent: several ids; `all_publishers` stores no rows; a publisher joined (member) or created (staff) after an
  "all" approval is reachable, while a list connection does not reach it; an id the user may not access (403);
  unknown id (404); empty and too many; deny with no publishers.
- Tool calls: missing `publisher_id` (422 with the hint); id outside the grant (403, same text for an existing and a
  nonexistent publisher); membership removed after approval (403 for that publisher, others still work); staff
  who lost staff status; an upload started at publisher A and finished naming publisher B (refused by the
  portal); `X-Tenant` equals the named publisher for each of two publishers in one connection;
  `publisher` block on every success result; audit row `publisher` and `requested_publisher_id`.
- Auth: token refused when no granted publisher is reachable.
- Migration: an existing single-publisher connection keeps working after migrate (scratch DB pair).
- Update `test_token_isolation`, `test_read_tools`, `test_write_tools`, `test_recitation_upload_tools`,
  `test_consent`, `test_endpoint` to pass `publisher_id`.
- Frontend: consent component (all/specific/none, one-publisher auto-tick, staff wording), connected-apps list,
  service payload; `ng build` as well as `ng test`.

## 8. Calls made (defaults; open to change)

1. "All" is live (user, 2026-12-20): it follows the user's access, including new publishers.
2. `publisher_id` is required on every tool, even when the connection covers one publisher (user, 2026-12-20).
3. The cap on publishers per connection is 1000 (a body-size guard only; "all" is never refused by it).
4. No legacy fields: backend and web app are released together (user, 2026-12-20).
5. No per-publisher revoke or rate limits.
6. Write scope applies to every publisher in the grant; the portal's role checks in each publisher are the guard,
   as they are today for the one publisher. The consent alert says so.
7. The global lookups (`list_reciters`, `list_riwayahs`) take `publisher_id` too; uploads are bound to their
   publisher by the portal, not by MCP.

## 9. Delivery

One backend PR and one frontend PR, merged and released together (the consent body and connections list change
shape). Staging live test with Claude Code: connect with two publishers, work in each, check the
audit rows, remove a membership and confirm that publisher is refused while the other still works.
