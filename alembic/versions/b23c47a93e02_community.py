"""Persistent community feed, relationships, and groups.

Revision ID: b23c47a93e02
Revises: 87a0d4b35e12
"""
from alembic import op
import sqlalchemy as sa

revision = "b23c47a93e02"
down_revision = "87a0d4b35e12"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("communitypost",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("author_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_communitypost_author_id", "communitypost", ["author_id"])
    op.create_table("communitylike",
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("communitypost.id"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True))
    op.create_table("communitycomment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("communitypost.id"), nullable=False),
        sa.Column("author_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("text", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_communitycomment_post_id", "communitycomment", ["post_id"])
    op.create_table("communityfollow",
        sa.Column("follower_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("followed_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True))
    op.create_table("communityfriendship",
        sa.Column("user_low_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("user_high_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True),
        sa.Column("requester_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("accepted", sa.Boolean(), nullable=False))
    op.create_table("communitygroup",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("creator_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("communitygroupmember",
        sa.Column("group_id", sa.Integer(), sa.ForeignKey("communitygroup.id"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), primary_key=True))


def downgrade() -> None:
    op.drop_table("communitygroupmember")
    op.drop_table("communitygroup")
    op.drop_table("communityfriendship")
    op.drop_table("communityfollow")
    op.drop_index("ix_communitycomment_post_id", table_name="communitycomment")
    op.drop_table("communitycomment")
    op.drop_table("communitylike")
    op.drop_index("ix_communitypost_author_id", table_name="communitypost")
    op.drop_table("communitypost")
