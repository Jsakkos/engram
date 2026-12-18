"""Settings pinned by a .env file and re-applied at every start."""

from pathlib import Path

import pytest
from loguru import logger
from sqlalchemy import delete

from app.config import Settings
from app.core import env_overrides as eo
from app.models.app_config import AppConfig
from app.services.config_service import get_config, update_config
from tests.unit.conftest import _unit_session_factory

TOKEN_DB = "eyJstored-token-in-the-database"
TOKEN_ENV = "eyJpinned-token-from-the-env-file"


async def _reset(**fields) -> None:
    async with _unit_session_factory() as session:
        await session.execute(delete(AppConfig))
        session.add(AppConfig(**fields))
        await session.commit()


def _env_file(tmp_path: Path, text: str, monkeypatch) -> Path:
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv(eo.ENV_FILE_VAR, str(path))
    return path


@pytest.fixture
def logs():
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    yield lines
    logger.remove(sink)


@pytest.fixture(autouse=True)
def _reset_pinned(monkeypatch):
    monkeypatch.setattr(eo, "_pinned", {})


def test_blank_env_file_var_turns_overrides_off(tmp_path, monkeypatch):
    monkeypatch.setattr(eo, "_REPO_ROOT", tmp_path)
    (tmp_path / ".env").write_text(f"ENGRAM_TMDB_API_KEY={TOKEN_ENV}\n")
    monkeypatch.setenv(eo.ENV_FILE_VAR, "")
    monkeypatch.setenv("ENGRAM_MAX_CONCURRENT_MATCHES", "4")

    assert eo.find_env_file() is None
    assert eo.read_raw_overrides() == {}


def test_explicit_path_wins(tmp_path, monkeypatch):
    path = _env_file(tmp_path, "ENGRAM_MAX_CONCURRENT_MATCHES=4\n", monkeypatch)
    assert eo.find_env_file() == path


def test_explicit_path_that_does_not_exist(tmp_path, monkeypatch, logs):
    monkeypatch.setenv(eo.ENV_FILE_VAR, str(tmp_path / "missing.env"))
    assert eo.find_env_file() is None
    assert any("does not exist" in line for line in logs)


def test_source_checkout_prefers_repo_root_then_backend(tmp_path, monkeypatch):
    monkeypatch.delenv(eo.ENV_FILE_VAR, raising=False)
    monkeypatch.setattr(eo, "is_frozen", lambda: False)
    root, backend = tmp_path / "repo", tmp_path / "repo" / "backend"
    backend.mkdir(parents=True)
    monkeypatch.setattr(eo, "_REPO_ROOT", root)
    monkeypatch.setattr(eo, "_BACKEND_DIR", backend)

    assert eo.find_env_file() is None
    (backend / ".env").write_text("X=1\n")
    assert eo.find_env_file() == backend / ".env"
    (root / ".env").write_text("X=1\n")
    assert eo.find_env_file() == root / ".env"


def test_packaged_build_reads_beside_the_database(tmp_path, monkeypatch):
    monkeypatch.delenv(eo.ENV_FILE_VAR, raising=False)
    monkeypatch.setattr(eo, "is_frozen", lambda: True)
    monkeypatch.setattr(eo.Path, "home", lambda: tmp_path)
    (tmp_path / ".engram").mkdir()
    (tmp_path / ".engram" / ".env").write_text("X=1\n")

    assert eo.find_env_file() == tmp_path / ".engram" / ".env"


def test_file_uses_the_export_key_names_in_upper_case(tmp_path, monkeypatch, logs):
    _env_file(
        tmp_path,
        "\n".join(
            [
                f"TMDB_API_KEY={TOKEN_ENV}",
                "ENGRAM_LIBRARY_TV_PATH=/media/tv",
                "DEBUG=true",
                "VITE_PORT=5273",
                "max_concurrent_matches=2",
                "TMDB_API_KYE=x",
                "ENGRAM_NOT_A_SETTING=1",
                "ENGRAM_SETUP_COMPLETE=true",
            ]
        ),
        monkeypatch,
    )
    raw = eo.read_raw_overrides()

    assert raw == {"tmdb_api_key": TOKEN_ENV, "library_tv_path": "/media/tv"}
    warning = next(line for line in logs if "unknown setting" in line)
    for key in (
        "max_concurrent_matches",
        "TMDB_API_KYE",
        "ENGRAM_NOT_A_SETTING",
        "ENGRAM_SETUP_COMPLETE",
    ):
        assert key in warning
    assert "DEBUG" not in warning and "VITE_PORT" not in warning
    assert TOKEN_ENV not in "".join(logs)


