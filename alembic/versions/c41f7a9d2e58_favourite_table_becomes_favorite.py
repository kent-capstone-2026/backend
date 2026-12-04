"""favourite table becomes favorite

Revision ID: c41f7a9d2e58
Revises: ba3b43280b6a
Create Date: 2026-12-03 21:40:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c41f7a9d2e58'
down_revision: Union[str, Sequence[str], None] = 'ba3b43280b6a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Rename the table and the two constraints Postgres named after it. No rows move."""
    op.rename_table('favourite', 'favorite')
    op.execute('ALTER TABLE favorite RENAME CONSTRAINT favourite_pkey TO favorite_pkey')
    op.execute('ALTER TABLE favorite RENAME CONSTRAINT favourite_entry_id_fkey TO favorite_entry_id_fkey')


def downgrade() -> None:
    op.execute('ALTER TABLE favorite RENAME CONSTRAINT favorite_entry_id_fkey TO favourite_entry_id_fkey')
    op.execute('ALTER TABLE favorite RENAME CONSTRAINT favorite_pkey TO favourite_pkey')
    op.rename_table('favorite', 'favourite')
