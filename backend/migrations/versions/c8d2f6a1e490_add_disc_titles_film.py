"""add disc_titles.film_title/film_year/film_tmdb_id (a second film on one disc)

Revision ID: c8d2f6a1e490
Revises: 7d4e9a2c1b8f
Create Date: 2027-01-02 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.migration_guards import add_column_if_missing

# revision identifiers, used by Alembic.
revision: str = "c8d2f6a1e490"
down_revision: str | Sequence[str] | None = "7d4e9a2c1b8f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    add_column_if_missing("disc_titles", sa.Column("film_title", sa.String(), nullable=True))
    add_column_if_missing("disc_titles", sa.Column("film_year", sa.Integer(), nullable=True))
    add_column_if_missing("disc_titles", sa.Column("film_tmdb_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("disc_titles", "film_tmdb_id")
    op.drop_column("disc_titles", "film_year")
    op.drop_column("disc_titles", "film_title")
