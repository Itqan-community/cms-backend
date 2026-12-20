# MCP: upload a recitation and its timings from Claude (C17)

Date: 2026-12-16. Roadmap item: C17 in `cms/TODO.md`. Builds on the admin MCP server (C8, `2026-12-09-admin-mcp-design.md`).

## 1. Goal

From Claude, a publisher admin can create a recitation, upload its surah audio (new or replacing a draft track) and upload its ayah and word timings. Everything lands in the recitation's **draft** (B40). Apps see nothing until someone publishes a version in the portal, so these tools never publish.

## 2. Rules (same as the existing write tools)

- Scope `mcp:write` to see and call them, and the user's own portal permission on the connection's publisher. Each tool calls the portal endpoint in-process through `call_portal`, so `@permission_required`, `PublisherMiddleware` and the endpoint's own validation run unchanged. Missing permission comes back as the portal's 403.
- The publisher is always the connection's. No tool takes a publisher. `create_recitation` sends the connection's publisher as `publisher_id`. The upload endpoints scope the recitation with `request.publisher_q()` (the connection's `X-Tenant`), so another publisher's recitation id gets the portal's 404.
- One object per call (one recitation, one surah file, one timing upload of a few surahs). Every call leaves an `McpToolCall` audit row. Writes count toward the 20 writes/min limit.
- No business rule is re-implemented. Names, slug, reciter/qiraah/riwayah checks: `RecitationService.create_recitation`. File name, surah number, duplicates, quality, storage key: `AssetRecitationAudioTracksDirectUploadService`. Timing format and checks: `bulk_upload_recitation_ayah_timestamps`.

## 3. Tools

### Read (`mcp:read`), to find the ids `create_recitation` needs

| Tool | Portal endpoint | Permission |
|---|---|---|
| `list_reciters` (search, page) | `GET /portal/reciters/` | `portal_read_reciter` |
| `list_riwayahs` (search, qiraah_id, page) | `GET /portal/filters/riwayahs/` | signed in |

### Write (`mcp:write`)

| Tool | Arguments | Portal endpoint(s) | Permission |
|---|---|---|---|
| `create_recitation` | names and descriptions (ar/en), `reciter_id`, `qiraah_id`, `riwayah_id`, `madd_level`, `meem_behaviour`, `year`, `license`, `is_open_access`, `slug` | `POST /portal/recitations/` | `portal_create_recitation` |
| `start_recitation_track_upload` | `recitation_id`, `filename` (`002.mp3`), `size_bytes`, `quality_id`?, `replace`? | `POST /portal/recitation-tracks/uploads/start/` (with `replace`, it deletes nothing; see Replace below) | update or create recitation; `replace` also needs delete recitation |
| `finish_recitation_track_upload` | `recitation_id`, `filename`, `key`, `upload_id`, `parts` [{`part_number`, `etag`}], `duration_ms`?, `generate_lower_qualities`? | `POST /portal/recitation-tracks/uploads/finish/` (completes the R2 upload, swaps out the track the key names, creates the track, rebuilds the JSON). No size: the portal reads the stored object's | update or create recitation; `replace` also needs delete recitation |
| `abort_recitation_track_upload` | `key`, `upload_id` | `POST /portal/recitation-tracks/uploads/abort/` | update or create recitation |
| `upload_recitation_timings` | `recitation_id`, `quality_id`?, `surahs` (timing objects) | `POST /portal/timing/upload/` (multipart, one file per object) | `portal_upload_timing` |
| `start_recitation_timings_upload` (amendment, 2026-12-20) | `recitation_id`, `quality_id`? | none; the files go to `POST /mcp/uploads/timings/`, which calls `POST /portal/timing/upload/` (see §5) | `portal_upload_timing`, checked at upload |

## 4. Audio: how the bytes travel

Audio can't go in tool arguments (the MCP body limit is 1 MiB, and the model would have to hold the file). The tools wrap the portal's direct-to-R2 multipart flow that the web app already uses:

1. `start_recitation_track_upload` calls the portal's start endpoint (all its checks: file name, surah, quality, duplicate). It then presigns a `PUT` URL for every part with the same service (`sign_part`). The answer has the `key`, `upload_id`, the part size and, per part, its number, URL and byte range, plus a short how-to.
2. The client PUTs each byte range to its URL (for example `curl --upload-file`) and keeps each response's `ETag` header.
3. `finish_recitation_track_upload` sends the ETags to the portal's finish endpoint. That completes the upload, creates the draft track (waveform and lower-bitrate copies are queued as in the portal) and rebuilds the recitations JSON.
4. `abort_recitation_track_upload` drops an unfinished upload. Uploads left behind are also cleaned up by the existing stuck-upload task.

Parts are signed in the tool rather than with one in-process call to `sign-part/` per part. Signing is local (no network, no query). The key was issued a moment earlier by the portal's start call, which already checked the user, the publisher and the recitation. A file of N parts would otherwise cost N extra portal calls (about 5 queries each). If signing fails after R2 opened the upload, the tool aborts that upload before returning the error, since the client never got its `upload_id` (if the abort fails too, the stuck-upload cleanup takes it). A request cut off after start but before the answer reaches the client leaves the upload to that cleanup as well.

Part size: 8 MiB (the web app's chunk), raised so that a file has at most 20 parts (all parts but the last the same size, as R2 requires; the last can be smaller, down to 1 byte). Files up to 1 GiB. URLs last 1 hour.

`finish` takes the quality from the storage key (not from an argument) and refuses a file name whose surah differs from the key's, so the track row always matches its file.

**Replace** (revised 2026-12-17, user: swap at finish). The portal refuses a second draft track for the same surah and quality (`duplicate_track`, 409). `replace=true` is passed to the portal's upload `start`. Start then lets the upload begin although the surah has a draft track, deletes nothing, and names that track in the storage key with a digest of the audio and timings it has at start (`{surah}-{token}-r{track id}-{state digest}.mp3`). R2 binds a key to its multipart upload, so finish can neither drop nor change it, and finish takes no `replace` argument (revised after review: a flag at finish let an ordinary upload turn into a deletion, and picking the draft by surah at finish could delete a newer draft saved since start). Finish deletes the named track, only while it is still the surah's draft with that audio and those timings (a newer draft, or this one after a version restore or an edit changed its audio or timings, is kept and the upload fails as a duplicate), with its timings and generated copies (`RecitationService.delete_tracks`), in the transaction that creates the new track: if the new track can't be saved the old one stays, and an upload that fails or is aborted never touches it. One exception: if the database commits but its acknowledgment is lost, finish reports an error although the swap happened, so after an error the user checks the draft in the portal before retrying. Both steps need the delete-recitation permission, checked at start so no bytes are sent for a replacement finish would refuse. Published versions keep their own files (B40). `start_recitation_track_upload` keeps `destructiveHint` (it is where the client declares a replacement), and its description asks the client to confirm with the user.

Once finish has saved the track (and any swap), refreshing caches and rebuilding the recitations JSON can no longer fail the call: a failed rebuild is logged and queued as a task, and the answer still carries the new and replaced track ids. Queuing is best-effort: if it fails too, that is logged and the call still succeeds with no retry pending. Nothing then rebuilds the JSON on its own; an operator runs `sync_recitations_json_task` for that quality (the log line names it).

**Known limits (not in this PR):** a timing upload targets each surah's current draft track; it can't yet require the track id that finish returned, so a track replaced between the two calls gets the timings (TODO C17). The 1 GiB limit shapes the upload plan and the signed part count; it does not cap what R2 accepts per part. Fanar records the measured size. A finish whose answer is lost after commit can't be replayed: finishing again fails, so the user checks the surah's draft track in the portal before starting another replacement (no MCP read tool returns track ids yet). The replaced track's files are removed by the same after-commit task as an explicit delete; if that task never runs, the files stay in R2 unreferenced.

**Who may finish a replacement:** only the portal finish, after checking delete permission again; it passes `allow_replace` to the shared service. The Django admin finish doesn't check that permission, so the service refuses a replacement key from it (`replace_not_allowed`, 403) before completing anything. The swap locks the quality before the track, the order lower-bitrate generation locks them in, so the two can't deadlock.

## 5. Timings

Timings are small JSON, so they travel in the arguments: `surahs` is a list of timing objects in the portal's upload format (one per surah: `surah_number`, `ayahs` with `start`/`end` in seconds and optional `words`, optional `breath_groups`; Munajjam v1/v2). The tool sends each object as one JSON file to the portal's upload endpoint, so it is parsed and checked exactly like a portal upload: riwayah check, `audio_sha256` manifest check, end before start, missing tracks. One bad file (or two files for one surah) rolls back the whole upload, and the tool returns the portal's per-file errors. A surah with no draft track is not an error: the portal skips it, lists it in `missing_tracks` and still saves the other surahs' timings. Word timings come in the ayahs' `words` arrays, as in the portal file. Limits: 114 objects per call, and the whole request must stay under the endpoint's 1 MiB.

**Amendment (2026-12-20): timing files.** "Timings are small" was wrong for word timings: a whole recitation's word timings and breath groups are about 10 MB, ten times the body cap. Even under the cap, the model would have to write every byte as output tokens, which is why audio never goes in arguments either. A publisher's session uploaded Al-Fatiha inline and could not send the other 113 surahs. `start_recitation_timings_upload` now returns a token signed with `SECRET_KEY` for that connection, recitation and quality (one hour; the quality is resolved at signing, the default when omitted, so the token names one concrete quality), and the client POSTs the files from disk to `/mcp/uploads/timings/` with `curl`, token in `X-Fanar-Upload-Token`. That endpoint checks the connection again (revoked, inactive, removed member, no `mcp:write`), caps the body at 50 MiB from `Content-Length`, counts as a write call for the rate limit, and forwards the files to the portal endpoint, so validation is unchanged. The token travels in a header, which Caddy's access log drops. Why not R2, like audio: timings must be parsed by the portal anyway, and one direct request needs no staging bucket, no finish call and no cleanup, and gives the result in the same response. The inline tool stays for clients without a shell (claude.ai). Since C21 (one connection, several publishers) the token also names the publisher the start call named, and the upload acts on that publisher, checked again with `resolve_call_publisher` (`docs/AUTHENTICATION.md`). Measured with real `curl` on 114 generated surahs (8.9 MB, 6,236 ayahs, 149,664 words): one request, 9.5 s locally.

Found while measuring: a re-upload that changes every ayah's times ran about 9,000 queries, because the import loaded existing timings with `.only(...)` and `bulk_update_with_history` reads every field for the history rows (one query per deferred field and row). It now loads whole rows: 728 queries, 13.8 s down to 9.4 s locally. At staging's ~5 ms per query, that is the difference between about 45 s and 4 s of round-trips, against gunicorn's 60 s timeout. The web app's upload benefits too.

## 6. Results

Shaped like the read tools: ids, slugs, names, status and counts. No file URLs except the presigned upload URLs `start` must return. The recitation from `create_recitation` has the same shape as `get_recitation`.

## 7. Performance

Each tool costs its portal endpoints' queries plus 3 (MCP auth: token, connection; the audit insert). `replace` adds a draft lookup and the track's timing fingerprint (5 queries) at start; finishing a replacement adds the quality and track locks, the fingerprint again, and the track delete's own queries. Signing parts costs no query. Pinned with query-count tests (`test_each_upload_tool_query_budget`).

Measured locally (tool total, of which the portal's own): `create_recitation` 31 (28), `start_recitation_track_upload` 8 (5), with `replace` 22 (18 + 1 lookup), `finish_recitation_track_upload` 11 (8), `abort_recitation_track_upload` 9 (6), `upload_recitation_timings` with one surah 33 (30).

## 8. Decisions to confirm

- The `tools/list` budget goes from 15 KB to 20 KB (20 tools).
- Audio needs a client that can reach the storage host (`*.r2.cloudflarestorage.com`): Claude Code can; claude.ai only if its code sandbox allows that host.
- One file per `start`/`finish` call: a full 114-surah recitation is 228 write calls, about 12 minutes at the 20 writes/min limit.
