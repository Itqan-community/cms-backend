"""Fanar's consent step for MCP clients (spec §1 steps 4-5, S2, S3, S4, S8).

``/o/authorize/`` sends every MCP request to the web app's consent page (``apps.mcp.views_oauth``), which
calls these through the portal API with the original OAuth query. DOT does all the OAuth work: it
validates the request (client, CIMD fetch, redirect URI, PKCE, scopes) and mints the code. On top of
that, Fanar requires:

- scopes: ``mcp:*`` only (no ``scope`` means ``mcp:read``; DOT's default ``read`` must never reach an MCP
  token; ``mcp:write`` without ``mcp:read``, a client's step-up after 403 ``insufficient_scope``, means both),
  and the user grants a subset of what was requested that includes ``mcp:read``;
- resource: exactly ``MCP_RESOURCE_URI``, which the code then carries;
- the publishers the user can access in the portal (staff: any): a chosen set (at most
  ``MCP_MAX_PUBLISHERS_PER_CONNECTION``) or all of them, live (no rows stored), recorded on an ``McpConnection``;
- a client Fanar trusts: one that registered through an allowlisted metadata document (CIMD), or an app an
  active Itqan staff member owns (pre-registered). Apps anyone can create (DOT's ``/o/applications/``, the
  developer API) are refused, whatever name they give themselves.

Every approval creates its own connection (one per sign-in), bound to the code DOT mints for it; reconnecting
revokes nothing. A user holds at most ``MCP_MAX_ACTIVE_CONNECTIONS`` active connections.
"""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.http import HttpRequest, QueryDict
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from oauth2_provider.exceptions import FatalClientError, OAuthToolkitError
from oauth2_provider.models import Application, Grant
from oauth2_provider.settings import oauth2_settings
from oauth2_provider.views.mixins import OAuthLibMixin
from oauthlib.common import add_params_to_uri
from oauthlib.oauth2 import OAuth2Error
from oauthlib.oauth2.rfc6749 import errors as oauth_errors
from rest_framework.exceptions import PermissionDenied

from apps.core.ninja_utils.errors import ItqanError
from apps.mcp.constants import (
    MCP_MAX_ACTIVE_CONNECTIONS,
    MCP_MAX_PUBLISHERS_PER_CONNECTION,
    MCP_SCOPE_PREFIX,
    MCP_SCOPE_READ,
    MCP_SCOPE_WRITE,
)
from apps.mcp.models import McpConnection, abandoned_approval_cutoff
from apps.mcp.oauth_validator import MCP_GRANT_CALLBACK
from apps.mcp.repositories.connection import McpConnectionRepository
from apps.publishers.middlewares.publisher_middleware import portal_publisher_q
from apps.publishers.models import Publisher
from apps.users.models import User

# Portal request META that decides the host and scheme of a URL DOT builds (plus SECURE_PROXY_SSL_HEADER).
_HOST_META_KEYS = (
    "HTTP_HOST",
    "SERVER_NAME",
    "SERVER_PORT",
    "wsgi.url_scheme",
    "HTTP_X_FORWARDED_HOST",
    "HTTP_X_FORWARDED_PORT",
)

# OAuth error codes passed through as the portal error_name; anything else is reported as invalid_request.
_OAUTH_ERROR_MESSAGES = {
    "invalid_request": _("The app sent an invalid sign-in request. Go back to the app and try again."),
    "invalid_scope": _("The app asked for permissions Fanar does not offer."),
    "invalid_target": _("The app asked for access to something other than Fanar's MCP server."),
    "unauthorized_client": _("This app is not allowed to use this kind of sign-in."),
    "unsupported_response_type": _("The app asked for a sign-in response Fanar does not support."),
}


@dataclass(frozen=True)
class PublisherChoice:
    id: int
    name: str


@dataclass(frozen=True)
class AuthorizationSummary:
    # Verified host of the client's CIMD URL (S4); None for a pre-registered client.
    client_host: str | None
    # Name the client gave itself (CIMD) or that staff registered; secondary to client_host.
    client_name: str
    preregistered: bool
    # As requested, so the page can offer mcp:write as an opt-in.
    scopes: list[str]
    publishers: list[PublisherChoice]
    # Staff reach every publisher, so the page offers "all publishers" with a staff-specific note.
    is_staff: bool
    redirect_host: str


