"""add disc playlists (SPEC-058)

Revision ID: de8604d8f3f7
Revises: f3552c5454ea
Create Date: 2026-12-11 13:18:48.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.migration_guards import index_exists, table_exists

# revision identifiers, used by Alembic.
revision: str = "de8604d8f3f7"
down_revision: str | Sequence[str] | None = "f3552c5454ea"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "disc_playlists"
_INDEX = "ix_disc_playlists_job_id"


def upgrade() -> None:
    """Upgrade schema."""
    # init_db()'s create_all() makes this table and its index from the model
    # before Alembic runs, so converge rather than re-create.
    if not table_exists(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("job_id", sa.Integer(), sa.ForeignKey("disc_jobs.id"), nullable=False),
            sa.Column("playlist_id", sa.String(), nullable=False),
            sa.Column("source", sa.String(), nullable=False),
            sa.Column("duration_seconds", sa.Integer(), nullable=False),
            sa.Column("clip_ids", sa.String(), nullable=False),
            sa.Column("redundant_of", sa.String(), nullable=True),
            sa.Column("menu_label", sa.String(), nullable=True),
            sa.Column("menu_label_source", sa.String(), nullable=True),
            sa.Column("mapped_title_index", sa.Integer(), nullable=True),
        )
    if not index_exists(_TABLE, _INDEX):
        op.create_index(_INDEX, _TABLE, ["job_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    if not table_exists(_TABLE):
        return
    if index_exists(_TABLE, _INDEX):
        op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_table(_TABLE)
