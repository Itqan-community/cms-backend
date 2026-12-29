# Authentication Guide

This document explains how authentication works in Fanar, covering both internal users and external developers.

---

## Overview

Fanar uses **two distinct authentication systems** for different user types:

| User Type | API | Authentication Method | Use Case |
|-----------|-----|----------------------|----------|
| **Internal Frontend Users** | `cms-api` | django-allauth (Headless JWT) | Publishers and staff managing content |
| **Developers** | Public API (`/`) | django-oauth-toolkit (OAuth2) | External developers accessing resources programmatically |

---

## 1. Internal Frontend Users (CMS)

### Authentication System: django-allauth

The `cms-api` is designed for **Publishers** and **staff members** who manage the content platform.

### Features

- **Headless Mode**: API-first authentication using JWT tokens
- **Social Authentication**: Login with Google, GitHub, etc.
- **Email/Password**: Traditional email-based authentication
- **Multi-Factor Authentication (MFA)**: Optional TOTP, recovery codes, and WebAuthn. Authenticator apps and passkey prompts show the account as "Fanar" (`MFA_TOTP_ISSUER`). Passkeys belong to `cms.itqan.dev` (`WEBAUTHN_RP_ID`) and also work on `fanar.itqan.dev`: the server accepts the origins in `WEBAUTHN_RELATED_ORIGINS`, and the browser checks the same list at `https://cms.itqan.dev/.well-known/webauthn`, so that file must stay reachable without a redirect
- **Session Management**: Track and manage active sessions

### Authentication Flow

```mermaid
sequenceDiagram
    participant User as Publisher
    participant Frontend as CMS Frontend
    participant CMS as cms-api
    participant Auth as django-allauth

    User->>Frontend: Navigate to login page
    Frontend->>CMS: POST /cms-api/auth/login
    CMS->>Auth: Validate credentials

    alt Email/Password Login
        Auth->>Auth: Verify email & password
        Auth->>CMS: Return JWT tokens
    else Social Login (Google/GitHub)
        Auth->>Google/GitHub: OAuth redirect
        Google/GitHub->>Auth: Return user info
        Auth->>CMS: Return JWT tokens
    end

    CMS->>Frontend: access_token + refresh_token
    Frontend->>User: Logged in successfully

    Note over Frontend,CMS: Subsequent requests use access_token

    Frontend->>CMS: GET /cms-api/resources<br/>Authorization: Bearer {access_token}
    CMS->>Frontend: Return resources
```

### Key Endpoints (django-allauth)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/cms-api/auth/login` | POST | Login with email/password |
| `/cms-api/auth/signup` | POST | Register new account |
| `/cms-api/auth/logout` | POST | Logout and invalidate tokens |
| `/cms-api/auth/token/refresh` | POST | Refresh access token |
| `/cms-api/auth/providers/google` | GET | Google OAuth login |
| `/cms-api/auth/providers/github` | GET | GitHub OAuth login |

### Documentation