def test_environment_reads_only_the_prefixed_form(tmp_path, monkeypatch):
    monkeypatch.setenv(eo.ENV_FILE_VAR, str(tmp_path / "missing.env"))
    monkeypatch.setenv("TVDB_API_KEY", "built-in")
    monkeypatch.setenv("ENGRAM_TMDB_API_KEY", TOKEN_ENV)

    assert eo.read_raw_overrides() == {"tmdb_api_key": TOKEN_ENV}


def test_process_environment_beats_the_file(tmp_path, monkeypatch, logs):
    _env_file(tmp_path, "ENGRAM_MAX_CONCURRENT_MATCHES=2\n", monkeypatch)
    monkeypatch.setenv("ENGRAM_MAX_CONCURRENT_MATCHES", "5")
    monkeypatch.setenv("ENGRAM_HEADLESS", "1")

    assert eo.read_raw_overrides() == {"max_concurrent_matches": "5"}
    assert not any("unknown setting" in line for line in logs)


async def test_values_are_coerced_to_the_setting_type(tmp_path, monkeypatch):
    _env_file(
        tmp_path,
        "ENGRAM_MAX_CONCURRENT_MATCHES=4\nENGRAM_ALWAYS_REVIEW=true\nENGRAM_AUTO_EJECT_ENABLED=0\n",
        monkeypatch,
    )
    assert await eo.load_env_overrides() == {
        "max_concurrent_matches": 4,
        "always_review": True,
        "auto_eject_enabled": False,
    }


async def test_invalid_value_is_skipped_without_echoing_it(tmp_path, monkeypatch, logs):
    _env_file(
        tmp_path,
        "MAX_CONCURRENT_MATCHES=lots\n"
        "DISCORD_WEBHOOK_URL=http://127.0.0.1/secret-hook\n"
        "ALWAYS_REVIEW=true\n",
        monkeypatch,
    )
    assert await eo.load_env_overrides() == {"always_review": True}
    text = "".join(logs)
    assert "MAX_CONCURRENT_MATCHES ignored" in text
    assert "DISCORD_WEBHOOK_URL ignored" in text
    assert "secret-hook" not in text and "lots" not in text


async def test_blank_secret_is_not_pinned(tmp_path, monkeypatch):
    _env_file(tmp_path, "ENGRAM_TMDB_API_KEY=\n", monkeypatch)
    assert await eo.load_env_overrides() == {}


async def test_apply_writes_the_env_value_over_the_database(tmp_path, monkeypatch, logs):
    await _reset(tmdb_api_key=TOKEN_DB, max_concurrent_matches=2)
    _env_file(
        tmp_path,
        f"ENGRAM_TMDB_API_KEY={TOKEN_ENV}\nENGRAM_MAX_CONCURRENT_MATCHES=2\n",
        monkeypatch,
    )

    changed = await eo.apply_env_overrides()

    assert changed == ["tmdb_api_key"]
    assert (await get_config()).tmdb_api_key == TOKEN_ENV
    assert eo.env_overridden_fields() == ["max_concurrent_matches", "tmdb_api_key"]
    text = "".join(logs)
    assert "tmdb_api_key" in text
    assert TOKEN_ENV not in text and TOKEN_DB not in text


async def test_apply_heals_a_lost_value_on_every_start(tmp_path, monkeypatch):
    await _reset(tmdb_api_key="")
    _env_file(tmp_path, f"ENGRAM_TMDB_API_KEY={TOKEN_ENV}\n", monkeypatch)

    assert await eo.apply_env_overrides() == ["tmdb_api_key"]
    assert await eo.apply_env_overrides() == []

    await _reset(tmdb_api_key="")
    assert await eo.apply_env_overrides() == ["tmdb_api_key"]
    assert (await get_config()).tmdb_api_key == TOKEN_ENV


