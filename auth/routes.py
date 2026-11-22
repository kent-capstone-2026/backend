import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field
from sqlmodel import Session

import mail
from auth import email_auth, providers, service, tokens
from auth.deps import CurrentUser
from database import get_session
from models import User
from settings import settings

router = APIRouter(prefix="/auth", tags=["auth"])


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    email_verified: bool
    first_name: str | None
    last_name: str | None
    avatar_url: str | None


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    # Seconds until the access token expires; refresh before then.
    expires_in: int
    user: UserOut


class GoogleSignIn(BaseModel):
    id_token: str
    device_label: str | None = None


class AppleSignIn(BaseModel):
    identity_token: str
    # Apple gives the name to the app once, on first sign-in; pass it through.
    first_name: str | None = None
    last_name: str | None = None
    device_label: str | None = None


class DevSignIn(BaseModel):
    email: EmailStr
    first_name: str | None = None
    last_name: str | None = None
    device_label: str | None = None


class RefreshRequest(BaseModel):
    refresh_token: str


class EmailSignUp(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    first_name: str | None = Field(default=None, max_length=80)
    last_name: str | None = Field(default=None, max_length=80)


class EmailSignIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class CodeVerify(BaseModel):
    challenge_id: str
    code: str = Field(pattern=r"^\s*\d{6}\s*$")
    device_label: str | None = None


class ChallengeRef(BaseModel):
    challenge_id: str


class ForgotPassword(BaseModel):
    email: EmailStr


class PasswordReset(BaseModel):
    challenge_id: str
    code: str = Field(pattern=r"^\s*\d{6}\s*$")
    new_password: str = Field(min_length=8, max_length=128)


class ChallengeResponse(BaseModel):
    """A code was emailed; hold the challenge id and post it back with the code."""

    challenge_id: str
    email: str
    # Seconds until the code expires.
    expires_in: int
    # Seconds the app should wait before offering "resend".
    resend_after: int
    # "email" when the code was sent; "log" when the API has no SMTP configured and only
    # printed it (development), so the app can say where to look.
    delivery: str


def _respond(session: Session, user: User, device_label: str | None = None, refresh_token: str | None = None) -> TokenResponse:
    return TokenResponse(
        access_token=tokens.create_access_token(user.id),
        refresh_token=refresh_token or tokens.issue_refresh_token(session, user, device_label),
        expires_in=settings.access_token_minutes * 60,
        user=UserOut.model_validate(user, from_attributes=True),
    )


@router.post("/google", response_model=TokenResponse)
def sign_in_with_google(body: GoogleSignIn, session: Session = Depends(get_session)):
    identity = providers.google_identity(body.id_token)
    user = service.sign_in(session, identity)
    return _respond(session, user, body.device_label)


@router.post("/apple", response_model=TokenResponse)
def sign_in_with_apple(body: AppleSignIn, session: Session = Depends(get_session)):
    identity = providers.apple_identity(body.identity_token, body.first_name, body.last_name)
    user = service.sign_in(session, identity)
    return _respond(session, user, body.device_label)


@router.post("/dev", response_model=TokenResponse)
def sign_in_for_development(body: DevSignIn, session: Session = Depends(get_session)):
    """Local development only: signs in as any email with no proof. Exists solely so
    the app can be built before Google/Apple credentials are set up. Off unless
    AUTH_DEV_LOGIN=true, and must never be enabled in production."""
    if not settings.dev_login:
        raise HTTPException(404, "Not Found")
    identity = providers.Identity(
        provider="dev",
        subject=str(body.email).lower(),
        email=str(body.email),
        email_verified=True,
        first_name=body.first_name,
        last_name=body.last_name,
    )
    user = service.sign_in(session, identity)
    return _respond(session, user, body.device_label)


def _challenge(challenge_id: str, email: str) -> ChallengeResponse:
    # Every challenge is fresh when returned, so the full lifetime is reported rather than
    # a measured remainder: identical answers for real and placeholder challenges.
    return ChallengeResponse(
        challenge_id=challenge_id,
        email=email,
        expires_in=settings.email_code_minutes * 60,
        resend_after=settings.email_code_resend_seconds,
        delivery=mail.delivery_kind(),
    )


@router.post("/email/signup", response_model=ChallengeResponse, status_code=201)
def email_sign_up(body: EmailSignUp, session: Session = Depends(get_session)):
    """Create an account with a password, then email the first sign-in code. The account is
    unusable until a code is verified, which also confirms the address."""
    user = email_auth.register(session, body.email, body.password, body.first_name, body.last_name)
    return _challenge(email_auth.start_challenge(session, user).id, user.email)


@router.post("/email/login", response_model=ChallengeResponse)
def email_sign_in(body: EmailSignIn, session: Session = Depends(get_session)):
    """First factor: the password. On success a one-time code is emailed; no tokens yet."""
    user = email_auth.authenticate(session, body.email, body.password)
    return _challenge(email_auth.start_challenge(session, user).id, user.email)


@router.post("/email/verify", response_model=TokenResponse)
def email_verify(body: CodeVerify, session: Session = Depends(get_session)):
    """Second factor: the emailed code. Issues the session tokens."""
    user = email_auth.verify_code(session, body.challenge_id, body.code)
    return _respond(session, user, body.device_label)


@router.post("/email/resend", response_model=ChallengeResponse)
def email_resend(body: ChallengeRef, session: Session = Depends(get_session)):
    row, user = email_auth.resend_code(session, body.challenge_id)
    return _challenge(row.id, user.email)


@router.post("/email/forgot", response_model=ChallengeResponse, status_code=202)
def email_forgot_password(body: ForgotPassword, session: Session = Depends(get_session)):
    """Starts a password reset. The answer is the same whether or not the address has an
    account, so this can't be used to list accounts; a code is only emailed when there is
    a password to reset."""
    found = email_auth.forgot_password(session, body.email)
    if found is None:
        return _challenge(secrets.token_urlsafe(32), str(body.email).lower())
    row, user = found
    return _challenge(row.id, user.email)


@router.post("/email/reset", status_code=204)
def email_reset_password(body: PasswordReset, session: Session = Depends(get_session)):
    """Sets a new password with the emailed reset code and signs the user out everywhere.
    They then sign in normally, code and all."""
    email_auth.reset_password(session, body.challenge_id, body.code, body.new_password)


@router.post("/refresh", response_model=TokenResponse)
def refresh(body: RefreshRequest, session: Session = Depends(get_session)):
    user, new_refresh = tokens.rotate_refresh_token(session, body.refresh_token)
    return _respond(session, user, refresh_token=new_refresh)


@router.post("/logout", status_code=204)
def logout(body: RefreshRequest, session: Session = Depends(get_session)):
    """Ends the session behind this refresh token. Access tokens expire on their own."""
    tokens.revoke_refresh_token(session, body.refresh_token)


@router.get("/me", response_model=UserOut)
def me(user: CurrentUser):
    return user
