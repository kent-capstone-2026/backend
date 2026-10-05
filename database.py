import os

from dotenv import load_dotenv
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

load_dotenv()

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///database.db")

# FastAPI runs sync handlers in a thread pool, so SQLite must allow that.
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})


@event.listens_for(engine, "connect")
def enable_foreign_keys(dbapi_connection, _record):
    # SQLite ignores foreign keys unless this is turned on for every connection.
    dbapi_connection.execute("PRAGMA foreign_keys=ON")


def create_db_and_tables():
    import models  # noqa: F401  (importing registers the tables on the metadata)

    SQLModel.metadata.create_all(engine)


def get_session():
    with Session(engine) as session:
        yield session
