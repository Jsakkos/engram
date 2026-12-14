"""_resolve_movie_feature hands auto_curate to the cut pick (SPEC-056)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.disc_job import DiscJob, DiscTitle


def _config(auto_curate):
    return SimpleNamespace(
        auto_curate=auto_curate, tmdb_api_key=None, analyst_movie_min_duration=80 * 60
    )


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (_config(True), True),
        (_config(False), False),
        (MagicMock(tmdb_api_key=None, analyst_movie_min_duration=80 * 60), False),
    ],
)
async def test_prefer_runtime_cut_only_when_auto_curate_is_true(monkeypatch, config, expected):
    from app.services.job_manager import JobManager

    monkeypatch.setattr("app.services.config_service.get_config", AsyncMock(return_value=config))
    pick = MagicMock(return_value="decision")
    monkeypatch.setattr("app.core.analyst.select_movie_main_feature", pick)
    titles = [
        DiscTitle(job_id=1, title_index=0, duration_seconds=8_000),
        DiscTitle(job_id=1, title_index=1, duration_seconds=9_000),
    ]
    job = DiscJob(id=1, drive_id="E:", volume_label="X")

    assert await JobManager._resolve_movie_feature(MagicMock(), job, titles) == "decision"
    assert pick.call_args.kwargs["prefer_runtime_cut"] is expected
