"""add disc_titles.suggested_filename

Records the exact output filename MakeMKV suggests for a title (TINFO attr 27),
captured at scan time. MakeMKV builds the name from a user-editable template,
so the "_tNN" suffix ``output_index`` is parsed from is optional: without it a
title is written as e.g. ``B1.mkv`` and nothing could find the file (#958).
Mirrors the database.py reconciler path used by frozen builds (which skip
Alembic); the two must stay in agreement.

Revision ID: d7f2a9c41e58
Revises: c6e3a8d2f5b1
Create Date: 2026-12-03 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.migration_guards import add_column_if_missing

# revision identifiers, used by Alembic.
revision: str = "d7f2a9c41e58"
down_revision: str | Sequence[str] | None = "c6e3a8d2f5b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    add_column_if_missing(
        "disc_titles", sa.Column("suggested_filename", sa.String(), nullable=True)
    )


def downgrade() -> None:
    with op.batch_alter_table("disc_titles", schema=None) as batch_op:
        batch_op.drop_column("suggested_filename")
