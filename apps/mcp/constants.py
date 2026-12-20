"""Fixed values for the Fanar admin MCP server (C8). Deployment-specific values live in settings."""

MCP_SCOPE_READ = "mcp:read"
MCP_SCOPE_WRITE = "mcp:write"
# Every MCP scope starts with this; a request for any of them goes through Fanar's consent step.
MCP_SCOPE_PREFIX = "mcp:"
# Scope named in the 401 challenge. Clients (claude.ai) request exactly this, so it names both scopes and
# the consent page decides: write is a separate opt-in there, off by default.
MCP_CHALLENGE_SCOPE = f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}"

MCP_ACCESS_TOKEN_SECONDS = 3600

# Every approval on the consent page creates its own connection (one per sign-in). A user may hold this many
# active ones; connections unused for MCP_CONNECTION_IDLE_DAYS are revoked by the daily cleanup.
MCP_MAX_ACTIVE_CONNECTIONS = 10
MCP_CONNECTION_IDLE_DAYS = 90
# Publishers one connection can be granted by name (the "all publishers" grant stores none).
MCP_MAX_PUBLISHERS_PER_CONNECTION = 1000

# Per connection: tool calls, write-tool calls (which also count as tool calls), and every other request
# (initialize, ping, tools/list, notifications...; claude.ai sends several of these per tool call).
MCP_RATE_PER_MIN = 120
MCP_WRITE_RATE_PER_MIN = 20
MCP_PROTOCOL_RATE_PER_MIN = 600

MCP_PAGE_SIZE_DEFAULT = 20
MCP_PAGE_SIZE_MAX = 50
MCP_TEXT_MAX_CHARS = 2000

# Path of the MCP endpoint (served with and without the trailing slash).
MCP_ENDPOINT_PATH = "/mcp"
# Largest request body /mcp/ reads; checked from Content-Length before the body is read (Django reads no more).
MCP_MAX_BODY_BYTES = 1_048_576

SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18")
# The versions with an initialize handshake: the only ones /mcp/ actually serves (see apps/mcp/protocol.py).
LEGACY_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18")

# Sentry tag set on every /mcp/ request's scope, so events from it and from its in-process portal calls (which carry
# the portal URL) are sent without the request body: tool arguments never reach Sentry (S13).
MCP_SENTRY_TAG = "fanar.mcp"

# WSGI environ key the in-process dispatcher uses to pass the user; HTTP headers only reach environ as HTTP_*.
INPROCESS_USER_ENVIRON_KEY = "fanar.mcp.user"

# Recitation audio uploads (C17): the client PUTs the file to R2 in parts. Parts are at least the web app's
# chunk size and grow so a file has at most MCP_UPLOAD_MAX_PARTS (equal parts but the last, as R2 requires).
MCP_UPLOAD_PART_BYTES = 8 * 1024 * 1024
MCP_UPLOAD_MAX_PARTS = 20
MCP_UPLOAD_MAX_BYTES = 1024 * 1024 * 1024
# How long the signed part URLs work (the storage service's default).
MCP_UPLOAD_URL_SECONDS = 3600
# Surah timing objects one upload_recitation_timings call takes (the whole request stays under the body cap).
MCP_TIMING_MAX_SURAHS = 114
# Timing files: start_recitation_timings_upload signs a token for MCP_TIMING_UPLOAD_PATH, where the client POSTs
# the files themselves (e.g. with curl). Neither the /mcp/ body cap nor the model's output then limits them, and
# the model never writes their bytes. The token goes in a header, never the URL, so access logs never hold it.
MCP_TIMING_UPLOAD_PATH = "/mcp/uploads/timings/"
MCP_TIMING_UPLOAD_HEADER = "X-Fanar-Upload-Token"
MCP_TIMING_UPLOAD_MAX_BYTES = 50 * 1024 * 1024
# The name the upload's McpToolCall audit row carries.
MCP_TIMING_UPLOAD_AUDIT_NAME = "timing_files_upload"
