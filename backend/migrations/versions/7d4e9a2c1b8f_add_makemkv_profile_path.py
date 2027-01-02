"""add app_config.makemkv_profile_path (MakeMKV --profile) and disc_jobs.makemkv_profile_note

Revision ID: 7d4e9a2c1b8f
Revises: 8b3e6d1f7c24
Create Date: 2026-12-30 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.migration_guards import add_column_if_missing

# revision identifiers, used by Alembic.
revision: str = "7d4e9a2c1b8f"
down_revision: str | Sequence[str] | None = "8b3e6d1f7c24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    add_column_if_missing(
        "app_config",
        sa.Column(
            "makemkv_profile_path",
            sa.String(),
            nullable=False,
            server_default=sa.text("''"),
        ),
    )
    add_column_if_missing(
        "disc_jobs", sa.Column("makemkv_profile_note", sa.String(), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("disc_jobs", "makemkv_profile_note")
    op.drop_column("app_config", "makemkv_profile_path")
