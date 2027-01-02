"""Upgrading with an AI provider selected that this version no longer offers.

Only one AI key is stored and nothing records whose it is, so the guarantee
these tests protect is that the retired provider's key is gone before another
provider can be chosen.
"""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import app.database as db_mod
from app.api.routes import require_localhost_or_lan
from app.core.ai_client import KNOWN_PROVIDERS, RETIRED_PROVIDERS, complete_json
from app.main import app
from app.models.app_config import AppConfig
from app.services import config_transfer as ct
from app.services.config_service import get_config
from tests.unit.conftest import _unit_engine, _unit_session_factory

OLD_KEY = "sk-tr-old"
UPGRADED = {
    "ai_provider": "trustedrouter",
    "ai_api_key": OLD_KEY,
    "ai_model": "vendor/some-model",
    "ai_identification_enabled": True,
    "ai_episode_matching_enabled": True,
    "tmdb_api_key": "tmdb-token",
}


async def _seed(**fields) -> None:
    async with _unit_session_factory() as session:
        session.add(AppConfig(**fields))
        await session.commit()


@pytest.fixture
async def client():
    app.dependency_overrides[require_localhost_or_lan] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as ac:
        yield ac
    app.dependency_overrides.pop(require_localhost_or_lan, None)


def _file(**settings) -> dict:
    return {"format": "engram-settings", "schema_version": 1, "settings": settings}


def test_retired_providers_are_not_offered():
    assert not RETIRED_PROVIDERS & KNOWN_PROVIDERS


class TestReset:
    async def test_clears_provider_key_and_model_only(self):
        await _seed(**UPGRADED)
        await db_mod._reset_retired_ai_provider(_unit_engine)

        config = await get_config()
        assert (config.ai_provider, config.ai_api_key, config.ai_model) == ("", "", "")
        # The features stay on, which is what makes the UI ask for a provider.
        assert config.ai_identification_enabled is True
        assert config.ai_episode_matching_enabled is True
        assert config.tmdb_api_key == "tmdb-token"

    @pytest.mark.parametrize("provider", sorted(KNOWN_PROVIDERS))
    async def test_leaves_every_other_provider_alone(self, provider):
        await _seed(ai_provider=provider, ai_api_key="sk-keep", ai_model="m")
        await db_mod._reset_retired_ai_provider(_unit_engine)

        config = await get_config()
        assert (config.ai_provider, config.ai_api_key, config.ai_model) == (
            provider,
            "sk-keep",
            "m",
        )

    async def test_init_db_runs_it_without_alembic(self, monkeypatch):
        """Frozen builds ship no alembic.ini, so init_db itself must do this."""
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SQLModel.metadata.create_all)
                await conn.execute(AppConfig.__table__.insert().values(**_row(UPGRADED)))
            monkeypatch.setattr(db_mod, "engine", engine)
            monkeypatch.setattr(db_mod, "_run_alembic_upgrade", lambda: None)
            monkeypatch.setattr(db_mod, "backup_before_migrate", lambda *a, **k: None)
            monkeypatch.setattr(db_mod, "mark_startup_complete", lambda *a, **k: None)

            await db_mod.init_db()

            async with engine.connect() as conn:
                table = AppConfig.__table__
                row = (await conn.execute(select(table.c.ai_provider, table.c.ai_api_key))).one()
            assert tuple(row) == ("", "")
        finally:
            await engine.dispose()


def _row(fields: dict) -> dict:
    return AppConfig(**fields).model_dump(exclude={"id"})


