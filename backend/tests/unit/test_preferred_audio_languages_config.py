"""preferred_audio_languages: empty by default, on a fresh row, through its migration.

SPEC-058 §8a variant policy. Empty is the default. With no movie original language
known either, it keeps the behaviour from before the setting existed: every
language variant among feature candidates is held for review; with one, the
copies are ranked by that language alone.
"""

import importlib

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlmodel import Session, SQLModel

from app.core.languages import parse_language_list
from app.models.app_config import AppConfig

REVISION = "e5b2c7a91f40"
PARENT = "ca8c38dd22a0"
COLUMN = "preferred_audio_languages"


def _columns(engine) -> set[str]:
    with engine.connect() as conn:
        return {col["name"] for col in inspect(conn).get_columns("app_config")}


def _insert_default_row(engine) -> None:
    with Session(engine) as session:
        session.add(AppConfig())
        session.commit()


def _read_value(engine) -> list:
    with engine.connect() as conn:
        return [row[0] for row in conn.execute(text(f"SELECT {COLUMN} FROM app_config"))]


@pytest.mark.unit
class TestDefault:
    def test_model_default_is_empty(self):
        assert AppConfig().preferred_audio_languages == ""

    def test_fresh_row_is_empty(self, tmp_path):
        importlib.import_module("app.models")
        engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
        try:
            SQLModel.metadata.create_all(engine)
            _insert_default_row(engine)
            assert _read_value(engine) == [""]
        finally:
            engine.dispose()

    def test_server_default_is_empty(self):
        """A row written by anything that does not name the column has no preference."""
        column = AppConfig.__table__.columns[COLUMN]
        assert str(column.server_default.arg) == "''"


@pytest.mark.unit
class TestParse:
    @pytest.mark.parametrize(
        ("raw", "parsed"),
        [
            ("", ()),
            (None, ()),
            (" , ,", ()),
            ("deu", ("deu",)),
            (" DEU , eng ,", ("deu", "eng")),
            ("deu,deu,eng", ("deu", "eng")),
        ],
    )
    def test_trims_lowercases_drops_empties_and_duplicates(self, raw, parsed):
        assert parse_language_list(raw) == parsed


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
    def test_revision_is_the_single_head_on_top_of_structure_capture(self, alembic_db):
        from alembic.script import ScriptDirectory

        cfg, _ = alembic_db
        script = ScriptDirectory.from_config(cfg)
        assert script.get_heads() == [REVISION]
        assert script.get_revision(REVISION).down_revision == PARENT

    def test_upgrade_adds_the_column_empty_for_an_existing_row(self, alembic_db):
        from alembic import command

        cfg, engine = alembic_db
        command.stamp(cfg, PARENT)

        command.upgrade(cfg, REVISION)

        assert COLUMN in _columns(engine)
        assert _read_value(engine) == [""]

    def test_downgrade_drops_it_and_upgrade_restores_it(self, alembic_db):
        from alembic import command

        cfg, engine = alembic_db
        command.stamp(cfg, PARENT)
        command.upgrade(cfg, REVISION)

        command.downgrade(cfg, PARENT)
        assert COLUMN not in _columns(engine)

        command.upgrade(cfg, REVISION)
        assert COLUMN in _columns(engine)
        assert _read_value(engine) == [""]
