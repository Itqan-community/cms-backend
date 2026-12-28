"""Passkeys work on every web host of Fanar, whichever host they were created on."""

from hashlib import sha256
from importlib import import_module
import secrets

from allauth.core import context as allauth_context
from allauth.mfa.models import Authenticator
from allauth.mfa.webauthn.internal import auth
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import RequestFactory, override_settings
from fido2.cose import ES256
from fido2.utils import websafe_encode
from fido2.webauthn import (
    AttestationObject,
    AttestedCredentialData,
    AuthenticatorData,
    CollectedClientData,
)
from model_bakery import baker

from apps.core.tests.base import BaseTestCase
from apps.users.models import User

RP_ID = "cms.itqan.dev"
CMS = "https://cms.itqan.dev"
FANAR = "https://fanar.itqan.dev"


class SoftAuthenticator:
    """An in-memory passkey: answers registration and sign-in options the way a browser does."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(16)
        self.rp_id_hash = sha256(RP_ID.encode()).digest()

    def create(self, options: dict, origin: str) -> dict:
        credential = AttestedCredentialData.create(
            b"\0" * 16, self.credential_id, ES256.from_cryptography_key(self.key.public_key())
        )
        flags = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.UV | AuthenticatorData.FLAG.AT
        auth_data = AuthenticatorData.create(self.rp_id_hash, flags, 0, credential)
        client_data = CollectedClientData.create("webauthn.create", options["publicKey"]["challenge"], origin)
        return self._response(
            clientDataJSON=websafe_encode(client_data),
            attestationObject=websafe_encode(AttestationObject.create("none", auth_data, {})),
        )

    def get(self, options: dict, origin: str) -> dict:
        flags = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.UV
        auth_data = AuthenticatorData.create(self.rp_id_hash, flags, 1)
        client_data = CollectedClientData.create("webauthn.get", options["publicKey"]["challenge"], origin)
        signature = self.key.sign(auth_data + client_data.hash, ec.ECDSA(hashes.SHA256()))
        return self._response(
            clientDataJSON=websafe_encode(client_data),
            authenticatorData=websafe_encode(auth_data),
            signature=websafe_encode(signature),
        )

    def _response(self, **response: str) -> dict:
        credential_id = websafe_encode(self.credential_id)
        return {
            "id": credential_id,
            "rawId": credential_id,
            "type": "public-key",
            "response": response,
            "clientExtensionResults": {},
        }


@override_settings(WEBAUTHN_RP_ID=RP_ID, WEBAUTHN_RELATED_ORIGINS=[FANAR], MFA_WEBAUTHN_ALLOW_INSECURE_ORIGIN=False)
class WebAuthnRelatedOriginsTest(BaseTestCase):
    def setUp(self) -> None:
        self.user = baker.make(User, email="passkey@example.com")
        self.device = SoftAuthenticator()
        self.request = RequestFactory().get("/")
        self.request.session = import_module(settings.SESSION_ENGINE).SessionStore()

    def _register(self, origin: str) -> Authenticator:
        credential = self.device.create(auth.begin_registration(self.user, True), origin)
        auth.complete_registration(auth.parse_registration_response(credential))
        return auth.WebAuthn.add(self.user, "Passkey", credential).instance

    def _sign_in(self, origin: str) -> Authenticator:
        return auth.complete_authentication(self.user, self.device.get(auth.begin_authentication(self.user), origin))

    def test_complete_authentication_where_passkey_from_other_host_should_sign_in(self) -> None:
        for created_on, used_on in [(CMS, FANAR), (FANAR, CMS), (CMS, CMS), (FANAR, FANAR)]:
            with self.subTest(created_on=created_on, used_on=used_on):
                # Arrange
                Authenticator.objects.all().delete()
                with allauth_context.request_context(self.request):
                    passkey = self._register(created_on)

                    # Act
                    authenticator = self._sign_in(used_on)

                # Assert
                self.assertEqual(passkey.pk, authenticator.pk)

    def test_complete_authentication_where_origin_not_listed_should_refuse(self) -> None:
        origins = [
            "https://evil.example",
            "https://staging.fanar.itqan.dev",  # only listed on staging
            "https://fanar.itqan.dev.evil.example",
            "http://fanar.itqan.dev",
        ]
        with allauth_context.request_context(self.request):
            # Arrange
            self._register(CMS)
            for origin in origins:
                with self.subTest(origin=origin):
                    # Act / Assert
                    with self.assertRaises(ValidationError) as raised:
                        self._sign_in(origin)
                    self.assertEqual("incorrect_code", raised.exception.code)
