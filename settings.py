"""Runtime configuration, read once from the environment.

Secrets pulled from Vercel live in `.env.local` (never committed); `.env` holds local
overrides. Real environment variables always win over both files.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent


def _load_env_files() -> None:
    """Fill in variables the environment doesn't already have: from .env (your local
    overrides) first, then .env.local (pulled from Vercel). An empty value in .env, like
    `AUTH_SECRET=` copied from .env.example, counts as unset rather than hiding the
    pulled one."""
    pulled = dotenv_values(ROOT / ".env.local")
    overrides = {key: value for key, value in dotenv_values(ROOT / ".env").items() if value}
    for key, value in {**pulled, **overrides}.items():
        if value is not None:
            os.environ.setdefault(key, value)


_load_env_files()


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
    # The local Postgres from compose.yaml unless told otherwise (see the README).
    database_url: str = os.environ.get("DATABASE_URL", "postgresql://bettereads:bettereads@localhost:5433/bettereads")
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
    mail_from: str = os.environ.get("MAIL_FROM", "Bookbinding <no-reply@bettereads.app>")
    # Enables POST /auth/dev, a password-less sign-in for local development only.
    dev_login: bool = field(default_factory=lambda: _flag("AUTH_DEV_LOGIN"))
    # Amazon Associates tracking id (e.g. "bookbinding-20"), added to Amazon and Kindle buy links on
    # book pages. Empty sends plain links.
    amazon_associate_tag: str = os.environ.get("AMAZON_ASSOCIATE_TAG", "")
    # New York Times Books API key (developer.nytimes.com) for the best seller lists on the home
    # page. Server side only: never put it in the app's EXPO_PUBLIC_ settings. Empty hides them.
    nyt_api_key: str = os.environ.get("NYT_API_KEY", "")
    # --- Shelf scanning -----------------------------------------------------------
    # The vision model is reached through OpenRouter (any OpenAI-compatible endpoint works:
    # change SCAN_API_BASE_URL). SCAN_MODEL is an OpenRouter model id, swappable at any time.
    openrouter_api_key: str = os.environ.get("OPENROUTER_API_KEY", "")
    scan_api_base_url: str = os.environ.get("SCAN_API_BASE_URL", "https://openrouter.ai/api/v1")
    scan_model: str = os.environ.get("SCAN_MODEL", "anthropic/claude-opus-5.5")
    # Reasoning effort passed to the model (low/medium/high/...); empty leaves the model's default.
    scan_reasoning_effort: str = os.environ.get("SCAN_REASONING_EFFORT", "medium")
    # Prompt caching: OpenRouter's top-level cache_control type ("ephemeral"), which puts a
    # cache breakpoint at the end of the conversation on every round so earlier rounds are
    # re-read at the provider's cached rate instead of re-paid in full. Empty disables it.
    scan_cache_control: str = os.environ.get("SCAN_CACHE_CONTROL", "ephemeral")
    # Optional OpenRouter provider preference, e.g. "anthropic" or "google-vertex,anthropic".
    scan_provider_order: list[str] = field(default_factory=lambda: _csv("SCAN_PROVIDER_ORDER"))
    # How many scans one worker process runs at the same time.
    scan_workers: int = int(os.environ.get("SCAN_WORKERS", "3"))
    # A scan whose job crashes is retried this many times, then marked failed.
    scan_max_attempts: int = int(os.environ.get("SCAN_MAX_ATTEMPTS", "3"))
    # A processing scan with no heartbeat for this long is assumed orphaned and requeued.
    scan_stale_seconds: int = int(os.environ.get("SCAN_STALE_SECONDS", "900"))
    # A scan nobody confirms is expired after this long (photos and books deleted), and
    # finished rows (failed, cancelled, expired) are removed after SCAN_HISTORY_TTL_DAYS.
    scan_review_ttl_days: int = int(os.environ.get("SCAN_REVIEW_TTL_DAYS", "7"))
    scan_history_ttl_days: int = int(os.environ.get("SCAN_HISTORY_TTL_DAYS", "30"))
    scan_max_upload_mb: int = int(os.environ.get("SCAN_MAX_UPLOAD_MB", "15"))
    scan_max_photos: int = int(os.environ.get("SCAN_MAX_PHOTOS", "6"))
    # Recommendations (recommender/). How far ranking leans toward "would pick it up" over
    # "would enjoy it" (scoring.blend), how many books the model must know on a shelf before
    # picks are personal, and how a reader's vector is fitted (scoring.fit_reader). Passes and rate were
    # chosen on held-out readers; see recommender/training/README.md before changing them.
    recommender_lean: float = float(os.environ.get("RECOMMENDER_LEAN", "0.5"))
    recommender_min_books: int = int(os.environ.get("RECOMMENDER_MIN_BOOKS", "5"))
    recommender_passes: int = int(os.environ.get("RECOMMENDER_PASSES", "5"))
    recommender_rate: float = float(os.environ.get("RECOMMENDER_RATE", "0.03"))
    # How many fits are averaged into a reader's vector. One fit alone depends on its random
    # guesses enough to reshuffle the picks; each extra fit costs a few milliseconds.
    recommender_fits: int = int(os.environ.get("RECOMMENDER_FITS", "8"))
    # How much of the typical reader's taste is taken out of a reader's vector before ranking
    # (scoring.own_taste): 0 ranks on the whole vector and gives everyone the same bestsellers,
    # 1 ranks only on how the reader differs. Chosen on held-out readers (training/README.md).
    recommender_own_taste: float = float(os.environ.get("RECOMMENDER_OWN_TASTE", "0.5"))
    # Stage one of a pick (scoring.candidates): how many nearest neighbours of each of the
    # reader's books become candidates, and how many of their books are used at most (a
    # shelf of thousands would otherwise make tens of thousands of candidates). Fewer
    # neighbours keep the picks closer to the shelf; chosen on held-out readers.
    recommender_neighbours: int = int(os.environ.get("RECOMMENDER_NEIGHBOURS", "30"))
    recommender_seeds: int = int(os.environ.get("RECOMMENDER_SEEDS", "150"))
    # How many random books are fetched per request to serve as the fit's guessed "no"s.
    recommender_guesses: int = int(os.environ.get("RECOMMENDER_GUESSES", "256"))
    # Vercel Blob holds the photos while a scan is reviewed. The SDK reads BLOB_READ_WRITE_TOKEN
    # itself; BLOB_ACCESS must match the store ("private" or "public").
    blob_token: str = os.environ.get("BLOB_READ_WRITE_TOKEN", "")
    blob_access: str = os.environ.get("BLOB_ACCESS", "private")
    # Open Library allows more requests per second when the User-Agent names a contact.
    open_library_contact: str = os.environ.get("OPEN_LIBRARY_CONTACT", "")
    # Exact origins allowed to call the API from a browser (deployed frontends).
    cors_origins: list[str] = field(default_factory=lambda: _csv("CORS_ORIGINS"))
    # Pattern for allowed origins; by default any local dev server on a port in the 8000s.
    cors_origin_regex: str = os.environ.get(
        "CORS_ORIGIN_REGEX", r"^https?://(localhost|127\.0\.0\.1):8\d{3}$"
    )


settings = Settings()
