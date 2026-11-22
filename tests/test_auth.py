import uuid
from datetime import timedelta

import jwt
import pytest
from sqlmodel import select

import settings as settings_module
from auth import providers, tokens
from auth.providers import Identity
from models import RefreshToken, User, UserIdentity, utcnow

GOOGLE_ADA = Identity(
    provider="google", subject="g-123", email="ada@example.com", email_verified=True,
    first_name="Ada", last_name="Lovelace", avatar_url="https://img.example/ada.png",
)
APPLE_ADA = Identity(provider="apple", subject="a-999", email="ada@example.com", email_verified=True)


@pytest.fixture
def google(monkeypatch):
    """Replace the real Google verification with a canned identity."""
    def use(identity):
        monkeypatch.setattr(providers, "google_identity", lambda token: identity)
    use(GOOGLE_ADA)
    return use


@pytest.fixture
def apple(monkeypatch):
    def use(identity):
        monkeypatch.setattr(providers, "apple_identity", lambda token, first_name=None, last_name=None: identity)
    use(APPLE_ADA)
    return use


def sign_in_google(client):
    return client.post("/auth/google", json={"id_token": "fake", "device_label": "test"})


# --- the wall -------------------------------------------------------------------

def test_every_api_route_needs_a_token(anon_client):
    assert anon_client.get("/books/search", params={"title": "dune"}).status_code == 401
    assert anon_client.post("/books", json={"query": "x", "open_library_key": "y"}).status_code == 401
    assert anon_client.get("/auth/me").status_code == 401


def test_public_routes_need_no_token(anon_client):
    assert anon_client.get("/").status_code == 200
    assert anon_client.get("/health").status_code == 200
    assert anon_client.get("/openapi.json").status_code == 200


def test_a_bad_or_expired_token_is_rejected(anon_client, user, monkeypatch):
    anon_client.headers["Authorization"] = "Bearer not-a-token"
    assert anon_client.get("/auth/me").status_code == 401

    monkeypatch.setattr(settings_module.settings, "access_token_minutes", -1)
    anon_client.headers["Authorization"] = f"Bearer {tokens.create_access_token(user.id)}"
    assert anon_client.get("/auth/me").status_code == 401


def test_a_signed_in_user_can_reach_the_api_and_themselves(client, user):
    assert client.get("/books/search", params={"title": "dune"}).status_code == 200
    me = client.get("/auth/me").json()
    assert me["email"] == "reader@example.com"
    assert me["first_name"] == "Ada"


# User ids can't be guessed or counted: Postgres makes them UUIDv7 (uuidv7()).
def test_user_ids_are_uuidv7(client, user):
    me = client.get("/auth/me").json()
    assert uuid.UUID(me["id"]) == user.id
    assert user.id.version == 7


# Access tokens issued before user ids were UUIDs say "sub": "42". They are refused like
# any other bad token, so the app falls back to its refresh token, which still works.
def test_an_access_token_with_an_integer_user_id_is_refused(anon_client, google):
    first = sign_in_google(anon_client).json()
    now = utcnow()
    old = jwt.encode(
        {"sub": "1", "type": "access", "iat": now, "exp": now + timedelta(minutes=5)},
        settings_module.settings.auth_secret,
        algorithm=tokens.ALGORITHM,
    )
    anon_client.headers["Authorization"] = f"Bearer {old}"
    assert anon_client.get("/auth/me").status_code == 401

    refreshed = anon_client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]}).json()
    anon_client.headers["Authorization"] = f"Bearer {refreshed['access_token']}"
    assert anon_client.get("/auth/me").status_code == 200


# --- signing in -----------------------------------------------------------------

def test_first_google_sign_in_creates_the_user(anon_client, session, google):
    response = sign_in_google(anon_client)

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["user"]["email"] == "ada@example.com"
    assert body["user"]["avatar_url"] == GOOGLE_ADA.avatar_url
    assert session.exec(select(User)).one().email_verified is True
    identity = session.exec(select(UserIdentity)).one()
    assert (identity.provider, identity.provider_user_id) == ("google", "g-123")

    # The access token works straight away.
    anon_client.headers["Authorization"] = f"Bearer {body['access_token']}"
    assert anon_client.get("/auth/me").json()["id"] == body["user"]["id"]


def test_signing_in_again_finds_the_same_user(anon_client, session, google):
    first = sign_in_google(anon_client).json()["user"]["id"]
    second = sign_in_google(anon_client).json()["user"]["id"]

    assert first == second
    assert len(session.exec(select(User)).all()) == 1


def test_a_verified_email_links_a_second_provider_to_the_same_account(anon_client, session, google, apple):
    google_user = sign_in_google(anon_client).json()["user"]["id"]
    apple_user = anon_client.post("/auth/apple", json={"identity_token": "fake"}).json()["user"]["id"]

    assert google_user == apple_user
    providers_used = {row.provider for row in session.exec(select(UserIdentity)).all()}
    assert providers_used == {"google", "apple"}