@dataclass(frozen=True)
class _ValidatedRequest:
    oauth_request: HttpRequest
    scopes: list[str]
    credentials: dict[str, Any]
    application: Application
    # True for an app an active staff member owns; False for a CIMD client.
    preregistered: bool


class _ConsentOAuthLib(OAuthLibMixin):
    """DOT's oauthlib glue. A subclass of its own, so DOT caches its core here and not on the mixin."""


def accessible_publishers(user: User) -> QuerySet[Publisher]:
    """The publishers the user may connect: their active memberships, or every publisher for staff."""
    return Publisher.objects.filter(portal_publisher_q(user, None, "id")).order_by("name")


def describe_authorization(user: User, query: str, http_request: HttpRequest | None = None) -> AuthorizationSummary:
    """Validate an MCP authorization request and say what the consent page should show. Writes nothing
    except DOT's own CIMD client row on first sight.

    ``http_request`` is the portal request; only its host is used, for the issuer when it is not pinned.
    """
    validated = _validate(user, query, http_request)
    application = validated.application
    return AuthorizationSummary(
        client_host=None if validated.preregistered else urlsplit(application.client_id).hostname,
        client_name=application.name,
        preregistered=validated.preregistered,
        scopes=validated.scopes,
        publishers=[PublisherChoice(id=p.id, name=p.name) for p in accessible_publishers(user)],
        is_staff=bool(user.is_staff),
        redirect_host=urlsplit(validated.credentials["redirect_uri"]).hostname or "",
    )


def decide_authorization(
    user: User,
    query: str,
    publisher_ids: list[int],
    all_publishers: bool,
    scopes: list[str],
    allow: bool,
    http_request: HttpRequest | None = None,
) -> str:
    """Record the user's decision and return the URL to send the browser to (the client's callback).

    On allow, DOT mints a code bound to ``MCP_RESOURCE_URI`` and a new connection for the chosen publishers (or
    all of them, live) and scopes is bound to it; the user's other connections, to this client or any other, are
    left as they are.
    409 once the user has ``MCP_MAX_ACTIVE_CONNECTIONS`` active ones. ``http_request`` is as in
    :func:`describe_authorization`.

    On deny the publisher arguments are ignored. On allow they are checked before DOT mints anything:
    ``all_publishers`` wins over ``publisher_ids`` (no rows stored) but needs at least one reachable publisher;
    otherwise ids are de-duplicated, at least one is required, at most ``MCP_MAX_PUBLISHERS_PER_CONNECTION``, and
    each must exist and be reachable.
    """
    validated = _validate(user, query, http_request)
    oauthlib = _ConsentOAuthLib()
    # Reusing the client DOT already loaded saves a query and a second CIMD freshness check.
    credentials = {**validated.credentials, "client": validated.application}

    if not allow:
        try:
            oauthlib.create_authorization_response(validated.oauth_request, "", credentials, allow=False)
        except OAuthToolkitError as error:
            return _error_redirect(validated.oauth_request, validated.credentials["redirect_uri"], error.oauthlib_error)
        raise AssertionError("DOT granted a denied authorization")  # pragma: no cover

    granted = _granted_scopes(validated.scopes, scopes)
    publishers = _chosen_publishers(user, publisher_ids, all_publishers)

    credentials["resource"] = [settings.MCP_RESOURCE_URI]
    repository = McpConnectionRepository()
    connected: list[McpConnection] = []

    def connect(grant: Grant) -> None:
        # DOT calls this as it saves the code, inside the transaction below.
        connected.append(
            repository.create(
                user=user,
                application=validated.application,
                publishers=publishers,
                all_publishers=all_publishers,
                scope=" ".join(granted),
                grant=grant,
            )
        )

    credentials[MCP_GRANT_CALLBACK] = connect
    with transaction.atomic():
        # Locking the user serializes their approvals, so two tabs cannot both take the last free slot.
        repository.lock_user(user=user)
        if _connections_in_use(repository, user) >= MCP_MAX_ACTIVE_CONNECTIONS:
            raise ItqanError(
                "connection_limit_reached",
                _("You have %(count)d connected apps. Revoke one in your profile to connect another.")
                % {"count": MCP_MAX_ACTIVE_CONNECTIONS},
                status_code=409,
            )
        try:
            redirect_to, _headers, _body, _status = oauthlib.create_authorization_response(
                validated.oauth_request, " ".join(granted), credentials, allow=True
            )
        except FatalClientError as error:
            raise _invalid_client() from error
        except OAuthToolkitError as error:
            raise _redirectable_error(
                validated.oauth_request, validated.credentials["redirect_uri"], error.oauthlib_error
            ) from error
        if not connected:
            raise AssertionError("DOT issued a code without saving it")  # pragma: no cover
    return redirect_to


