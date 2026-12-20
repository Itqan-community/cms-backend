# Fanar admin MCP server (C8): design and security/performance review

Date: 2026-12-09. Roadmap item: C8 in `cms/TODO.md`. Chosen approach: **A, a remote MCP endpoint in the backend**. Its tools go through the existing portal endpoints in-process.

## 1. What we build

- `POST /mcp/` on the API host (`api.cms.itqan.dev`, staging `staging.api.cms.itqan.dev`). It is an MCP Streamable HTTP endpoint: stateless, with plain JSON responses (no SSE).
- About 15 hand-picked tools for publisher admins. Read tools come first, then a few reversible write tools. v1 has no hard-delete tools (see S9).
- Sign-in is OAuth 2.1 through the **django-oauth-toolkit 3.4.1** already installed. It ships PKCE, RFC 8707 resource indicators (`AccessToken.resource`, `allows_audience()`), Client ID Metadata Documents (`CIMD_*` settings, `SafeMetadataFetcher`, `HostAllowlistCIMDPermission`), RFC 8414 / RFC 9728 metadata views and RFC 9700 hardening switches. We configure these instead of writing protocol code.
- Consent happens in the Fanar web app at a new `/oauth/authorize` page, so the existing login (password, MFA, Google/GitHub) is reused. The user picks one publisher, and read-only or read and write.
- Works with claude.ai, Claude Desktop and mobile (all through Anthropic's cloud, callback `https://claude.ai/api/mcp/auth_callback`) and Claude Code (localhost callback).

### Request flow

1. The client calls `/mcp/` with no token. The server returns 401 with `WWW-Authenticate: Bearer resource_metadata="https://<api>/.well-known/oauth-protected-resource/mcp", scope="mcp:read mcp:write"`. Both scopes: claude.ai requests exactly the challenge's scope, and write is decided on the consent page (off by default).
2. The client reads the protected resource metadata (issuer `https://<api>/o`). Then it reads the authorization server metadata at `/o/.well-known/openid-configuration`, which already returns 200 on staging.
3. The client opens `/o/authorize/?client_id=<CIMD URL>&resource=https://<api>/mcp&code_challenge=…&code_challenge_method=S256&scope=mcp:read mcp:write&state=…`.
4. Our replacement authorize view sees `resource == MCP_RESOURCE_URI` and redirects to `https://<web>/oauth/authorize?<same query>`. Any other request falls through to DOT's own view unchanged, so the documented developer flow (`docs/AUTHENTICATION.md`) keeps working.
5. The Angular page (user already signed in) calls `GET /portal/mcp/authorize/` to validate the request, and DOT fetches and caches the CIMD document. The page shows the client host, scopes and publisher picker. On Allow it calls `POST /portal/mcp/authorize/`. That endpoint creates an `McpConnection` row and the DOT grant, and returns `redirect_to` (the client callback with `code`, `state` and `iss`).
6. The client exchanges the code at `/o/token/` with PKCE and `resource`, and receives a 1-hour access token plus a rotating refresh token.
7. Each `/mcp/` call passes these checks: Origin check, bearer token, audience = MCP resource, scope, active `McpConnection`, rate limit. Then the JSON-RPC method runs. `tools/call` dispatches in-process to a portal endpoint through Django's full handler. It carries the connection's publisher as `X-Tenant` and the user in a non-HTTP environ key, so the portal's own auth, publisher middleware, `@permission_required` and history all apply.

## 2. Security review

| # | Risk | Mitigation | Enforced in |
|---|---|---|---|
| S1 | **Token confusion, MCP → rest of the API.** `OAuth2TokenMiddleware` is global and turns any valid bearer into `request.user` on every Django view. `PublicAuth` also accepts OAuth2 tokens. An MCP token for a staff user would then work on the public API and on `/django-admin/` GET pages. | MCP tokens carry `resource=[MCP_RESOURCE_URI]`. A `FanarOAuth2Backend` (replacing `oauth2_provider.backends.OAuth2Backend`) and `OAuth2Auth` both refuse tokens whose resource includes the MCP URI. | `apps/core/ninja_utils/auth.py`, new backend, tests |
| S2 | **Token confusion, rest of the API → MCP.** Public-API client-credentials tokens or developer tokens get used on `/mcp/`. | `/mcp/` accepts only tokens where `allows_audience(MCP_RESOURCE_URI)` holds, with scope `mcp:read`, a user set, and an active connection. Everything else gets 401 (spec: servers MUST NOT accept tokens not issued for them). | `apps/mcp/auth.py` |
| S3 | **Open client registration** (spam apps, phishing consent screens). | DCR stays off (`DCR_ENABLED=False`; it is also deprecated in the 2026-07-28 MCP spec). CIMD is on, with `HostAllowlistCIMDPermission` and `CIMD_ALLOWED_HOSTS` from env (default `["claude.ai"]`, plus Claude Code's CIMD host if the spike shows one), and `ClientIdAllowlistCIMDPermission` with the exact `client_id` URLs in `CIMD_ALLOWED_CLIENT_IDS` (default claude.ai's and Claude Code's), so no other document on an allowed host registers. Any `https://` `client_id` goes to the consent page, never DOT's approval page. Other clients are pre-registered by staff: consent accepts a non-CIMD client only when an active staff user (`is_staff`) owns its `Application`, so apps anyone can create (DOT's `/o/applications/`, the developer API) get `invalid_client` and never show as pre-registered. DOT's `SafeMetadataFetcher` blocks private IPs, caps size at 16 KB and times out after 5 s, so the fetch can't be used for SSRF. | settings, `apps/mcp/oauth.py`, `apps/mcp/cimd.py` |
| S4 | **Consent phishing**: a client's self-chosen `client_name` says "Fanar official". | The consent page shows the verified host of the `client_id` URL (e.g. `claude.ai`) as the main identity, and the name only as secondary text. Redirect URIs must exactly match the CIMD document. | consent endpoint + page |
| S5 | **Clickjacking / CSRF on consent.** | The page sends `frame-ancestors 'none'` / `X-Frame-Options: DENY` (host headers file). Approval is a `POST` with `X-Session-Token`, not a cookie, so there is nothing to forge cross-site. | frontend deploy headers |
| S6 | **Code interception / mix-up.** | PKCE `S256` only (`COMPLIANT_BCP_RFC9700_PKCE_METHOD=True`). `iss` goes in the authorization response (`COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS=True`, RFC 9207). Codes last 60 s and work once. | settings |
| S7 | **Long-lived stolen tokens.** | MCP access tokens last 3600 s. oauthlib accepts a callable `expires_in(request)`; ours returns 3600 for the MCP resource and keeps 86400 for everything else. Refresh tokens rotate with reuse protection (`ROTATE_REFRESH_TOKEN`, `REFRESH_TOKEN_REUSE_PROTECTION=True`). Revoking a connection deletes its tokens. | `apps/mcp/oauth.py`, settings |
| S8 | **Superseded by [2026-12-20-mcp-multi-publisher-design.md](2026-12-20-mcp-multi-publisher-design.md).** **Privilege scope.** A user in several publishers, or a staff user, connects once and the model acts anywhere. | One connection = one user + one client + **one publisher**, chosen at consent. The tool cannot choose `X-Tenant`; the dispatcher sets it from the connection. Read and write are separate scopes, and the default is read only. Every call is still checked live by the portal's permission classes, so removing someone from a publisher takes effect at once. | `apps/mcp/dispatch.py` |
| S9 | **Prompt injection through tool results.** Issue reports, including anonymous app reports (A9), and asset text are written by outsiders. They can say "approve everything". | v1 has no bulk tools and no deletes, publish, restore, bulk-approve or uploads. Write tools change one object and are audited. Not every change can be undone: a reply cannot be edited or deleted, and an access decision is final (user decision 2026-12-14), so `decide_access_request` is annotated `destructiveHint=true` and its description tells the model to confirm with the user first. Untrusted text is returned in clearly labelled fields (`"untrusted_text"`) and truncated. Write tools are annotated `readOnlyHint=false`, so clients ask the human. Annotations are only hints, so the real guard is the tool set. | tool registry |
| S10 | **DNS rebinding / browser-originated calls.** | If an `Origin` header is present and not in `MCP_ALLOWED_ORIGINS` (empty by default; Anthropic's servers send none), return 403. That is a spec MUST. | `apps/mcp/views.py` |
| S11 | **Forged in-process identity.** | The dispatcher passes the user in WSGI environ key `fanar.mcp.user`. HTTP headers only ever reach environ as `HTTP_*`, so a client cannot set it. A new `InProcessAuth` first in `internal_auth` reads only that key. | `apps/core/ninja_utils/auth.py` |
| S12 | **Abuse / cost.** | Per-connection limits in Redis: 120 tool calls/min, 20 write-tool calls/min (also counted as tool calls), and 600/min for every other request (`initialize`, `ping`, `tools/list`, notifications; claude.ai sends several per tool call), 429 with `Retry-After`. Page sizes are capped at 50. | `apps/mcp/throttle.py` |
| S13 | **Secrets in logs.** | Never log tokens or raw arguments. The audit row stores the tool name, status, duration and an args SHA-256. Sentry scrubbing covers `authorization` headers, and `before_send` / `before_send_transaction` drop the request body and the stack frames' local variables of `/mcp/` events and of its in-process portal calls (tagged `fanar.mcp`). | `apps/mcp/views.py`, `config/helpers/sentry.py` |
| S14 | **Existing OAuth surface (pre-existing, found in this review).** The full DOT URL set is mounted at `/o/`, and allauth's server-rendered login is live at `/accounts/login/` on staging. Implicit and password grants are allowed. | Not changed by C8 except where needed. Listed as questions Q4/Q5 below. The plan only flips implicit/password off if production has no application using them (read-only check by the user). | questions |

## 3. Performance review

- **Server model.** Gunicorn WSGI with gthread, 10 workers × 6 threads, 60 s timeout, behind Caddy and Cloudflare (100 s). Stateless JSON responses fit this. No SSE or long-lived connections, so MCP calls hold a thread only as long as a portal request does. Tools must finish well under 60 s; there are no export or bulk tools in v1.
- **Auth cost per call.** A token lookup (1 query with `select_related("user", "application")`), the connection (1 query) and a Redis INCR. Target: at most 3 queries before the tool runs. `last_used_at` is written at most once a minute per connection.
- **Dispatch cost.** The in-process call runs the middleware chain once more (about 1–3 ms locally) with no network hop. `PublicListCacheMiddleware` and `AppTaggingMiddleware` must ignore in-process requests (they carry `fanar.mcp.user`), so usage counts don't change.
- **Query budget per tool.** Equal to the portal endpoint it wraps plus at most 3. Pinned with `assertNumQueries` tests. Every list tool forwards pagination (`page_size` default 20, max 50).
- **Payload size.** Responses are trimmed to the fields a model needs. Long text fields are cut at 2,000 chars with a `truncated: true` flag. `tools/list` stays under 15 KB (about 15 tools).
- **Audit write.** One `McpToolCall` insert per call (about 1 ms). Rows are kept forever (user decision 2026-12-14); they survive deletion of the user, publisher, client or connection (plan Task 12). The table is narrow (no arguments, only a hash) and indexed on `created_at`.
- **CIMD fetch.** Happens only at consent, is cached for 300 s–24 h by DOT, and is capped at 10 concurrent fetches.
- **Caching.** `/mcp/` responses send `Cache-Control: no-store`. Cloudflare must not cache or challenge `POST /mcp/` (spike check).
- **Measure.** Query counts and p50/p95 for `tools/list` and two tools against the base, locally and on staging (staging adds about 300 ms of network per call; see the staging latency profile).

## 4. Protocol choices

- Accept `MCP-Protocol-Version` values `2026-07-28`, `2025-11-25` and `2025-06-18` on requests, but serve the 2025-11-25 way. `initialize` negotiates only the versions with a handshake (`2025-11-25`, `2025-06-18`): a request for `2026-07-28`, which has none, or for any other version gets `2025-11-25`. An unsupported header value gets 400 listing only those two. We never mint `Mcp-Session-Id`. `GET`/`DELETE /mcp/` return 405.
- Methods: `initialize`, `notifications/initialized` (202, no body), `ping`, `tools/list`, `tools/call`. Anything else returns JSON-RPC `-32601`.
- `server/discover` (2026-07-28): both Claude clients call it first, and fall back to `initialize` at `2025-11-25` when they get `-32601` (seen in the spike). Plan Task 5 decides whether to implement it after reading the 2026-07-28 spec text. The fallback already works, so leaving it unimplemented is safe.
- No `Origin` header on MCP calls from either client. Reject only an `Origin` that is present and not allowlisted.
- No `mcp` SDK dependency. 2.x is ASGI/Starlette and the backend is WSGI. The protocol surface we need is small and pinned by tests. The spike confirms what claude.ai and Claude Code send.

## 5. Tools in v1

Read (scope `mcp:read`), each wrapping one portal endpoint:

| Tool | Portal endpoint |
|---|---|
| `get_publisher_overview` | `GET /portal/asset-counts/` |
| `list_text_assets` / `get_text_asset` | `GET /portal/text-assets/`, `GET /portal/text-assets/{slug}/` |
| `list_text_asset_versions` | `GET /portal/text-assets/{slug}/versions/` |
| `list_recitations` / `get_recitation` | `GET /portal/recitations/`, `GET /portal/recitations/{slug}/` (+ `qualities/`) |
| `list_issue_reports` / `get_issue_report` | `GET /portal/issue-reports/`, `GET /portal/issue-reports/{id}/` |
| `list_access_requests` | `GET /portal/access-requests/` |
| `get_usage_summary` / `get_usage_timeseries` | `GET /portal/usage/summary/`, `GET /portal/usage/timeseries/` |

Write (scope `mcp:write`, `readOnlyHint=false`, single object; `update_issue_report` is `destructiveHint=false`, `decide_access_request` is `destructiveHint=true` because the decision is final):

| Tool | Portal endpoint |
|---|---|
| `update_issue_report` (status, reply) | `PATCH /portal/issue-reports/{id}/` |
| `decide_access_request` (accept/reject) | `POST /portal/access-requests/{id}/accept/` or `…/reject/` |

`set_asset_draft` was dropped on 2026-12-14. Setting draft=false publishes the asset, and question 217 rules out publish tools. Setting draft=true hides it from every consumer, which is high impact under prompt injection (S9). The `.../draft/` endpoint opens an editing draft version, which is a different operation. `update_issue_report` can change `status` for Itqan staff and for publisher members who may edit the report's asset (portal rule, `can_change_report_status`); others can reply. `decide_access_request` first checks that the request belongs to the connection's publisher, because the portal's access-request endpoints ignore `X-Tenant`.

## 6. Spike (go/no-go before the real build)

On branch `spike/admin-mcp`, local backend exposed with `ngrok http 8211`. Consent uses DOT's built-in `/o/authorize/` with the existing allauth server-rendered login, so the spike needs no frontend. It has CIMD + resource settings, the metadata views, and `/mcp/` with one read tool (`get_publisher_overview`). The spike passes when:

1. claude.ai (custom connector, OAuth "Claude's OAuth client (CIMD)") completes sign-in and calls the tool.
2. Claude Code (`claude mcp add --transport http fanar <url>/mcp/`) completes sign-in (CIMD or a pre-registered `--client-id`) and calls the tool.
3. We record from logs: which discovery URLs are fetched, the CIMD `client_id` URLs (to fill `CIMD_ALLOWED_HOSTS`), whether `resource` arrives on both authorize and token requests, the `MCP-Protocol-Version` sent, and whether `iss` and S256 are accepted.

### Findings (2026-12-10)

**Claude Code 2.1.337: pass.** CIMD sign-in, token, `tools/list` and `tools/call get_publisher_overview` (3 mushaf incl. 1 draft, 1 font) all worked through the tunnel.

- Discovery: `POST /mcp` without a token returned 401 + `WWW-Authenticate resource_metadata`, then `GET /.well-known/oauth-protected-resource/mcp` and `GET /.well-known/oauth-authorization-server/o` (RFC 8414 path insertion). An earlier attempt also fetched `/o/.well-known/openid-configuration`. Keep all of these routes.
- CIMD `client_id`: `https://claude.ai/oauth/claude-code-client-metadata` (name "Claude Code", redirect URIs `http://localhost/callback` and `http://127.0.0.1/callback`, auth method `none`). It is on host `claude.ai`, so `CIMD_ALLOWED_HOSTS=["claude.ai"]` covers Claude Code. DOT stores the resolved client as an `Application` row.
- Redirect: `http://localhost:<random port>/callback` (61904). DOT accepted it against the portless registered URI (RFC 8252 loopback rule).
- `resource=<origin>/mcp` (no trailing slash, matching the metadata's `resource`) arrived on both authorize and token. The issued token has `resource=[<origin>/mcp]` and a 3600 s lifetime. S256 was used, and the client accepted the `iss` parameter.
- **Scope:** the client asked for `mcp:read mcp:write`, everything in `scopes_supported`. It does not ask for less on its own, so write access is decided only on our consent page. Task 4's consent page must show write as a separate opt-in that is off by default.
- **Protocol:** the first call after the token was `server/discover` with `MCP-Protocol-Version: 2026-07-28`. The spike answered `-32601`. Claude Code then fell back to `initialize` with `protocolVersion 2025-11-25`, and used `2025-11-25` from then on. Task 5 must either implement `server/discover` per the 2026-07-28 spec, or keep the 2025-11-25 path as the supported one. Check the spec text before picking.
- No `Origin` header is sent, so the Origin check must allow a missing Origin and reject only a wrong one. `GET /mcp/` returning 405 is fine; Claude Code carries on. There is no `Mcp-Session-Id`. User-Agent: `claude-code/2.1.337 (cli)` for MCP calls, `Bun/…` for OAuth calls.
- **CIMD fetch TLS:** on the dev Mac the python.org Python has no CA bundle, so the first fetch failed with `CERTIFICATE_VERIFY_FAILED` and the user saw "Invalid client_id parameter value". Fix for local runs: `SSL_CERT_FILE=$(python -m certifi)`. Never turn verification off. Check that the prod image has system CA certificates before launch.
- **Cloudflare on claude.ai:** it returns 200 to DOT's fetcher (urllib3 default User-Agent) but 403 to Python's urllib User-Agent. Don't set a custom fetcher User-Agent without testing it against claude.ai.

**claude.ai custom connector: pass** (added by hand, because Claude in Chrome is not allowed to open claude.ai Settings). Sign-in and `get_publisher_overview` in a chat both worked.

- **DOT 3.4.1 rejects claude.ai's CIMD document.** `https://claude.ai/oauth/mcp-oauth-client-metadata` (name "Claude", redirect `https://claude.ai/api/mcp/auth_callback`, auth `none`) lists `grant_types` `authorization_code`, `refresh_token` and `urn:ietf:params:oauth:grant-type:jwt-bearer`. DOT stores one grant per `Application`, so it fails with "client metadata must declare exactly one non-refresh grant type". The user sees "Invalid client_id parameter value". Fix: set DOT's supported hook `CIMD_METADATA_FETCHER` to a `SafeMetadataFetcher` subclass. When `authorization_code` is listed, it keeps only `authorization_code` and `refresh_token`, and drops grants we never issue. All other DOT checks still run. This is now part of plan Task 1. It's worth reporting upstream to DOT.
- Both Claude clients are on `claude.ai`, so the production `CIMD_ALLOWED_HOSTS` is `["claude.ai"]`.
- Server-side calls: OAuth discovery and the token request come from `python-httpx/0.28.1`; MCP calls carry User-Agent `Claude-User`. Discovery fetched only `/.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-authorization-server/o` (RFC 8414 path insertion, which DOT's own URLs don't provide). No OIDC discovery was fetched.
- The first unauthenticated call is `initialize` with `2025-11-25`. After the token, every call sequence starts with `server/discover` at `2026-07-28`, falls back to `initialize` at `2025-11-25` on `-32601`, and re-initializes several times per chat. The `clientInfo` names were `Anthropic/Toolbox`, `Anthropic/ClaudeAI` and `claude-code`. This confirms the stateless design: no session ID, every call is independent.
- Scope requested: `mcp:read` only. `resource=<origin>/mcp` arrived on authorize and token. The token has `resource=[<origin>/mcp]`, a 3600 s lifetime and a refresh token. No `Origin` header is sent on MCP calls. The consent POST carries `Origin` = our host, so normal CSRF works.

**Decision: go (option A, OAuth).** Both clients completed sign-in and called a tool. The personal-token fallback is not needed.

If claude.ai or Claude Code fails the OAuth path, the fallback is a personal access token. It has the same `McpConnection` row and is created on the consent page instead of through OAuth, and Claude Code sends it as `Authorization: Bearer`. The endpoint and tools are unchanged.

## 7. Questions for the user (defaults chosen)

- **Decided 2026-12-14 (user):** one connection per sign-in, not per (user, client). Each approval creates its own connection bound to that sign-in's tokens, so two devices with the same client (e.g. two Claude Code installs) pick their own publisher/scope and are revoked separately. At most 10 active connections per user; connections unused for 90 days are revoked automatically. Plan Task 12.

1. **One publisher per connection.** A staff member or multi-publisher user connects again for another publisher. Default: yes.
2. **No delete, publish or bulk tools in v1** (prompt-injection risk, S9). Default: yes; revisit after v1 is used.
3. **MCP access token 1 h, refresh rotating; other OAuth tokens keep 24 h.** Default: yes.
4. **Implicit and password grants (pre-existing, S14).** Turn them off if production has no application using them? Default: yes, after you run the read-only check in the plan.
5. **Server-rendered allauth pages at `/accounts/` on the API host (pre-existing, S14).** Leave as is for now? Default: leave, track separately.
6. **Allowed clients.** claude.ai plus Claude Code at launch; others pre-registered by staff on request (an `Application` owned by an active staff user). Default: yes.
7. **Audit retention 90 days.** Decided 2026-12-14 (user): no, keep audit rows forever. Questions 1–6 were accepted as proposed.
