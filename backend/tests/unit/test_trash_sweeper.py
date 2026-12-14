"""Post-rip trailer sweep: moves trailers to _discarded/, never deletes (SPEC-056)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.disc_job import DiscJob, DiscTitle, TitleState
from app.services.trash_sweeper import DISCARDED_SUBDIR, sweep_post_rip_trailers


def _title(tmp_path, idx, seconds):
    f = tmp_path / f"t{idx:02d}.mkv"
    f.write_bytes(b"x" * 10)
    return DiscTitle(
        job_id=1,
        title_index=idx,
        duration_seconds=seconds,
        output_filename=str(f),
        state=TitleState.MATCHED,
    )


async def test_trailer_moved_aside_and_marked(tmp_path):
    feature = _title(tmp_path, 0, 8_000)
    trailer = _title(tmp_path, 1, 150)
    extra = _title(tmp_path, 2, 200)
    verdict = AsyncMock(side_effect=lambda p: "trailer" if p.name == "t01.mkv" else None)
    out = await sweep_post_rip_trailers([feature, trailer, extra], verdict=verdict)
    assert out == [trailer]
    assert not (tmp_path / "t01.mkv").exists()
    assert (tmp_path / DISCARDED_SUBDIR / "t01.mkv").exists()
    assert trailer.state == TitleState.FAILED and trailer.matched_episode == "skip"
    assert json.loads(trailer.match_details)["discard_reason"] == "trailer"
    assert extra.state == TitleState.MATCHED and (tmp_path / "t02.mkv").exists()
    # The longest title (feature) and long titles are never offered to the verdict.
    assert {c.args[0].name for c in verdict.await_args_list} == {"t01.mkv", "t02.mkv"}


async def test_verdict_errors_are_fail_open(tmp_path):
    a, b = _title(tmp_path, 0, 8_000), _title(tmp_path, 1, 150)
    out = await sweep_post_rip_trailers([a, b], verdict=AsyncMock(side_effect=RuntimeError("down")))
    assert out == [] and (tmp_path / "t01.mkv").exists()


# --- JobManager wiring: the sweep only runs with auto_curate is True + an AI provider ---


def _config(auto_curate, ai_api_key="k"):
    return SimpleNamespace(auto_curate=auto_curate, ai_provider="anthropic", ai_api_key=ai_api_key)


@pytest.mark.parametrize(
    ("config", "import_files"),
    [
        (_config(False), False),
        (_config(MagicMock()), False),  # a mocked flag is not an opt-in
        (_config(True, ai_api_key=""), False),  # no provider is not a degraded state (R-1)
        (_config(True), True),  # imports are the user's own files
    ],
)
async def test_sweep_is_gated(monkeypatch, tmp_path, config, import_files):
    from app.services.job_manager import JobManager

    monkeypatch.setattr("app.services.config_service.get_config", AsyncMock(return_value=config))
    sweep = AsyncMock(return_value=[])
    monkeypatch.setattr("app.services.trash_sweeper.sweep_post_rip_trailers", sweep)
    titles = [_title(tmp_path, 0, 8_000), _title(tmp_path, 1, 150)]
    job = DiscJob(id=1, drive_id="E:", volume_label="X")
    out = await JobManager._sweep_trailers_if_curating(
        MagicMock(), job, titles, MagicMock(), import_files=import_files
    )
    assert out == titles
    sweep.assert_not_awaited()


async def test_sweep_runs_when_curating_and_drops_discarded(monkeypatch, tmp_path):
    from app.services.job_manager import JobManager

    monkeypatch.setattr(
        "app.services.config_service.get_config", AsyncMock(return_value=_config(True))
    )
    titles = [_title(tmp_path, 0, 8_000), _title(tmp_path, 1, 150)]
    monkeypatch.setattr(
        "app.services.trash_sweeper.sweep_post_rip_trailers",
        AsyncMock(return_value=[titles[1]]),
    )
    monkeypatch.setattr(
        "app.services.trash_sweeper.make_llm_trailer_verdict", MagicMock(return_value=None)
    )
    broadcast = AsyncMock()
    import sys

    # The package re-exports the singleton under the module's name; take the module.
    jm = sys.modules["app.services.job_manager"]
    monkeypatch.setattr(jm.ws_manager, "broadcast_title_update", broadcast)
    session = MagicMock()
    session.commit = AsyncMock()
    job = DiscJob(id=1, drive_id="E:", volume_label="X", detected_title="Inception")
    out = await JobManager._sweep_trailers_if_curating(
        MagicMock(), job, titles, session, import_files=False
    )
    assert out == [titles[0]]
    session.add.assert_called_once_with(titles[1])
    session.commit.assert_awaited_once()
    broadcast.assert_awaited_once()


async def test_sweep_crash_is_fail_open(monkeypatch, tmp_path):
    """R-1: anything going wrong in the sweep leaves every title in play."""
    from app.services.job_manager import JobManager

    monkeypatch.setattr(
        "app.services.config_service.get_config", AsyncMock(return_value=_config(True))
    )
    monkeypatch.setattr(
        "app.services.trash_sweeper.make_llm_trailer_verdict",
        MagicMock(side_effect=RuntimeError("boom")),
    )
    titles = [_title(tmp_path, 0, 8_000), _title(tmp_path, 1, 150)]
    job = DiscJob(id=1, drive_id="E:", volume_label="X")
    out = await JobManager._sweep_trailers_if_curating(
        MagicMock(), job, titles, MagicMock(), import_files=False
    )
    assert out == titles
