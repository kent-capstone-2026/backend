"""Email + password sign-in with an emailed one-time code as the second factor, and
password reset with the same kind of code.

    register / authenticate  →  start_challenge (code emailed)  →  verify_code (tokens issued)
    forgot_password          →  (code emailed)                  →  reset_password

Codes are six digits, stored hashed, expire after EMAIL_CODE_MINUTES, work once, and allow a
handful of wrong guesses before the challenge is dead. Each code is tied to a purpose, so a
sign-in code can't reset a password and a reset code can't sign anyone in.
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from sqlmodel import Session, select

import mail
from auth.errors import AuthError
from auth.password import hash_password, needs_rehash, verify_password
from auth.tokens import as_utc, revoke_all_for_user
from models import EmailCode, User, UserCredential, utcnow
from settings import settings

CODE_DIGITS = 6
SIGN_IN = "sign_in"
PASSWORD_RESET = "password_reset"

LOGIN_FAILED = "Email or password is incorrect"
NOT_QUITE = "Not quite. Check the code and try again."
START_AGAIN = "That code is no longer valid. Ask for a new one."
WAIT = "Please wait a moment before asking for another code"


def check_password_rules(email: str, password: str) -> None:
    if password.strip().lower() == email.strip().lower():
        raise AuthError(400, "Choose a password that isn't your email address")


def register(session: Session, email: str, password: str, first_name: str | None = None, last_name: str | None = None) -> User:
    email = email.strip().lower()
    check_password_rules(email, password)
    if session.exec(select(User).where(User.email == email)).first() is not None:
        raise AuthError(409, "An account with this email already exists. Sign in instead.")
    user = User(email=email, email_verified=False, first_name=first_name or None, last_name=last_name or None)
    session.add(user)
    session.flush()
    session.add(UserCredential(user_id=user.id, password_hash=hash_password(password)))
    session.commit()
    session.refresh(user)
    return user


def authenticate(session: Session, email: str, password: str) -> User:
    """The first factor. One generic error for unknown email, no password, or wrong password."""
    user = session.exec(select(User).where(User.email == email.strip().lower())).first()
    credential = session.get(UserCredential, user.id) if user is not None else None
    ok = verify_password(credential.password_hash if credential else None, password)
    if user is None or credential is None or not ok:
        raise AuthError(401, LOGIN_FAILED)
    if needs_rehash(credential.password_hash):
        credential.password_hash = hash_password(password)
        credential.updated_at = utcnow()
        session.commit()
    return user


def _new_code() -> str:
    return f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"


def _hash(challenge_id: str, code: str) -> str:
    return hashlib.sha256(f"{challenge_id}:{code}".encode()).hexdigest()


def _expiry() -> datetime:
    return utcnow() + timedelta(minutes=settings.email_code_minutes)


def start_challenge(session: Session, user: User, purpose: str = SIGN_IN) -> EmailCode:
    """Create a code for the user and email it. Returns the challenge row (never the code)."""
    challenge_id = secrets.token_urlsafe(32)
    code = _new_code()
    row = EmailCode(id=challenge_id, user_id=user.id, purpose=purpose, code_hash=_hash(challenge_id, code), expires_at=_expiry())
    session.add(row)
    session.commit()
    _deliver(user, code, purpose)
    return row


def forgot_password(session: Session, email: str) -> tuple[EmailCode, User] | None:
    """Email a reset code when the address belongs to an account with a password.
    Returns None otherwise; the caller answers the same way either way."""
    user = session.exec(select(User).where(User.email == email.strip().lower())).first()
    if user is None or session.get(UserCredential, user.id) is None:
        return None
    return start_challenge(session, user, PASSWORD_RESET), user


def resend_code(session: Session, challenge_id: str) -> tuple[EmailCode, User]:
    """Replace the code on a live challenge with a fresh one and email it again."""
    row = session.get(EmailCode, challenge_id)
    if row is None:
        # Same answer as "too soon", so a guessed or placeholder id reveals nothing.
        raise AuthError(429, WAIT)
    if row.consumed_at is not None:
        raise AuthError(401, START_AGAIN)
    waited = (utcnow() - as_utc(row.last_sent_at)).total_seconds()
    if waited < settings.email_code_resend_seconds:
        raise AuthError(429, WAIT)
    if row.resends >= settings.email_code_max_resends:
        raise AuthError(429, "Too many codes requested. Start over to get a new one.")
    user = session.get(User, row.user_id)
    if user is None:
        raise AuthError(401, START_AGAIN)
    code = _new_code()
    row.code_hash = _hash(row.id, code)
    row.expires_at = _expiry()
    row.last_sent_at = utcnow()
    row.resends += 1
    row.attempts = 0
    session.commit()
    _deliver(user, code, row.purpose)
    return row, user


def _live_challenge(session: Session, challenge_id: str, purpose: str) -> tuple[EmailCode, User]:
    """The challenge if it can still be answered. An unknown id or one made for another
    purpose gets the same answer as a wrong code."""
    row = session.get(EmailCode, challenge_id)
    if row is None or row.purpose != purpose:
        raise AuthError(401, NOT_QUITE)
    if row.consumed_at is not None:
        raise AuthError(401, START_AGAIN)
    if as_utc(row.expires_at) <= utcnow():
        raise AuthError(401, "That code has expired. Ask for a new one.")
    user = session.get(User, row.user_id)
    if user is None:
        raise AuthError(401, START_AGAIN)
    return row, user


def _match(session: Session, row: EmailCode, code: str) -> None:
    """Compare the code; a wrong one counts as an attempt and may end the challenge."""
    if hmac.compare_digest(row.code_hash, _hash(row.id, code.strip())):
        return
    row.attempts += 1
    if row.attempts >= settings.email_code_max_attempts:
        row.consumed_at = utcnow()
        session.commit()
        raise AuthError(401, "Too many wrong codes. Start over to get a new one.")
    session.commit()
    raise AuthError(401, NOT_QUITE)


def verify_code(session: Session, challenge_id: str, code: str) -> User:
    """The second factor of sign-in. On success the code is consumed and the email counts as verified."""
    row, user = _live_challenge(session, challenge_id, SIGN_IN)
    _match(session, row, code)
    row.consumed_at = utcnow()
    user.email_verified = True
    session.commit()
    session.refresh(user)
    return user


def reset_password(session: Session, challenge_id: str, code: str, new_password: str) -> User:
    """Set a new password with a reset code. Every existing session of the user is ended,
    so whoever had the old password is signed out everywhere."""
    row, user = _live_challenge(session, challenge_id, PASSWORD_RESET)
    # Checked before the code is spent, so a rejected password doesn't cost the user a new email.
    check_password_rules(user.email, new_password)
    _match(session, row, code)
    credential = session.get(UserCredential, user.id)
    if credential is None:
        raise AuthError(401, START_AGAIN)
    row.consumed_at = utcnow()
    credential.password_hash = hash_password(new_password)
    credential.updated_at = utcnow()
    user.email_verified = True
    session.commit()
    revoke_all_for_user(session, user.id)
    session.refresh(user)
    return user


def _deliver(user: User, code: str, purpose: str) -> None:
    minutes = settings.email_code_minutes
    greeting = f"Hi {user.first_name}," if user.first_name else "Hi,"
    if purpose == PASSWORD_RESET:
        subject = "Reset your Bookbinding password"
        text = (
            f"{greeting}\n\n"
            f"Your password reset code is {code}. It expires in {minutes} minutes and works once.\n\n"
            "If you didn't ask to reset your password, you can ignore this email; your password "
            "stays as it is.\n\n"
            "— Bookbinding"
        )
    else:
        subject = "Your Bookbinding sign-in code"
        text = (
            f"{greeting}\n\n"
            f"Your Bookbinding sign-in code is {code}. It expires in {minutes} minutes and works once.\n\n"
            "If you didn't try to sign in, you can ignore this email. Someone may have typed your "
            "address by mistake; without this code they can't get in.\n\n"
            "— Bookbinding"
        )
    try:
        mail.mailer.send(to=user.email, subject=subject, text=text)
    except mail.MailError as e:
        raise AuthError(502, "We couldn't send the email right now. Please try again in a moment.") from e
