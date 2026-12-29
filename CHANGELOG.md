## v3.11.0 (2026-12-29)

### Feat

- **mcp**: report MCP calls to Sentry's MCP monitoring
- **usage**: backfill requests the import used to drop
- **usage**: update rollups for late events without losing listening time
- **usage**: count listening time of ayah-range clips
- **usage**: count publisher-site API calls as their own channel
- **deploy**: serve the API on the fanar hosts next to the cms ones
- **auth**: let cms.itqan.dev passkeys work on the Fanar hosts
- **brand**: use fanar.itqan.dev as the Wikipedia user agent contact URL
- **brand**: link API key sign-in to fanar.itqan.dev

### Fix

- **mcp**: tell clients a whole khatmah's timing files fit in one request
- **core**: keep a repeated request's query out of the throttle log
- **deploy**: slice two surahs at once on production
- **deploy**: give the default worker three slots
- **content**: run waveform and slicing jobs on their own media queue and worker
- **deploy**: let the default worker reserve only tasks it can start
- **core**: count a repeated request by its query string too
- **usage**: upsert an hour's R2 reads so an overlapping run cannot collide
- **content**: take a whole khatmah's timing files with their manifest
- **usage**: use the MP3 bitrates of the clip's sample rate
- **usage**: wait for pending rollups instead of stopping the backfill
- **usage**: recount edge requests of recovered audio
- **usage**: hold the backfill's locks inside its transaction
- **usage**: make the backfill cheap to resume and retry reads
- **usage**: guard apply_added_events against misuse
- **usage**: take a clip's listening time from its track's bitrate
- **usage**: count API calls served without a trailing slash
- **usage**: count audio files stored per quality and content-addressed ayahs

### Perf

- **content**: look up an asset's timing level through its tracks

## v3.10.0 (2026-12-29)

### Feat

- **developers**: give each access row its quran-pm install name
- **developers**: tell developers about new versions of open assets their apps used
- **issues**: email a report's reporter replies at most once per 10 minutes
- **developers**: add the developer dashboard endpoint
- **api-keys**: return when each key was last used
- **issues**: let reporters reply and email the publisher
- **issues**: let reporters list and read their issue reports
- **access**: list the signed-in developer's access requests and grants
- **recitations**: report stored tracks with no MP3 length header
- **recitations**: refuse MP3 uploads with no Xing/Info length header
- **gallery**: list every recitation bitrate and filter by any of them
- **gallery**: list the riwayahs and qiraahs gallery recitations use
- **gallery**: filter recitations by timing level, riwayah, qiraah and bitrate
- **gallery**: list every timing level a recitation has

### Fix

- **content**: skip app owners when the asset went back to draft during the send
- **content**: check again that the version is still served before emailing app owners
- **developers**: recheck open access before emailing app owners about a new version
- **developers**: email new versions to live grant holders and send each group on its own
- **developers**: leave tag-attributed file requests out of an app's failed requests
- **developers**: judge a recitation update by its own quality before emailing app owners
- **developers**: count only key-made requests as an app using an open asset
- **issues**: check a reply email's recipient again at send time and never fall back to the reporter
- **developers**: give no install name to an asset without a SemVer version
- **developers**: count an open asset's first use from the end of its first hour
- **issues**: give the reply-email window back when the email could not be queued
- **developers**: email app owners about a new version only while it is served
- **issues**: check a reporter's reply against the report under a row lock
- **issues**: send and retry a reporter's reply per recipient
- **issues**: email a reporter's reply to members who can reply by any grant
- **issues**: call the status email's link "View your report" like the comment email
- **issues**: translate the Fanar label on a reporter's thread
- **issues**: label only non-member staff as Fanar on a reporter's thread
- **developers**: date served versions by what consumers actually get
- **issues**: link reporters to their report page in issue emails
- **celery**: keep the default worker consuming behind long tasks
- **content**: cut ayah slices that keep their sound
- **content**: bound the stuck-upload cleanup's storage calls
- **content**: report an unfinished stuck-upload cleanup and continue it
- **content**: end the stuck-upload cleanup inside its time limit
- **content**: skip slicing a track deleted before the task ran
- **content**: slice an ayah that ends just past the track length
- **recitations**: judge a one-frame MP3 followed by a trailing tag
- **recitations**: leave published generated copies out of the length-header report
- **recitations**: count only MP3 length headers that hold a frame count
- **recitations**: find the length header of CRC-protected MP3s at either offset
- **content**: read more Uthmani spellings in the last word-matching pass
- **content**: keep a v2 timing word's word_index as its fallback position
- **content**: place words a timing file writes in standard spelling on the Uthmani text
- **users**: keep the Site-name fallback for the passkey prompt name
- **users**: name the 2FA authenticator entry and passkey site Fanar

### Refactor

- **content**: share the localized surah-name helper

### Perf

- **developers**: cache the dashboard's failed requests per user for 5 minutes
- **api-keys**: read last use with one index probe per app
- **content**: cut a batch of ayahs per ffmpeg run
- **recitations**: read each shared file once in the length-header report
- **recitations**: read an MP3's start again only when a large tag hides its audio

## v3.9.1 (2026-12-22)

### Perf

