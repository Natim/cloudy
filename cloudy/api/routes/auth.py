from constance import config
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from cloudy.accounts.models import EmailCode, UserProfile

from .. import email_codes
from ..auth import require_user, revoke_access_tokens, token_response
from ..errors import ApiHttpError
from ..google_identity import GoogleIdentity, verify_id_token
from ..profiles import (
    active_user_for_email,
    check_password,
    clean_aerodrome,
    clean_birth_date,
    clean_name,
    clean_phone,
    create_account,
    email_taken,
    FieldErrors,
    invalid_credentials,
    pilot_profile,
)
from ..schemas.auth import (
    CodeIn,
    CompleteRegistrationIn,
    EmailIn,
    GoogleAuthOut,
    GoogleLinkIn,
    GoogleRegistrationIn,
    GoogleTokenIn,
    ResetPasswordIn,
    TokenIn,
    TokenOut,
)
from ._common import bearer_auth

router = Router(tags=["auth"])

CODE_SENT = {"detail": "Code sent", "expires_in": int(email_codes.CODE_TTL.total_seconds())}


def _valid_email(raw: str) -> str:
    email = email_codes.normalize_email(raw)
    try:
        validate_email(email)
    except ValidationError:
        errors = FieldErrors()
        errors.add("email", "Enter a valid email address.", "invalid")
        errors.raise_if_any("Invalid email")
    return email


def _too_many_requests() -> ApiHttpError:
    return ApiHttpError(429, "Wait a minute before asking for another code", code="rate_limited")


def _signup_closed() -> ApiHttpError:
    return ApiHttpError(403, "Sign-up is closed", code="signup_closed")


def _clean_pilot_profile(payload: CompleteRegistrationIn | GoogleRegistrationIn) -> dict:
    """Profile fields shared by both sign-ups, or a 400 listing every invalid one."""
    errors = FieldErrors()
    fields = {
        "first_name": clean_name(payload.first_name, "first_name", errors),
        "last_name": clean_name(payload.last_name, "last_name", errors),
        "birth_date": clean_birth_date(payload.birth_date, errors),
        "phone": clean_phone(payload.phone, errors),
        "base_aerodrome": clean_aerodrome(payload.base_aerodrome, errors),
    }
    errors.raise_if_any("Invalid registration")
    return fields


@router.post("/auth/token", response=TokenOut, auth=None)
def auth_token(request: HttpRequest, payload: TokenIn):
    user = authenticate(request, username=payload.email, password=payload.password)
    if user is None:
        raise HttpError(401, "Invalid credentials")
    return token_response(user)


@router.post("/auth/refresh", response=TokenOut, auth=bearer_auth)
def auth_refresh(request: HttpRequest):
    """Trade a still-valid token for a fresh one."""
    return token_response(require_user(request))


@router.post("/auth/register", response=dict, auth=None)
def auth_register(request: HttpRequest, payload: EmailIn):
    """Mail a sign-up code. Also used to ask for a new one."""
    email = _valid_email(payload.email)
    if not config.SIGNUP_AUTHORIZED:
        raise _signup_closed()
    if active_user_for_email(email) is not None:
        raise email_taken()
    if email_codes.recently_sent(email, EmailCode.SIGNUP):
        raise _too_many_requests()
    email_codes.issue_code(email, EmailCode.SIGNUP)
    return CODE_SENT


@router.post("/auth/verify-otp", response=dict, auth=None)
def auth_verify_otp(request: HttpRequest, payload: CodeIn):
    """Check a sign-up or password-reset code without using it up."""
    email = email_codes.normalize_email(payload.email)
    email_codes.check_code(email, payload.otp, (EmailCode.SIGNUP, EmailCode.PASSWORD_RESET))
    return {"valid": True}


@router.post("/auth/complete-registration", response={201: TokenOut}, auth=None)
def auth_complete_registration(request: HttpRequest, payload: CompleteRegistrationIn):
    email = _valid_email(payload.email)
    if not config.SIGNUP_AUTHORIZED:
        raise _signup_closed()
    if active_user_for_email(email) is not None:
        raise email_taken()
    code = email_codes.check_code(email, payload.otp, (EmailCode.SIGNUP,))

    fields = _clean_pilot_profile(payload)
    errors = FieldErrors()
    check_password(
        payload.password,
        User(email=email, first_name=fields["first_name"], last_name=fields["last_name"]),
        errors,
    )
    errors.raise_if_any("Invalid registration")

    user = create_account(request, email=email, password=payload.password, **fields)
    email_codes.consume(code)
    return 201, token_response(user)


