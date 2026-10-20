"""Turning a verified provider identity into a user row (and linking identities)."""

from sqlmodel import Session, select

from auth.errors import AuthError
from auth.providers import Identity
from models import User, UserIdentity


def sign_in(session: Session, identity: Identity) -> User:
    """Find or create the user behind a verified identity.

    1. Same provider + subject seen before: that's the user.
    2. Otherwise, a verified email that matches an existing account links this
       identity to it. An unverified email never auto-links (account takeover).
    3. Otherwise, create the account.
    """
    existing = session.exec(
        select(UserIdentity).where(
            UserIdentity.provider == identity.provider,
            UserIdentity.provider_user_id == identity.subject,
        )
    ).first()
    if existing is not None:
        user = session.get(User, existing.user_id)
        if user is None:  # orphaned identity; should not happen with foreign keys on
            raise AuthError(401, "That account no longer exists")
        _fill_missing_profile(user, identity)
        session.commit()
        return user

    if not identity.email:
        raise AuthError(400, "We need an email address to create your account")
    email = identity.email.strip().lower()

    user = session.exec(select(User).where(User.email == email)).first()
    if user is not None and not identity.email_verified:
        raise AuthError(
            409,
            "An account with this email already exists. Sign in the way you did before.",
        )
    if user is None:
        user = User(
            email=email,
            email_verified=identity.email_verified,
            first_name=identity.first_name,
            last_name=identity.last_name,
            avatar_url=identity.avatar_url,
        )
        session.add(user)
        session.flush()
    else:
        user.email_verified = True
        _fill_missing_profile(user, identity)

    session.add(
        UserIdentity(
            user_id=user.id,
            provider=identity.provider,
            provider_user_id=identity.subject,
            provider_email=identity.email,
        )
    )
    session.commit()
    session.refresh(user)
    return user


def _fill_missing_profile(user: User, identity: Identity) -> None:
    """Providers are the only source of names and photos for now, so fill blanks
    but never overwrite what the user already has."""
    if not user.first_name and identity.first_name:
        user.first_name = identity.first_name
    if not user.last_name and identity.last_name:
        user.last_name = identity.last_name
    if not user.avatar_url and identity.avatar_url:
        user.avatar_url = identity.avatar_url
