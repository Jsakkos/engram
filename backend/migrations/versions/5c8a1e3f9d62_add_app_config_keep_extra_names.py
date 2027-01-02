"""add app_config.keep_extra_names (#1010)

Revision ID: 5c8a1e3f9d62
Revises: 7d4e9a2c1b8f
Create Date: 2027-01-02 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.migration_guards import add_column_if_missing

# revision identifiers, used by Alembic.
revision: str = "5c8a1e3f9d62"
down_revision: str | Sequence[str] | None = "7d4e9a2c1b8f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    add_column_if_missing(
        "app_config",
        sa.Column("keep_extra_names", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("app_config", "keep_extra_names")
