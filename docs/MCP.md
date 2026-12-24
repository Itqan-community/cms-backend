# Connecting Claude to Fanar (MCP)

Fanar has an MCP server. MCP is the way Claude talks to other apps. Once connected, Claude can read your publisher's content in Fanar, and with your permission make a few changes. It acts as you, in one publisher at a time, and can do only what you can do in the Fanar portal. One connection can cover several publishers.

This page is for publishers who want to connect Claude, and for the people who run Fanar. The technical details of the sign-in (OAuth) are in [AUTHENTICATION.md](AUTHENTICATION.md#oauth-for-mcp-clients).

## Server URL

| Environment | URL |
|---|---|
| Production | `https://api.cms.itqan.dev/mcp` |
| Staging | `https://staging.api.cms.itqan.dev/mcp` |

## Connecting

When you connect, Claude opens a Fanar page. Sign in if you are not signed in yet. The page shows the app asking for access (for example `claude.ai`). Pick the publishers Claude may work on: tick one or several, or choose **All my publishers**. Choose read only, or read and write. Then allow.

### claude.ai

1. Open **Settings → Connectors**.
2. Choose **Add custom connector**.
3. Paste the server URL and add it.
4. Choose **Connect** and finish the Fanar page.

### Claude Desktop and mobile

These apps use the connectors of your Claude account. Add Fanar once on claude.ai (or in Claude Desktop under **Settings → Connectors**) and it is there too.

### Claude Code

Run:

```bash
claude mcp add --transport http fanar https://api.cms.itqan.dev/mcp
```

Then run `/mcp` in Claude Code, pick `fanar` and finish the Fanar page in your browser.

## Tools

Every tool except `list_my_publishers` takes a required `publisher_id`: the publisher that call acts on. Claude is told (in the server's `instructions` and in each tool's description) to call `list_my_publishers` first, to ask you which publisher when you have not said and there is more than one, to keep using the same one for the whole task, and to say which publisher it acted on. Every result names the publisher it came from (`publisher: {id, name}`), and an error raised after the publisher is resolved starts with the publisher's name (refusals and validation errors do not).

If the call names a publisher the connection does not cover, the tool answers 403: "This connection does not include publisher {id}. Call list_my_publishers to see the publishers it covers." If you have since left that publisher: "You are no longer a member of {name}. Ask its admin, or pick another publisher from list_my_publishers." Each call is still checked live against your role in that publisher.

Read tools need `mcp:read`:

- `list_my_publishers`: the publishers this connection covers right now (`id` and `name`) and whether it was approved for all of them (`all_publishers`). It takes no `publisher_id`.
- `get_publisher_overview`: the publisher and how many assets it has of each type.
- `list_text_assets`: the publisher's text assets (tafsir, translation and so on).
- `get_text_asset`: one text asset, with its descriptions and published versions.
- `list_text_asset_versions`: a text asset's published versions, newest first.
- `list_recitations`: the publisher's recitations.
- `get_recitation`: one recitation, with its descriptions and audio qualities.
- `list_issue_reports`: issue reports users filed on the publisher's assets. As in the portal, this needs the "View Issue Reports" permission; without it you see only reports you filed yourself.
- `get_issue_report`: one issue report with its comments (same rule).
- `list_access_requests`: developers' requests for access to restricted assets.
- `get_usage_summary`: headline usage numbers for a date range.
- `get_usage_timeseries`: one usage number over time.
- `list_reciters`: search Fanar's reciters, for the id a new recitation needs.
- `list_riwayahs`: search riwayahs, each with its qiraah, for the ids a new recitation needs.

Write tools need `mcp:write`:

- **Write:** `update_issue_report`: reply on an issue report, or change its status. As in the portal, Itqan staff and publisher members who may edit the report's asset can change the status; replying needs the "Reply to Issue Reports" permission, except on a report you filed yourself.
- **Write:** `decide_access_request`: accept or reject a developer's access request. **The decision is final.** It cannot be undone in Fanar, and the developer gets an email. Claude is told to ask you first.

- **Write:** `create_recitation`: create a recitation for the publisher (names, reciter, riwayah, license...).
- **Write:** `start_recitation_track_upload`: start uploading one surah's MP3 (named like `002.mp3`). It answers with a signed upload URL for each part of the file. With `replace`, it starts a replacement of that surah's draft track and names that track (`replaces_track_id`). Claude is told to ask you first.
- **Write:** `finish_recitation_track_upload`: finish the upload with each part's `ETag`. This creates the surah's track. For an upload started with `replace`, this is the moment the track start named, with its timings and its generated lower-bitrate copies, is deleted, in the same step that saves the new one: an upload that fails or is cancelled deletes nothing. Rarely, finish can report an error after the swap was saved (the database's confirmation was lost), so after a finish error check the surah's draft track in the portal before retrying.
- **Write:** `abort_recitation_track_upload`: cancel an unfinished upload.
- **Write:** `upload_recitation_timings`: upload ayah timings, with word timings, for surahs that have their audio. One timing object per surah, in the same format as a timing file in the portal. It replaces the ayah timings of those ayahs. **Word timings and breath groups are each handled on their own, for the whole surah:** if the object has at least one usable word timing, its word timings replace all the surah's stored word timings, and the same for breath groups, so include every one you want to keep. A word or breath group without a usable start and end time (or a breath group without `ayah_numbers`) is skipped, not kept; the answer counts them in `words_skipped` and `sentences_skipped`. A level with no usable entries (not sent, empty, or every entry skipped) counts as left out. **If an ayah is added or an ayah's times change, each level the object leaves out is deleted**, because it no longer lines up: sending word timings without breath groups deletes the surah's stored breath groups. If no ayah is added and no ayah's times change, the levels it leaves out are kept as they are.
- **Write:** `start_recitation_timings_upload`: get a token to send timing files from disk to one recitation (and quality), instead of writing their contents into `upload_recitation_timings`. They are read and saved exactly the same way. See "Uploading timings" below.

These tools need the same permission in the portal as doing it there yourself (create recitation, update recitation, delete recitation to replace a track, upload timings). Everything they do goes into the recitation's draft. Apps get it only when someone publishes a version in the portal.

There are no tools to delete (other than replacing a surah's draft track), publish or change many things at once.

### Uploading audio

Audio does not go through the MCP connection. Claude uploads the file straight to Fanar's file storage, the same way the portal does:

1. `start_recitation_track_upload` with the recitation id, the file name and its exact size in bytes. The answer lists the parts: each has a byte range and a URL that works for one hour. Every part but the last is 8 MiB or larger; the last one can be smaller (even 1 byte). A file has at most 20 parts, so files can be up to 1 GiB. That limit applies to the size start is given; the storage URLs themselves don't check what they receive. Fanar records the size of the stored file, or 0 if storage can't report it.
2. Claude sends each part's bytes to its URL with an HTTP `PUT`, for example `curl -sS -D - -o /dev/null --upload-file part1 '<url>'`, and keeps the `ETag` header of each answer.
3. `finish_recitation_track_upload` with the recitation id, file name, key and upload id that start returned, and the parts' numbers and ETags. Fanar measures the stored file's size itself.

To replace a surah's draft track, pass `replace=true` to start. The upload's storage key then names that track and the state of its audio and timings. Finishing the upload deletes that track, its timings, and its generated lower-bitrate copies with their timings, only if it is still the surah's draft and its audio and timings haven't changed. The new track gets new copies only if lower-quality generation is on for it. If someone else saved a newer draft in the meantime, or changed the track's audio or timings (for example by restoring a version), the finish is refused as a duplicate and their draft is kept. Finish has no `replace` argument, so an ordinary upload can never delete anything. A replacement can only be finished through the portal API (which MCP uses), where delete permission is checked again; the Django admin upload refuses it.

This needs a Claude that can run commands and reach the storage host (`*.r2.cloudflarestorage.com`), such as Claude Code. On claude.ai it works only if code execution may reach that host.

### Uploading timings

There are two ways, and both check each surah exactly like a timing file uploaded in the portal. If one is wrong, or two are for the same surah, nothing in that request is saved, and the answer says which file and why. A surah with no draft audio track is different: it is skipped and listed in `missing_tracks`, and the other surahs' timings are saved.

- **In the tool call** (`upload_recitation_timings`): Claude writes the timing objects into the call, which must stay under 1 MB. This suits a few surahs, and works on claude.ai without running commands.
- **As files** (`start_recitation_timings_upload`): for timing files on disk, such as a whole recitation's word timings (about 10 MB). Claude never writes the files' contents; it sends them with a command:
  1. `start_recitation_timings_upload` with the publisher, the recitation id (and the quality id, if not the default). Fanar checks the recitation and quality in that publisher now and puts the publisher's and the quality's ids in the token, so a later change of the default quality doesn't move the upload. The answer has the upload URL (`<api host>/mcp/uploads/timings/`), a token that works for one hour, and a ready `curl` command.
  2. Claude POSTs the JSON files as the multipart field `files`, with the token in the `X-Fanar-Upload-Token` header: `curl -sS -H 'X-Fanar-Upload-Token: <token>' -F files=@001.json -F files=@002.json '<url>'`. Up to 114 files and 50 MiB per request; more can go in further requests with the same token. The answer is JSON: the same counts as `upload_recitation_timings`, or `error_name`, `message` and, for bad files, `file_errors`.

  The token is tied to your connection, to the publisher named in the start call and to that one recitation and quality: every upload with it acts on that publisher, whichever publisher later calls name. Each request is checked again: revoking the connection, removing you from that publisher or taking away write access stops it at once, and the portal checks your "Upload Timings" permission as usual. Anyone who has the token can upload timings to that recitation until it expires, as with the audio upload links. This needs a Claude that can run commands and reach the Fanar API host, such as Claude Code.

## Scopes

- `mcp:read`: Claude can read. Every connection has it.
- `mcp:write`: Claude can also use the write tools. It is off unless you turn it on when you connect.

## Connections

- Every sign-in is its own connection, with its own publishers and scopes. claude.ai, Claude Desktop and mobile share one connection, because they use the connectors of your Claude account. Claude Code has its own, one per machine you sign in on.
- You can have up to 10 active connections. To add another, revoke one first.
- A connection that is not used for 90 days is revoked automatically. Connect again to use it.
- To revoke a connection yourself, open your profile in Fanar. It stops working at once. Your other connections keep working. One exception: upload links it was already given go straight to file storage, which doesn't check the connection, so its client can still send those file parts until the links expire (one hour at most). It can't finish the upload, so nothing reaches the recitation, and the unfinished upload is cleaned up later.
- A connection covers the publishers you ticked, or **all** of them. "All" is live: it covers every publisher you can reach at the time of each call, including ones you join later (for Itqan staff, every new publisher), and it stores no list. A list connection covers exactly the publishers you ticked, as long as you are still a member of them (staff: while they exist). Up to 1000 can be ticked (`MCP_MAX_PUBLISHERS_PER_CONNECTION`).
- A grant is never edited. To add a publisher, connect again with the full set, then revoke the old connection in your profile (the new one takes one of the 10 slots). To work in another publisher already on the connection, ask Claude to switch; you do not sign in again.
- Rolling the migrations back past `0005` keeps each list connection's first publisher (by name) and deletes "all publishers" connections, which the old model cannot express, and list connections whose granted publishers were all deleted since (their tokens are left unlinked and the older code refuses them); their audit rows stay. Rolling back past `0004` also drops `McpToolCall.requested_publisher_id`, so export the refused calls first if you need them (`SELECT * FROM mcp_mcptoolcall WHERE requested_publisher_id IS NOT NULL AND publisher_id IS NULL`).
- The old `mcp_mcpconnection.publisher_id` column stays for one release, nullable and without its foreign key, because deploys migrate while the previous web still serves requests and reads it (`0006`). A later release drops it.
- A connection stops working (Claude signs in again) when you can no longer reach any of its publishers.

## Audit

Fanar keeps a row for every tool call that reaches a tool, including an unknown tool or invalid arguments: which tool, who, which publisher the call acted on (and the publisher id the model asked for, kept as a number so a refused attempt at a publisher outside the connection is still visible), which app, when, and whether it worked. Calls refused before that are not recorded: a sign-in that fails, a rate-limited call, or a write tool called on a read-only connection (refused with 403). Recording is best effort: if the row cannot be written, the error is logged and the call still returns its result. Fanar does not keep what you asked or what the tool was given, only a fingerprint of it. These rows are kept forever. When the connection, the user, the publisher or the app is deleted, the row stays and only its link to that record is cleared; the app's `client_id` is kept as text.

## For operators

### Settings

| Setting | What it does |
|---|---|
| `MCP_ENABLED` | Turns the server on. While it is off, `/mcp/`, the consent and connected-apps endpoints (`/portal/mcp/...`), MCP sign-ins at `/o/authorize/` and the MCP discovery documents answer 404, and the web app hides connected apps. |
| `MCP_RESOURCE_URI` | The server URL above, with no trailing slash. It also fixes the OAuth issuer to that API host. |
| `CIMD_ALLOWED_HOSTS` | Hosts whose apps may sign in on their own (Client ID Metadata Documents). The default `claude.ai` covers claude.ai, Claude Desktop, mobile and Claude Code. Other apps need a client that staff create: an OAuth application owned by an active staff account. Apps other users register are refused on the consent page. |
| `CIMD_ALLOWED_CLIENT_IDS` | The exact Client ID Metadata Document URLs that may sign in on their own, comma-separated. Both this and `CIMD_ALLOWED_HOSTS` must allow an app. The default is claude.ai's (`https://claude.ai/oauth/mcp-oauth-client-metadata`, also used by Claude Desktop and mobile) and Claude Code's (`https://claude.ai/oauth/claude-code-client-metadata`). |
| `MCP_ALLOWED_ORIGINS` | Browser origins allowed to call `/mcp/`. Claude sends no `Origin`, so leave it empty. |
| `MCP_CONSENT_URL` | The Fanar page that asks for consent. It defaults to `FRONTEND_BASE_URL` + `/oauth/authorize`. |

Set `MCP_RESOURCE_URI` before, or in, the deploy that turns `MCP_ENABLED` on. Its checks run in `migrate` and `manage.py check`, so a deploy with a bad value stops before it serves:

- `mcp.E001`: `MCP_ENABLED` is on but `MCP_RESOURCE_URI` is not set.
- `mcp.E002`: `MCP_RESOURCE_URI` is not an absolute `http` or `https` URL.
- `mcp.E003`: `MCP_RESOURCE_URI` points at a loopback host (such as `localhost`) while `DEBUG` is off.

A daily task at 04:20 (Riyadh time) revokes connections unused for 90 days.

Tokens Claude holds stay MCP-only for their whole life: the rest of the API refuses any token with an `mcp:` scope, whatever `MCP_RESOURCE_URI` says now. Removing an app from `CIMD_ALLOWED_CLIENT_IDS` stops new connections at once; revoke its existing ones with the command below, filtered by `application__client_id`.

Before you roll the backend back to a release without MCP, revoke every MCP connection first. Older code does not know MCP tokens and would accept them on the rest of the API until they expire:

```bash
python manage.py shell -c "from apps.mcp.models import McpConnection
for c in McpConnection.objects.filter(revoked_at__isnull=True): c.revoke()"
```

### Sentry

Every MCP request that passes authentication, the protocol-version check, the scope check and the rate limit gets an `mcp.server` span, so it shows in Sentry's MCP monitoring (Insights → AI → MCP). The server is our own JSON-RPC code rather than the official `mcp` package, so Sentry's `MCPIntegration` cannot see it and the span is added by hand (`apps/mcp/views.py`).

| Attribute | Value |
|---|---|
| span name | `tools/call <tool>` for a tool call, otherwise the method (`initialize`, `tools/list`, `ping`, ...) |
| `mcp.method.name` | The method. Methods we don't serve are `other`. |
| `mcp.tool.name` | The tool. Names that are not registered are `unknown`, so clients cannot create new span or transaction names. |
| `mcp.request.id` | The JSON-RPC id. |
| `mcp.session.id` | The connection id. The server is stateless, so the connection (one per sign-in and app) stands in for a session. |
| `mcp.transport` / `network.transport` | `http` / `tcp` |
| `mcp.protocol.version` | The negotiated `MCP-Protocol-Version`. |
| `mcp.tool.result.is_error` | Whether the tool call failed, including unknown tools, invalid arguments and malformed params. |
| `mcp.tool.result.content_count` | How many content blocks the tool returned. |

The span never carries the tool arguments or the result content: we do not set `mcp.request.argument.*` or `mcp.tool.result.content`, the same rule that strips the request body from MCP error events. The transaction is named `mcp:<method>` or `mcp:tools/call:<tool>`, and every event from an MCP request is tagged `fanar.mcp`. Spans follow `SENTRY_TRACES_SAMPLE_RATE`.

### Icon

The server names the Fanar icon in `initialize` (`serverInfo.icons`, MCP 2025-11-25), with the title "Fanar" and the web app as `websiteUrl`. The icon is `https://<api host>/mcp/icon.png`, a 192×192 PNG served by the backend on the server's own origin, as the spec asks. The API host also serves `/favicon.ico`. Both are public, cached for a day, and served even while `MCP_ENABLED` is off. The source is `apps/mcp/icons/fanar-icon.svg`, made from the web app's logo.

claude.ai does not read `serverInfo.icons` for custom connectors yet. It shows the favicon Google's favicon service has for the connector's domain, and it looks the domain up as the last two labels of the host (`itqan.dev`, not `api.cms.itqan.dev`). So on claude.ai the icon is the favicon of `itqan.dev`. The backend's icon takes over when Claude reads `serverInfo.icons` or looks up the full host.

### Cloudflare

These paths on the API host must not be cached and must not be challenged (no bot check, no managed challenge):

- `POST /mcp/` (and `/mcp`) and `/o/token/`: called by Claude's servers and by Claude Code, not by a browser, so they cannot pass a challenge. `/mcp/` answers with `Cache-Control: no-store`.
- `/.well-known/oauth-protected-resource*` and `/.well-known/oauth-authorization-server/o`: claude.ai fetches these from its servers.
- `/o/authorize/`: it redirects to the consent page with the client's query.
- `/portal/mcp/*`: the consent page and connected apps call it.
- `GET /mcp/icon.png` and `GET /favicon.ico`: favicon services and Claude fetch them without a browser.
- `POST /mcp/uploads/timings/`: Claude Code sends timing files here with a command (no browser), up to 50 MiB per request (`MCP_TIMING_UPLOAD_MAX_BYTES`), which is under Cloudflare's 100 MB request limit on every plan. It answers with `Cache-Control: no-store`.

Checked on staging on 2026-12-17 through Cloudflare, with Claude Code and claude.ai: no challenge, nothing cached.
