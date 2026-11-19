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

## Community

Community endpoints require authentication. `GET /community/posts` returns the latest
100 public posts; `POST /community/posts` creates a text or passage post (up to 500
characters). Use `PUT` or `DELETE` on `/community/posts/{id}/like` and `GET` or `POST`
on `/community/posts/{id}/comments` for reactions and comments. The comments endpoint
returns up to 200 comments.

`GET /community/readers` returns up to 200 other readers, with the caller's follow and
friendship status. `PUT`/`DELETE /community/following/{user_id}` follows or unfollows.
`POST /community/friends/{user_id}` sends a request, `PUT` accepts an incoming request,
and `DELETE` cancels, declines, or removes the relationship. Friendship requires the
recipient's acceptance. Community profiles and posts are visible to signed-in users.

`GET /community/groups` lists up to 200 public groups; `POST /community/groups` creates
one and joins its creator. `PUT`/`DELETE /community/groups/{id}/membership` joins or
leaves. Group matching, private groups, reading progress, photo posts and polls are not
implemented.

Profile settings are available with `GET` and `PUT` on `/profile`; `PUT` and `DELETE`
on `/profile/photo` manage the profile photo. Photo URLs are public, immutable image
URLs so community avatars can be displayed without sending authentication headers.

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
| `POST /auth/email/signup` | `{ email, password, first_name?, last_name? }` | creates the account, emails a code; returns a challenge |
| `POST /auth/email/login` | `{ email, password }` | checks the password, emails a code; returns a challenge |
| `POST /auth/email/verify` | `{ challenge_id, code }` | checks the code; access + refresh token, user |
| `POST /auth/email/resend` | `{ challenge_id }` | emails a fresh code for the same challenge |
| `POST /auth/email/forgot` | `{ email }` | always 202; emails a reset code when the address has a password |
| `POST /auth/email/reset` | `{ challenge_id, code, new_password }` | sets the password, signs the user out everywhere; 204 |

Every other route requires `Authorization: Bearer <access token>` (see `auth/middleware.py`;
new endpoints are protected automatically). Access tokens last 15 minutes; refresh tokens
30 days, rotate on every use, and a replayed one ends all of that user's sessions.

Tables: `user` (the person), `useridentity` (one row per provider login, keyed on the
provider's subject id), `refreshtoken` (hashed, with `revoked_at`). A verified email from
a second provider links to the existing account; an unverified one is refused (409).

**Email + password** is the route for people who don't want Google or Apple. Passwords are
stored as Argon2id hashes in `usercredential` (never in clear). Every email sign-in or sign-up is
two-factor: after the password, a six-digit code is emailed (`emailcode`, stored hashed) that
expires after `EMAIL_CODE_MINUTES` (5), works once, allows 5 wrong guesses and 3 resends at least
30 seconds apart. Verifying the first code also marks the email as verified. Wrong password and
unknown email return the same 401 so accounts can't be enumerated.

Password reset uses the same codes with a separate purpose: `/auth/email/forgot` always answers 202
(a placeholder challenge for unknown addresses, so nothing leaks) and emails a reset code only when the
address has a password; `/auth/email/reset` checks the code, stores the new Argon2id hash and revokes
every refresh token of that user. A sign-in code can't reset a password and a reset code can't sign in.

Email goes out over SMTP (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `MAIL_FROM`);
any provider with an SMTP endpoint works. With `SMTP_HOST` unset, the message is printed to the
server log instead, which is how to get the code while developing. The API prints `Mail: …` at startup
and reports `"mail": "email"` or `"log"` on `/health`; challenge responses carry `delivery`, and the
app shows a hint when codes are only logged. **Settings are read once at startup: restart the API
after changing `.env.local`.**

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

## Shelf scans

A user photographs a bookshelf; the app uploads the photos (`POST /scans`), a vision model
reads the spines, every book is looked up on Open Library, and the user reviews the list
before it goes on their shelf. The API only queues scans. A separate worker runs them:

```
python worker.py
```

The scans table is the queue (oldest `queued` row first, `select … for update skip locked`,
so several workers can share it). `SCAN_WORKERS` scans run at once per worker process. A
worker that stops or dies puts its in-flight scans back in the queue on the next start and
they begin again from the photos; a user's cancel is noticed after the model round in
flight. The model conversation has no cap on rounds or close-up crops; what each scan
cost (rounds, crops, tokens, dollars, seconds) is stored on the scan row as `stats`.

The model is reached through OpenRouter (`OPENROUTER_API_KEY`, `SCAN_MODEL`), so providers
can be swapped by changing one variable. Photos sit in a Vercel Blob store
(`BLOB_READ_WRITE_TOKEN`) until the scan is confirmed or cancelled, then they are deleted.

The worker also does the housekeeping, once at startup and then hourly: scans nobody
confirms within `SCAN_REVIEW_TTL_DAYS` (7) are expired (photos and extracted books deleted,
the row kept as `expired`), finished rows older than `SCAN_HISTORY_TTL_DAYS` (30) are
removed, and the Open Library search cache is trimmed. `DELETE /scans/{id}` throws a scan
away on demand.

To try a model on a photo without the app or the database:

```
python -m scans.cli photo.jpg
```

## Audible import

A user can connect their Audible account and import the audiobooks they own onto their shelf
(`audible_link.py`, `audible_routes.py`). Audible has no developer program, so this uses the
API Audible's own apps use, through the `audible` package (AGPL-3.0):

1. `POST /audible/link/start` builds Amazon's OAuth 2.0 sign-in URL (authorization code with
   PKCE, scope `device_auth_access`) for a fresh device serial and keeps the verifier under a
   one-time `state` (`audiblelink`, valid 30 minutes).
2. The app shows that page; the user signs in on Amazon's own site. Amazon redirects to its own
   `/ap/maplanding?openid.oa2.authorization_code=…`. The native app intercepts that address in a
   WebView; on web the user pastes it.
3. `POST /audible/link/complete` exchanges the code: Amazon registers "Audible for iPhone" on the
   account (it appears in the user's Amazon device list) and returns access/refresh tokens and
   device keys, stored encrypted with a key derived from `AUTH_SECRET` (`audibleaccount`).
4. `POST /audible/import` queues a scan with `source = "audible"` and no photos. The worker
   fetches `GET /1.0/library` with the stored tokens instead of running the vision model, builds
   the same `Extraction` a shelf scan produces, and the matching, review and confirm steps are
   unchanged. Podcasts, periodicals and the parts of multi-part books are skipped.
5. `DELETE /audible/account` deregisters the device at Amazon (best effort) and deletes the row.

Bookbinder never sees the Amazon password and holds no client registration of its own: it acts
as an Audible device on the user's account, which Amazon tolerates but does not document. Tests
fake the three network calls (`register_device`, `deregister_device`, `fetch_items`).
