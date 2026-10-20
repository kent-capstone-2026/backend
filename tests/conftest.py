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
from auth import tokens  # noqa: E402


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
