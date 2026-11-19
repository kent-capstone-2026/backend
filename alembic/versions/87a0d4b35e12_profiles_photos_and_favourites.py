"""profiles, photos and favourites

Revision ID: 87a0d4b35e12
Revises: 62a7ee7a50a4
"""
from alembic import op
import sqlalchemy as sa

revision = "87a0d4b35e12"
down_revision = "62a7ee7a50a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("userprofile",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("username", sa.String(), nullable=True),
        sa.Column("bio", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("avatar_tone", sa.String(), nullable=False),
        sa.Column("banner", sa.String(), nullable=False),
    )
    op.create_index("ix_userprofile_username", "userprofile", ["username"], unique=True)
    op.create_table("profilephoto",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("digest", sa.String(), nullable=False),
        sa.Column("jpeg", sa.LargeBinary(), nullable=False),
    )
    op.create_table("favourite",
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("bookshelfentry.id", ondelete="CASCADE"), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("favourite")
    op.drop_table("profilephoto")
    op.drop_index("ix_userprofile_username", table_name="userprofile")
    op.drop_table("userprofile")
