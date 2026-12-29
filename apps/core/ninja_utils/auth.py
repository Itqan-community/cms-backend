from collections.abc import Callable
import re

from allauth.headless.contrib.ninja.security import XSessionTokenAuth
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from ninja.errors import AuthenticationError
from ninja_keys.auth import ApiKeyAuth as BaseApiKeyAuth
from oauth2_provider.contrib.rest_framework import OAuth2Authentication

from apps.core.ninja_utils.api_key_grace import grace_application
from apps.core.ninja_utils.errors import ItqanError
from apps.mcp.constants import INPROCESS_USER_ENVIRON_KEY
from apps.mcp.oauth import is_mcp_token
from apps.users.models import User

EXTERNAL_USER_ID_HEADER = "X-External-User-Id"
EXTERNAL_USER_ID_MAX_LENGTH = 64
EXTERNAL_USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
EXTERNAL_USER_ID_PHONE_RE = re.compile(r"^[+0-9][0-9().\-\s]{5,}[0-9]$")


def _validate_external_user_id(request):
    value = request.headers.get(EXTERNAL_USER_ID_HEADER)
    if value is None:
        request.external_user_id = None
        return None

    candidate = value.strip()
    if not candidate:
        raise ItqanError(
            "invalid_external_user_id",
            _("The external user identifier cannot be empty."),
            status_code=400,
        )
    if len(candidate) > EXTERNAL_USER_ID_MAX_LENGTH:
        raise ItqanError(
            "invalid_external_user_id",
            _("The external user identifier is too long."),
            status_code=400,
        )
    if "@" in candidate or EXTERNAL_USER_ID_PHONE_RE.fullmatch(candidate):
        raise ItqanError(
            "invalid_external_user_id",
            _("The external user identifier must not contain personal information."),
            status_code=400,
        )
    if not EXTERNAL_USER_ID_RE.fullmatch(candidate):
        raise ItqanError(
            "invalid_external_user_id",
            _("The external user identifier contains invalid characters."),
            status_code=400,
        )

    request.external_user_id = candidate
    return candidate


class OAuth2Auth(OAuth2Authentication):
    def __call__(self, request):
        res = self.authenticate(request)
        if res is None:
            return None
        # MCP-bound tokens are only valid at the MCP endpoint, which authenticates them itself.
        if is_mcp_token(res[1]):
            return None
        request.user = res[0]
        return res


class SessionToken(XSessionTokenAuth):
    def __call__(self, request):
        res: User | None = super().__call__(request)
        if res is None:
            return None
        request.user = res
        return res


class InProcessAuth:
    """Authenticates the MCP dispatcher's in-process portal calls (``apps.mcp.dispatch``; spec S11).

    The user travels only in the WSGI environ key ``INPROCESS_USER_ENVIRON_KEY``. HTTP headers reach environ only
    as ``HTTP_*``, so no client can set it. Without the key this returns None and the next method runs. With it,
    only an active ``User`` instance is accepted; anything else is a 401, never a fall back to other credentials.
    Not part of the OpenAPI schema (no ``openapi_security_schema``): it is not a way in for clients.
    """

    def __call__(self, request):
        if INPROCESS_USER_ENVIRON_KEY not in request.META:
            return None
        user = request.META[INPROCESS_USER_ENVIRON_KEY]
        if not isinstance(user, User) or not user.is_active:
            raise AuthenticationError()
        request.user = user
        return user


internal_auth = [InProcessAuth(), SessionToken()]


class ApiKeyAuth(BaseApiKeyAuth):
    """API key auth that binds the key's owner to ``request.user``.

    The resolved ``APIKey`` itself is returned so Django Ninja exposes it as
    ``request.auth``. Usage tracking can then use the key's non-secret prefix for
    per-app attribution without re-resolving the raw X-API-Key header.
    ``request.user`` is still set to the key's owner for per-asset access checks
    and user-scoped permissions.
    """

    def authenticate(self, request, key):
        # Only a missing header is anonymous; an empty one is a key that names nothing.
        if key is None:
            return None
        model = self.model
        # A key that is sent but unusable is an error, not an anonymous call: falling back
        # would hide a stale key behind the much smaller anonymous budget.
        try:
            api_key = model.objects.get_from_key(key)
        except model.DoesNotExist:
            raise ItqanError(
                "invalid_api_key",
                _("The API key is not valid or has been revoked."),
                status_code=401,
            ) from None
        if api_key.has_expired:
            raise ItqanError("invalid_api_key", _("The API key has expired."), status_code=401)

        request.user = api_key.user
        return api_key


def _authenticate_public_credentials(request):
    """The API key or OAuth2 token on the request, or None when it carries neither."""
    _validate_external_user_id(request)

    methods = []
    if settings.ENABLE_API_KEY_AUTH:
        methods.append(ApiKeyAuth())
    if settings.ENABLE_OAUTH2:
        methods.append(OAuth2Auth())
    for auth_method in methods:
        result = auth_method(request)
        if result is not None:
            return result
    return None


def _anonymous(request) -> AnonymousUser:
    request.user = AnonymousUser()
    return request.user


class PublicAuth:
    """Requires an API key on the public API.

    Without one, only the applications of `api_key_grace` get through, as anonymous callers and until
    the grace period ends. `ENABLE_ANONYMOUS_TRAFFIC` lets everyone through (local development).
    `keyless_allowed` is an endpoint's own proof that a key was already checked, such as a signed link.
    """

    openapi_security_schema: dict = {
        "type": "apiKey",
        "in": "header",
        "name": "X-API-Key",
        "description": "API key issued for your Application, sent in the X-API-Key header.",
    }

    def __init__(self, keyless_allowed: Callable[[HttpRequest], bool] | None = None) -> None:
        self.keyless_allowed = keyless_allowed

    def __call__(self, request):
        result = _authenticate_public_credentials(request)
        if result is not None:
            return result
        if settings.ENABLE_ANONYMOUS_TRAFFIC or (self.keyless_allowed is not None and self.keyless_allowed(request)):
            return _anonymous(request)
        if grace_application(request) is not None:
            # Read by PublicListCacheMiddleware: a shared cache must not hand this response to others.
            request.api_key_grace = True
            return _anonymous(request)
        raise ItqanError(
            "authentication_required",
            _("An API key is required. Create one in your Fanar account and send it in the X-API-Key header."),
            status_code=401,
        )


public_auth = [PublicAuth()]


class _OptionalAllAuth:
    """Tries every configured auth method; falls back to AnonymousUser."""

    def __call__(self, request):
        for auth_method in [*internal_auth, _authenticate_public_credentials]:
            result = auth_method(request)
            if result is not None:
                return result
        return _anonymous(request)


optional_auth = _OptionalAllAuth()
