from apps.core.ninja_utils.auth import public_auth
from apps.core.ninja_utils.autodiscover import auto_discover_ninja_routers
from apps.core.ninja_utils.error_handling import register_exception_handlers
from apps.core.ninja_utils.throttle import PublicApiAnonRateThrottle, PublicApiUserRateThrottle

from .ninja_api import assert_all_itqan_routers, create_ninja_api

# Rendered as the intro markdown at the top of the Scalar docs. Note that
# ``openapi_extra["info"]["description"]`` overrides the ``description=`` param,
# so the data blurb and the authentication guidance live together here.
_DEVELOPERS_API_DESCRIPTION = """\
REST API for Quranic recitation data — reciters, recitations, riwayat, qira'at, \
and ayah-level audio timings — plus the text of tafsirs and translations per ayah, \
from verified publishers.

# Authentication

Every request needs an API key, which identifies your application. A request without one \
gets `401 authentication_required`.

A few applications that called without a key before keys became mandatory may continue until \
**28 February 2027** (UTC). From 1 March 2027 every request needs a key.

## Get an API key

1. Sign in to the Asset Library at [fanar.itqan.dev](https://fanar.itqan.dev).
2. Open your account settings and go to **API Keys**.
3. Create a key, give it a descriptive name (e.g. `my-recitation-app`), and copy it.
4. Store it securely. Treat the key like a password — keep it in an environment \
variable or secret manager, never commit it to source control or expose it in \
client-side code.

Send the key in the `X-API-Key` header on each request. A key that does not exist, was \
revoked or has expired gets `401 invalid_api_key`; it is never treated as a call without a key.

Responses to requests with an API key carry an `X-Fanar-App` header with your app's public \
slug, and audio and file URLs get a `c=<slug>` query parameter. Keep that parameter when you \
play or download the files: it is how publishers see that their content is used in your app. \
You can change the slug on the **API Keys** page.

`X-Fanar-App` and `X-Fanar-Warning` were called `X-Itqan-App` and `X-Itqan-Warning` before. \
Responses still carry the old headers too, with the same value, for now; they are deprecated, \
so read the `X-Fanar-*` ones.

For per-end-user usage metrics, include an opaque identifier in the
`X-External-User-Id` header. The value is trimmed and must be 1-64 ASCII
characters, start with an alphanumeric character, and otherwise contain only
letters, digits, `.`, `_`, `:`, or `-`. Do not send PII, including email
addresses or phone numbers. The value is treated as opaque metadata for usage
accounting only.

# Identifying your app

Two optional headers let you tell us which build of your application is calling, \
so an error can be traced back to the release that introduced it:

- `X-Client-Name` — a stable identifier for your app, e.g. `quran-companion` \
(max 64 chars of `A-Z a-z 0-9 . _ -`)
- `X-Client-Version` — the version making the call, e.g. `2.4.1` \
(max 32 chars of `A-Z a-z 0-9 . _ + -`; semver pre-release and build metadata are accepted)

Neither header affects the response, your rate limit, or authentication. A malformed \
value is ignored rather than rejected, and the response carries an `X-Fanar-Warning` \
header explaining what was dropped.
"""

developers_api = create_ninja_api(
    title="Fanar Public APIs",
    urls_namespace="",
    auth=public_auth,
    # Enforced global per-client throttling: authenticated clients and
    # keyless (per-IP) traffic, allowed only in the grace period, each get their
    # own budget across all public endpoints. Exceeding it returns HTTP 429.
    throttle=[PublicApiUserRateThrottle(), PublicApiAnonRateThrottle()],
    openapi_extra={"info": {"description": _DEVELOPERS_API_DESCRIPTION}},
)

register_exception_handlers(developers_api)

auto_discover_ninja_routers(developers_api, "api/public")

# Safety check: ensure routers are of type ItqanRouter
assert_all_itqan_routers(developers_api)
