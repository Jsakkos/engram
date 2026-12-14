"""The disc_playlists table (SPEC-058 T5): model columns and its Alembic revision."""

import importlib

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlmodel import SQLModel

from app.models import DiscPlaylist

REVISION = "de8604d8f3f7"
PARENT = "f3552c5454ea"
INDEX = "ix_disc_playlists_job_id"

EXPECTED_COLUMNS = {
    "id",
    "job_id",
    "playlist_id",
    "source",
    "duration_seconds",
    "clip_ids",
    "redundant_of",
    "menu_label",
    "menu_label_source",
    "mapped_title_index",
}


@pytest.mark.unit
class TestDiscPlaylistModel:
    def test_column_set(self):
        assert set(DiscPlaylist.__table__.columns.keys()) == EXPECTED_COLUMNS

    def test_job_id_is_an_indexed_foreign_key(self):
        job_id = DiscPlaylist.__table__.columns["job_id"]
        assert job_id.index is True
        assert {fk.target_fullname for fk in job_id.foreign_keys} == {"disc_jobs.id"}

    def test_unread_fields_default_to_none(self):
        row = DiscPlaylist(job_id=1, playlist_id="00029")
        assert row.source == "bdmv"
        assert row.duration_seconds == 0
        assert row.clip_ids == ""
        assert row.redundant_of is None
        assert row.menu_label is None
        assert row.menu_label_source is None
        assert row.mapped_title_index is None


@pytest.fixture
def alembic_db(tmp_path):
    """A temp SQLite DB at the current schema, minus disc_playlists, wired into Alembic."""
    from alembic.config import Config

    import app.database as db_mod

    importlib.import_module("app.models")

    db_path = tmp_path / "migrate.db"
    engine = create_engine(f"sqlite:///{db_path}")
    original_url = db_mod.settings.database_url
    db_mod.settings.database_url = f"sqlite+aiosqlite:///{db_path}"
    try:
        SQLModel.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE disc_playlists"))
        yield Config(str(db_mod._ALEMBIC_INI)), engine
    finally:
        db_mod.settings.database_url = original_url
        engine.dispose()


def _tables(engine) -> set[str]:
    with engine.connect() as conn:
        return set(inspect(conn).get_table_names())


def _columns(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        return {col["name"] for col in inspect(conn).get_columns(table)}


def _indexes(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        return {ix["name"] for ix in inspect(conn).get_indexes(table)}


@pytest.mark.unit
class TestDiscPlaylistMigration:
    def test_revision_sits_on_the_single_linear_history(self, alembic_db):
        from alembic.script import ScriptDirectory

        cfg, _ = alembic_db
        script = ScriptDirectory.from_config(cfg)
        heads = script.get_heads()
        assert len(heads) == 1  # no branch introduced
        lineage = {rev.revision for rev in script.walk_revisions(head=heads[0])}
        assert REVISION in lineage
        assert script.get_revision(REVISION).down_revision == PARENT

    def test_upgrade_creates_the_model_table(self, alembic_db):
        from alembic import command

        cfg, engine = alembic_db
        command.stamp(cfg, PARENT)

        command.upgrade(cfg, REVISION)

        assert _columns(engine, "disc_playlists") == EXPECTED_COLUMNS
        assert INDEX in _indexes(engine, "disc_playlists")

    def test_downgrade_drops_it_and_upgrade_restores_it(self, alembic_db):
        from alembic import command

        cfg, engine = alembic_db
        command.stamp(cfg, PARENT)
        command.upgrade(cfg, REVISION)

        command.downgrade(cfg, PARENT)
        assert "disc_playlists" not in _tables(engine)

        command.upgrade(cfg, REVISION)
        assert _columns(engine, "disc_playlists") == EXPECTED_COLUMNS
