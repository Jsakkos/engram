"""add preferred_audio_languages (SPEC-058 variant policy)

Revision ID: e5b2c7a91f40
Revises: ca8c38dd22a0
Create Date: 2026-12-12 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from app.migration_guards import add_column_if_missing, drop_column_if_exists

# revision identifiers, used by Alembic.
revision: str = "e5b2c7a91f40"
down_revision: str | Sequence[str] | None = "ca8c38dd22a0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "app_config"
_COLUMN = "preferred_audio_languages"


def upgrade() -> None:
    """Upgrade schema."""
    add_column_if_missing(
        _TABLE,
        sa.Column(_COLUMN, sa.String(), nullable=False, server_default=sa.text("''")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    drop_column_if_exists(_TABLE, _COLUMN)