async def test_apply_without_a_file_changes_nothing(monkeypatch):
    await _reset(tmdb_api_key=TOKEN_DB)
    monkeypatch.setenv(eo.ENV_FILE_VAR, "")

    assert await eo.apply_env_overrides() == []
    assert (await get_config()).tmdb_api_key == TOKEN_DB
    assert eo.env_overridden_fields() == []


async def test_apply_never_raises(monkeypatch, logs):
    async def boom():
        raise RuntimeError("broken")

    monkeypatch.setattr(eo, "load_env_overrides", boom)
    assert await eo.apply_env_overrides() == []
    assert any("Could not apply .env settings" in line for line in logs)


async def test_conflicts_name_only_changed_pinned_settings(tmp_path, monkeypatch):
    await _reset()
    _env_file(
        tmp_path,
        f"ENGRAM_TMDB_API_KEY={TOKEN_ENV}\nENGRAM_MAX_CONCURRENT_MATCHES=3\n",
        monkeypatch,
    )
    await eo.apply_env_overrides()

    assert (
        eo.env_override_conflicts(
            {
                "tmdb_api_key": "",
                "max_concurrent_matches": 3,
                "library_tv_path": "/elsewhere",
            }
        )
        == []
    )
    assert eo.env_override_conflicts({"max_concurrent_matches": 1}) == ["max_concurrent_matches"]


def test_server_settings_tolerate_engram_keys_in_backend_env(tmp_path):
    path = tmp_path / ".env"
    path.write_text(f"ENGRAM_TMDB_API_KEY={TOKEN_ENV}\nDB_POOL_SIZE=7\n")

    settings = Settings(_env_file=path)

    assert settings.db_pool_size == 7


async def test_every_reader_uses_the_oldest_settings_row():
    await _reset(tmdb_api_key=TOKEN_DB)
    async with _unit_session_factory() as session:
        session.add(AppConfig(tmdb_api_key="eyJhbGciOiJIUzI1NiJ9.test"))
        session.add(AppConfig(tmdb_api_key="eyJhbGciOiJIUzI1NiJ9.test_token"))
        await session.commit()

    assert (await get_config()).tmdb_api_key == TOKEN_DB

    await update_config(max_concurrent_matches=5)
    real = await get_config()
    assert real.tmdb_api_key == TOKEN_DB and real.max_concurrent_matches == 5


@pytest.fixture
async def client():
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as ac:
        yield ac


async def test_settings_api_names_pinned_fields_and_warns_on_save(tmp_path, monkeypatch, client):
    await _reset(tmdb_api_key=TOKEN_DB)
    _env_file(
        tmp_path,
        f"ENGRAM_TMDB_API_KEY={TOKEN_ENV}\nENGRAM_MAX_CONCURRENT_MATCHES=3\n",
        monkeypatch,
    )
    await eo.apply_env_overrides()

    body = (await client.get("/api/config")).json()
    assert body["env_overridden_fields"] == ["max_concurrent_matches", "tmdb_api_key"]
    assert body["tmdb_api_key"] == "***"

    saved = (await client.put("/api/config", json={"max_concurrent_matches": 1})).json()
    assert saved["env_overridden"] == ["max_concurrent_matches"]

    saved = (await client.put("/api/config", json={"max_concurrent_matches": 3})).json()
    assert saved["env_overridden"] == []


def test_env_example_follows_the_settings_screens():
    import io
    import re

    from dotenv import dotenv_values

    example = (eo._REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    listed = [k.lower() for k in re.findall(r"^# ([A-Z0-9_]+)=", example, re.M)]
    assert len(listed) == len(set(listed))
    assert set(listed) <= set(eo.overridable_fields())

    wizard = (eo._REPO_ROOT / "frontend/src/components/ConfigWizard.tsx").read_text("utf-8")
    nav = re.findall(r"\{ key: '\w+', label: '([^']+)', step: \d \}", wizard)
    screens = [label for label in nav if label != "Import & Export"]
    headings = re.findall(r"^# ===== (.+) =====$", example, re.M)
    assert headings == screens

    uncommented = re.sub(r"^# ([A-Z0-9_]+=)", r"\1", example, flags=re.M)
    values = dotenv_values(stream=io.StringIO(uncommented))
    assert values["NAMING_EPISODE_FORMAT"] == "{show} - S{season:02d}E{episode:02d}"
