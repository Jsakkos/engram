"""auto_curate skips copyright loops / catalogue trailers before the rip (SPEC-056)."""

import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlmodel import select

from app.api.websocket import manager as ws_manager
from app.core.analyst import TitleInfo
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.identification_coordinator import IdentificationCoordinator
from tests.unit.conftest import _unit_session_factory

config_service_module = importlib.import_module("app.services.config_service")


async def _seed():
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="/dev/sr0",
            volume_label="2001",
            content_type=ContentType.MOVIE,
            state=JobState.IDENTIFYING,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        for idx, secs in ((0, 8_940), (1, 330)):
            session.add(DiscTitle(job_id=job.id, title_index=idx, duration_seconds=secs))
        await session.commit()
        return job.id


def _coord():
    coord = object.__new__(IdentificationCoordinator)
    coord._get_discdb_mappings = lambda job_id: []
    return coord


def _scan():
    return [
        TitleInfo(
            index=0,
            duration_seconds=8_940,
            size_bytes=30_000_000_000,
            chapter_count=30,
            audio_languages=["eng"],
        ),
        TitleInfo(
            index=1,
            duration_seconds=330,
            size_bytes=209_983_488,
            chapter_count=1,
            audio_languages=[],
        ),
    ]


async def _titles(job_id):
    async with _unit_session_factory() as session:
        rows = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id))
        return {t.title_index: t for t in rows.scalars().all()}


async def test_loop_is_skipped_with_reason_when_enabled(monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(
        config_service_module,
        "get_config",
        AsyncMock(return_value=SimpleNamespace(auto_curate=True)),
    )
    job_id = await _seed()
    async with _unit_session_factory() as session:
        await _coord()._skip_trash_titles_before_rip(session, job_id, _scan())
    titles = await _titles(job_id)
    assert titles[1].state == TitleState.SKIPPED and titles[1].is_selected is False
    details = json.loads(titles[1].match_details)
    assert details["discard_reason"] == "copyright_loop" and details["auto_skipped"] is True
    assert titles[0].state == TitleState.PENDING and titles[0].is_selected is True


async def test_nothing_happens_when_disabled(monkeypatch):
    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(
        config_service_module,
        "get_config",
        AsyncMock(return_value=SimpleNamespace(auto_curate=False)),
    )
    job_id = await _seed()
    async with _unit_session_factory() as session:
        await _coord()._skip_trash_titles_before_rip(session, job_id, _scan())
    assert all(t.state == TitleState.PENDING for t in (await _titles(job_id)).values())


async def test_a_mocked_flag_is_not_an_opt_in(monkeypatch):
    """`is True`, not truthiness: a MagicMock config's auto_curate must not skip."""
    from unittest.mock import MagicMock

    monkeypatch.setattr(ws_manager, "broadcast_title_update", AsyncMock())
    monkeypatch.setattr(config_service_module, "get_config", AsyncMock(return_value=MagicMock()))
    job_id = await _seed()
    async with _unit_session_factory() as session:
        await _coord()._skip_trash_titles_before_rip(session, job_id, _scan())
    assert all(t.state == TitleState.PENDING for t in (await _titles(job_id)).values())