def _chosen_publishers(user: User, publisher_ids: list[int], all_publishers: bool) -> list[Publisher]:
    """The publishers to store for an approval ([] for "all"), or the error that refuses it."""
    if all_publishers:
        if not accessible_publishers(user).exists():
            raise _no_publishers()
        return []
    ids = list(dict.fromkeys(publisher_ids))
    if not ids:
        raise _no_publishers()
    if len(ids) > MCP_MAX_PUBLISHERS_PER_CONNECTION:
        raise ItqanError(
            "too_many_publishers",
            _("You can connect at most %(count)d publishers by name. Choose all publishers instead.")
            % {"count": MCP_MAX_PUBLISHERS_PER_CONNECTION},
            status_code=400,
        )
    reachable = {p.pk: p for p in accessible_publishers(user).filter(pk__in=ids)}
    missing = [publisher_id for publisher_id in ids if publisher_id not in reachable]
    if missing:
        # Staff reach every publisher that exists, so for them a missing id is an unknown one.
        if user.is_staff:
            raise ItqanError("publisher_not_found", _("Publisher not found."), status_code=404)
        raise PermissionDenied(_("You do not have access to this publisher."))
    return [reachable[publisher_id] for publisher_id in ids]


def _no_publishers() -> ItqanError:
    return ItqanError("no_publishers", _("Pick at least one publisher."), status_code=400)


def _connections_in_use(repository: McpConnectionRepository, user: User) -> int:
    """How many of the user's active connections hold a slot, revoking their abandoned approvals on the way.

    An approval holds a slot while its code can still be exchanged (DOT's code lifetime) and once a token is
    linked to it. One whose code expired unexchanged never gets a token, so it is revoked here.
    """
    cutoff = abandoned_approval_cutoff()
    active = repository.list_active_with_has_tokens(user=user)
    abandoned = [connection for connection in active if not connection.has_tokens and connection.created_at < cutoff]
    for connection in abandoned:
        connection.revoke()
    return len(active) - len(abandoned)


def revoke_connection(user: User, connection_id: int) -> McpConnection:
    """Revoke one of the user's own active connections; its tokens stop working at once."""
    connection = McpConnectionRepository().get_active_for_user(user=user, connection_id=connection_id)
    if connection is None:
        raise ItqanError("connection_not_found", _("Connection not found."), status_code=404)
    connection.revoke()
    return connection


def connection_client_host(application: Application) -> str | None:
    """The verified host of a CIMD client's ``client_id`` URL, or None for a pre-registered client."""
    if application.registration_source != Application.RegistrationSource.CIMD:
        return None
    return urlsplit(application.client_id).hostname


# --- validation ---


def _validate(user: User, query: str, http_request: HttpRequest | None) -> _ValidatedRequest:
    params = QueryDict(query, mutable=True)
    requested_scopes = " ".join(params.getlist("scope")).split()
    if not requested_scopes:
        params["scope"] = MCP_SCOPE_READ
    elif MCP_SCOPE_WRITE in requested_scopes and MCP_SCOPE_READ not in requested_scopes:
        # A step-up asking for write alone: read is part of every connection.
        params["scope"] = " ".join([MCP_SCOPE_READ, *requested_scopes])
    oauth_request = _oauth_request(user, params.urlencode(), http_request)
    try:
        requested, credentials = _ConsentOAuthLib().validate_authorization_request(oauth_request)
    except FatalClientError as error:
        # Unknown or unverifiable client (incl. a failed or timed-out CIMD fetch) or a redirect URI the
        # client never registered: never redirect anywhere.
        raise _invalid_client() from error
    except OAuthToolkitError as error:
        raise _redirectable_error(oauth_request, error.oauthlib_error.redirect_uri, error.oauthlib_error) from error

    oauthlib_request = credentials.pop("request", None)
    application = getattr(oauthlib_request, "client", None) or Application.objects.get(
        client_id=credentials["client_id"]
    )
    preregistered = not _is_cimd_client(application)
    if not preregistered and application.client_id not in settings.CIMD_ALLOWED_CLIENT_IDS:
        # DOT serves a stored CIMD client without consulting the allowlist while its metadata is fresh, so a
        # client_id an operator removed would keep getting new connections.
        raise _invalid_client()
    if preregistered and not _owned_by_active_staff(application):
        # Not sent back to the app's redirect URI: whoever registered it chose that URI.
        raise _invalid_client()
    redirect_uri = credentials["redirect_uri"]
    state = credentials.get("state")
    scopes = list(dict.fromkeys(requested))

    if credentials.get("response_type") != "code":
        raise _redirectable_error(oauth_request, redirect_uri, oauth_errors.UnsupportedResponseTypeError(state=state))
    if not all(scope.startswith(MCP_SCOPE_PREFIX) for scope in scopes):
        raise _redirectable_error(
            oauth_request,
            redirect_uri,
            oauth_errors.InvalidScopeError(description="Only mcp: scopes can be requested here.", state=state),
        )
    if params.getlist("resource") != [settings.MCP_RESOURCE_URI]:
        raise _redirectable_error(
            oauth_request,
            redirect_uri,
            oauth_errors.CustomOAuth2Error(
                error="invalid_target",
                description=f"resource must be {settings.MCP_RESOURCE_URI}",
                state=state,
            ),
        )
    return _ValidatedRequest(oauth_request, scopes, credentials, application, preregistered)


