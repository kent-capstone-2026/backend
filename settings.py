"""Runtime configuration, read once from the environment.

Secrets pulled from Vercel live in `.env.local` (never committed); `.env` holds local
overrides. Real environment variables always win over both files.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env.local")
load_dotenv(ROOT / ".env")


def _csv(name: str) -> list[str]:
    return [item.strip() for item in os.environ.get(name, "").split(",") if item.strip()]


def _google_client_ids() -> list[str]:
    """GOOGLE_CLIENT_IDS (comma separated), or else the app's own EXPO_PUBLIC_GOOGLE_*_CLIENT_ID
    variables, so one env file copied from the frontend works for the API too."""
    explicit = _csv("GOOGLE_CLIENT_IDS")
    if explicit:
        return explicit
    names = ("EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID", "EXPO_PUBLIC_GOOGLE_IOS_CLIENT_ID", "EXPO_PUBLIC_GOOGLE_ANDROID_CLIENT_ID")
    return [v.strip() for v in (os.environ.get(n, "") for n in names) if v.strip()]


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    database_url: str = os.environ.get("DATABASE_URL", "sqlite:///database.db")
    # Signs our own access tokens. Generate with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    auth_secret: str = os.environ.get("AUTH_SECRET", "")
    access_token_minutes: int = int(os.environ.get("ACCESS_TOKEN_MINUTES", "15"))
    refresh_token_days: int = int(os.environ.get("REFRESH_TOKEN_DAYS", "30"))
    # OAuth client IDs that may appear as the audience of a Google ID token (web, iOS, Android).
    google_client_ids: list[str] = field(default_factory=_google_client_ids)
    # The iOS bundle identifier (and web services ID, if used) that Apple puts in the audience.
    apple_client_ids: list[str] = field(default_factory=lambda: _csv("APPLE_CLIENT_IDS"))
    # Email sign-in: lifetime and limits of the one-time code (the second factor).
    email_code_minutes: int = int(os.environ.get("EMAIL_CODE_MINUTES", "5"))
    email_code_max_attempts: int = int(os.environ.get("EMAIL_CODE_MAX_ATTEMPTS", "5"))
    email_code_max_resends: int = int(os.environ.get("EMAIL_CODE_MAX_RESENDS", "3"))
    email_code_resend_seconds: int = int(os.environ.get("EMAIL_CODE_RESEND_SECONDS", "30"))
    # Outgoing mail over SMTP. With no SMTP_HOST, codes are printed to the server log instead.
    smtp_host: str = os.environ.get("SMTP_HOST", "")
    smtp_port: int = int(os.environ.get("SMTP_PORT", "587"))
    smtp_username: str = os.environ.get("SMTP_USERNAME", "")
    smtp_password: str = os.environ.get("SMTP_PASSWORD", "")
    smtp_starttls: bool = field(default_factory=lambda: os.environ.get("SMTP_STARTTLS", "true").strip().lower() not in {"0", "false", "no", "off"})
    mail_from: str = os.environ.get("MAIL_FROM", "Bettereads <no-reply@bettereads.app>")
    # Enables POST /auth/dev, a password-less sign-in for local development only.
    dev_login: bool = field(default_factory=lambda: _flag("AUTH_DEV_LOGIN"))
    # Exact origins allowed to call the API from a browser (deployed frontends).
    cors_origins: list[str] = field(default_factory=lambda: _csv("CORS_ORIGINS"))
    # Pattern for allowed origins; by default any local dev server on a port in the 8000s.
    cors_origin_regex: str = os.environ.get(
        "CORS_ORIGIN_REGEX", r"^https?://(localhost|127\.0\.0\.1):8\d{3}$"
    )


settings = Settings()