For detailed django-allauth headless documentation, see:
- [django-allauth Headless Documentation](https://docs.allauth.org/en/latest/headless/introduction.html)

---

## 2. Developers (OAuth2 Client Credentials)

### Authentication System: django-oauth-toolkit

The public API (mounted at `/`) is designed for **external developers** who want to integrate Itqan resources into their applications.

---

## Developer Journey: Getting Started

### Step 1: Register an Account

Developers must first create an account via the **CMS Frontend GUI**.

```mermaid
flowchart LR
    A["Visit CMS Frontend"] --> B{"Choose Registration Method"}
    B --> C["Email/Password"]
    B --> D["Google OAuth"]
    B --> E["GitHub OAuth"]
    C & D & E --> F["Account Created"]
    F --> G["Email Verification<br/>(if required)"]
    G --> H["Login to CMS"]
```

**Registration Options:**
- Email/Password
- Google OAuth
- GitHub OAuth

---

### Step 2: Create an OAuth Application

After logging in, navigate to `/o/applications/` to create and manage OAuth applications.

```mermaid
sequenceDiagram
    participant Dev as Developer
    participant CMS as CMS Frontend
    participant OAuth as django-oauth-toolkit
    participant DB as Database

    Dev->>CMS: Login to account
    Dev->>CMS: Navigate to /o/applications/
    Dev->>CMS: Click "Create Application"

    Note over Dev,CMS: Fill out application form

    Dev->>CMS: Submit application details
    CMS->>OAuth: Create OAuth2 Application
    OAuth->>OAuth: Generate client_id
    OAuth->>OAuth: Generate client_secret
    OAuth->>DB: Save application
    OAuth->>CMS: Return credentials
    CMS->>Dev: Display client_id & client_secret

    Note over Dev: ⚠️ COPY AND SAVE client_secret<br/>It will only be shown once!
```

### Application Configuration

When creating an application, you can configure:

| Field | Description | Example |
|-------|-------------|---------|
| **Name** | Application name | "My Quran App Backend" |
| **Client Type** | `Confidential` (recommended) or `Public` | Confidential |
| **Authorization Grant Type** | OAuth flow type | `Client credentials` |
| **Redirect URIs** | Callback URLs (not needed for client credentials) | N/A |

### Auto-Generated Credentials

Each application receives:

- **`client_id`**: Public identifier for your application
- **`client_secret`**: Secret key (treat like a password!)

> ⚠️ **IMPORTANT**: The `client_secret` is shown **only once** during creation. Store it securely!

---

### Step 3: Obtain an Access Token

Use the `client_credentials` grant type to obtain an access token.

```mermaid
sequenceDiagram
    participant App as Developer App
    participant API as Public API
    participant OAuth as OAuth2 Provider

    App->>API: POST /o/token/<br/>grant_type=client_credentials<br/>client_id={client_id}<br/>client_secret={client_secret}

    API->>OAuth: Validate credentials

    alt Valid Credentials
        OAuth->>OAuth: Generate access_token
        OAuth->>API: Return access_token
        API->>App: {<br/>  "access_token": "abc123...",<br/>  "token_type": "Bearer",<br/>  "expires_in": 86400<br/>}
    else Invalid Credentials
        OAuth->>API: Authentication failed
        API->>App: 401 Unauthorized
    end
```

### Token Request Example

```bash
curl -X POST https://api.itqan.com/o/token/ \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "grant_type=client_credentials" \
  -d "client_id=YOUR_CLIENT_ID" \
  -d "client_secret=YOUR_CLIENT_SECRET"
```

**Response:**

```json
{
  "access_token": "AbCdEf123456...",
  "token_type": "Bearer",
  "expires_in": 86400,
  "scope": "read"
}
```

---

### Step 4: Use the Access Token

Include the access token in the `Authorization` header for all API requests.

```mermaid
sequenceDiagram
    participant App as Developer App
    participant API as Public API
    participant System as Fanar

    App->>API: GET /assets<br/>Authorization: Bearer {access_token}
    API->>API: Validate access_token

    alt Valid Token
        API->>System: Fetch assets
        System->>API: Return assets
        API->>App: 200 OK + assets data
    else Invalid/Expired Token
        API->>App: 401 Unauthorized
        Note over App: Request new token
    end
```

### API Request Example

```bash
curl -X GET https://api.itqan.com/assets \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN"
```

---

## Complete Developer OAuth Flow

```mermaid
flowchart TB
    Start["🚀 Start"] --> Register["1️⃣ Register Account<br/>(CMS Frontend)"]
    Register --> Login["2️⃣ Login to CMS"]
    Login --> CreateApp["3️⃣ Create OAuth Application<br/>(/o/applications/)"]
    CreateApp --> SaveCreds["4️⃣ Save client_id<br/>& client_secret"]

    SaveCreds --> Backend["5️⃣ Store credentials<br/>on Backend Server"]

    Backend --> RequestToken["6️⃣ Request Access Token<br/>POST /o/token/"]
    RequestToken --> ReceiveToken["7️⃣ Receive access_token"]

    ReceiveToken --> UseAPI["8️⃣ Make API Requests<br/>with Authorization header"]

    UseAPI --> TokenExpired{"Token<br/>Expired?"}
    TokenExpired -->|Yes| RequestToken
    TokenExpired -->|No| UseAPI

    style SaveCreds fill:#ff9
    style Backend fill:#f96
```

---

## Security Best Practices

### 🔐 Client Secret Protection

The `client_secret` represents **your application's identity** and access to our APIs.

| ✅ DO | ❌ DON'T |
|-------|----------|
| Store `client_secret` on your **backend server** | Embed in mobile apps or web frontend |
| Use environment variables or secret management | Commit to version control (Git) |
| Rotate credentials if compromised | Share credentials publicly |
| Keep credentials encrypted at rest | Hardcode in source code |

### Recommended Architecture

```mermaid
flowchart LR
    subgraph Client["Client-Side (Insecure)"]
        Mobile["📱 Mobile App"]
        Web["🌐 Web App"]
    end

    subgraph Backend["Your Backend Server (Secure)"]
        Server["🖥️ Backend API"]
        Secrets[("🔒 client_secret<br/>(Environment Variable)")]
    end

    subgraph Itqan["Fanar"]
        DevAPI["Public API (/)"]
    end

    Mobile & Web -->|"User requests"| Server
    Server -->|"Uses client_secret"| DevAPI
    Secrets -.->|"Reads"| Server
    DevAPI -->|"Returns data"| Server
    Server -->|"Returns data"| Mobile & Web

    style Secrets fill:#f96
    style Server fill:#9f9
```

**Why?**
- Mobile apps and web frontends can be **decompiled or inspected**
- Anyone with your `client_secret` can impersonate your application
- Keep secrets on the backend where they're protected

---

## Rate Limiting & Fair Use

### Application Monitoring

Each OAuth application represents your usage of Itqan APIs. We monitor application behavior to ensure fair use.

### Enforcement Actions

| Violation | Example | Action |
|-----------|---------|--------|
| **Excessive Requests** | 1000+ requests/second | Rate limiting |
| **Denial of Service (DoS)** | Intentional API flooding | Client blocking |
| **Terms of Service Violation** | Unauthorized data scraping | Account suspension |

### Rate Limits (Default)

| User Type | Limit |
|-----------|-------|
| No API key (grace period only) | 100 requests/hour |
| Authenticated (OAuth) | 1000 requests/hour |

> 📧 **Need Higher Limits?** Contact us to discuss your use case and request a rate limit increase.

### Fair Use Policy

We reserve the right to:
- **Rate limit** applications making excessive requests
- **Temporarily block** clients engaged in abusive behavior
- **Permanently revoke** access for repeated violations

**Recommendations:**
- Implement **caching** to reduce API calls
- Use **exponential backoff** for retries
- **Batch requests** when possible
- Monitor your application's **error rates**

---

## OAuth2 Scopes

| Scope | Description |
|-------|-------------|
| `read` | Default scope: a token requested without `scope` gets only this |
| `write` | Writing scope |
| `mcp:read` | Read a publisher's content through the Fanar MCP server (Claude) |
| `mcp:write` | Change a publisher's content through the Fanar MCP server |

The public API does not check `read`/`write` today, so every developer token has the same access. The MCP scopes are only granted through the MCP consent flow (see [OAuth for MCP clients](#oauth-for-mcp-clients)).

### Granular scopes (future)

Future versions will support granular scopes:

| Scope | Description |
|-------|-------------|
| `read:assets` | Read asset metadata and download files |
| `read:resources` | Read resource metadata |
| `write:assets` | Upload and modify assets |
| `admin` | Full administrative access |

---

## OAuth for MCP clients

The admin MCP server (C8) lets Claude (claude.ai, Claude Desktop and mobile, Claude Code) act for a publisher admin. How publishers connect Claude, the tool list and the operator settings are in [MCP.md](MCP.md). These clients use the authorization-code flow on the same django-oauth-toolkit server at `/o/`. The settings below apply to every OAuth client, not only MCP ones:

- **PKCE is required and must use `S256`.** A request without `code_challenge`, or with `code_challenge_method=plain`, is redirected back with `error=invalid_request`.
- **`iss` in the authorization response** (RFC 9207): the redirect carries `iss=<api host>/o` next to `code` and `state`. When `MCP_RESOURCE_URI` is set, the issuer is pinned to its API host (`OIDC_ISS_ENDPOINT` = `<api host>/o`, which the protected-resource metadata also names), so it is the same whichever host a request arrives on; it then also sets the OIDC issuer and the endpoint URLs in the discovery documents. When it is not set, the issuer follows the request host, as before. `MCP_RESOURCE_URI` is required while `MCP_ENABLED` is on, and outside `DEBUG` it must not be a loopback host: the system checks `mcp.E001`–`mcp.E003` (run by `migrate` and `manage.py check`) fail otherwise.
- **Loopback redirects on any port** (RFC 8252): a client registered with `http://127.0.0.1/…` or `http://localhost/…` may be called back on any port (Claude Code listens on a random one). Host, scheme and path must still match.
- **Only the authorization-code (with PKCE), client-credentials and refresh-token grants work.** The implicit grant (`response_type=token`) and the password grant are refused (RFC 9700), even for an application registered for them: the authorize request is redirected back with `unauthorized_client`, and the token request gets `unauthorized_client`.
- **Refresh tokens rotate**, and replaying a used one revokes the whole token family (`invalid_grant`).
- **No open client registration.** Dynamic Client Registration is off. A client may instead use the URL of its Client ID Metadata Document (CIMD) as its `client_id`, but only from a host in `CIMD_ALLOWED_HOSTS` (default `claude.ai`, which serves the documents for both claude.ai and Claude Code) and only when the URL is one of `CIMD_ALLOWED_CLIENT_IDS` exactly (default `https://claude.ai/oauth/mcp-oauth-client-metadata` and `https://claude.ai/oauth/claude-code-client-metadata`), so no other document served on an allowed host can register. Django-oauth-toolkit fetches the document and stores it as a public `Application`. A `client_id` URL is always sent to the consent page (see below); any other one gets `invalid_client` there, and no `Application` is created. Fanar narrows a document's `grant_types` to `authorization_code` and `refresh_token`, because claude.ai's document also lists `jwt-bearer`, which Fanar never issues. Other MCP clients must be pre-registered: an `Application` owned by an active staff user (`is_staff`). Apps anyone can create (DOT's `/o/applications/`, the developer API) or that no active staff user owns get `invalid_client` on the consent page, whatever they are named.
- **MCP tokens last 1 hour.** A token whose RFC 8707 `resource` is `MCP_RESOURCE_URI` (sent on the token request, or inherited from the authorization grant or the refresh token) expires after 3600 seconds. All other tokens keep 24 hours.

### Consent for MCP clients

DOT's own approval page never handles an MCP request. `/o/authorize/` treats a request as MCP when any requested scope starts with `mcp:`, its `resource` is accepted for `MCP_RESOURCE_URI`, or its `client_id` is an `https://` URL (a CIMD client, which is only for MCP: consent refuses its non-`mcp:` scopes), and redirects it (GET or POST, signed in or not) to `MCP_CONSENT_URL` with the query unchanged; while `MCP_ENABLED` is off it answers 404 instead. Every other request, including the developer flow above, runs through DOT as before.

The web app's consent page calls the portal API with the session token. While `MCP_ENABLED` is off every endpoint below answers 404 `mcp_not_enabled`; the web app then hides connected apps and the consent page says connecting apps is not available.

| Endpoint | What it does |
|----------|--------------|
| `GET /portal/mcp/authorize/?<authorize query>` | Validates the request through DOT (which fetches the CIMD document, bounded by its 5 s timeout) and returns `client_host` (the verified host of the CIMD `client_id` URL, e.g. `claude.ai`; `null` with `preregistered: true` for an app an active staff user owns), `client_name` (secondary), the requested `scopes`, the `publishers` the user may connect (active memberships; every publisher for staff), `is_staff` (so the page can word the "all" option) and `redirect_host`. |
| `POST /portal/mcp/authorize/` | Body `{query, publisher_ids, all_publishers, scopes, allow}`: `publisher_ids` is 1 to `MCP_MAX_PUBLISHERS_PER_CONNECTION` (1000) distinct ids, or `all_publishers: true` (which wins over `publisher_ids`, though their type and length are still validated; it stores no rows and covers every publisher the user can reach at each call, so also ones joined or created later). There is no single `publisher_id` field. Returns `{redirect_to}`: the client's callback with `code`, `state` and `iss`, or with `error=access_denied` when `allow` is false. On allow DOT mints a code bound to `MCP_RESOURCE_URI` with only the granted scopes, and a new `McpConnection` for the chosen publishers (one `McpConnectionPublisher` row each) is bound to that code. Each approval is its own connection: earlier ones, to the same client or not, are kept (two devices on one client each have their own publishers, scopes and revocation). |
| `GET /portal/mcp/connections/` | The user's active connections, one row per sign-in, newest first; an approval whose code expired before the app exchanged it is left out (`client_host`, `client_name`, `publishers` as `[{id, name}]` (empty for an "all" connection), `all_publishers`, `scopes`, `created_at`, `last_used_at`). |
| `DELETE /portal/mcp/connections/{id}/` | Revokes one of the user's own connections: deletes its access tokens, revokes their refresh tokens and voids its code if it was not exchanged yet. Other connections keep working (204; `connection_not_found` for anyone else's or one already revoked). Presigned R2 part URLs already returned by `start_recitation_track_upload` stay valid until they expire (at most one hour): R2 doesn't consult the connection, and revocation doesn't abort open uploads. The revoked connection can't finish them, so nothing reaches a track; `cleanup_stuck_multipart_uploads_task` aborts them later. |

Rules: only `mcp:` scopes (no `scope` means `mcp:read`, and `mcp:write` alone, a client's step-up after `insufficient_scope`, means `mcp:read mcp:write`; DOT's default `read` never reaches an MCP token), `resource` exactly `MCP_RESOURCE_URI`, `response_type=code`. The user grants a subset of the requested scopes that includes `mcp:read`, so `mcp:read` alone can be granted when `mcp:read mcp:write` was requested. Errors (400 unless noted):

| `error_name` | When |
|--------------|------|
| `invalid_client` | Unknown or non-allowlisted client, a hand-registered app that no active staff user owns, CIMD document not fetched or invalid, or a redirect URI the client did not register. No `redirect_to`: the user is not sent anywhere. |
| `invalid_request`, `invalid_scope`, `invalid_target`, `unauthorized_client`, `unsupported_response_type` | The OAuth error of that name (e.g. PKCE missing, a non-`mcp:` scope, a missing or other `resource`). `extra.redirect_to` returns the user to the client with the error and `iss`. |
| `scope_not_requested` / `read_scope_required` | The decision grants a scope that was not requested, or leaves out `mcp:read`. |
| `permission_denied` (403) / `publisher_not_found` (404) | One of the ids is not a publisher the user may connect / it does not exist (staff; a non-staff user gets 403 for an unknown id too). Nothing is created. |
| `no_publishers` | No id sent and `all_publishers` false, or `all_publishers` while the user can reach no publisher. |
| `validation_error` | The body is malformed, checked before anything else, also on a deny and with `all_publishers: true`: a `publisher_ids` entry that is not an integer (e.g. `"5"`) or a list longer than twice `MCP_MAX_PUBLISHERS_PER_CONNECTION`. |
| `too_many_publishers` | More than `MCP_MAX_PUBLISHERS_PER_CONNECTION` distinct ids (after de-duplication), up to twice that; longer lists fail as `validation_error`. Not raised on a deny or with `all_publishers`. |
| `connection_limit_reached` (409) | The user already has 10 active connections (`MCP_MAX_ACTIVE_CONNECTIONS`); they revoke one in their profile first. A connection holds a slot once a token is linked to it, or while its code can still be exchanged (DOT's `AUTHORIZATION_CODE_EXPIRE_SECONDS`). An approval whose code expired unexchanged never gets a token: it does not count, and the next approval revokes it. |

**Tokens and connections.** Every MCP access token is tied to the connection it was issued for (`McpTokenLink`), written by Fanar's OAuth validator (`apps.mcp.oauth_validator.McpOAuth2Validator`, set as DOT's `OAUTH2_VALIDATOR_CLASS`) in the same transaction as the token: on the code exchange from the connection consent bound to the code, and on each refresh from the refreshed token's connection. If that write fails, no token is issued and the code or refresh token can be used again. A refresh needs its connection to be active: the refresh locks the connection row in the token's transaction, so a refresh for a revoked connection (even one racing the revoke) gets `invalid_grant` and mints nothing. A daily task (`apps.mcp.tasks.revoke_idle_connections`, 04:20) revokes, the same way as `DELETE /portal/mcp/connections/{id}/`, every connection last used (or, never used, created) more than 90 days ago (`MCP_CONNECTION_IDLE_DAYS`). A token issued any other way (DOT's own authorize page, password or client-credentials grants) has no link and is refused at `/mcp/`. Developer tokens are not touched.

### Discovery

The protected-resource metadata (RFC 9728) is served at `/.well-known/oauth-protected-resource/mcp`, the URL the 401 challenge names. It names `MCP_RESOURCE_URI` as the resource, `<api host>/o` as its authorization server and only the `mcp:` scopes. There is none at the root `/.well-known/oauth-protected-resource` (a document there would have to describe the API host itself, RFC 9728 §3.3), and DOT's copies under `/o/.well-known/oauth-protected-resource` answer 404. The authorization-server metadata (RFC 8414) is served at `/.well-known/oauth-authorization-server/o` (the path-insertion form both Claude clients fetch) as well as DOT's `/o/.well-known/oauth-authorization-server`; its `issuer` is the same `<api host>/o`. Both, and the OIDC discovery document, list `none` among the token endpoint auth methods, because CIMD clients are public and send no secret (claude.ai falls back to dynamic registration without it); revocation lists it too. Introspection does not: it always needs client credentials or a token with the `introspection` scope. While `MCP_ENABLED` is off, the protected-resource document and `/.well-known/oauth-authorization-server/o` answer 404; DOT's own `/o/.well-known/...` documents stay, for the developer flow. Locally, CIMD fetches with the python.org Python on macOS fail with `CERTIFICATE_VERIFY_FAILED` unless `SSL_CERT_FILE=$(python -m certifi)` is set; never turn TLS verification off.

### Calling `/mcp/`

`POST /mcp/` (also `/mcp`) is a stateless, JSON-only MCP endpoint; it returns 404 while `MCP_ENABLED` is off. The global OAuth middleware skips it, and it checks the bearer token itself. A token is accepted only when it has not expired, its `resource` is `MCP_RESOURCE_URI` (an unrestricted token is refused), it carries `mcp:read`, it has a user (client-credentials tokens are refused), it is linked to an active `McpConnection` of that user and client (see "Tokens and connections" above), and the user can still reach at least one publisher of the connection: staff while one granted publisher exists, or an active member of a granted publisher; for an "all" connection, staff or an active member anywhere (checked in the same query as the link, so a user who lost every publisher gets 401, not an empty answer from an endpoint without a permission check). The scopes in effect are the token's scopes that the connection also granted. Responses:

| Status | When |
|---|---|
| 401 + `WWW-Authenticate: Bearer [error="invalid_token", ]scope="mcp:read mcp:write", resource_metadata="<api host>/.well-known/oauth-protected-resource/mcp"` | No token, or any check above fails (expired, revoked connection, public-API token...). The client signs in again. |
| 403 + `WWW-Authenticate: Bearer error="insufficient_scope", scope="mcp:read mcp:write", resource_metadata=...` | A write tool called on a read-only connection. The client can sign in again and ask for write; the challenge names read too, so the new connection keeps it. |
| 403 | An `Origin` header that is not in `MCP_ALLOWED_ORIGINS` (a missing `Origin` is fine). |
| 405 | Any method but `POST`. |
| 413 (`-32600`) | A body over 1 MiB (`MCP_MAX_BODY_BYTES`), refused from `Content-Length` before it is read. The message points to `start_recitation_timings_upload` for timings. |
| 400 | Malformed JSON (`-32700`), a batch or non-object body (`-32600`), an unsupported `MCP-Protocol-Version` (`-32022`). |
| 429 + `Retry-After` | Per connection and minute: over 120 tool calls (`tools/call`), over 20 write-tool calls (also counted as tool calls), or over 600 other requests (`initialize`, `ping`, `tools/list`, notifications...). |

Every response carries `Cache-Control: no-store`. Methods: `initialize` (its result carries the server `instructions`: every tool except `list_my_publishers` acts on the publisher named by `publisher_id`, so call it first and ask the user when unsure; negotiates `2025-11-25` or `2025-06-18`; a request for `2026-07-28`, which has no handshake, or any other version gets `2025-11-25`), `ping`, `tools/list`, `tools/call`; notifications get 202. `server/discover` and any other method get `-32601`, which makes the Claude clients fall back to `initialize` at `2025-11-25`. A connection's `last_used_at` is updated at most once a minute.

### Timing files: `POST /mcp/uploads/timings/`

Timing files go here instead of into tool arguments (`apps/mcp/timing_files.py`), so neither the 1 MiB cap nor the model's output limits them. `start_recitation_timings_upload` signs a token with `SECRET_KEY` (`django.core.signing`, its own salt) naming the connection, the publisher the start call named (its `publisher_id`, resolved like any tool call's), the recitation and the quality; it expires after one hour (`MCP_UPLOAD_URL_SECONDS`). A token signed before tokens named their publisher (three items, not four) is refused as invalid. Before signing it looks the recitation up in that publisher and resolves the quality as the portal upload does (`resolve_quality_for_asset`: the default when none is given, never a generated one), so the token names one concrete quality even if the default changes later; a wrong recitation or quality is refused there, before any token exists. The client POSTs the JSON files as multipart field `files`, with the token in the `X-Fanar-Upload-Token` header. The token is never put in the URL, and Caddy's access log drops the header (`deployment/docker/Caddyfile`; Caddy logs request headers and only redacts standard credentials itself), so logs never hold it. No bearer token is sent; the global OAuth middleware sees no `Authorization` header. The view checks, in order:

| Status (`error_name`) | When |
|---|---|
| 404 | `MCP_ENABLED` is off. |
| 403 `origin_not_allowed` | An `Origin` not in `MCP_ALLOWED_ORIGINS`. CORS allows every origin, so this is what keeps a web page from posting here. |
| 405 | Any method but `POST`. |
| 401 `invalid_upload_token` | No token, or a forged, altered or expired one; or its connection no longer passes `context_for_connection` (revoked, user inactive, or the user reaches none of the publishers it covers: the bearer-token rule). |
| 403 `insufficient_scope` | The connection was granted no `mcp:write`. |
| 403 `permission_denied` | The token's publisher fails `resolve_call_publisher` now, as a tool call naming it would: outside the connection's grant, or the user lost access to it. Same message as the tool error, audited with `publisher` empty and `requested_publisher_id` the token's publisher. |
| 413 `upload_too_large` | `Content-Length` over 50 MiB (`MCP_TIMING_UPLOAD_MAX_BYTES`), before the body is read. |
| 429 `rate_limited` + `Retry-After` | Counted as a write tool call (`allow_call(..., is_write=True)`). |
| 400 `too_many_files` / `no_files` | Over 114 files (`DATA_UPLOAD_MAX_NUMBER_FILES`), or none. |
| the portal's | The files go to `POST /portal/timing/upload/` through `call_portal`, as the connection's user on the token's publisher (`X-Tenant`), with the grant's recitation and quality. A 2xx answers with the same keys as `upload_recitation_timings` and the tool results' `publisher` (`id`, `name`); anything else with the portal's `error_name` and `message` (after the publisher's name, as a tool error), plus `file_errors` for `upload_failed`. |

The token is a bearer secret for that one recitation and quality until it expires, like the audio flow's signed R2 part URLs, but every use checks the connection and its publisher again. Each upload refused at the publisher check or reaching the portal leaves an `McpToolCall` row named `timing_files_upload`, with the publisher it acted on and the token's publisher as `requested_publisher_id`; its digest is a SHA-256 over every file's name and bytes (empty when refused before the files are read). In Sentry its transaction is `mcp:uploads/timings`, and `before_send` treats the path like `/mcp/`: it drops the body, the frames' `vars` and the `X-Fanar-Upload-Token` header (`send_default_pii` keeps headers). Cost: the portal's queries plus 3 (the connection check, the publisher check and the audit insert), whatever the number of files; one UPDATE more when `last_used_at` is over a minute old.

### How tools reach the portal

Tools do not re-implement portal logic. Each one calls a `/portal/` endpoint in-process (`apps.mcp.dispatch.call_portal`), through Django's full middleware stack, as the connection's user on the publisher the tool call names (`publisher_id`), which must be in the connection's grant and still reachable by the user. The portal's own permission checks, `PublisherMiddleware`, history attribution and error messages therefore apply unchanged, and removing a user from the publisher takes effect on their next call.

- **Identity.** The user is passed in the WSGI environ key `fanar.mcp.user`. HTTP headers only reach environ as `HTTP_*`, so no client can set it. `InProcessAuth`, first in the portal's `internal_auth`, reads only that key and accepts only an active `User`; any other value is a 401, never a fall back to other credentials. It is not in the OpenAPI schema.
- **Publisher.** `X-Tenant` is always the publisher id `call_tool` resolved and checked: `publisher_id` is required on every tool but `list_my_publishers`, must be in the connection's grant (an "all" connection: any publisher the user can reach now) and must still be reachable by the user, else the tool answers 403. Tool arguments cannot set `X-Tenant` any other way. A tool result carries `publisher: {id, name}`, and the audit row records the resolved publisher plus `requested_publisher_id`.
- **Nothing is carried over** from the `/mcp/` request: no cookies, session, `Authorization` or other headers. The inner request has only `Host` (the API host of `MCP_RESOURCE_URI`), the proxy HTTPS header when that host is HTTPS, `X-Tenant`, `Accept-Language` (the active language) and, with a body, `Content-Type: application/json` (or `multipart/form-data` when a tool sends files, e.g. timing files).
- **Paths.** Only paths under `/portal/` are allowed, checked after percent-decoding and dot-segment normalisation; encoded `?`, `#`, `%` and backslashes are refused.
- **Usage.** `PublicListCacheMiddleware` and `AppTaggingMiddleware` skip in-process requests, so they never count as public traffic.

### Tools

`tools/list` shows the tools the connection's scopes allow (`apps/mcp/tools/`). The read tools (`mcp:read`, annotated `readOnlyHint: true`, `openWorldHint: false`) each wrap portal GET endpoints:

| Tool | Portal endpoint |
|---|---|
| `list_my_publishers` | none: reads the connection's grant (one query), `{publishers: [{id, name}], all_publishers}` |
| `get_publisher_overview` | `GET /portal/asset-counts/` |
| `list_text_assets` / `get_text_asset` | `GET /portal/text-assets/`, `GET /portal/text-assets/{slug}/` |
| `list_text_asset_versions` | `GET /portal/text-assets/{slug}/versions/` |
| `list_recitations` / `get_recitation` | `GET /portal/recitations/`, `GET /portal/recitations/{slug}/` (its `qualities` list) |
| `list_issue_reports` / `get_issue_report` | `GET /portal/issue-reports/`, `GET /portal/issue-reports/{id}/` + `.../comments/` (newest 50) |
| `list_access_requests` | `GET /portal/access-requests/`, always filtered to the call's publisher (that list ignores `X-Tenant`) |
| `get_usage_summary` / `get_usage_timeseries` | `GET /portal/usage/summary/`, `GET /portal/usage/timeseries/` |
| `list_reciters` / `list_riwayahs` | `GET /portal/reciters/`, `GET /portal/filters/riwayahs/` (Fanar-wide lists, for the ids `create_recitation` takes) |

The write tools (`mcp:write`, annotated `readOnlyHint: false`, `openWorldHint: false`) each change one object; a read-only connection calling one gets 403 `insufficient_scope`. There are no publish or bulk tools, and no delete tools except a replacing upload's delete of one surah's draft track. The change is attributed to the connection's user: a report's status change and an access decision in the model's history (and the decision's `approved_by` / `rejected_by`), a reply as the comment's `author`. The result is the changed object, shaped like the read tools' output:

| Tool | Portal endpoint |
|---|---|
| `update_issue_report` (`status`, `reply`; `destructiveHint: false`, `idempotentHint: false`) | `PATCH /portal/issue-reports/{id}/` for the status (the portal lets staff and members who may edit the report's asset change it, `can_change_report_status`; the tool reports an error when the portal keeps the old one), then `POST /portal/issue-reports/{id}/comments/` for the reply. Whoever may change the status can set it again; the portal cannot edit or delete a comment |
| `decide_access_request` (`accept`, or `reject` with a reason; `destructiveHint: true`, `idempotentHint: true`) | `POST /portal/access-requests/{id}/accept/` or `.../reject/`. These ignore `X-Tenant`, so the tool first checks that the request is for an asset of the call's publisher and otherwise answers as for an id that does not exist. The decision is final (it cannot be undone in Fanar, and the developer is emailed), so the description asks the client to confirm with the user first |

The recitation upload tools (C17, `apps/mcp/tools/recitation_upload.py`, design in `docs/superpowers/specs/2026-12-16-mcp-recitation-upload-design.md`) are write tools that change only a recitation's draft (B40); nothing reaches apps until a version is published in the portal:

| Tool | Portal endpoint |
|---|---|
| `create_recitation` (`destructiveHint: false`, `idempotentHint: false`) | `POST /portal/recitations/` with the call's publisher as `publisher_id` |
| `start_recitation_track_upload` (`destructiveHint: true`, `idempotentHint: false`) | `POST /portal/recitation-tracks/uploads/start/`, then the part URLs are signed with the same storage service (no extra portal call per part). With `replace` the portal also needs the delete-recitation permission, lets the upload start although the surah has a draft track, and names that track and a digest of its audio and timings in the storage key (`-r{id}-{digest}`) |
| `finish_recitation_track_upload` (`destructiveHint: true`, `idempotentHint: false`) | `POST /portal/recitation-tracks/uploads/finish/`, with the quality taken from the storage key; a file name for another surah than the key's is refused. For a key that names a track (started with `replace`), the portal needs the delete-recitation permission and deletes that track (timings, generated copies) in the transaction that saves the new one, only while it is still the surah's draft with the same audio and timings (the quality is locked before the track, the order lower-bitrate generation uses); there is no `replace` argument at finish, and the Django admin finish, which does not check delete permission, refuses such a key (`replace_not_allowed`). An MP3 with no Xing/Info length header is refused (`mp3_length_header_missing`) and its object deleted |
| `abort_recitation_track_upload` (`destructiveHint: false`, `idempotentHint: true`) | `POST /portal/recitation-tracks/uploads/abort/` |
| `upload_recitation_timings` (`destructiveHint: true`, `idempotentHint: true`) | `POST /portal/timing/upload/` as a multipart form, one JSON file per timing object; on `upload_failed` the per-file errors are in the result |
| `start_recitation_timings_upload` (`destructiveHint: true`, `idempotentHint: true`) | None: it signs the token for `POST /mcp/uploads/timings/` (above), which calls `POST /portal/timing/upload/`. It reads the call's publisher's recitation and resolves the quality first (2 queries), and signs that publisher into the token; the hints describe the upload it allows |

- **Arguments** are the endpoint's own filters plus `page` / `page_size` (default 20; above 50 is capped at 50), plus the required `publisher_id` (not on `list_my_publishers`). Unknown arguments are refused. Slugs must be Django slugs, so a slug cannot route the call to another endpoint.
- **Results** come as `structuredContent` and the same JSON in a text block. They keep ids, slugs, names, status, dates and counts; file and thumbnail URLs, e-mail addresses and each row's publisher block are dropped; the call's own `publisher: {id, name}` is added at the top. Text written by others (report descriptions, locations and comments, reporter, developer and app names, access-request reasons, asset descriptions, version summaries) is wrapped as `{"untrusted_text": ..., "truncated": bool}` and cut at 2,000 characters.
- **Errors** never become JSON-RPC errors: an unknown tool, invalid arguments (with each field's message), a portal answer outside 2xx (its own message, status and `error_name`, plus field errors for a validation error) or a crash come back as a result with `isError: true`.
- **Audit.** Each tool call that reaches tool dispatch (an unknown tool and invalid arguments included) writes one `McpToolCall` row after it runs; calls refused before dispatch (authentication, 429 rate limit, a write tool on a read-only connection's 403 `insufficient_scope`) leave none: tool, `ok`, status (the portal's; 404 for an unknown tool, 422 for invalid arguments, 500 for a crash), duration and the SHA-256 of the validated arguments' canonical JSON, plus the connection, user, publisher and the client's `client_id`. Rows are kept forever: deleting the connection, user, publisher or client sets that reference to null and keeps the row (and the `client_id` text). The arguments themselves are never stored or logged. A failed audit write is logged and does not fail the call. In Sentry the `/mcp/` transaction is named `mcp:<method>`, or `mcp:tools/call:<tool>`. Its scope is tagged `fanar.mcp`, and `before_send` and `before_send_transaction` drop the request body and every stack frame's local variables (`vars`, in `exception` and `threads`) from events of `/mcp/` and of anything so tagged (the in-process portal calls), so tool arguments never reach Sentry.
- **Cost.** A tool call runs its portal endpoint's queries plus 4: the token lookup, the link lookup (with connection), the publisher check (the publisher with its grant and reach, one query) and the audit insert; `list_my_publishers` has no publisher check, so it is its own one query plus 3; `start_recitation_timings_upload` has no portal call, only its 2 lookups (so 6 in all). When `last_used_at` is more than a minute old, one more UPDATE runs. `decide_access_request` adds one more for its publisher check; `finish_recitation_track_upload` for a replacement adds the track delete's own queries.

---

## Application Self-Identification (API Keys)

### Architecture Decision
Fanar uses the existing **API Key system** (`X-API-Key` header) as the standard mechanism for application self-identification.

> 💡 **Key Decision:** OAuth2 Applications and custom app-identity headers are **NOT used** for application self-identification in this epic.

> **Not a contradiction:** the public API also accepts optional `X-Client-Name` and
> `X-Client-Version` headers (see [ARCHITECTURE.md](./ARCHITECTURE.md#client-release-identification)).
> Those are **diagnostic only** — self-reported, unverified, and never consulted for
> identity, authorization, or rate limiting. The one temporary exception is the API key grace
> period (see below), which reads `X-Client-Name`. The API key remains the sole application
> identity.

---
**Phase 1 decisions:** it does **not** replace OAuth2 or any existing auth method.
App identifiers are open (not secret-backed) — spoofing is technically possible and
accepted for now; a stricter scheme will follow only if abuse becomes a real problem.
Since the per-user identifier is fully anonymised (no PII), its usage history can be
retained indefinitely.
---

### Core Properties & Requirements

* **Application Self-Identification:** The API key serves as the application self-identification token (`1 Key = 1 App`).
* **Ownership Binding:** Every key is bound to a logged-in developer via `APIKey.user`. This ensures any application using the system can be mapped directly to a developer for contact and governance.
* **Multiple Applications Support:** A single developer can hold multiple keys (one per application). This is supported directly by the `unique_together = ("user", "name")` constraint on the `APIKey` model.
* **Schema Impact:** No database schema changes or new models are required. The existing `APIKey` model satisfies all requirements.
* **Invalid keys are rejected:** a request whose `X-API-Key` names no usable key (unknown prefix, wrong secret, revoked or expired) gets `401 invalid_api_key` from `ApiKeyAuth`, on every surface that tries API keys (public, tenant and `optional_auth` routes). It never falls back to the anonymous user.
* **A key is required on the public API** (`developers_api`): `PublicAuth` answers a request with no `X-API-Key` header with `401 authentication_required`. The tenant API and the web app's `/cms-api/` keep their own rules and still serve anonymous readers. Exceptions:
  * **Grace period.** The applications listed in `apps/core/ninja_utils/api_key_grace.py`, recognised by `User-Agent` or `X-Client-Name`, may call without a key until the end of `API_KEY_GRACE_LAST_DAY` (UTC, default `2027-02-28`). They are anonymous callers with the per-IP rate limit, and shared caches may not store their responses. The headers can be copied by anyone, which is accepted because the exception ends on that day without a deploy. After it, delete the module and its use in `PublicAuth`.
  * **Signed download links.** The `download_url` from `/packages/resolve/…` carries a one-hour token for that version, because `quran-pm` fetches it without the header.
  * **OAuth2 access tokens** are still accepted when `ENABLE_OAUTH2` is on.
  * `ENABLE_ANONYMOUS_TRAFFIC=True` (default `False`) opens the API to everyone. It is meant for local development.

## API Keys: Public Identifiers, Not Secrets

> **Note:** this section applies only to the `X-API-Key` identifier, not the OAuth2
> `client_secret` described above. The OAuth2 `client_secret` remains a true secret and
> must stay server-side per the guidance in **Security Best Practices**.

API keys issued by Itqan (`X-API-Key`) are **public application identifiers, not secrets**.
They are designed to be embedded directly in frontend and mobile client code. Unlike a
traditional API secret, an Itqan API key does not need to be protected from exposure by
the developer using it, that exposure is expected and is not a security incident.

### Threat model

An Itqan API key identifies *which application* is calling the API. It does **not** grant
privileged access, and it is not a bearer credential in the traditional sense:

- A leaked key allows the app to be identified and attributed, nothing more.
- A leaked key does **not** grant access to another developer's data, another app's
  identity, or any administrative capability.
- Abuse from a leaked or misused key is handled through **revocation and rate limiting**
  (with spoofing accepted as a known limitation in this Phase 1), not through treating
  the key as a confidential secret.

If a key is exposed in a public client bundle, no rotation is required as a security
response, though a developer may still choose to rotate it simply to obtain a new
identifier.

### Rotation and revocation

- **Rotation** is reframed: a developer rotates a key to get a *new identifier*, not
  because the old one "leaked." Rotation is a routine action, not an incident response.
- **Revocation** is unchanged and remains the primary abuse-control mechanism, it lets a
  developer (or Itqan) disable a specific app identity independent of whether the key was
  ever exposed.

### Storage

Because the key is non-secret to its intended developer audience, developers can view and
copy it from the dashboard at any time. There is no reveal-once restriction, and no
"click to reveal" gating — hiding the key by default would imply a secrecy requirement
that no longer applies.

This "view/copy anytime" behavior is only possible because of a storage change. Two
different threats are relevant here, and they are not the same thing:

1. A developer exposing *their own* key in a public client bundle, accepted, non-incident.
2. A breach of Itqan's own database, a single incident that could expose *every* app's
   key at once if keys were stored in plaintext.

The previous hash-only storage (irreversible by design) cannot support "view anytime" at
all, a one-way hash cannot be turned back into the original key. To enable re-viewability
while still protecting against (2), the raw key is stored **encrypted at rest**
(AES-256-GCM), with the encryption key managed separately from the database (e.g. via a
KMS or Django's secret management), rather than hashed irreversibly, and rather than
stored in plaintext. This is a deliberate departure from the hashed-at-rest default,
acceptable specifically because the key does not grant privileged access.


---

## Token Lifecycle

### Access Token Expiration

- **Lifetime**: 86400 seconds (24 hours). MCP tokens are the exception: 3600 seconds (see below).
- **Refresh**: Request a new token when expired
- **No Refresh Tokens**: Client credentials flow doesn't use refresh tokens

### Token Refresh Flow

```mermaid
sequenceDiagram
    participant App as Developer App
    participant API as Public API

    App->>API: API Request with access_token
    API->>App: 401 Unauthorized (Token expired)

    Note over App: Token expired, request new one

    App->>API: POST /o/token/<br/>grant_type=client_credentials<br/>client_id + client_secret
    API->>App: New access_token

    App->>API: Retry API request with new token
    API->>App: 200 OK + data
```

---

## Troubleshooting

### Common Issues

| Error | Cause | Solution |
|-------|-------|----------|
| `401 Unauthorized` | Invalid or expired token | Request a new access token |
| `403 Forbidden` | Insufficient permissions | Check application scopes |
| `429 Too Many Requests` | Rate limit exceeded | Implement backoff and caching |
| `invalid_client` | Wrong client_id or client_secret | Verify credentials |

### Getting Help

- 📚 [django-oauth-toolkit Documentation](https://django-oauth-toolkit.readthedocs.io/)
- 📚 [django-allauth Documentation](https://docs.allauth.org/en/latest/)
- 📧 Contact: [support@itqan.com](mailto:support@itqan.com)

---

## Quick Reference

### For Publishers (Internal Users)

1. Login via CMS Frontend
2. Use `cms-api` with JWT tokens
3. Supports email/password and social login

### For Developers (External)

1. Register account on CMS Frontend
2. Create OAuth application at `/o/applications/`
3. Save `client_id` and `client_secret`
4. Request access token via `POST /o/token/`
5. Use token in API requests: `Authorization: Bearer {token}`
6. **Keep `client_secret` on backend server only!**

---

**See also:**
- [Architecture Documentation](./ARCHITECTURE.md)
- [Roadmap](./ROADMAP.md) — planned self-identification auth model
- [API Documentation](http://localhost:8000/docs/)
