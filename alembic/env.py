"""Alembic environment: migrates the database named by DATABASE_URL (see settings.py)
to match the SQLModel tables in models.py.

    alembic revision --autogenerate -m "describe the change"
    alembic upgrade head
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool, text
from sqlmodel import SQLModel

import models  # noqa: F401  (importing registers every table on SQLModel.metadata)
from database import engine_url
from settings import settings

config = context.config
config.set_main_option("sqlalchemy.url", engine_url(settings.database_url).replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = SQLModel.metadata

# Any constant works; it only has to be the same for every migration run.
MIGRATION_LOCK = 7_413_590_021


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of touching a database."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
        )
        with context.begin_transaction():
            # Two migrations at once (the API and the worker starting together, or two
            # people migrating production) would both try to apply the same revisions.
            # This lock makes the second wait, then find nothing left to do.
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK})
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