@router.post("/auth/forgot-password", response=dict, auth=None)
def auth_forgot_password(request: HttpRequest, payload: EmailIn):
    """Always answers the same way, so it never tells whether an account exists."""
    email = email_codes.normalize_email(payload.email)
    if active_user_for_email(email) is not None and not email_codes.recently_sent(
        email, EmailCode.PASSWORD_RESET
    ):
        email_codes.issue_code(email, EmailCode.PASSWORD_RESET)
    return CODE_SENT


@router.post("/auth/reset-password", response=TokenOut, auth=None)
def auth_reset_password(request: HttpRequest, payload: ResetPasswordIn):
    email = email_codes.normalize_email(payload.email)
    user = active_user_for_email(email)
    if user is None:
        raise email_codes.otp_expired()
    code = email_codes.check_code(email, payload.otp, (EmailCode.PASSWORD_RESET,))
    errors = FieldErrors()
    check_password(payload.password, user, errors)
    errors.raise_if_any("Invalid password")
    user.set_password(payload.password)
    user.save(update_fields=["password"])
    revoke_access_tokens(user)
    email_codes.consume(code)
    return token_response(user)


def _google_user(identity: GoogleIdentity) -> User | None:
    profile = (
        UserProfile.objects.select_related("user")
        .filter(google_sub=identity.subject, user__is_active=True)
        .first()
    )
    return profile.user if profile else None


def _link_google(user: User, identity: GoogleIdentity) -> None:
    profile = pilot_profile(user)
    if profile.google_sub == identity.subject:
        return
    if UserProfile.objects.filter(google_sub=identity.subject).exclude(pk=profile.pk).exists():
        raise ApiHttpError(
            409, "This Google account is linked to another account", code="GOOGLE_ACCOUNT_IN_USE"
        )
    profile.google_sub = identity.subject
    profile.save(update_fields=["google_sub"])


@router.post("/auth/google", response=GoogleAuthOut, auth=None)
def auth_google(request: HttpRequest, payload: GoogleTokenIn):
    """Sign in with a Google ID token.

    Answers `signed_in` with a session, or `needs_profile` with what Google
    knows of a new pilot (the app then calls /auth/google/complete-registration).
    An address already registered with a password answers 409
    GOOGLE_LINK_REQUIRED: the app asks for that password once (/auth/google/link).
    """
    identity = verify_id_token(payload.id_token)
    user = _google_user(identity)
    if user is None:
        user = active_user_for_email(identity.email)
        if user is not None:
            if user.has_usable_password():
                raise ApiHttpError(
                    409, "Confirm the password of this account to link Google", code="GOOGLE_LINK_REQUIRED"
                )
            # No password to confirm: Google has proven the address.
            _link_google(user, identity)
    if user is not None:
        return {"status": "signed_in", **token_response(user)}

    if not config.SIGNUP_AUTHORIZED:
        raise _signup_closed()
    return {
        "status": "needs_profile",
        "email": identity.email,
        "first_name": identity.first_name,
        "last_name": identity.last_name,
        "picture_url": identity.picture_url,
    }


@router.post("/auth/google/complete-registration", response={201: TokenOut}, auth=None)
def auth_google_complete_registration(request: HttpRequest, payload: GoogleRegistrationIn):
    """Create the account of a new pilot; Google stands in for the code and the password."""
    identity = verify_id_token(payload.id_token)
    if not config.SIGNUP_AUTHORIZED:
        raise _signup_closed()
    if _google_user(identity) is not None or active_user_for_email(identity.email) is not None:
        raise email_taken()

    fields = _clean_pilot_profile(payload)
    user = create_account(request, email=identity.email, password=None, **fields)
    _link_google(user, identity)
    return 201, token_response(user)


@router.post("/auth/google/link", response=TokenOut, auth=None)
def auth_google_link(request: HttpRequest, payload: GoogleLinkIn):
    """Link Google to the account registered with the same address, once its password is confirmed."""
    identity = verify_id_token(payload.id_token)
    user = authenticate(request, username=identity.email, password=payload.password)
    if user is None:
        raise invalid_credentials()
    _link_google(user, identity)
    return token_response(user)
