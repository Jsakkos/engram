"""structure_capture_enabled: on by default, on a fresh row, through its migration (SPEC-058 T7)."""

import importlib

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlmodel import Session, SQLModel

from app.models.app_config import AppConfig

REVISION = "ca8c38dd22a0"
PARENT = "de8604d8f3f7"
COLUMN = "structure_capture_enabled"


def _columns(engine) -> set[str]:
    with engine.connect() as conn:
        return {col["name"] for col in inspect(conn).get_columns("app_config")}


def _insert_default_row(engine) -> None:
    with Session(engine) as session:
        session.add(AppConfig())
        session.commit()


def _read_flag(engine) -> list:
    with engine.connect() as conn:
        return [row[0] for row in conn.execute(text(f"SELECT {COLUMN} FROM app_config"))]


@pytest.mark.unit
class TestDefault:
    def test_model_default_is_on(self):
        assert AppConfig().structure_capture_enabled is True

    def test_fresh_row_is_on(self, tmp_path):
        importlib.import_module("app.models")
        engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
        try:
            SQLModel.metadata.create_all(engine)
            _insert_default_row(engine)
            assert _read_flag(engine) == [1]
        finally:
            engine.dispose()

    def test_server_default_is_on(self):
        """A row written by anything that does not name the column still captures."""
        column = AppConfig.__table__.columns[COLUMN]
        assert str(column.server_default.arg) == "1"


@pytest.fixture
def alembic_db(tmp_path):
    """A temp SQLite DB at the current schema minus the new column, wired into Alembic."""
    from alembic.config import Config

    import app.database as db_mod

    importlib.import_module("app.models")

    db_path = tmp_path / "migrate.db"
    engine = create_engine(f"sqlite:///{db_path}")
    original_url = db_mod.settings.database_url
    db_mod.settings.database_url = f"sqlite+aiosqlite:///{db_path}"
    try:
        SQLModel.metadata.create_all(engine)
        _insert_default_row(engine)
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE app_config DROP COLUMN {COLUMN}"))
        yield Config(str(db_mod._ALEMBIC_INI)), engine
    finally:
        db_mod.settings.database_url = original_url
        engine.dispose()


@pytest.mark.unit
class TestMigration:
    def test_revision_sits_on_the_single_linear_history_on_top_of_disc_playlists(self, alembic_db):
        from alembic.script import ScriptDirectory

        cfg, _ = alembic_db
        script = ScriptDirectory.from_config(cfg)
        heads = script.get_heads()
        assert len(heads) == 1  # no branch introduced
        assert REVISION in {rev.revision for rev in script.walk_revisions(head=heads[0])}
        assert script.get_revision(REVISION).down_revision == PARENT

    def test_upgrade_adds_the_column_on_for_an_existing_row(self, alembic_db):
        from alembic import command

        cfg, engine = alembic_db
        command.stamp(cfg, PARENT)

        command.upgrade(cfg, REVISION)

        assert COLUMN in _columns(engine)
        assert _read_flag(engine) == [1]

    def test_downgrade_drops_it_and_upgrade_restores_it(self, alembic_db):
        from alembic import command

        cfg, engine = alembic_db
        command.stamp(cfg, PARENT)
        command.upgrade(cfg, REVISION)

        command.downgrade(cfg, PARENT)
        assert COLUMN not in _columns(engine)

        command.upgrade(cfg, REVISION)
        assert COLUMN in _columns(engine)
        assert _read_flag(engine) == [1]
