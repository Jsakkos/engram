"""add structure_capture_enabled (SPEC-058)

Revision ID: ca8c38dd22a0
Revises: de8604d8f3f7
Create Date: 2026-12-11 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from app.migration_guards import add_column_if_missing, drop_column_if_exists

# revision identifiers, used by Alembic.
revision: str = "ca8c38dd22a0"
down_revision: str | Sequence[str] | None = "de8604d8f3f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "app_config"
_COLUMN = "structure_capture_enabled"


def upgrade() -> None:
    """Upgrade schema."""
    add_column_if_missing(
        _TABLE,
        sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.text("1")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    drop_column_if_exists(_TABLE, _COLUMN)
