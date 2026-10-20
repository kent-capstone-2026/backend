"""Verifying the ID tokens that Google and Apple hand to the app.

Both are OpenID Connect ID tokens signed with keys the provider publishes (JWKS).
We check the signature, issuer, audience and expiry, then read the identity claims.
"""

from dataclasses import dataclass

import jwt
from jwt import PyJWKClient

from auth.errors import AuthError
from settings import settings

GOOGLE_JWKS = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}
APPLE_JWKS = "https://appleid.apple.com/auth/keys"
APPLE_ISSUERS = {"https://appleid.apple.com"}


@dataclass
class Identity:
    """What a provider told us about the person, in our own terms."""

    provider: str
    subject: str
    email: str | None
    email_verified: bool
    first_name: str | None = None
    last_name: str | None = None
    avatar_url: str | None = None


_jwks_clients: dict[str, PyJWKClient] = {}


def _jwks(url: str) -> PyJWKClient:
    if url not in _jwks_clients:
        _jwks_clients[url] = PyJWKClient(url, cache_keys=True)
    return _jwks_clients[url]


def verify_id_token(token: str, jwks_url: str, issuers: set[str], audiences: list[str], provider: str) -> dict:
    """Signature, issuer, audience and time checks. Returns the claims."""
    if not audiences:
        raise AuthError(503, f"{provider.capitalize()} sign-in is not configured on the server")
    try:
        key = _jwks(jwks_url).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience=audiences,
            options={"require": ["exp", "iat", "sub", "iss"]},
            leeway=60,
        )
    except jwt.PyJWTError:
        raise AuthError(401, f"That {provider.capitalize()} sign-in could not be verified")
    if claims.get("iss") not in issuers:
        raise AuthError(401, f"That {provider.capitalize()} sign-in could not be verified")
    return claims


def _truthy(value) -> bool:
    # Apple sends "true" as a string; Google sends a real boolean.
    return value is True or str(value).lower() == "true"


def google_identity(id_token: str) -> Identity:
    claims = verify_id_token(id_token, GOOGLE_JWKS, GOOGLE_ISSUERS, settings.google_client_ids, "google")
    return Identity(
        provider="google",
        subject=claims["sub"],
        email=claims.get("email"),
        email_verified=_truthy(claims.get("email_verified")),
        first_name=claims.get("given_name"),
        last_name=claims.get("family_name"),
        avatar_url=claims.get("picture"),
    )


def apple_identity(identity_token: str, first_name: str | None = None, last_name: str | None = None) -> Identity:
    """Apple only sends the name to the app, and only on the very first sign-in, so the
    app passes it along here."""
    claims = verify_id_token(identity_token, APPLE_JWKS, APPLE_ISSUERS, settings.apple_client_ids, "apple")
    return Identity(
        provider="apple",
        subject=claims["sub"],
        email=claims.get("email"),
        email_verified=_truthy(claims.get("email_verified")),
        first_name=first_name,
        last_name=last_name,
    )
