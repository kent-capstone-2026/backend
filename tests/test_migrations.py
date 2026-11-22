from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlmodel import SQLModel

import database


# The test database is built by running the migrations (see conftest.py), so any table,
# column, index or constraint that models.py has and the migrations don't shows up here,
# before it reaches production.
def test_the_migrations_match_the_models():
    with database.engine.connect() as conn:
        differences = compare_metadata(MigrationContext.configure(conn), SQLModel.metadata)

    assert differences == [], (
        "models.py and alembic/versions disagree; generate a migration with\n"
        '  alembic revision --autogenerate -m "..."\n'
        f"{differences}"
    )
