"""Our own credentials: short-lived access JWTs and rotating, hashed refresh tokens."""

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from sqlmodel import Session, select

from auth.errors import AuthError
from models import RefreshToken, User, utcnow
from settings import settings

ALGORITHM = "HS256"


def as_utc(value: datetime) -> datetime:
    """SQLite hands timestamps back without a zone; they were stored as UTC."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _secret() -> str:
    if not settings.auth_secret:
        raise RuntimeError(
            "AUTH_SECRET is not set. Add it to backend/.env.local, e.g. "
            'python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return settings.auth_secret


def create_access_token(user_id: uuid.UUID) -> str:
    now = utcnow()
    claims = {
        "sub": str(user_id),
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_minutes),
    }
    return jwt.encode(claims, _secret(), algorithm=ALGORITHM)


def user_id_from_access_token(token: str) -> uuid.UUID | None:
    """The user id inside a valid, unexpired access token, else None."""
    try:
        claims = jwt.decode(
            token, _secret(), algorithms=[ALGORITHM], options={"require": ["exp", "sub"]}
        )
    except jwt.PyJWTError:
        return None
    if claims.get("type") != "access":
        return None
    try:
        return uuid.UUID(claims["sub"])
    except (TypeError, ValueError, AttributeError):
        # Includes tokens from before user ids were UUIDs ("sub": "42"): the app gets a 401
        # and swaps its refresh token for a new access token, so nobody is signed out.
        return None


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def issue_refresh_token(session: Session, user: User, device_label: str | None = None) -> str:
    """Create a refresh token for the user and return the raw value (shown once)."""
    raw = secrets.token_urlsafe(32)
    session.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_token(raw),
            expires_at=utcnow() + timedelta(days=settings.refresh_token_days),
            device_label=device_label,
        )
    )
    session.commit()
    return raw


def rotate_refresh_token(session: Session, raw: str) -> tuple[User, str]:
    """Swap a refresh token for a new one. A token that was already rotated is being
    replayed, so every session of that user is ended."""
    row = session.exec(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw))).first()
    if row is None:
        raise AuthError(401, "Session expired, please sign in again")
    if row.revoked_at is not None:
        revoke_all_for_user(session, row.user_id)
        raise AuthError(401, "Session expired, please sign in again")
    if as_utc(row.expires_at) <= utcnow():
        row.revoked_at = utcnow()
        session.commit()
        raise AuthError(401, "Session expired, please sign in again")

    user = session.get(User, row.user_id)
    if user is None:
        raise AuthError(401, "Session expired, please sign in again")
    row.revoked_at = utcnow()
    session.commit()
    return user, issue_refresh_token(session, user, row.device_label)


def revoke_refresh_token(session: Session, raw: str) -> None:
    row = session.exec(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw))).first()
    if row is not None and row.revoked_at is None:
        row.revoked_at = utcnow()
        session.commit()


def revoke_all_for_user(session: Session, user_id: uuid.UUID) -> None:
    rows = session.exec(
        select(RefreshToken).where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))  # type: ignore[union-attr]
    ).all()
    for row in rows:
        row.revoked_at = utcnow()
    session.commit()