def _is_cimd_client(application: Application) -> bool:
    """Registered by DOT from an allowlisted metadata document. DOT alone sets this source: a hand-made app
    with an ``https://`` client_id keeps the default ``manual``."""
    return application.registration_source == Application.RegistrationSource.CIMD


def _owned_by_active_staff(application: Application) -> bool:
    """An app an active Itqan staff member registered: the only kind of non-CIMD client MCP accepts."""
    if application.user_id is None:
        return False
    return User.objects.filter(pk=application.user_id, is_staff=True, is_active=True).exists()


def _oauth_request(user: User, query: str, http_request: HttpRequest | None) -> HttpRequest:
    """The authorize request as DOT's own view would see it: a GET on ``/o/authorize/`` by ``user``.

    Only the portal request's host and scheme are copied (never its credentials or body). DOT uses them for
    the issuer when ``OIDC_ISS_ENDPOINT`` is not pinned, exactly as on its own authorize view.
    """
    meta: dict[str, Any] = {"REQUEST_METHOD": "GET", "QUERY_STRING": query}
    if http_request is not None:
        host_keys = {*_HOST_META_KEYS, *(settings.SECURE_PROXY_SSL_HEADER or ())[:1]}
        meta.update({key: http_request.META[key] for key in host_keys if key in http_request.META})
    request = HttpRequest()
    request.method = "GET"
    request.path = request.path_info = reverse("oauth2_provider:authorize")
    request.META = meta
    request.GET = QueryDict(query)
    request.user = user
    return request


def _granted_scopes(requested: list[str], granted: list[str]) -> list[str]:
    unique = set(granted)
    if not unique <= set(requested):
        raise ItqanError("scope_not_requested", _("You can only grant permissions the app asked for."), status_code=400)
    if MCP_SCOPE_READ not in unique:
        raise ItqanError("read_scope_required", _("Read access is required to connect an app."), status_code=400)
    return [scope for scope in requested if scope in unique]


# --- errors ---


def _invalid_client() -> ItqanError:
    return ItqanError(
        "invalid_client",
        _("Fanar could not verify the app that is asking to connect. Go back to the app and try again."),
        status_code=400,
    )


def _redirectable_error(oauth_request: HttpRequest, redirect_uri: str | None, error: OAuth2Error) -> ItqanError:
    """An OAuth error the client is told about. ``redirect_to`` sends the user back to the client with it."""
    code = error.error if error.error in _OAUTH_ERROR_MESSAGES else "invalid_request"
    extra = {"description": error.description or None}
    if redirect_uri:
        extra["redirect_to"] = _error_redirect(oauth_request, redirect_uri, error)
    return ItqanError(code, _OAUTH_ERROR_MESSAGES[code], status_code=400, extra=extra)


def _error_redirect(oauth_request: HttpRequest, redirect_uri: str, error: OAuth2Error) -> str:
    params = list(error.twotuples)
    # RFC 9207: error responses carry the same `iss` DOT puts on a successful one.
    if oauth2_settings.COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS:
        params.append(("iss", oauth2_settings.oauth2_authorization_server_issuer(oauth_request)))
    return add_params_to_uri(redirect_uri, params)
