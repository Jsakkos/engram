"""Descriptive names for extras (#1010): which names count, and how they are filed."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.extra_names import clean_extra_name, extra_name_for, import_extra_name
from app.core.organizer import organize_movie, organize_movie_extras, organize_tv_extras
from app.models.disc_job import DiscJob, DiscTitle

SCANS = Path(__file__).parents[1] / "fixtures" / "makemkv_scans"


def _job(**kw) -> DiscJob:
    return DiscJob(**{"drive_id": "E:", "volume_label": "GLASS", "detected_title": "Glass", **kw})


def _title(index: int = 1, **kw) -> DiscTitle:
    return DiscTitle(**{"job_id": 1, "title_index": index, "duration_seconds": 60, **kw})


def _mappings(*rows: tuple[int, str, str]) -> str:
    return json.dumps([{"index": i, "title_type": t, "episode_title": n} for i, t, n in rows])


class TestImportExtraName:
    @pytest.mark.parametrize(
        "stem",
        [
            "Making of Glass",
            "Behind_the_Scenes",
            "Deleted Scenes",
            "Theatrical Trailer 2",
            "予告編",
        ],
    )
    def test_keeps_a_descriptive_name(self, stem):
        assert import_extra_name(stem, ["Glass"]) == stem

    @pytest.mark.parametrize(
        "stem",
        [
            "title_t03",
            "Glass_t01",
            "Making of Glass_t04",  # MakeMKV's own output suffix, whatever precedes it
            "B1",
            "B1_t02",
            "01",
            "168",
            "Glass",
            "glass (2019)",
            "GLASS_DISC_2",
            "Glass - Extra 1",
            "Bonus Disc",
            "Track 05",
            "SF_ES_1",
            "Show - S01E05 - Pilot",  # claims to be an episode
            "",
        ],
    )
    def test_rejects_a_name_that_says_nothing(self, stem):
        assert import_extra_name(stem, ["Glass", "GLASS", None]) is None

    def test_no_makemkv_name_in_the_recorded_scans_qualifies(self):
        names = [
            name
            for scan in SCANS.glob("*.txt")
            for name in re.findall(r'TINFO:\d+,27,\d+,"(.*?)"', scan.read_text(encoding="utf-8"))
        ]
        assert len(names) > 50
        assert [n for n in names if import_extra_name(Path(n).stem, [])] == []


class TestCleanExtraName:
    def test_drops_characters_a_filename_cannot_hold(self):
        assert clean_extra_name("Suit Up / Shoot Up") == "Suit Up Shoot Up"
        assert clean_extra_name('HBO: "First" Look?') == "HBO First Look"

    @pytest.mark.parametrize(
        "raw", ["../../etc/passwd", "..\\..\\evil", "/abs/path", "C:\\x\\name"]
    )
    def test_cannot_leave_the_folder(self, raw):
        name = clean_extra_name(raw)
        assert name
        assert "/" not in name and "\\" not in name and not name.startswith(".")

    @pytest.mark.parametrize("raw", [None, "", "  ", "...", "???", "CON", "nul", "com1.x"])
    def test_unusable_names_are_refused(self, raw):
        assert clean_extra_name(raw) is None

    def test_control_characters_go(self):
        assert clean_extra_name("A" + chr(10) + "B" + chr(0) + chr(0x202E) + "C") == "ABC"

    def test_length_is_capped_in_characters_and_bytes(self):
        assert len(clean_extra_name("x" * 300)) == 100
        assert len(clean_extra_name(chr(0x4E88) * 300).encode()) <= 200


class TestExtraNameFor:
    def test_uses_the_discdb_name_of_that_title(self):
        job = _job(
            discdb_mappings_json=_mappings((1, "Trailer", "Trailer"), (2, "Extra", "Song & Story"))
        )
        assert extra_name_for(job, _title(2)) == "Song & Story"

    @pytest.mark.parametrize("kind", ["Episode", "MainMovie", "", None])
    def test_ignores_titles_discdb_does_not_list_as_extras(self, kind):
        job = _job(discdb_mappings_json=_mappings((1, kind, "Pilot")))
        assert extra_name_for(job, _title(1)) is None

    @pytest.mark.parametrize("raw", [None, "", "not json", "{}", "[1, null]", "null"])
    def test_malformed_mappings_mean_no_name(self, raw):
        assert extra_name_for(_job(discdb_mappings_json=raw), _title(1)) is None

    def test_never_uses_a_makemkv_name(self):
        title = _title(
            suggested_filename="Making Of.mkv", output_filename="/staging/job_1/Making Of.mkv"
        )
        assert extra_name_for(_job(), title) is None
        # A disc image import is scanned by MakeMKV too.
        assert extra_name_for(_job(drive_id="import"), title) is None
        assert (
            extra_name_for(_job(drive_id="staging"), _title(output_filename="/s/Real.mkv")) is None
        )

    def test_uses_the_import_file_name(self):
        title = _title(output_filename="/rips/Glass/Making of Glass.mp4")
        assert extra_name_for(_job(drive_id="import"), title) == "Making of Glass"

    def test_discdb_wins_over_the_import_file_name(self):
        job = _job(
            drive_id="import", discdb_mappings_json=_mappings((1, "Extra", "A Conversation"))
        )
        assert extra_name_for(job, _title(output_filename="/r/Making of.mkv")) == "A Conversation"


@pytest.fixture
def library(tmp_path):
    """Organizer config over tmp_path; flip ``cfg.keep_extra_names`` per test."""
    cfg = SimpleNamespace(
        library_movies_path=str(tmp_path / "movies"),
        library_tv_path=str(tmp_path / "tv"),
        staging_path=str(tmp_path / "staging"),
        naming_movie_format="{title} ({year})",
        naming_movie_file_format="",
        naming_tv_show_format="{show}",
        naming_season_format="Season {season:02d}",
        keep_extra_names=True,
    )
    with patch("app.services.config_service.get_config_sync", return_value=cfg):
        yield cfg


def _file(folder: Path, name: str, content: str | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(content or name)
    return path


def _listing(folder: Path) -> dict[str, str]:
    return {p.name: p.read_text() for p in folder.iterdir()}


class TestMovieExtras:
    def _extras(self, files, names):
        return organize_movie_extras(files, "Glass", 2019, already_clean=True, extra_names=names)

    def test_named_and_unnamed_extras(self, library, tmp_path):
        a, b = _file(tmp_path / "s", "a.mkv"), _file(tmp_path / "s", "b.mkv")
        result = self._extras([a, b], {a: "Deleted Scenes"})
        assert result["success"]
        assert _listing(result["extras_dir"]) == {
            "Deleted Scenes.mkv": "a.mkv",
            "Extra 1.mkv": "b.mkv",
        }

    def test_off_keeps_numbered_names(self, library, tmp_path):
        library.keep_extra_names = False
        a = _file(tmp_path / "s", "a.mkv")
        result = self._extras([a], {a: "Deleted Scenes"})
        assert _listing(result["extras_dir"]) == {"Extra 1.mkv": "a.mkv"}

    def test_the_same_name_never_overwrites(self, library, tmp_path):
        """On one disc, on a second disc, and across containers."""
        first = [_file(tmp_path / "d1", "a.mkv", "1a"), _file(tmp_path / "d1", "b.mkv", "1b")]
        second = [_file(tmp_path / "d2", "a.mp4", "2a")]
        self._extras(first, dict.fromkeys(first, "Trailer"))
        result = self._extras(second, dict.fromkeys(second, "Trailer"))
        assert _listing(result["extras_dir"]) == {
            "Trailer.mkv": "1a",
            "Trailer (2).mkv": "1b",
            "Trailer (3).mp4": "2a",
        }

    def test_a_name_that_looks_numbered_does_not_collide(self, library, tmp_path):
        a, b = _file(tmp_path / "s", "a.mkv"), _file(tmp_path / "s", "b.mkv")
        result = self._extras([a, b], {a: "Extra 1"})
        assert _listing(result["extras_dir"]) == {"Extra 1.mkv": "a.mkv", "Extra 2.mkv": "b.mkv"}

    def test_organize_movie_names_the_extras_it_finds(self, library, tmp_path):
        staging = tmp_path / "staging" / "job_1"
        main = _file(staging, "Glass_t00.mkv", "main movie")
        extra = _file(staging, "Glass_t01.mkv", "x")
        result = organize_movie(
            main, "Glass", 2019, already_clean=True, extra_names={extra: "Storyboards"}
        )
        assert result["success"]
        assert result["main_file"].name == "Glass (2019).mkv"
        assert result["extras_mapping"]["Glass_t01.mkv"].name == "Storyboards.mkv"


class TestTvExtras:
    def _extra(self, source, index=6, disc=2, name="Trailer"):
        return organize_tv_extras(
            source, "Show", 1, disc_number=disc, title_index=index, extra_name=name
        )

    def test_uses_the_name(self, library, tmp_path):
        result = self._extra(_file(tmp_path / "s", "a.mkv"))
        expected = tmp_path / "tv" / "Show" / "Season 01" / "Extras" / "Trailer.mkv"
        assert result["final_path"] == expected

    @pytest.mark.parametrize("enabled, name", [(False, "Trailer"), (True, None)])
    def test_off_or_unnamed_keeps_todays_name(self, library, tmp_path, enabled, name):
        library.keep_extra_names = enabled
        result = self._extra(_file(tmp_path / "s", "a.mkv"), name=name)
        assert result["final_path"].name == "Show Disc 2 Extra t06.mkv"

    def test_a_taken_name_says_which_disc_and_title(self, library, tmp_path):
        self._extra(_file(tmp_path / "s", "a.mkv", "1"), index=3, disc=1)
        result = self._extra(_file(tmp_path / "s", "b.mkv", "2"))
        assert _listing(result["final_path"].parent) == {
            "Trailer.mkv": "1",
            "Trailer (Disc 2 t06).mkv": "2",
        }

    def test_both_names_taken_is_held_for_review(self, library, tmp_path):
        for content in ("1", "2"):
            self._extra(_file(tmp_path / "s", "a.mkv", content))
        third = _file(tmp_path / "s", "a.mkv", "3")
        result = self._extra(third)
        assert result["error_code"] == "FILE_EXISTS"
        assert third.exists()

    def test_refiling_an_extra_onto_itself_does_not_rename_it(self, library, tmp_path):
        filed = self._extra(_file(tmp_path / "s", "a.mkv"))["final_path"]
        assert self._extra(filed)["error_code"] == "FILE_EXISTS"
        assert filed.exists()


class TestSetting:
    def test_off_by_default_and_in_every_schema(self):
        from app.api.routes import ConfigResponse, ConfigUpdate
        from app.models import AppConfig

        assert AppConfig().keep_extra_names is False
        assert "keep_extra_names" in ConfigUpdate.model_fields
        assert "keep_extra_names" in ConfigResponse.model_fields

    async def test_an_upgraded_frozen_build_database_reads_it_as_off(self, tmp_path, monkeypatch):
        """Frozen builds skip Alembic: the column must converge with a usable value."""
        import sqlite3

        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlmodel import SQLModel, select

        import app.database as db_mod
        from app.config import settings
        from app.models import AppConfig

        path = tmp_path / "old.db"
        url = f"sqlite+aiosqlite:///{path.as_posix()}"
        engine = create_async_engine(url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(settings, "database_url", url)
        monkeypatch.setattr(db_mod, "engine", engine)
        monkeypatch.setattr(db_mod, "async_session", sessions)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SQLModel.metadata.create_all)
            async with sessions() as session:
                session.add(AppConfig(extras_policy="ask"))
                await session.commit()
            with sqlite3.connect(path) as raw:
                raw.execute("ALTER TABLE app_config DROP COLUMN keep_extra_names")

            await db_mod._add_missing_columns()

            async with sessions() as session:
                config = (await session.execute(select(AppConfig))).scalars().one()
            assert config.keep_extra_names is False
            assert config.extras_policy == "ask"
        finally:
            await engine.dispose()
