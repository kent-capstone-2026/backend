# Backend

FastAPI backend. Locally it can run on a SQLite file; the shared database is a Neon Postgres
(managed through Vercel). Needs Python 3.10 or newer.

## Setup

From this folder, on Windows (PowerShell or cmd):

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
copy .env.example .env
```

On Linux or macOS:

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
```

Settings come from the environment, `.env.local` (secrets pulled from Vercel, never
committed) and `.env` (local overrides), in that order of precedence. See `.env.example`
for every variable. At minimum set `AUTH_SECRET`; without `DATABASE_URL` a local
`database.db` SQLite file is used.

## Run

```
python -m fastapi dev main.py
```

The API is at http://127.0.0.1:8000 and its docs are at http://127.0.0.1:8000/docs.
Pass `--port 5000` (or whatever the app's `EXPO_PUBLIC_API_URL` says) if 8000 is taken.

## Database and migrations

Postgres is managed with Alembic; tables are never created implicitly there.

```
alembic upgrade head                       # apply migrations to DATABASE_URL
alembic revision --autogenerate -m "..."   # after changing models.py; review the file it writes
```

With SQLite (no `DATABASE_URL`) tables are created on startup and there are no migrations,
so delete `database.db` when the models change.

## Auth

Sign-in is "Sign in with Google" and "Sign in with Apple". The app gets an ID token from the
provider, posts it to this API, and the API answers with its own tokens:

| Endpoint | Body | Result |
|---|---|---|
| `POST /auth/google` | `{ id_token }` | access + refresh token, user |
| `POST /auth/apple` | `{ identity_token, first_name?, last_name? }` | same |
| `POST /auth/refresh` | `{ refresh_token }` | new pair (the old refresh token is dead) |
| `POST /auth/logout` | `{ refresh_token }` | 204 |
| `GET /auth/me` | bearer access token | the signed-in user |
| `POST /auth/dev` | `{ email }` | development only, see below |

Every other route requires `Authorization: Bearer <access token>` (see `auth/middleware.py`;
new endpoints are protected automatically). Access tokens last 15 minutes; refresh tokens
30 days, rotate on every use, and a replayed one ends all of that user's sessions.

Tables: `user` (the person), `useridentity` (one row per provider login, keyed on the
provider's subject id), `refreshtoken` (hashed, with `revoked_at`). A verified email from
a second provider links to the existing account; an unverified one is refused (409).

Provider setup:
- **Google**: create OAuth client IDs (web, iOS, Android) in Google Cloud Console and list
  them in `GOOGLE_CLIENT_IDS`. The app uses the same IDs.
- **Apple**: `APPLE_CLIENT_IDS` is the iOS bundle identifier (`com.bettereads.app` in
  `frontend/app.json`), plus a Services ID if Apple sign-in on web is added later.

`AUTH_DEV_LOGIN=true` enables `POST /auth/dev`, which signs in any email with no proof so
the app can be worked on before the providers are configured. Never set it in production.

## Test

```
pytest
```

Tests use their own temporary SQLite database and never call Open Library, Google or Apple.
