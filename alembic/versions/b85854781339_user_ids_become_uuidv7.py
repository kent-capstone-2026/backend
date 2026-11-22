"""user ids become UUIDv7

Revision ID: b85854781339
Revises: 62a7ee7a50a4
Create Date: 2026-11-22 16:00:00.000000

"user".id changes from a serial integer to a UUIDv7 made by Postgres 18's uuidv7(), and
every column that points at it follows. Those columns are found by asking the database,
not listed here, so a table added on another branch (trivia) is converted too, and the
constraint and index names are whatever this database really has.

Existing users get UUIDs whose time part is their created_at, so ids stay in signup order.
Downgrading numbers users 1, 2, 3... in signup order again; it gives them back working
integer ids, not the ids they had before.

Everything runs in one transaction: if any step fails, nothing changes.
"""
from dataclasses import dataclass
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b85854781339"
down_revision: Union[str, Sequence[str], None] = "62a7ee7a50a4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    swap_user_ids(
        "uuid",
        fill='UPDATE "user" SET new_id = uuidv7(created_at - clock_timestamp())',
        then=['ALTER TABLE "user" ALTER COLUMN id SET DEFAULT uuidv7()'],
    )


def downgrade() -> None:
    swap_user_ids(
        "integer",
        fill=(
            'UPDATE "user" u SET new_id = n.number FROM '
            '(SELECT id, row_number() OVER (ORDER BY created_at, id) AS number FROM "user") n '
            "WHERE n.id = u.id"
        ),
        # What `id SERIAL` creates.
        then=[
            'CREATE SEQUENCE user_id_seq AS integer OWNED BY "user".id',
            "ALTER TABLE \"user\" ALTER COLUMN id SET DEFAULT nextval('user_id_seq')",
            "SELECT setval('user_id_seq', COALESCE((SELECT max(id) FROM \"user\"), 0) + 1, false)",
        ],
    )


@dataclass
class Reference:
    """A column that points at "user".id, and everything to rebuild once it is replaced."""

    table: str
    column: str
    nullable: bool
    foreign_key: str
    ondelete: str | None
    # (name, columns) of the table's primary key, when this column is part of it.
    primary_key: tuple[str, list[str]] | None
    uniques: list[tuple[str, list[str]]]
    # (name, columns, unique) of indexes that aren't just a constraint's own index.
    indexes: list[tuple[str, list[str], bool]]


def find_references(bind) -> list[Reference]:
    inspector = sa.inspect(bind)
    found = []
    for table in inspector.get_table_names():
        for fk in inspector.get_foreign_keys(table):
            if fk["referred_table"] != "user":
                continue
            [column] = fk["constrained_columns"]
            pk = inspector.get_pk_constraint(table)
            found.append(
                Reference(
                    table=table,
                    column=column,
                    nullable=next(c["nullable"] for c in inspector.get_columns(table) if c["name"] == column),
                    foreign_key=fk["name"],
                    ondelete=fk["options"].get("ondelete"),
                    primary_key=(pk["name"], pk["constrained_columns"]) if column in pk["constrained_columns"] else None,
                    uniques=[
                        (u["name"], u["column_names"])
                        for u in inspector.get_unique_constraints(table)
                        if column in u["column_names"]
                    ],
                    indexes=[
                        (i["name"], i["column_names"], i["unique"])
                        for i in inspector.get_indexes(table)
                        if column in i["column_names"] and not i.get("duplicates_constraint")
                    ],
                )
            )
    return found


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def columns(names: list[str]) -> str:
    return ", ".join(quote(n) for n in names)


def swap_user_ids(new_type: str, *, fill: str, then: list[str]) -> None:
    """Give "user" a new id column of `new_type` (values from `fill`), repoint every
    reference at it, then put back each primary key, unique constraint, index and
    foreign key under its old name."""
    bind = op.get_bind()
    references = find_references(bind)
    user_pkey = sa.inspect(bind).get_pk_constraint("user")["name"]

    op.execute(f'ALTER TABLE "user" ADD COLUMN new_id {new_type}')
    op.execute(fill)
    for r in references:
        table, new = quote(r.table), quote(r.column + "_new")
        op.execute(f"ALTER TABLE {table} ADD COLUMN {new} {new_type}")
        op.execute(f'UPDATE {table} t SET {new} = u.new_id FROM "user" u WHERE u.id = t.{quote(r.column)}')

    # Takes the primary key, the old sequence and every foreign key pointing at it.
    op.execute('ALTER TABLE "user" DROP COLUMN id CASCADE')
    op.execute('ALTER TABLE "user" RENAME COLUMN new_id TO id')
    op.execute('ALTER TABLE "user" ALTER COLUMN id SET NOT NULL')
    for statement in then:
        op.execute(statement)
    op.execute(f'ALTER TABLE "user" ADD CONSTRAINT {quote(user_pkey)} PRIMARY KEY (id)')

    for r in references:
        table, column = quote(r.table), quote(r.column)
        # Takes the column's indexes and every constraint that includes it.
        op.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        op.execute(f"ALTER TABLE {table} RENAME COLUMN {quote(r.column + '_new')} TO {column}")
        if not r.nullable:
            op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET NOT NULL")
        if r.primary_key:
            name, cols = r.primary_key
            op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {quote(name)} PRIMARY KEY ({columns(cols)})")
        for name, cols in r.uniques:
            op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {quote(name)} UNIQUE ({columns(cols)})")
        for name, cols, unique in r.indexes:
            op.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {quote(name)} ON {table} ({columns(cols)})")
        ondelete = f" ON DELETE {r.ondelete}" if r.ondelete else ""
        op.execute(
            f'ALTER TABLE {table} ADD CONSTRAINT {quote(r.foreign_key)} FOREIGN KEY ({column}) REFERENCES "user" (id){ondelete}'
        )
