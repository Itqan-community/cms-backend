from allauth.mfa import app_settings
from allauth.mfa.webauthn.internal import auth
from django.conf import settings
from fido2.rpid import verify_rp_id
from fido2.server import Fido2Server

_allauth_get_server = auth.get_server


def get_server() -> Fido2Server:
    """allauth's WebAuthn server, also accepting the web origins in ``WEBAUTHN_RELATED_ORIGINS``.

    A passkey belongs to one RP ID, and by default works only on that host and its subdomains. Fanar is
    served on several hosts, so they share the RP ID through WebAuthn Related Origin Requests: the browser
    checks the list at ``https://<RP ID>/.well-known/webauthn`` (served by the web app) and we check this one.
    """
    server = _allauth_get_server()
    if app_settings.WEBAUTHN_ALLOW_INSECURE_ORIGIN:
        return server
    rp_id = server.rp.id or ""
    return Fido2Server(
        server.rp,
        verify_origin=lambda origin: verify_rp_id(rp_id, origin) or origin in settings.WEBAUTHN_RELATED_ORIGINS,
    )


def install() -> None:
    # allauth has no setting or adapter hook for the origin check; every ceremony looks get_server up here.
    auth.get_server = get_server
