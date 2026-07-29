"""The signing key behind devauth's issued tokens.

Generated once per process and never persisted — restarting the dev server
invalidates every previously issued token, which is the correct behaviour
for a throwaway development-only signer, not a bug to work around.
"""

from __future__ import annotations

import time
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from jwt.algorithms import RSAAlgorithm

#: Arbitrary but fixed key id — devauth only ever has the one key, so this
#: never has to disambiguate between rotated keys the way a real IdP's would.
KEY_ID = 'devauth-1'

_signing_key: RSAPrivateKey = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwks() -> dict[str, Any]:
    """The JWK Set served at `/jwks`: the public key only, never the private one."""
    public_jwk = RSAAlgorithm.to_jwk(_signing_key.public_key(), as_dict=True)
    return {'keys': [{**public_jwk, 'use': 'sig', 'alg': 'RS256', 'kid': KEY_ID}]}


def issue_id_token(claims: dict[str, Any], *, expires_in: int = 300) -> str:
    """Sign `claims` as an RS256 JWT, adding `iat`/`exp`.

    `expires_in` is a parameter (not a hardcoded constant) so a test can
    pass a negative value and assert that an already-expired devauth token
    is rejected exactly like an expired Keycloak one would be — the
    validation is `mozilla_django_oidc`/PyJWT's, not devauth's, but devauth
    has to be able to *produce* the case to prove it.
    """
    now = int(time.time())
    payload = {**claims, 'iat': now, 'exp': now + expires_in}
    return jwt.encode(payload, _signing_key, algorithm='RS256', headers={'kid': KEY_ID})
