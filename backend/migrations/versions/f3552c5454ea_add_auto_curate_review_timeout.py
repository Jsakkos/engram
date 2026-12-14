"""add auto_curate_review_timeout_minutes (SPEC-057)

Revision ID: f3552c5454ea
Revises: e5b9c2d7a1f4
Create Date: 2026-12-10 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.migration_guards import add_column_if_missing

# revision identifiers, used by Alembic.
revision: str = "f3552c5454ea"
down_revision: str | Sequence[str] | None = "e5b9c2d7a1f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    add_column_if_missing(
        "app_config",
        sa.Column(
            "auto_curate_review_timeout_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("180"),
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("app_config", "auto_curate_review_timeout_minutes")