class TestAfterTheUpgrade:
    async def test_choosing_another_provider_without_a_key_has_no_key(self, client):
        """A blank key on save keeps the stored one, so nothing may be stored."""
        await _seed(**UPGRADED)
        await db_mod._reset_retired_ai_provider(_unit_engine)

        resp = await client.put("/api/config", json={"ai_provider": "openrouter"})
        assert resp.status_code == 200
        config = await get_config()
        assert (config.ai_provider, config.ai_api_key) == ("openrouter", "")

        with patch("app.core.ai_client.complete_json", new=AsyncMock()) as call:
            resp = await client.post("/api/validate/ai", json={"provider": "openrouter"})
        assert resp.json()["valid"] is False
        call.assert_not_awaited()

    async def test_other_settings_still_save(self, client):
        """The Settings form always sends ai_provider, blank included."""
        await _seed(**UPGRADED)
        await db_mod._reset_retired_ai_provider(_unit_engine)

        resp = await client.put("/api/config", json={"ai_provider": "", "extras_policy": "skip"})
        assert resp.status_code == 200
        assert (await get_config()).extras_policy == "skip"

    async def test_put_refuses_the_retired_provider(self, client):
        """A browser tab left open across the upgrade still offers it."""
        await _seed(ai_provider="openai", ai_api_key="sk-keep")
        resp = await client.put(
            "/api/config", json={"ai_provider": "trustedrouter", "ai_api_key": OLD_KEY}
        )
        assert resp.status_code == 422
        assert "Choose one of" in resp.json()["detail"]
        config = await get_config()
        assert (config.ai_provider, config.ai_api_key) == ("openai", "sk-keep")

    async def test_test_connection_sends_nothing(self, client):
        with patch("app.core.ai_client.httpx.AsyncClient") as http:
            resp = await client.post(
                "/api/validate/ai", json={"provider": "trustedrouter", "api_key": OLD_KEY}
            )
        assert resp.json()["valid"] is False
        assert "Choose another provider" in resp.json()["error"]
        http.assert_not_called()

    @pytest.mark.parametrize("provider", ["", "trustedrouter"])
    async def test_matching_and_title_resolution_send_nothing(self, provider):
        """Both go through complete_json; neither crashes nor reaches a host."""
        with patch("app.core.ai_client.httpx.AsyncClient") as http:
            result = await complete_json(
                prompt="x", schema=None, provider=provider, api_key=OLD_KEY, raise_on_error=True
            )
        assert result is None
        http.assert_not_called()


class TestSettingsFile:
    FILE = _file(
        ai_provider="trustedrouter",
        ai_api_key=OLD_KEY,
        ai_model="vendor/some-model",
        extras_policy="skip",
    )

    async def test_preview_refuses_the_provider_with_its_key_and_model(self):
        await _seed(ai_provider="openai", ai_api_key="sk-keep")
        rows = {f["key"]: f for f in (await ct.preview_import(self.FILE))["fields"]}
        for key in ("ai_provider", "ai_api_key", "ai_model"):
            assert rows[key]["status"] == "invalid"
            assert rows[key]["selected"] is False
            assert rows[key]["error"]
        assert rows["extras_policy"]["selected"] is True

    @pytest.mark.parametrize("key", ["ai_provider", "ai_api_key", "ai_model"])
    async def test_apply_refuses_each_of_them_alone(self, key):
        """The key by itself would be stored beside this install's provider."""
        await _seed(ai_provider="openai", ai_api_key="sk-keep")
        with pytest.raises(ct.ImportRejected):
            await ct.apply_import(self.FILE, [key])
        config = await get_config()
        assert (config.ai_provider, config.ai_api_key) == ("openai", "sk-keep")

    async def test_the_rest_of_the_file_applies(self):
        await _seed(ai_provider="openai", ai_api_key="sk-keep")
        assert await ct.apply_import(self.FILE, ["extras_policy"]) == ["extras_policy"]

    async def test_a_blank_provider_does_not_unset_the_chosen_one(self):
        await _seed(ai_provider="openai", ai_api_key="sk-keep")
        preview = await ct.preview_import(_file(ai_provider=""))
        assert preview["fields"] == []

    async def test_a_supported_provider_still_imports_with_its_key(self):
        await _seed()
        data = _file(ai_provider="gemini", ai_api_key="AIza-new")
        await ct.apply_import(data, ["ai_provider", "ai_api_key"])
        config = await get_config()
        assert (config.ai_provider, config.ai_api_key) == ("gemini", "AIza-new")
