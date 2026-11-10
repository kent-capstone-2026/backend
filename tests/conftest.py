import os
from pathlib import Path

# database.py reads this when it is first imported, so set it before anything below.
# Tests always use their own database (bettereads_test, in the same local Postgres as the
# development one, created on first use) and never touch a real one, even when
# DATABASE_URL is set.
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://bettereads:bettereads@localhost:5433/bettereads_test"
)
os.environ["AUTH_SECRET"] = "test-secret-not-for-production-at-least-32-bytes-long"
os.environ["AUTH_DEV_LOGIN"] = "false"

import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, make_url, text  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from sqlmodel import Session, SQLModel  # noqa: E402

import books  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402  (importing registers the tables)
import storage  # noqa: E402
from auth import tokens  # noqa: E402
from scans import matching  # noqa: E402

ALEMBIC_DIR = Path(__file__).resolve().parent.parent / "alembic"


def alembic_config() -> Config:
    # No alembic.ini, so env.py leaves pytest's logging alone.
    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    return config


def create_test_database() -> None:
    url = make_url(database.engine_url(os.environ["DATABASE_URL"]))
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            if not conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": url.database}).first():
                conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    except OperationalError as e:
        pytest.exit(f"Can't reach the test database at {url.render_as_string()}; start it with `just db`.\n{e}", returncode=1)
    finally:
        admin.dispose()


@pytest.fixture(scope="session", autouse=True)
def migrated_database():
    """Build the test database the way production is built: by running every migration."""
    create_test_database()
    with database.engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    command.upgrade(alembic_config(), "head")


class FakeOpenLibrary:
    """Stands in for Open Library so tests never use the network."""

    def __init__(self):
        self.calls: list[str] = []
        self.answers: dict[str, list[dict]] = {}
        self.error: Exception | None = None

    def __call__(self, query: str) -> list[dict]:
        self.calls.append(query)
        if self.error:
            raise self.error
        return self.answers.get(query, [])


@pytest.fixture(autouse=True)
def fresh_database():
    """Every test starts with empty tables and ids counting from 1 again."""
    tables = ", ".join(f'"{table.name}"' for table in SQLModel.metadata.sorted_tables)
    with database.engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture(autouse=True)
def open_library(monkeypatch):
    fake = FakeOpenLibrary()
    monkeypatch.setattr(books, "search_books", fake)
    return fake


@pytest.fixture
def session():
    with Session(database.engine) as session:
        yield session


@pytest.fixture
def anon_client():
    """A client with no credentials, for testing sign-in and the auth wall."""
    with TestClient(main.app) as client:
        yield client


@pytest.fixture
def user(session):
    user = models.User(email="reader@example.com", email_verified=True, first_name="Ada", last_name="Reader")
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


@pytest.fixture
def client(anon_client, user):
    """A client signed in as `user`. Every API route needs this."""
    anon_client.headers["Authorization"] = f"Bearer {tokens.create_access_token(user.id)}"
    return anon_client


class FakeStorage:
    """Stands in for the blob store: photos live in a dict."""

    def __init__(self):
        self.blobs: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def put_photo(self, pathname: str, data: bytes) -> str:
        self.blobs[pathname] = data
        return f"https://fake.blob/{pathname}"

    def get_photo(self, pathname: str) -> bytes:
        return self.blobs[pathname]

    def delete_photos(self, pathnames: list[str]) -> None:
        for pathname in pathnames:
            self.blobs.pop(pathname, None)
        self.deleted.extend(pathnames)


@pytest.fixture(autouse=True)
def photo_storage(monkeypatch):
    fake = FakeStorage()
    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "put_photo", fake.put_photo)
    monkeypatch.setattr(storage, "get_photo", fake.get_photo)
    monkeypatch.setattr(storage, "delete_photos", fake.delete_photos)
    return fake


class FakeShelfSearch:
    """Stands in for Open Library in the scan matcher: answers by lowercased title or ISBN."""

    def __init__(self):
        self.by_title: dict[str, list[dict]] = {}
        self.by_isbn: dict[str, list[dict]] = {}
        self.calls: list[tuple] = []

    def candidates(self, title, author=None, limit=5):
        self.calls.append(("candidates", title, author))
        return self.by_title.get(title.lower(), [])

    def text(self, query, limit=5):
        self.calls.append(("text", query))
        return []

    def isbn(self, isbn):
        self.calls.append(("isbn", isbn))
        return self.by_isbn.get(isbn, [])


@pytest.fixture(autouse=True)
def shelf_search(monkeypatch):
    fake = FakeShelfSearch()
    monkeypatch.setattr(matching, "search_candidates", fake.candidates)
    monkeypatch.setattr(matching, "search_text", fake.text)
    monkeypatch.setattr(matching, "search_isbn", fake.isbn)
    return fake


@pytest.fixture
def tiny_model(monkeypatch):
    """Stands in for the trained book vectors: eight books with four numbers each, small
    enough to reason about. Books 1-4 share one taste and books 5-8 another."""
    from recommender import model as trained

    keys = [f"/works/OLREC{n}W" for n in range(1, 9)]
    first, second = [2.0, 0.0, 0.4, 0.0], [0.0, 2.0, 0.0, 0.4]
    vectors = [[v + 0.05 * n for v in (first if n < 4 else second)] for n in range(8)]
    model = trained.build(keys, vectors, vectors, likes=[10, 80, 30, 40, 70, 60, 50, 20], authors=[f"OLAUTHOR{n}A" for n in range(8)])
    monkeypatch.setattr(trained, "load", lambda: model)
    return model
