"""add the joined-episode settings

Revision ID: 8b3e6d1f7c24
Revises: d7f2a9c41e58
Create Date: 2026-12-27 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.migration_guards import add_column_if_missing

# revision identifiers, used by Alembic.
revision: str = "8b3e6d1f7c24"
down_revision: str | Sequence[str] | None = "d7f2a9c41e58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("analyst_joined_episodes_min_duration", sa.Integer(), "10800"),
    ("split_joined_episodes", sa.Boolean(), "1"),
    ("split_min_title_duration", sa.Integer(), "4200"),
    ("split_min_episodes", sa.Integer(), "3"),
)


def upgrade() -> None:
    """Upgrade schema."""
    for name, kind, default in _COLUMNS:
        add_column_if_missing(
            "app_config",
            sa.Column(name, kind, nullable=False, server_default=sa.text(default)),
        )


def downgrade() -> None:
    """Downgrade schema."""
    for name, _, _ in reversed(_COLUMNS):
        op.drop_column("app_config", name)
