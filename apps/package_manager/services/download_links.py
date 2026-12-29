"""Signed links to the package download endpoint.

`/packages/resolve/…` needs an API key; the link it returns carries a token instead, because clients
(every released `quran-pm`) fetch `download_url` as it is, without the `X-API-Key` header. The token stands
for the key requirement only: a restricted asset still needs its access grant.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core import signing

if TYPE_CHECKING:
    from django.http import HttpRequest

TOKEN_PARAM = "token"  # nosec B105 - a query parameter name
# Long enough for `quran-pm install` to download everything it resolved in one call.
LINK_MAX_AGE_SECONDS = 60 * 60
_SALT = "package-download"


def download_token(asset_version_id: int) -> str:
    return signing.dumps(asset_version_id, salt=_SALT)


def is_signed_download(request: HttpRequest) -> bool:
    """Whether the request carries a valid token for the version in its path."""
    token = request.GET.get(TOKEN_PARAM)
    if not token or request.resolver_match is None:
        return False
    try:
        signed_id = signing.loads(token, salt=_SALT, max_age=LINK_MAX_AGE_SECONDS)
    except signing.BadSignature:  # SignatureExpired is one too
        return False
    return str(signed_id) == str(request.resolver_match.kwargs.get("asset_version_id"))