def test_an_unverified_email_never_links_to_an_existing_account(anon_client, google, apple):
    sign_in_google(anon_client)
    apple(Identity(provider="apple", subject="a-1", email="ada@example.com", email_verified=False))

    response = anon_client.post("/auth/apple", json={"identity_token": "fake"})

    assert response.status_code == 409


def test_apple_name_is_kept_from_the_first_sign_in(anon_client, session, apple, monkeypatch):
    captured = {}

    def fake_apple(token, first_name=None, last_name=None):
        captured.update(first_name=first_name, last_name=last_name)
        return Identity(provider="apple", subject="a-2", email="n@example.com", email_verified=True,
                        first_name=first_name, last_name=last_name)

    monkeypatch.setattr(providers, "apple_identity", fake_apple)
    anon_client.post("/auth/apple", json={"identity_token": "fake", "first_name": "Nora", "last_name": "Ellery"})

    assert captured == {"first_name": "Nora", "last_name": "Ellery"}
    assert session.exec(select(User)).one().first_name == "Nora"


def test_provider_sign_in_fails_cleanly_when_not_configured(anon_client, monkeypatch):
    # With no client IDs configured, verification must refuse rather than guess an audience.
    monkeypatch.setattr(settings_module.settings, "google_client_ids", [])
    response = sign_in_google(anon_client)

    assert response.status_code == 503


def test_dev_sign_in_is_off_unless_enabled(anon_client, monkeypatch):
    assert anon_client.post("/auth/dev", json={"email": "dev@example.com"}).status_code == 404

    monkeypatch.setattr(settings_module.settings, "dev_login", True)
    response = anon_client.post("/auth/dev", json={"email": "dev@example.com", "first_name": "Dev"})

    assert response.status_code == 200
    assert response.json()["user"]["email"] == "dev@example.com"


# --- sessions -------------------------------------------------------------------

def test_refresh_rotates_the_token(anon_client, google):
    first = sign_in_google(anon_client).json()

    refreshed = anon_client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})

    assert refreshed.status_code == 200
    assert refreshed.json()["refresh_token"] != first["refresh_token"]
    anon_client.headers["Authorization"] = f"Bearer {refreshed.json()['access_token']}"
    assert anon_client.get("/auth/me").status_code == 200


def test_replaying_an_old_refresh_token_ends_every_session(anon_client, session, google):
    first = sign_in_google(anon_client).json()
    second = anon_client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]}).json()

    replay = anon_client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})

    assert replay.status_code == 401
    # The legitimate successor is dead too: someone had a copy of the old token.
    assert anon_client.post("/auth/refresh", json={"refresh_token": second["refresh_token"]}).status_code == 401
    assert all(row.revoked_at is not None for row in session.exec(select(RefreshToken)).all())


def test_an_expired_refresh_token_is_rejected(anon_client, session, google):
    first = sign_in_google(anon_client).json()
    row = session.exec(select(RefreshToken)).one()
    row.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()

    assert anon_client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]}).status_code == 401


def test_logout_revokes_the_refresh_token(anon_client, google):
    first = sign_in_google(anon_client).json()

    assert anon_client.post("/auth/logout", json={"refresh_token": first["refresh_token"]}).status_code == 204
    assert anon_client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]}).status_code == 401


def test_unknown_refresh_token_is_rejected(anon_client):
    assert anon_client.post("/auth/refresh", json={"refresh_token": "nope"}).status_code == 401


# --- CORS -----------------------------------------------------------------------

def preflight(client, origin):
    return client.options(
        "/auth/me", headers={"Origin": origin, "Access-Control-Request-Method": "GET"}
    )


@pytest.mark.parametrize("origin", ["http://localhost:8081", "http://127.0.0.1:8999", "http://localhost:8000"])
def test_any_local_dev_server_in_the_8000s_may_call_the_api(anon_client, origin):
    response = preflight(anon_client, origin)

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


@pytest.mark.parametrize("origin", ["http://localhost:3000", "http://localhost:9000", "https://evil.example"])
def test_other_origins_are_not_allowed(anon_client, origin):
    response = preflight(anon_client, origin)

    assert "access-control-allow-origin" not in response.headers


# --- settings ---------------------------------------------------------------------

def test_google_client_ids_fall_back_to_the_apps_expo_variables(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_IDS", raising=False)
    monkeypatch.setenv("EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID", "web.apps.googleusercontent.com")
    monkeypatch.setenv("EXPO_PUBLIC_GOOGLE_IOS_CLIENT_ID", "")
    monkeypatch.setenv("EXPO_PUBLIC_GOOGLE_ANDROID_CLIENT_ID", "android.apps.googleusercontent.com")

    assert settings_module.Settings().google_client_ids == ["web.apps.googleusercontent.com", "android.apps.googleusercontent.com"]

    monkeypatch.setenv("GOOGLE_CLIENT_IDS", "explicit.apps.googleusercontent.com")
    assert settings_module.Settings().google_client_ids == ["explicit.apps.googleusercontent.com"]
