"""auto_curate resolves a held movie review after the grace period (SPEC-057).

always_review parks every movie disc for the principal's confirmation. When nobody
acts for ``auto_curate_review_timeout_minutes`` (default 180), auto_curate applies
the feature the machine already selected. TV review, discs with no selected
feature, and recently touched reviews are never auto-resolved.
"""

import importlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models import DiscJob, JobState
from app.models.app_config import AppConfig
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.job_manager import MOVIE_ALWAYS_REVIEW_REASON, job_manager
from tests.unit.conftest import _unit_session_factory


def _cfg(auto_curate=True, timeout=180):
    return SimpleNamespace(
        auto_curate=auto_curate,
        auto_curate_review_timeout_minutes=timeout,
        watchdog_poll_seconds=60,
    )


async def _seed(
    tmp_path,
    *,
    content_type=ContentType.MOVIE,
    age_minutes=200,
    with_feature=True,
    review_reason=MOVIE_ALWAYS_REVIEW_REASON,
):
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="/dev/sr0",
            volume_label="SOME_MOVIE",
            content_type=content_type,
            state=JobState.REVIEW_NEEDED,
            detected_title="Some Movie",
            staging_path=str(tmp_path),
            review_reason=review_reason,
            updated_at=datetime.now(UTC) - timedelta(minutes=age_minutes),
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)

        feature_file = tmp_path / "title_t00.mkv"
        feature_file.write_bytes(b"x")
        extra_file = tmp_path / "title_t01.mkv"
        extra_file.write_bytes(b"x")
        feature = DiscTitle(
            job_id=job.id,
            title_index=0,
            duration_seconds=6000,
            state=TitleState.MATCHED,
            is_selected=with_feature,
            output_filename=str(feature_file) if with_feature else None,
        )
        extra = DiscTitle(
            job_id=job.id,
            title_index=1,
            duration_seconds=300,
            state=TitleState.REVIEW,
            is_selected=True,
            is_extra=True,
            output_filename=str(extra_file),
        )
        session.add(feature)
        session.add(extra)
        await session.commit()
        await session.refresh(feature)
        return job.id, feature.id


@pytest.fixture
def apply_mock(monkeypatch):
    m = AsyncMock()
    monkeypatch.setattr(job_manager, "apply_review", m)
    return m


def test_config_default_is_three_hours():
    assert AppConfig().auto_curate_review_timeout_minutes == 180


async def test_timeout_ignored_when_auto_curate_off(tmp_path, apply_mock):
    await _seed(tmp_path)
    applied = await job_manager._auto_curate_review_tick(_cfg(auto_curate=False))
    assert applied == []
    apply_mock.assert_not_called()


async def test_recent_review_not_resolved(tmp_path, apply_mock):
    await _seed(tmp_path, age_minutes=30)
    applied = await job_manager._auto_curate_review_tick(_cfg())
    assert applied == []
    apply_mock.assert_not_called()


async def test_stale_movie_review_with_selected_feature_is_applied(tmp_path, apply_mock):
    job_id, feature_id = await _seed(tmp_path)
    applied = await job_manager._auto_curate_review_tick(_cfg())
    assert applied == [job_id]
    apply_mock.assert_awaited_once_with(job_id, feature_id)


async def test_stale_review_without_selected_feature_is_skipped(tmp_path, apply_mock):
    await _seed(tmp_path, with_feature=False)
    applied = await job_manager._auto_curate_review_tick(_cfg())
    assert applied == []
    apply_mock.assert_not_called()


async def test_stale_review_with_missing_feature_file_is_skipped(tmp_path, apply_mock):
    # apply_review re-rips a selected title whose file is gone; never do that unattended.
    await _seed(tmp_path)
    (tmp_path / "title_t00.mkv").unlink()
    applied = await job_manager._auto_curate_review_tick(_cfg())
    assert applied == []
    apply_mock.assert_not_called()


async def test_conflict_or_other_review_reason_is_skipped(tmp_path, apply_mock):
    # Only the always_review hold is auto-resolved; a FILE_EXISTS conflict or an
    # ambiguous-feature review replaces the reason and needs a human.
    await _seed(tmp_path, review_reason="A file with this name already exists")
    applied = await job_manager._auto_curate_review_tick(_cfg())
    assert applied == []
    apply_mock.assert_not_called()


async def test_tv_review_never_auto_resolved(tmp_path, apply_mock):
    await _seed(tmp_path, content_type=ContentType.TV)
    applied = await job_manager._auto_curate_review_tick(_cfg())
    assert applied == []
    apply_mock.assert_not_called()


async def test_review_with_active_operation_is_skipped(tmp_path, apply_mock, monkeypatch):
    job_id, _ = await _seed(tmp_path)
    ops = importlib.import_module("app.services.review_operation").review_operations
    monkeypatch.setattr(ops, "active_for", lambda jid: object() if jid == job_id else None)
    applied = await job_manager._auto_curate_review_tick(_cfg())
    assert applied == []
    apply_mock.assert_not_called()


async def test_one_failure_does_not_stop_the_others(tmp_path, monkeypatch):
    first_dir = tmp_path / "a"
    second_dir = tmp_path / "b"
    first_dir.mkdir()
    second_dir.mkdir()
    first_job, _ = await _seed(first_dir)
    second_job, second_feature = await _seed(second_dir)
    calls = []

    async def _apply(job_id, title_id):
        calls.append(job_id)
        if job_id == first_job:
            raise RuntimeError("boom")

    monkeypatch.setattr(job_manager, "apply_review", _apply)
    applied = await job_manager._auto_curate_review_tick(_cfg())
    assert calls == [first_job, second_job]
    assert applied == [second_job]


async def test_apply_review_touches_updated_at(tmp_path, monkeypatch):
    job_id, feature_id = await _seed(tmp_path, age_minutes=500)
    monkeypatch.setattr(job_manager._finalization, "apply_review", AsyncMock())
    monkeypatch.setattr(job_manager._prewarmer, "cancel_and_wait", AsyncMock())
    before = datetime.now(UTC) - timedelta(minutes=1)
    await job_manager.apply_review(job_id, feature_id)
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, job_id)
    touched = job.updated_at
    if touched.tzinfo is None:
        touched = touched.replace(tzinfo=UTC)
    assert touched >= before


async def test_apply_review_batch_touches_updated_at(tmp_path, monkeypatch):
    job_id, _ = await _seed(tmp_path, age_minutes=500)
    monkeypatch.setattr(job_manager._finalization, "apply_review_batch", AsyncMock())
    monkeypatch.setattr(job_manager._prewarmer, "cancel_and_wait", AsyncMock())
    before = datetime.now(UTC) - timedelta(minutes=1)
    await job_manager.apply_review_batch(job_id, [])
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, job_id)
    touched = job.updated_at
    if touched.tzinfo is None:
        touched = touched.replace(tzinfo=UTC)
    assert touched >= before
