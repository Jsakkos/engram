"""add auto_curate (SPEC-056)

Revision ID: e5b9c2d7a1f4
Revises: d7f2a9c41e58
Create Date: 2026-12-10 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.migration_guards import add_column_if_missing

# revision identifiers, used by Alembic.
revision: str = "e5b9c2d7a1f4"
down_revision: str | Sequence[str] | None = "d7f2a9c41e58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    add_column_if_missing(
        "app_config",
        sa.Column("auto_curate", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("app_config", "auto_curate")
