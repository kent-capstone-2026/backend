import os
import tempfile
from pathlib import Path

# database.py reads this when it is first imported, so set it before anything
# below. Tests always get their own file and never touch the real database.
test_db = Path(tempfile.mkdtemp()) / "test.db"
os.environ["DATABASE_URL"] = f"sqlite:///{test_db.as_posix()}"
os.environ["AUTH_SECRET"] = "test-secret-not-for-production-at-least-32-bytes-long"
os.environ["AUTH_DEV_LOGIN"] = "false"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, SQLModel  # noqa: E402

import books  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402  (importing registers the tables)
import storage  # noqa: E402
from auth import tokens  # noqa: E402
from scans import matching  # noqa: E402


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
    SQLModel.metadata.drop_all(database.engine)
    SQLModel.metadata.create_all(database.engine)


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
