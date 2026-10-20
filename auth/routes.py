from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr
from sqlmodel import Session

from auth import providers, service, tokens
from auth.deps import CurrentUser
from database import get_session
from models import User
from settings import settings

router = APIRouter(prefix="/auth", tags=["auth"])


class UserOut(BaseModel):
    id: int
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
