from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from settings import settings

DATABASE_URL = settings.database_url
IS_SQLITE = DATABASE_URL.startswith("sqlite")


def engine_url(url: str) -> str:
    """Normalise a Postgres URL (Neon/Vercel hand out `postgres://` or `postgresql://`)
    so SQLAlchemy uses the psycopg 3 driver."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


if IS_SQLITE:
    # FastAPI runs sync handlers in a thread pool, so SQLite must allow that.
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _record):
        # SQLite ignores foreign keys unless this is turned on for every connection.
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

else:
    # Hosted Postgres closes idle connections; pre-ping replaces dead ones silently.
    engine = create_engine(engine_url(DATABASE_URL), pool_pre_ping=True)


def create_db_and_tables():
    """Create tables directly. Only for SQLite (local scratch databases and tests);
    Postgres is managed with Alembic migrations (see README)."""
    import models  # noqa: F401  (importing registers the tables on the metadata)

    if IS_SQLITE:
        SQLModel.metadata.create_all(engine)


def get_session():
    with Session(engine) as session:
        yield session