- **core**: cache the cms-api assets list for 60 seconds (#689)

## v3.9.0 (2026-12-21)

### Feat

- **recitations**: download a quality's timings at any level
- **recitations**: offer lower-quality copies only below the uploaded audio
- **mcp**: show requested publisher id in tool call admin
- **mcp**: approve a connection for several publishers or all of them
- **mcp**: list a connection's publishers and refuse a token that reaches none
- **mcp**: every tool names its publisher
- **mcp**: resolve a tool call's publisher from the connection's grant
- **mcp**: store the publishers a connection covers
- **mcp**: upload timing files from disk instead of tool arguments

### Fix

- **recitations**: count a stored 0 kbps upload as unmeasured in the bitrate cap
- **recitations**: tie a timing download to its audio and treat blank provenance as none
- **recitations**: guard every field a timing download writes back
- **recitations**: leave the bitrate cap open while an uploaded file is unmeasured
- **recitations**: make a timing download safe to upload again
- **mcp**: grant connections approved between the copy and the trigger
- **mcp**: grant connections the previous release approves while this one deploys
- **mcp**: keep the old publisher column for one release so the running web survives the deploy
- **mcp**: bind a timing upload to the publisher of its start call
- **mcp**: strict int publisher ids and bounded list on consent decision
- **mcp**: reversible 0005 migration so rollback past it works
- **content**: keep the editorial recommendation tables until the old web container stops
- **mcp**: bind a timing upload token to a concrete quality
- **deploy**: keep the MCP upload token out of Caddy's access log
- **content**: warn about timings past the audio only beyond 500 ms

### Refactor

- **mcp**: drop the single-publisher field

### Perf

- **mcp**: load a connection's granted publishers with their grants in the admin
- **content**: stop querying per ayah when a timing re-upload moves ayahs

## v3.8.0 (2026-12-20)

### Feat

- **recitations**: serve word and sentence timings in our Quran text
- **gallery**: serve a preview surah's timings and text for following along
- **recitations**: word and sentence timings and a surah filter on the public track list
- **content**: replace a draft track when its new upload finishes
- **mcp**: upload a recitation, its audio and its timings from Claude
- **content**: look up a surah's draft track by publisher and quality
- **mcp**: add list_reciters and list_riwayahs read tools
- **mcp**: send multipart forms to portal upload endpoints
- **mcp**: show the Fanar icon to MCP clients

### Fix

- **recitations**: see a word continue into a timed segment of several words
- **recitations**: decide access and pick a pinned version from one snapshot
- **gallery**: check gallery membership in the snapshot that picks the recording
- **recitations**: let a word's last part run on into the words after it
- **gallery**: serve a preview track's timings only while the preview offers it
- **recitations**: keep a word timed in parts on it when its first part matches loosely
- **recitations**: check cached access decisions against the asset's generation
- **recitations**: store a track list's generation only with a response
- **gallery**: serve the timings of the recording the preview is playing
- **recitations**: place a word timed in parts on its word, whatever comes later
- **recitations**: look for the next word after one placed by its number
- **recitations**: answer a surah filter int() refuses with a validation error
- **recitations**: retire track-list responses with a per-asset generation key
- **recitations**: keep the omitted, slug and hashed quality tokens apart in cache keys
- **recitations**: read a track and its timings from one snapshot
- **recitations**: retire every cached track-list variant on invalidation
- **recitations**: keep quality spellings apart in cache keys
- **recitations**: serve a pinned version's ayah timings in play order
- **mcp**: abort the opened upload when signing its parts fails
- **content**: bind a replacement to its track's timings as well as its audio
- **content**: keep a finished upload's object while a track names it
- **content**: bind a replacement to the audio its track had at start
- **content**: lock the quality before the track when finishing a replacement
- **content**: refuse a replacement upload at the Django admin finish
- **content**: don't report a finished upload as failed when the JSON rebuild fails
- **content**: bind a replacement to the draft track named at start
- **content**: keep an upload whose size can't be read, and clear every replaced quality's cache
- **content**: report no writes when a timing upload fails
- **content**: delete a finished upload's object whenever its transaction rolls back
- **content**: catch repeated surahs whose timing files share a name
- **mcp**: measure uploaded size on the server and clarify the upload steps
- **content**: refuse two timing files for the same surah
- **content**: bound upload durations and delete the new object on any failed save
- **content**: give the reciter and riwayah lists a stable order
- **content**: check the riwayah/qiraah pair only when its values change
- **content**: finish a track upload in the surah and quality its key was opened for
- **content**: refuse a riwayah that doesn't belong to the recitation's qiraah

### Refactor

- **mcp**: drop the unused files argument of the upload tools' _send

## v3.7.0 (2026-12-17)

### Feat

- **permissions**: add issue report view and reply permissions
- **mcp**: revoke MCP connections unused for 90 days
- **mcp**: mark access-request decisions as final
- **mcp**: keep tool-call audit rows when their user, publisher, client or connection is deleted
- **mcp**: one connection per sign-in so devices are revoked separately
- **mcp**: write tools for issue reports and access requests
- **mcp**: read-only tools for assets, recitations, issue reports, access requests and usage
- **mcp**: call portal endpoints in-process with the connection's user and publisher
- **mcp**: stateless MCP endpoint with OAuth bearer auth
- **mcp**: consent flow for MCP clients through the Fanar web app
- **mcp**: connection and tool-call audit models
- **oauth**: harden OAuth for MCP clients (PKCE S256, iss, CIMD allowlist, 1h MCP tokens)

### Fix

- **mcp**: refuse a status change with a reply the user may not send
- **issue-reports**: find a report to update only where it may be viewed
- **issue-reports**: hide editor issue lists without the view permission
- **access-requests**: let staff manage settings with the permission at the selected publisher
- **access-requests**: refuse a decision when the request moved after the asset lock
- **issue-reports**: require view and reply permissions in the portal
- **access-requests**: decide and scope requests at the asset's publisher
- **mcp**: keep MCP tokens MCP-only for their whole lifetime
- **mcp**: refuse a stored CIMD client that left the allowlist
- **sentry**: drop stack-frame variables from MCP events
- **mcp**: describe who may change an issue report's status as the portal does
- **mcp**: hash tool arguments that hold a lone surrogate
- **mcp**: accept only CIMD clients and staff-owned apps on MCP consent
- **mcp**: treat a blank resource as absent when choosing token lifetime
- **mcp**: read a refresh's connection only from the validator's own attribute
- **sentry**: drop MCP request bodies from performance events too
- **mcp**: say "Itqan staff" in the issue-report tool text
- **mcp**: refuse a connection whose user left its publisher
- **mcp**: keep tool arguments out of Sentry events
- **mcp**: send every metadata-document client to the consent page
- **mcp**: allow only the two Claude client documents to register
- **mcp**: serve the protected-resource metadata only at the /mcp path
- **mcp**: list the "none" auth method only where it is true
- **mcp**: let a write step-up reach the consent page and finish
- **mcp**: switch the whole MCP surface off while MCP_ENABLED is off
- **i18n**: drop the duplicate "Publisher not found." entry
- **mcp**: list only the MCP scopes in the resource metadata
- **mcp**: ask for read and write scopes in the sign-in challenge
- **mcp**: advertise token auth method none for CIMD clients
- **mcp**: don't refresh tokens of a revoked connection
- **mcp**: ignore a client-supplied grant callback parameter
- **oauth**: turn off the implicit and password grants
- **mcp**: free the slot of an approval whose code expired unexchanged
- **mcp**: note that only staff change issue-report status
- **mcp**: mark the issue-report location as untrusted text
- **mcp**: negotiate only handshake protocol versions in initialize
- **mcp**: rate-limit tool calls apart from protocol requests
- **mcp**: refuse request bodies over 1 MiB before reading them
- **oauth**: pin the issuer only when MCP_RESOURCE_URI is configured
- **oauth**: pin the OAuth issuer to the API host
- **oauth**: accept a localhost loopback callback on any port
- **auth**: refuse MCP tokens outside the MCP endpoint
- **oauth**: treat a token as MCP whenever DOT accepts it for the MCP resource

## v3.6.0 (2026-12-16)

### Feat

- **recitations**: add a command withdrawing the exports of qualities apps already don't get
- **dependabot**: understand shelf entries in manifests and lockfiles
- **content**: return the shelf of community packages in the gallery
- **package_manager**: install community packages through their shelf
- **package_manager**: let publishers manage their shelves in the portal
- **package_manager**: add shelves for community packages, with takedown
- **packages**: serve text packages in other formats with a format parameter
- **packages**: convert text versions to JSON and SQLite once per version
- **recitations**: version, publish and unpublish generated qualities with their source quality
- **recitations**: let generate_lower_qualities re-queue tracks left pending with no job
- **recitations**: expose generated qualities and the audio fields in the consumer APIs and catalog
- **recitations**: fill the audio fields of every upload in the waveform peaks job
- **recitations**: generated qualities follow their source quality's visibility
- **recitations**: generate lower qualities for the uploaded tracks of a quality from the portal
- **recitations**: transcode uploads into generated lower-bitrate qualities
- **content**: add generated-quality and Marqoom audio fields to recitations
- **content**: delete a recitation only while nothing of it was ever published
- **content**: keep replaced ayah slices for 15 days before a scheduled cleanup
- **content**: leave recitations with nothing published off consumer lists
- **content**: unpublish a recitation quality with a reason
- **content**: portal tools edit the draft, consumers read only the published version
- **content**: reference-counted track file cleanup and content-addressed ayah slices
- **content**: give every recitation upload its own storage key
- **core**: purge rewritten files from the storage edge cache
- **content**: email subscribers when a recitation version is published
- **api**: ?version= and the versions list cover published versions only
- **portal**: recitation version review and publish endpoints
- **content**: create, review and publish recitation versions from the draft
- **content**: draft and published recitation tracks, existing ones published as 1.0
- **content**: publish unversioned changes before a restore
- **api**: serve a recitation version with ?version= and list versions
- **portal**: recitation version endpoints
- **content**: make existing recitation qualities version 1.0
- **content**: publish, restore and delete recitation versions
- **content**: add recitation version models
- **content**: let asset editors change the status of their reports
- **content**: list a recitation track's open issue reports by ayah

### Fix

- **search**: match translated fields in Arabic and English
- **recitations**: re-check under the quality lock before the backfill withdraws an export
- **recitations**: retry a withdrawn export's deletion until it succeeds
- **recitations**: purge a withdrawn export's URL only after its file is deleted
- **recitations**: withdraw the JSON exports of deleted qualities
- **recitations**: withdraw a quality's JSON export while it is hidden or unpublished, and rebuild it when served again
- **dependabot**: accept the format field in manifests and lockfiles
- **content**: show the install command for shelf packages
- **recitations**: keep a generated track's audio file read-only in the admin
- **recitations**: keep generated qualities' visibility in step with their source in the admin
- **recitations**: clear cached track responses when a file's audio fields are measured
- **recitations**: refuse a rename that leaves a quality with no name after the locked merge
- **recitations**: queue a copy job for restored audio when the source's own job was in flight
- **recitations**: scope a generation job's retry and failure to the file it claimed
- **recitations**: clean up a stored copy whose transaction rolls back
- **recitations**: merge a quality rename with the names stored under the lock
- **recitations**: clear the caches of generated qualities deleted with their source
- **recitations**: lock the quality before its tracks when deleting timings, as creating a version does
- **recitations**: fail an audio-fields-only job when ffprobe can't read the file
- **recitations**: measure a published file again when no row kept its audio fields
- **recitations**: store audio measurements against the file that was measured, and carry them on restore
- **recitations**: re-queue generation jobs whose message never reached the transcode queue
- **recitations**: keep a generation job pending while its storage retry waits, and fail it if the retry can't be queued
- **recitations**: run a generation job only for the file it was queued for, and drop copies of replaced audio
- **recitations**: give the copies their source's current timings when a version freezes them
- **recitations**: check for copies in progress with the draft locked, also before a restore saves the draft
- **recitations**: apply the recitation's generation default to uploads whose caller makes no choice
- **recitations**: keep generation lineage, job state and measurements read-only in the admin
- **recitations**: serve published rows with their file's audio fields and label them generated by their quality
- **recitations**: make lower-quality copies from the draft upload, as drafts under their own keys
- **recitations**: rebuild a quality's recitations JSON when its tracks' audio fields are measured
- **recitations**: keep a short edge ayah from collapsing to zero length in a generated copy
- **recitations**: save only the renamed fields of a quality so a rename can't restore an old visibility
- **recitations**: export each track's real audio fields in the recitations JSON
- **recitations**: slice a source's generated copies once the source's own slices exist
- **recitations**: claim tracks under a row lock in the generate_lower_qualities command
- **recitations**: treat a generation job running past its time limit as interrupted so it can be retried
- **recitations**: mark a generation job failed on any unexpected error instead of leaving it running
- **recitations**: mark a track failed when its generation job can't be queued, so it can be retried
- **recitations**: lock the source quality when creating a copy and when changing its visibility
- **recitations**: keep a generated quality's name within the column limit
- **recitations**: keep a generated track's file name within the column limit
- **recitations**: lock a quality's tracks before deleting its timings so a running copy can't keep them
- **recitations**: translate the upload validation messages
- **recitations**: answer 503 with a message when upload storage is not configured
- **recitations**: name the surah in generated-quality failure messages
- **content**: publishing after an unpublish is never a rollback
- **core**: skip the CDN purge quietly when no Cloudflare token is set
- **content**: lock the draft tracks before restore decides whether to save them
- **content**: reverse the 1.0 backfill instead of leaving numbered rows behind
- **content**: keep the JSON export the newest row for processes still on the previous release
- **content**: hold timing writers off while the 1.0 backfill reads them
- **content**: sort non-numeric ayah keys instead of failing the version snapshot
- **content**: fingerprint recitation timings as JSON rows so text can't shift fields
- **content**: publish through the shared slicing and cleanup helpers, audit rollback withdrawals
- **content**: name the surah, not its number, in the restore error
- **usage**: keep recitation versions out of the served-version ids
- **content**: queue the report status email after the change commits

### Refactor

- **recitations**: move the ffprobe and sha256 helpers into an audio_probe module
- **content**: drop the recitation version audio copies, uploads never overwrite

### Perf

- **recitations**: read each file once when backfilling the audio fields

## v3.5.0 (2026-12-14)

### Feat

- **dependabot**: list every skipped version's release notes in bump PRs
- **package_manager**: add POST /packages/changelog/ for update release notes

### Fix

- **content**: lock fixed storage keys between file cleanup and writers
- **dependabot**: keep the bump PR on database errors and keep the new version's withdrawn mark
- **package_manager**: reject an empty from_version in the changelog request

### Refactor

- **content**: share the bulk deletion-history writer

### Perf

- **portal**: delete recitation tracks in bulk without per-row signals

## v3.4.0 (2026-12-07)

### Feat

- name the service Fanar API in the health check
- **timings**: follow the Munajjam v2 / Marqoom spec on timing uploads
- **timings**: accept Munajjam alignment format v2 uploads
- **dependabot**: name Fanar Dependabot in the not-opted-in error
- **dependabot**: sign PRs and messages as Fanar Dependabot
- **dependabot**: open bump PRs on fanar-dependabot/ branches, still updating open itqan-dependabot/ ones
- **dependabot**: send the fanar-dependabot user agent to GitHub
- **dependabot**: rename ENABLE_ITQAN_DEPENDABOT to ENABLE_FANAR_DEPENDABOT, still reading the old name
- **api**: send X-Fanar-App / X-Fanar-Warning alongside the deprecated X-Itqan-* headers
- name the CLI quran-pm (`quran add <slug>`) in user-facing and API-doc strings
- **dependabot**: write the # quran-pm:columns marker in quran-assets.yaml, read both markers
- **dependabot**: prefer quran-assets.yaml/.lock, falling back to itqan-assets.*
- **usage**: read the X-Quran-Pm-* install headers, falling back to X-Itqan-*
- **usage**: count quran-pm user agents as CLI traffic

### Fix

- **docs**: call the API host, not the web app, in the client-version examples
- **timings**: refuse a fractional format_version or surah_number instead of truncating it
- **content**: never delete an existing track's audio on a duplicate upload
- **core**: log path-throttle bursts only from our own web pages
- **content**: skip the waveform of a track whose audio is missing from storage
- **core**: time out a stalled SMTP connection after 20 seconds
- **usage**: skip a Logpush file another import run already stored
- **content**: log a malformed timing upload as a warning
- **content**: survive non-UTF-8 ffmpeg output when cutting and decoding audio

### Perf

- **content**: read every user's recent history in one query for personalized recommendations
- **package-manager**: look up a manifest's assets in one query
- **core**: count a distinct page by its ids

## v3.3.0 (2026-12-07)

### Feat

- **content**: refuse a review sent against a stale timings revision (B32)
- **content**: a timings save takes up to 10,000 words or sentences (B32)
- **content**: save word timings and the sentence list from the timing editor (B32)
- **content**: the timing editor reads word and sentence timings and ayah confidence (B32)
- **content**: timing level reports word and sentence when a recitation has them (B32)
- **content**: keep word and breath-group timings from uploaded alignment files (B32)
- **content**: word and sentence timings, and ayah confidence (B32)
- **content**: count reviewed ayahs per recitation track (B32)
- **content**: mark ayah timings approved or flagged (B32)
- **content**: save a track's ayah timings with validation and a revision check (B32)
- **content**: re-slice only the ayahs whose timing changed (B32)
- **content**: read a track's ayah timings with text and review status (B32)
- **content**: review status on recitation ayah timings (B32)
- **scripts**: rebuild Mukhtasar's master spreadsheet from their Fanar assets
- **issues**: show a report's source app and contact address in the admin
- **issues**: let apps report an issue for their users through the public API
- **issues**: show the source app and reply reach of a report in the portal
- **issues**: email replies on an app report to the address its user left
- **issues**: let a report come from an app, with an optional contact email

### Fix

- **scripts**: read Mukhtasar assets that name their columns sura and aya
- **content**: lock the quality row for the JSON rebuild with FOR NO KEY UPDATE
- **content**: skip upload rows with negative times before rounding them to milliseconds
- **content**: keep stored word and sentence timings when an upload sends an empty level
- **content**: rebuild the recitations JSON after a timing save in a retrying task (B32)
- **content**: a slice job publishes an ayah only if its timing is unchanged (B32)
- **content**: the ayah overlap check compares each change with every ayah, even after other errors (B32)
- **content**: match a sentence save's unchanged sentences one to one with the stored ones (B32)
- **content**: an upload that moves an approved ayah sends it back to unreviewed (B32)
- **content**: a timing upload locks the quality's tracks like an editor save (B32)
- **content**: an empty word or breath-group array clears that level; an all-unusable one keeps it (B32)
- **content**: an infinite word or breath-group time skips that row, not the file (B32)
- **content**: a word sent twice in one save is refused with duplicate_word (B32)
- **content**: sentence text counts in the timings revision (B32)
- **content**: a sentence save re-checks only new or moved sentences (B32)
- **content**: an upload skips and counts word and breath-group rows with unusable times (B32)
- **content**: an ayah-only upload that adds an ayah drops stale word and sentence timings (B32)
- **content**: deleting a quality's timings also deletes its word and sentence timings (B32)
- **content**: rebuild a quality's recitations JSON under its row lock (B32)
- **content**: bound saved timing values to the integer column's range (B32)
- **content**: refuse to save timings for a track with no known length (B32)
- **content**: check only the requested ayahs when re-slicing part of a track (B32)
- **content**: lock the track while reviewing ayah timings (B32)
- **content**: run each after-save step on its own after the timings commit (B32)
- **content**: store an end inside the track tolerance as the track end (B32)
- **content**: accept only canonical ayah keys when saving timings (B32)
- **issues**: keep two identical app reports sent at once from filing twice

### Perf

- **content**: replace word and sentence timings with one delete statement (B32)
- **content**: build the timing review index concurrently (B32)

## v3.2.0 (2026-12-02)

### Feat

- **usage**: count apps that install with the CLI as integrating apps
- **issues**: require the word on reports for word-level assets
- **usage**: backfill old ayah text calls one event per asset
- **usage**: record the surah of an ayah text call
- **content**: precompute recitation track waveform peaks for the timestamp editor

### Fix

- **usage**: count each use once in the latest-version share
- **usage**: count each download or install once in the public gallery counts
- **issues**: search the asset picker in both languages
- **usage**: keep a request whose path has non-ASCII digits
- **usage**: read the surah from a percent-encoded ayah key

## v3.1.0 (2026-12-01)

### Feat

- **content**: delete a recitation quality's ayah timings from the portal
- **content**: filter the editor grid's entries to rows with open issues

## v3.0.0 (2026-12-01)

### BREAKING CHANGE

- the package registry's resolve endpoints answer these
errors with 400 instead of 422. itqan-cli keys on error_name from the
release that handles invalid_api_key on, so that release must ship first.
- GET /tenant/issue-reports/ and GET/PATCH/DELETE
/tenant/issue-reports/{id}/ are removed.
- the 423 body has error_name/message/extra instead of error.
- GET /recitations/{id}/, /recitations/{id}/{surah}/range/,
/recommendations/similar/{id}/ and /tenant/recitation-tracks/{id}/ return
asset_not_found instead of not_found; the range returns track_not_found
for a missing surah track.
- the ayah range endpoint, POST /packages/{slug}/request-access/
and invalid X-External-User-Id headers return 400 instead of 422.
- clients sending a stale X-API-Key get 401 instead of an
anonymous 200; expired keys report invalid_api_key instead of
authentication_error.

### Feat

- **publishers**: store contact-to-join requests and list them in Django admin
- **publishers**: take the landing page's contact-to-join form at cms-api publisher-inquiries/
- **email**: let EmailService set a Reply-To address
- **api**: cache public lists for 60 seconds and answer If-None-Match
- **auth**: reject an invalid API key with 401 invalid_api_key
- **usage**: count each text asset an ayah text call serves
- **content**: return the timing level in the public recitation list
- **package-manager**: return the timing level in the packages catalog
- **content**: return the timing level in the gallery asset list and detail
- **content**: return the timing level of portal recitations
- **content**: let a text issue report name its own row: the word, or the asset's own page
- **content**: list a text asset's open issues by surah:ayah for the editor grid

### Fix

- **issues**: keep a tenant issue report to its site's own assets
- **auth**: reject an empty X-API-Key header with 401 invalid_api_key
- **api**: vary public list responses on X-API-Key
- **api**: keep the app header on a 304 from a public list
- **usage**: keep a NUL in ?assets= from failing the Logpush import
- **usage**: count GET requests only in the legacy download sync
- **usage**: keep the country of gallery views and downloads
- **usage**: count end users per app
- **publishers**: make the inquiry admin delete-proof as well as read-only
- **publishers**: reject line breaks in an inquiry's name and organization
- **content**: link open recitations to the CDN on the tenant API
- **registry**: return the version-constraint errors with 400
- **issues**: make tenant issue reports create-only
- **content**: check access before the tenant API serves a restricted recitation
- **publishers**: send the 423 publisher-closed error in the standard envelope
- **api**: name a missing recitation asset_not_found everywhere
- **api**: return every validation error with 400
- **api**: send extra as null when an error has no details
- **content**: land grid issue markers on the asset's own rows
- **content**: diff against a file-only head's own file
- **content**: read a file-only source head's ranges from its file
- **content**: restore a file-only version's own file
- **content**: stop public recitation responses being shared-cacheable

### Refactor

- **usage**: remove the legacy GraphQL download sync (#629)
- **content**: remove unused usage-event helpers

### Perf

- **content**: read a version's entries once when falling back to the fold

## v2.3.0 (2026-11-29)

### Feat

- **issues**: email the reporter when a publisher member comments
- **issues**: add a comment thread to portal issue reports
- **issues**: hide the reporter's email from publisher members in the portal
- **issues**: add a portal asset search scoped to the selected publisher
- **publishers**: remove Publisher.mixpanel_board_url and the usage board-url endpoint
- **ai**: allow AI translate for version and commit-message editors
- **content**: serve several text assets for an ayah in one call
- **content**: preview a file's columns for a text asset being created
- **content**: accept column_mapping when a text asset is created with a file
- **content**: preview a content file's header row for column mapping
- **content**: accept an explicit column_mapping on content imports
- **brand**: allow fanar.itqan.dev hosts and origins alongside cms.itqan.dev
- **brand**: rename product to Fanar in OpenAPI titles, health check and user agent
- **brand**: rename product to Fanar in emails, portal templates and usage text
- **packages**: add POST /packages/{slug}/request-access/ for API-key callers
- **usage**: add text-asset reports for publishers
- **usage**: add a metric for all usage across every channel
- **usage**: count CLI updates apart from installs
- **content**: store original recitation filename as R2 object metadata

### Fix

- **issues**: reject a portal issue on another publisher's asset
- **i18n**: regenerate Arabic messages so the localization check passes
- **content**: do not flag rows whose only text is in ignored columns
- **content**: find the first data row by its unit columns in the preview
- **content**: preview files that match by name with name-matching header search
- **content**: require the header in the first row of a mapped import
- **content**: take the import header only from above the first data row
- **content**: treat every int()-readable cell as a unit number in header detection
- **content**: ignore unmapped columns in data rows, not only the header
- **content**: never take a data row as the import header row
- **content**: keep ayah text responses out of shared caches
- **content**: read a file-only version's own file even after versions with entries
- **content**: read legacy file-only published versions in the ayah text endpoint
- **content**: return ayah_not_found for ayah keys int() can't parse
- **content**: drop cached ayah text responses when a text asset's access changes
- **i18n**: regenerate Arabic messages so the localization check passes
- **brand**: keep a reachable contact URL in the Wikipedia user agent
- **brand**: link API key sign-in to the live CMS host
- **brand**: keep health check service name unchanged
- **i18n**: regenerate Arabic messages so the localization check passes
- **usage**: apply the metric's exclusions to the privacy floor count
- **usage**: count a non-CLI registry install once in all usage
- **usage**: tell same-named versions apart in the version breakdown
- **recommendations**: hide editorial assets that consumers cannot see
- **deploy**: require Flower credentials instead of public defaults
- **content**: break created_at ties by id when picking a language's latest version
- **core**: process each object once in the duplicate-history cleanup
- **usage**: rebuild each hour once per fold-in run and keep finished rows when time runs out
- **deploy**: publish Flower on localhost only
- **core**: read duplicate audit history in chunks and give weekly jobs 25 minutes
- **usage**: rebuild each rollup day once under a lock and cap job run time
- **core**: reset a worker's DB connection left inside a transaction

### Refactor

- **content**: drop @track_usage from the ayah text endpoint
- **usage**: remove the Mixpanel client and the audio usage sync
- **usage**: remove @track_usage and the Mixpanel event buffer

### Perf

- **publishers**: cache tenant domain lookups that match nothing
- **recommendations**: prefetch tags on editorial collections
- **portal**: flag head and first text-asset versions without a query per row
- **usage**: read reconciliation edge counts in one query

## v2.2.0 (2026-11-23)

### Feat

- **content**: let the create form set a text asset's columns

### Fix

- **content**: refuse repeated keys in the pre-create CSV template
- **content**: check create-time column rights at the asset's publisher

## v2.1.0 (2026-11-23)

### Feat

- **content**: show recitation ayah-timing coverage in the portal
- **i18n**: rename text assets to tafsirs, translations and Quranic sciences

## v2.0.0 (2026-11-14)

### Feat

- **publishers**: tell the portal whether a publisher has a website
- **usage**: bucket usage series by day, week or month
- **content**: require an asset location on issue reports
- **content**: give the AI buttons the Arabic fields and write Arabic descriptions
- **portal**: count the publisher's assets per type
- **content**: merge translations and tafsirs into tagged text assets

### Fix

- **usage**: count report uniques per metric so the summary stops timing out
- **i18n**: drop an obsolete duplicate of the text-asset id message
- **content**: drop the doubled word in the text-asset id mismatch message

## v1.0.0 (2026-11-13)

### BREAKING CHANGE

- restricted_for_tenant is removed. The migration turns every
channel on for every asset, so assets that were limited to their publisher's
tenant become visible on all surfaces.
- ?folder= is no longer accepted on the public, tenant and
internal recitation endpoints; it returns 400 folder_param_renamed. The
folders field on recitation lists is now qualities, and folder_not_found is
now quality_not_found.

### Feat

- **content**: choose each asset's distribution channels
- **content**: rename recitation folders to qualities
- **portal**: let publishers mark any asset as a draft
- **content**: allow deleting a sole published version and say why others can't
- **content**: filter page-template entries by page number
- **review**: filter review changes by the grid's column filters (#582)

### Fix

- **deploy**: stop staging caddy crash-looping on prod-only origin cert
- **content**: address review on version deletion

## v0.25.1 (2026-10-29)

### Fix

- **deploy**: compile translations into the image (#579)

## v0.25.0 (2026-10-29)

### Feat

- **gallery**: recitation and font preview endpoints
- **users**: return is_staff in the profile
- **groups**: return each role's permission count
- **groups**: group the permission list by usage and include each permission's implications
- **admin**: show permission names in the admin's language
- **groups**: bilingual role names and translated permission names in the portal API
- **publishers**: give each role an English and an Arabic name
- **publishers**: return each publisher's effective permissions from publishers/me
- **members**: assign only the publisher's own groups and show their display names
- **groups**: scope portal groups to the request's publisher
- **auth**: resolve portal permissions per publisher membership
- **publishers**: give each publisher its own copy of the groups its members use
- **publishers**: add PublisherGroup to scope permission groups to a publisher
- **audit**: readable history trail, diffs, and retention policy (ITQ-36) (#434)
- **content**: edit tafsir groups from the grid
- **content**: add ayah-group and word-group tafsir templates
- **usage**: recitation reports for publishers and staff
- **users**: send emails in the user's preferred language

### Fix

- **gallery**: skip unreadable fonts in a zip instead of failing
- **gallery**: follow the surah/ayah rename in the font preview
- **content**: show no tenant issue reports when no tenant domain resolved
- **usage**: only return the board of a publisher the caller may see
- **content**: scope issue reports to the request's publisher
- **usage**: let Itqan staff pick the legacy board's publisher
- **content**: pass the publisher to the quran range permission check
- **groups**: call them roles in user-facing messages
- **i18n**: translate Portal as لوحة التحكم in every permission name
- **audit**: order the PublisherMember history migration after the audit merge migration
- **audit**: order the PublisherMember history migration after staging's audit migrations
- **publishers**: split the role-name migration so it runs on tables with rows
- **members**: name the publisher and role in each invitee's language
- **groups**: only newly added permissions count against the grant ceiling
- **auth**: scope inline permission checks to the request's publisher
- **audit**: merge the two 0007 audit migrations
- **content**: point the version entry/change admins at the renamed surah field
- **audit**: keep no-op saves by other actors when deduplicating history
- **content**: return None from unit_key_of when no complete unit is set
- **i18n**: call tafsir groups نطاق in Arabic
- **publishers**: stop re-seeding publisher groups on every migrate
- **usage**: rebuild_traffic_rollups waits for the fold-in and maintenance jobs
- **usage**: reject order=growth for the hour-of-week breakdown
- **core**: log path-throttle bursts only for web page requests
- **sentry**: drop Flower's rejected-request errors

### Refactor

- **publishers**: derive member permissions from the membership, not user.groups
- rename sura/aya to surah/ayah (Marqoom naming)

### Perf

- **docker**: drop the builder's source copy and second uv sync
- **docker**: copy the venv and the source as separate layers
- **tests**: use a fast password hasher in tests
- **content**: load snapshots only when the orphaned-groups check applies
- **package-manager**: load the catalog's languages and versions per page

## v0.24.0 (2026-10-25)

### Feat

- **content**: the draft carries the asset's template and defaults to the source language
- **content**: multi-column tafsirs and translations
- **usage**: translate usage report messages to Arabic
- **usage**: expose public usage counts behind a flag
- **usage**: serve developer usage reports with a privacy floor
- **usage**: serve Itqan admin usage reports, leaderboard and reconciliation
- **usage**: serve publisher usage reports and CSV export
- **usage**: add the usage report query engine
- **usage**: validate usage report parameters and define report metrics
- **usage**: fold Django views and downloads into traffic events hourly
- **usage**: record CLI package resolves as installs
- **content**: record the real client IP and serve open gallery downloads through the CDN
- **usage**: attribute imported traffic to apps and count API POST routes
- **usage**: tag API-key responses with the app slug and keep them out of shared caches
- **usage**: give every API key a public app slug
- **audit**: snapshot recovery and reversibility service (ITQ-35) (#433)
- **usage**: import Logpush files hourly, reconcile R2 reads and purge old events
- **usage**: store traffic events and rebuild hourly, daily and monthly rollups
- **usage**: parse Cloudflare Logpush lines for asset files and public API routes
- **usage**: classify requests and hash stable client identities
- **usage**: add traffic event, rollup and import-state models
- **users**: show a sortable date joined column in the user admin
- **content**: flag recitations with ayah timings in the gallery list
- **content**: add portal AI translate endpoint
- **content**: set human-friendly template slugs on asset create
- **core**: add free-tier Gemini client and deploy wiring

### Fix

- **content**: default the draft language only when it is omitted
- **dependabot**: keep the bump when the manifest can't be read for column notes
- **content**: lock a replaced version before its asset, as publishing does
- **i18n**: regenerate the Arabic catalog and call committed versions محفوظ
- **content**: address the multi-column review
- **publishers**: the portal's tenant picker needs only portal access
- **usage**: clear the cached app slug only after the change commits
- **usage**: hide previous values below the developer privacy floor
- **usage**: do not compare unique counts counted on different bases
- **usage**: skip proxy-IP events in the Django fold-in
- **usage**: hide totals and asset uniques that would reveal private counts
- **users**: save the API-key name and app slug in one transaction
- **usage**: retry app creation after a slug collision
- **usage**: attribute API calls only from the X-Itqan-App header
- **usage**: start the Django fold-in at deploy and keep late rows for the next run
- **usage**: keep no-store and mark every tagged response private
- **content**: require the public base URL before CDN gallery downloads
- **usage**: document the 403 response of the admin usage reports
- **usage**: escape formula-like names in usage CSV exports
- **usage**: keep the folded split series apart from a real "other" value
- **packages**: serve open-access package files through the storage CDN domain
- **content**: keep a recitation year suffix within the slug length

### Refactor

- **usage**: remove the superseded download statistics endpoints

### Perf

- **content**: load the asset and version once for entries and pending-diff

## v0.23.0 (2026-10-14)

### Feat

- **usage**: expose asset download stats to publishers in the portal
- **usage**: sync asset downloads from Cloudflare into hourly and daily stats
- **content**: show how to install an asset with the itqan CLI
- **packages**: report newer versions on resolve
- **content**: publish mushaf and font versions like translations
- **packages**: let Itqan admins undo a version removal
- **packages**: withdraw versions on rollback and let admins remove them
- **content**: issue version numbers for mushaf and font versions
- **packages**: add GET /packages/me/ to check an API key
- **packages**: report the caller's access to each asset in the catalog
- **packages**: exclude recitations from the package registry
- **packages**: add search and category filters to the package catalog
- **content**: bilingual version name and summary
- **content**: let reviewers upload a pre-approved version
- **content**: bulk-approve review changes
- **package-manager**: add `itqan init` to create a starter manifest
- **package-manager**: add a catalog of installable packages
- **package-manager**: let the manifest choose the assets folder
- **package-manager**: resolve per language and generate missing files on download
- **audit**: preserve history in bulk operations and bulk updates (ITQ-34) (#432)

### Fix

- **usage**: keep the first retained hour, separate IP-less requests, always release the sync lock
- **packages**: enable asset access on public API and update coverage version to 7.16.2
- **packages**: keep a legacy version's language when removing or reinstating it
- **packages**: mark versions published before the release from audit history
- **packages**: serve only published or approved versions of reviewed assets
- **content**: store asset and member languages as codes
- **package-manager**: default the CLI to the production registry
- **package-manager**: hide draft assets from the package registry
- **content**: prevent asset access request races (#517)
- stream R2 audio fallback in bounded chunks

### Refactor

- **package-manager**: move the itqan CLI to its own repository
- **package-manager**: remove the Distribution model

### Perf

- **content**: read installable languages from published versions on asset detail
- **content**: count version changes in the database when listing versions

## v0.22.0 (2026-10-12)

### Feat

- **content**: issue version numbers for mushaf and font versions

### Fix

- **content**: store asset and member languages as codes

### Perf

- **content**: count version changes in the database when listing versions

## v0.21.0 (2026-10-11)

### Feat

- **packages**: add GET /packages/me/ to check an API key
- **packages**: report the caller's access to each asset in the catalog
- **packages**: exclude recitations from the package registry
- **packages**: add search and category filters to the package catalog

## v0.20.0 (2026-10-08)

### Feat

- **content**: bilingual version name and summary
- **content**: let reviewers upload a pre-approved version
- **content**: bulk-approve review changes
- **package-manager**: add `itqan init` to create a starter manifest
- **package-manager**: add a catalog of installable packages
- **package-manager**: let the manifest choose the assets folder
- **package-manager**: resolve per language and generate missing files on download
- **audit**: preserve history in bulk operations and bulk updates (ITQ-34) (#432)

### Fix

- **package-manager**: default the CLI to the production registry
- **package-manager**: hide draft assets from the package registry
- **content**: prevent asset access request races (#517)
- stream R2 audio fallback in bounded chunks

### Refactor

- **package-manager**: move the itqan CLI to its own repository
- **package-manager**: remove the Distribution model

## v0.19.0 (2026-10-07)

### Feat

- **content**: number tafsir and translation versions as major.minor
- **audit**: enable history on tracked models (ITQ-33) (#431)
- **content**: review every change, with a filter by version
- **content**: let the source language be hidden; drop unseen assets from the gallery
- **content**: browse any committed version read-only
- **content**: flag the first version of each language in version lists
- **content**: name the editor of each change on the review page
- **content**: publish translations/tafsirs only once every change is approved
- **content**: flag draft entries differing from published versions as "changed"
- **content**: implement comprehensive filters for entries endpoint
- **content**: add CSV export for templates and assets across all categories
- **dependabot**: implement PR updater automation on AssetVersion pub… (#510)

### Fix

- **core**: add missing migration in audit_migrations
- **content**: keep the version number when reversing 0071 without a label
- **audit**: qualify AssetVersion fk reference in AssetLanguage
- **audit**: format migrations and allow audit db in dependabot tests
- **content**: lock a version while publishing it or changing its content
- **content**: only the newest version of a language can be replaced or deleted
- **content**: serve an uploaded version's file generated from its reviewed entries
- **content**: reject uploads whose rows would be dropped unreviewed
- **content**: give no review state to diffs computed on the fly
- **content**: prevent cross-tenant recitation upload mutations (#511)

### Refactor

- **content**: stop auto-deleting idle content drafts

## v0.18.0 (2026-09-28)

### Feat

- **content**: list every unit in content downloads
- **content**: expose review comments on version history
- **content**: add per-category permissions for editing content
- **content**: seed the Madinah and Shamarly mushaf layouts
- expose asset template and mushaf layout on internal assets API
- template-aware export and ayah-only verse sampling
- make the content importer template-aware
- accept and expose asset template on create
- add mushaf layout portal CRUD endpoints
- add mushaf layout permissions, repository and service
- make the review surface template-aware
- make entry writes and diffs template-aware
- enumerate entries from the template unit set
- add UnitSpec template descriptor
- enforce asset template immutability at the model layer
- add unit columns to asset version entries and changes
- add Asset.template and mushaf_layout with ayah backfill
- add MushafLayout model and AssetTemplateChoice
- **package-manager**: add itqan install CLI (ITQ-22) (#503)
- **audit**: configure django-simple-history and audit database router (#430) (#500)
- **content**: implement commit-style history with stored diffs and pruning
- **content**: add version restore functionality and seeded-language support
- **content**: enable language tagging and support for sparse draft translations
- **api**: add ayah-range combined audio endpoint
- **audit-db**: run audit migrations in CI/deploy and configure staging/production
- **audit-db**: add audit database to settings and add database router
- **content**: add verbose export option with surah name and original ayah text
- **content**: implement multi-language support for assets
- **content**: store per-ayah audio reference on RecitationAyahTiming
- **dependabot**: add GitHub installation webhook and docs
- **dependabot**: add GitHub manifest discovery
- **dependabot**: add repository opt-in persistence
- **dependabot**: add GitHub installation token exchange
- **dependabot**: add GitHub App JWT foundation
- remove footnotes from asset version entries and related processing
- **content**: public api to serve single-ayah recitation audio (#414)
- **content**: add package registry resolution API (#417)
- **client-version**: add middleware and logging for client identification via headers

### Fix

- **content**: return absolute file URLs from the portal API
- **content**: name gallery downloads {name}-{language}-{version}
- **quran**: store each word's position within its ayah
- eliminate N+1 on verbose ayah history downloads, add review-flagged tests
- guard mushaf layout name uniqueness and persist renamed physical name column
- generalize review dedup and baseline correlation to all unit templates
- correct authenticate_user idiom throughout the plan
- bound entries pagination and fix patch-response gaps from review
- overlay source_text in the entries plan instead of nulling it
- drop unused select_related and clarify UnitSpec contracts
- prevent RecursionError and stale-snapshot false positive in Asset template guard
- take the template snapshot from the raw row, not the instance
- split constraint validation into its own migration, tighten unit_id
- conform QuranDataMixin shape to downstream task assertions
- guard branch A of mushaf layout constraint against SQL NULL
- close NULL hole in asset_mushaf_layout_consistency and wire up create paths
- close NULL hole in asset_mushaf_layout_consistency constraint
- **recommendations**: reuse cache connection class for Redis pool creation
- **i18n**: refresh Arabic catalog for new range strings
- **api**: reject hidden default folders on the range path
- **api**: defer recitation cache bust until after commit
- **api**: invalidate recitation cache on tenant-restriction flips
- **api**: single-flight ayah-range builds on the range key
- **api**: log non-miss R2 HEAD failures in ayah-range check
- **api**: version ayah-range clip keys by content
- **api**: invalidate recitation cache when is_open_access changes
- **api**: precommit for ayah range
- **api**: ayah-range get silence audio in the end
- **content**: resolve AttributeError in usage analytics and fix task import
- **audit-db**: pass AUDIT_DB_* secrets to staging/production deploy env
- **audit-db**: document AUDIT_DB_* env vars and wait for audit DB readiness in the .sh
- **migrations**: sequence recitation ayah timing migration after 0057
- **content**: defer version notification dispatch
- **tests**: call superclass tearDownClass in base test class
- **tests**: restore Django test transaction cleanup
- **dependabot**: resolve CI validation issues
- **dependabot**: harden webhook reconciliation
- **dependabot**: satisfy CI ruff checks
- **dependabot**: address review feedback
- **migrations**: rename migration files and update dependencies
- **content**: invalidate recitation cache on asset visibility update
- **i18n**: add Arabic translations for single-ayah error messages
- **core**: stop permission_class() from polluting DRF metaclass __repr__
- **package-manager**: enforce asset access before version resolution
- **package-manager**: tighten SemVer validation and remove collision info disclosure
- **content**: address CodeRabbit review findings on #417
- **content**: satisfy mypy type checks for package registry

### Refactor

- **package-manager**: move package registry into dedicated app

## v0.17.1 (2026-09-20)

### Fix

- **recitations**: add id filter support to RecitationFilter schemas (#506)

## v0.17.0 (2026-09-06)

### Feat

- **client-version**: add middleware and logging for client identification via headers (#491)
- **client-version**: add middleware and logging for client identification via headers

## v0.16.0 (2026-09-06)

### Feat

- **api**: implement real sample data endpoints (#464)
- **recitations**: add folder visibility and set-default portal support
- log entry replacement details and return count from entry processing
- enforce draft edit tracking and restrict publishing unedited drafts
- extend version handling with draft rebuilding, export, and file processing
- editing part 1
- add support for file upload with versioning in asset creation APIs
- **content**: add similar-content recommendations (step 1 of #226)
- **recitations**: add ayah slicing storage sizing
- **recitations**: add ayah audio slicing
- **usage-tracking**: track API key prefix as application identity
- introduce folder management for recitations
- **quran**: add surah to ayah to word hierarchy tree api
- ensure Arabic catalog is compiled during tests and runtime
- implement assignable group logic and update translations

### Fix

- **migrations**: rename migration files and update dependencies
- **i18n**: update Arabic translations and remove unused entries
- **publishers**: handle invitations with missing member (#470)
- **migrations**: renumber is_visible migration to 0053 on staging
- **i18n**: remove trailing whitespace from django.po header
- **i18n**: add Arabic translations for folder visibility errors
- **recitations**: soft-unpublish folder timings without deleting JSON file
- **ci**: align migration 0050 with model and pass pre-commit
- **content**: resolve redis test client host from REDIS_URL, not django-redis
- **content**: resolve redis test client host from django-redis instead of hardcoding localhost
- **content**: restore missing closing brace in celery beat schedule
- **content**: correct import ordering in recommendation tests
- **content**: enforce access control and private caching on public recitation tracks
- **recitations**: add Arabic slicing error translations
- **recitations**: satisfy lint and localization checks
- **recitations**: clamp fades for short ayah slices
- **recitations**: address ayah slicing review feedback
- **recitations**: address ayah slicing review feedback
- **recitations**: preserve source audio parameters when slicing
- **recitations**: address audio slicing review feedback
- **core**: prevent race condition and data leak in throttle logging
- **users**: prevent data loss on partial developer profile updates
- **quran**: address hierarchy pr review feedback
- adjust translation and publisher permission labels and hierarchy logic
- refine logging format and update static markup nosec flag

### Perf

- **content**: resolve N+1 queries in internal asset endpoints
- **docker**: optimize Dockerfile.backend and compose setups

## v0.15.0 (2026-09-06)

### Feat

- **client-version**: add middleware and logging for client identification via headers

## v0.14.0 (2026-08-30)

### Feat

- exclude reciter endpoints from Sentry performance tracing

### Refactor

- remove reciter usage tracking to reduce costs

## v0.13.0 (2026-08-17)

### Feat

- introduce folder management for recitations
- **quran**: add surah to ayah to word hierarchy tree api

### Fix

- **quran**: address hierarchy pr review feedback

### Perf

- **docker**: optimize Dockerfile.backend and compose setups

## v0.12.0 (2026-08-10)

### Feat

- ensure Arabic catalog is compiled during tests and runtime
- implement assignable group logic and update translations

### Fix

- adjust translation and publisher permission labels and hierarchy logic

## v0.11.1 (2026-08-09)

### Fix

- update Redis connection logic to use connection pool for better configurability

## v0.11.0 (2026-08-09)

### Feat

- implement translation support for validation messages and exceptions across backend services
- redefine permission hierarchy for CRUD symmetry and implement expanded tests
- improve group management in admin with validation, permission hierarchy application, and related tests
- **usage**: update event name
- **usage**: add env vars (#400)
- add support for file upload with versioning in asset creation APIs (#398)
- **reciters**: make reciters list public and add detail endpoint
- **assets**: add reciter field and reciter_id filter to public assets API
- enhance API description, authentication guidance, and upgrade dependencies
- add reciter slug support in recitations API and update tests accordingly
- **quran**: add Quran module with sura/ayah data models, APIs, and import command

### Fix

- refine logging format and update static markup nosec flag
- correct default type for `AUDIO_USAGE_SYNC_WINDOW_HOURS` config parameter
- correct default type for `AUDIO_USAGE_SYNC_WINDOW_HOURS` config parameter
- health-check staging pushes against staging API, not production (#397)
- cache asset name_ar so recitation detail cache-hit path does not 500
- use Arabic name fields for recitation tracking and publisher metadata and deffrentiate between recitation and recitation_track
- **migrations**: update dependency for asset migration file to correct sequence
- bug when creating new users from admin page
- **emails**: localize site name in account emails and update Arabic translations
- **emails**: update hosted logo URL and remove unused STATICFILES_DIRS
- **emails**: use hosted logo image and fix RTL direction in account emails
- **emails**: use hosted logo image and fix RTL direction in account emails
- **emails**: render allauth account emails as branded HTML

### Refactor

- **auth**: remove legacy authentication endpoints and associated tests covered by ENABLE_ALLAUTH as it fully rolled out (#392)

## v0.10.3 (2026-08-02)

### Fix

- restore Cloudflare Origin CA cert config, fix bind-mount drift

## v0.10.2 (2026-08-02)

### Fix

- forward real client IP (Cf-Connecting-Ip) to Django, not Cloudflare's edge IP

## v0.10.1 (2026-08-02)

### Fix

- switch gunicorn to sync WSGI/gthread workers with bounded concurrency

## v0.10.0 (2026-07-22)

### Feat

- **reciters**: make reciters list public and add detail endpoint
- **assets**: add reciter field and reciter_id filter to public assets API

## v0.9.0 (2026-07-06)

### Feat

- add reciter slug support in recitations API and update tests accordingly

## v0.8.0 (2026-07-02)

### Feat

- increase throttle rates for public API users and anonymous clients

## v0.7.4 (2026-07-01)

### Perf

- move ayah timing sort to DB and scale gunicorn workers (#387)

## v0.7.3 (2026-07-01)

### Perf

- batch Mixpanel tracking via Redis buffer (#386)

## v0.7.2 (2026-07-01)

### Perf

- pre-serialized response cache for /recitations endpoint (#385)

## v0.7.1 (2026-07-01)

### Perf

- skip DB on cache hit in recitation tracks endpoint (#384)

## v0.7.0 (2026-06-30)

### Feat

- add structured logging for throttled requests with user/client context

## v0.6.2 (2026-06-30)

### Fix

- Caddy rewrite for missing trailing slash on /recitations/{id} (#383)

## v0.6.1 (2026-06-30)

### Fix

- cap page_size at 50 on public recitations endpoint (#382)

## v0.6.0 (2026-06-30)

### Feat

- implement global per-client throttling for public API with user and anonymous rate limits

## v0.5.0 (2026-06-29)

### Feat

- allow adding riwayah and qiraah for normal assets, i.e. fonts, mushafs, etc...

## v0.4.0 (2026-06-29)

### Feat

- allow adding riwayah and qiraah for normal assets, i.e. fonts, mushafs, etc...

## v0.3.3 (2026-06-21)

### Fix

- use PgBouncer port 25061 for prod DB in CI env generation
- use PgBouncer port 25061 for prod DB in CI env generation

## v0.3.2 (2026-06-21)

### Fix

- remove DB_POOL_HOST override causing Unix socket fallback

## v0.3.1 (2026-06-21)

### Fix

- set CONN_MAX_AGE=0 for PgBouncer transaction mode
- set CONN_MAX_AGE=0 for PgBouncer transaction mode

## v0.3.0 (2026-06-18)

### Feat

- add readonly fields for created_at and updated_at in admin list display
- Add Service for setting permissions, and for Groups and choosing permissions

### Fix

- **release**: verify gemini ai release notes generation
- **ci**: correct sentry deploys new syntax for v2 cli
- **ci**: register sentry production deployment after release
- **ci**: include commits in fallback release notes when Gemini API unavailable
- **ci**: trigger BE release notification to verify Slack integration
- **ci**: re-trigger version bump after removing branch naming check requirement
- **ci**: trigger version bump pipeline test
- store name when inviting publisher member (#367)
- remove db queries from track_api_task and guard it with no_db_queries context manager to prevent database queries in tasks

## v0.2.5 (2026-06-17)

### Fix

- **release**: verify gemini ai release notes generation

## v0.2.4 (2026-06-17)

### Fix

- **ci**: correct sentry deploys new syntax for v2 cli

## v0.2.3 (2026-06-17)

### Fix

- **ci**: register sentry production deployment after release

## v0.2.2 (2026-06-17)

### Fix

- **ci**: include commits in fallback release notes when Gemini API unavailable

## v0.2.1 (2026-06-17)

### Fix

- **ci**: trigger BE release notification to verify Slack integration

## v0.2.0 (2026-06-17)

### Feat

- near zero downtime by rolling 2 web containers
- generate english slugs even for arabic entries
- filter publishers in portal by x-tenant header and add new api portal/publishers/me/
- unify publisher_q
- filter all portal apis based upon the user's publisher
- allow access to session cookies by setting SESSION_COOKIE_HTTPONLY to False
- change social account email verification to optional
- enable verified email parameter for OAuth configuration
- enable automatic email authentication connection for social accounts
- use session instead of jwt (#327)
- limit recovery code to only once
- Add GitHub OAuth credentials for social login
- Add Google OAuth credentials for social login
- add tracing logs to all apis, services, and background tasks. apply f-string style
- add tracing logs to all apis, services, and background tasks. apply f-string style
- remove black from pyproject.toml because it is used in pre-commit-config
- use django-watchfiles for faster reload and efficient CPU usage
- add ayah_timings_url to recitation detail endpoint
- add ayah timing upload
- calculate file_size and add search for versions
- Add portal tafsir and translation versions and clean tests and APIs
- Add localization check to pipeline
- add ar localization
- raise ItqanError for ProtectedError
- raise ItqanError for ProtectedError
- make qiraah and riwayah optional in Recitation update and create
- add filters for riwayahs and qiraahs
- add filters for riwayahs and qiraahs
- Fix and change portal/reciters
- change license type to LicenseChoice
- add portal/translations api
- add portal/tafsirs api
- add portal/translations api
- add portal/tafsirs api
- add Reciter Creation API with CRUD endpoints
- add default sorting and additional fields to reciters
- add portal list publishers endpoint with filters and search
- add portal create publisher endpoint
- enhance publisher statistics functionality and improve cache handling
- implement publisher statistics endpoint and related tasks
- add retrieve, update, and delete publisher endpoints
- add portal list publishers endpoint with filters and search
- add portal create publisher endpoint
- add user authentication to recitation list tests
- enhance RecitationFilter with qiraah_id and additional search fields
- rebase and ix previous pr issues
- add more fields to publisher model
- **reciters**: search reciters API with pagination + full text
- add portal api and update docs
- address rabbit code comments
- remove the mention of develop branch and add migrate to uv
- use ManifestStaticFilesStorage for static files to avoid overwriting them on every deployment to speed deployment up
- use ManifestStaticFilesStorage for static files to avoid overwriting them on every deployment to speed deployment up
- Add bio Field for Riwayah
- change the riwayah to optional to reflect changes in the database
- add bio fields to qiraah model and update related schemas
- add external URL field to apis
- add external URL field and consistency constraint to resource model
- add external URL field and consistency constraint to resource model
- implement resource and asset service and send email for new versions
- update Qiraah and Riwayah handling, add qiraah field to admin and change categories endpoint
- add ContentIssueReport model and related functionality for issue reporting
- Introduce `is_external` field to the Resource model and integrate it across relevant APIs, tests, and the admin interface.
- Add more categories to support new design
- add qiraah to asset to support recitations that have multiple riwayahs
- add qiraahs in migrations, add qiraah filter
- add qiraahs/ endpoint
- add Qiraah model
- add reciter bio and image_url to admin
- add rewayahs/
- add repo and service layer for recitations
- fix test cases to abide by database constraints
- fix comments
- add saudi center apis
- add EMAIL_PORT default to env vars
- add email_backend to env vars
- disable ENABLE_ALLAUTH in env.example
- Add Templates for Django allauth to work as PoC
- Add ALLAUTH to handle Frontend authentication, forget password, MFA, et...  replaces simple_jwt
- add architecture and authentication documentation
- skip tests based on ENABLE_OAUTH2
- extend Oauth2 flags to hide the auth endpoints and applications endpoints
- add command to import per-ayah timings from JSON files
- implement Cloudflare R2 storage for all deployed environments
- add English names for reciters and riwayahs, and update admin interface for multilingual support
- relied on resource from qul.tarteel for surah info. enhance recitation apis with related and others fixes and enhancements
- implement oauth2
- add Oauth2 authentication
- add Sentry integration and configuration options closes #104
- Implement tests for Publisher middleware and resource domain filtering
- Add Publisher middleware and change the APIs to filter data according to HOST
- implement forced download for asset and resource files with presigned URLs
- add Sentry integration and configuration options closes #104
- add CI/CD workflow for testing and linting with Docker closes #100
- Update black python version and reorder imports (riwayahs_list)
- Add Riwayah listing endpoint (feature/riwayahs_list)
- Update black python version and reorder imports
- Update python version in pre-commit config (recitations-details)
- Add recitations listing endpoint (recitations-details)
- Add reciters listing endpoint (develop)
- remove optional authentication for asset and resource detail endpoints and update validation for resource name
- update asset and resource models to allow optional thumbnail URLs and simplify IP address retrieval
- create usage events for resource views and downloads
- implement usage event creation for asset downloads
- add usage_event when asset_detail is used
- add description and title fields to assetpreview model + return snapshots to asset details api
- **serializers**: add license fields to PublisherSerializer to match with APIs contract
- **config**: add localhost:4200 to CORS_ALLOWED_ORIGINS for local development
- implement GHCR integration for develop environment only
- Add comprehensive schema safety protocol to prevent database mismatches
- implement Django admin cleanup to hide third-party models
- add deployment rules enforcement and pre-push hook
- improve deployment and OAuth configuration
- fix registration role requirement and add Postman collection
- add staging environment configuration

### Fix

- **ci**: re-trigger version bump after removing branch naming check requirement
- **ci**: trigger version bump pipeline test
- create recitation json file after finishing upload
- translations with wrrong keys
- add filter_reciter_names for mixpanel fields
- admin fields
- upload image in the reciter api patch
- RawPostDataException because oauth toolkit is accessing body prematurly
- usage tracking tests
- handle ClientError during multipart upload initiation to R2 (#337) (#338)
- add annotation to AbsoluteUrl
- handle ClientError during multipart upload initiation to R2 (#337)
- fix reutrning mixpanel_board_url
- fix creating users in mixpanel
- fix creating users in mixpanel
- add username to mixpanel mapping
- add headless-spec
- override create identity
- override create identity
- override create identity
- get mixpanel url dynamically
- remove silk and make sure dev deps dont download on staging
- fix SamlProcessor
- check saml entity of mixpanel
- check saml entity of mixpanel
- accepting POST redirection from mixapanel
- parsing certificate and key
- social login emails verified
- Widen session/CSRF cookie domain for staging OAuth callbacks
- Fix null defaults across the project
- Publisher.description should be nullable
- remove DatabaseScheduler and rely on default Celery's PersistentScheduler
- some fields are optional in DB but not optional in API, this commit fixes this
- handle null in translated fields
- multiple fixes for is_external and external_url
- add language to tafsir and translation to be updated
- add missing fields
- Add portal/recitation apis
- Add portal/recitation apis
- add missing thumbnail_url from tafsir api and icon_url to publisher apis
- add qiraah and publisher to select_related in recitation list query
- replace deprecated .dict() with .model_dump() for Pydantic v2
- add max_length validation and 401 response docs
- address remaining CodeRabbit review comments
- align reciter tests with repo naming conventions and type hints
- make name_ar and name_en required for reciter creation
- address CodeRabbit round 2 review comments
- address CodeRabbit review comments on reciter API
- address code review feedback on publisher endpoints
- exclude empty countries from total countries count in publisher stats
- إصلاح ملاحظات CodeRabbit على PR #268
- move authenticate_user from setUp to individual test methods
- address CodeRabbit review feedback
- return recitations with combined riwayahs under one qiraah, but no single riwayah
- correct comment formatting in RecitationsListTest
- add type hint for setUp method in RecitationsListTest
- **reciters**: fix tests and lint issues
- **reciters**: address review comments + tests
- revert back static files changes
- ManifestStaticFilesStorage urls
- pre_populated fields
- fix test cases and pass filters to repo and service
- fix test cases and address code rabbit comments
- fix test cases and address code rabbit comments
- pagination bug
- test suite: resolve S3/storage configuration issues and refactor test structure closes #90
- GHCR authentication and repository access
- correct TARGET_BRANCH for workflow_dispatch and improve container cleanup
- improve pre-push hook validation logic
- update GitHub OAuth configuration for development environment
- remove duplicate OAuth APP configs in development.py
- configure GitHub OAuth for develop environment
- use development settings for develop env and add api.cms.itqan.dev to ALLOWED_HOSTS
- disable Redis and use dummy cache for develop environment
- add develop/staging domains to ALLOWED_HOSTS
- **prod**: wrap Sentry integration in ImportError guard
- entrypoint handles fake-initial migrations for accounts/admin
- **dev**: remove deprecated Sentry auto_enabling flags; log to /app/logs/django.log
- **prod**: remove deprecated Sentry auto_enabling flags; log to /app/logs/django.log
- Update deployment configuration for django-allauth

### Refactor

- move read operation
- standardize permission constants naming convention in permissions.py
- standardize permission constants naming convention in permissions.py
- simplify OAuth2 authentication flow and add end-to-end tests for OAuth2 workflow
- update test method names in RecitationsListTest for clarity
- **developers**: remove unused developer module files
- update user and organization models to use ImageField for avatar and icon URLs
- rename docker-compose.yml to docker-compose.develop.yml for clarity
- **entrypoint**: use migrate --fake-initial for simplicity
