from sqlmodel import Session, create_engine

from settings import settings

DATABASE_URL = settings.database_url


def engine_url(url: str) -> str:
    """Normalise a Postgres URL (Neon/Vercel hand out `postgres://` or `postgresql://`)
    so SQLAlchemy uses the psycopg 3 driver."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


# The schema is managed with Alembic everywhere (`just migrate`, see the README); tables
# are never created implicitly. Hosted Postgres closes idle connections; pre-ping
# replaces dead ones silently.
engine = create_engine(engine_url(DATABASE_URL), pool_pre_ping=True)


def get_session():
    with Session(engine) as session:
        yield session
