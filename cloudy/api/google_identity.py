"""Google sign-in: check the ID token the mobile app gets from Google.

The token is a JWT signed by Google. Its signature is checked against Google's
published keys, its audience against GOOGLE_OAUTH_CLIENT_IDS, and only a
verified email address is accepted.
"""

from dataclasses import dataclass

import jwt
from django.conf import settings

from . import email_codes
from .errors import ApiHttpError

GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
# Google rotates its keys every few days; an hour of cache keeps verification fast.
_KEYS_CACHE_SECONDS = 60 * 60

_jwks_client: jwt.PyJWKClient | None = None


@dataclass(frozen=True)
class GoogleIdentity:
    subject: str
    email: str
    first_name: str
    last_name: str
    picture_url: str


def google_sign_in_disabled() -> ApiHttpError:
    return ApiHttpError(403, "Google sign-in is not available", code="GOOGLE_SIGN_IN_DISABLED")


def invalid_google_token() -> ApiHttpError:
    return ApiHttpError(401, "Invalid Google token", code="GOOGLE_TOKEN_INVALID")


def _signing_key(token: str):
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(GOOGLE_CERTS_URL, cache_keys=True, lifespan=_KEYS_CACHE_SECONDS)
    return _jwks_client.get_signing_key_from_jwt(token).key


def verify_id_token(token: str) -> GoogleIdentity:
    """Return who the token belongs to, or raise an API error the app can act on."""
    audiences = settings.GOOGLE_OAUTH_CLIENT_IDS
    if not audiences:
        raise google_sign_in_disabled()
    try:
        payload = jwt.decode(
            token,
            _signing_key(token),
            algorithms=["RS256"],
            audience=audiences,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWKClientConnectionError as exc:
        raise ApiHttpError(503, "Google could not be reached", code="GOOGLE_UNAVAILABLE") from exc
    except jwt.PyJWTError as exc:
        raise invalid_google_token() from exc

    email = email_codes.normalize_email(payload.get("email", ""))
    if payload["iss"] not in GOOGLE_ISSUERS or not email or payload.get("email_verified") is not True:
        raise invalid_google_token()
    return GoogleIdentity(
        subject=str(payload["sub"]),
        email=email,
        first_name=payload.get("given_name", ""),
        last_name=payload.get("family_name", ""),
        picture_url=payload.get("picture", ""),
    )
