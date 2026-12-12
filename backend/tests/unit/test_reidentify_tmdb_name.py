"""Re-identify with an explicit TMDB id must keep ``tmdb_name`` in step (#970).

A user corrected "Manchester City - Season 2004/05" (the auto-pick) to
MythBusters by picking a result in the Re-identify modal. That sends an
explicit ``tmdb_id``, and ``re_identify`` set only the id: ``tmdb_name`` kept
the rejected show's name. Retry from staging then carried the stale name and
renamed the show back to "Manchester City" while the poster (keyed on the id)
stayed right.
"""

from unittest.mock import AsyncMock

import pytest

from app.api.websocket import manager as ws_manager
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType
from app.services.identification_coordinator import IdentificationCoordinator
from tests.unit.conftest import _unit_session_factory

_MANCHESTER_ID = 202020
_MYTHBUSTERS_ID = 1428


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(
        "app.services.identification_coordinator.async_session", _unit_session_factory
    )
    monkeypatch.setattr(
        "app.services.identification_coordinator._resolve_year", lambda *a, **k: None
    )

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(ws_manager, "broadcast_job_update", _noop)


@pytest.fixture
def display_names(monkeypatch):
    """Stub the TMDB details lookup; records the (id, type) pairs asked for."""
    calls: list[tuple[int, ContentType]] = []
    names = {_MYTHBUSTERS_ID: "MythBusters"}

    def fake(tmdb_id, content_type):
        calls.append((tmdb_id, content_type))
        return names.get(tmdb_id)

    monkeypatch.setattr("app.services.identification_coordinator._resolve_tmdb_display_name", fake)
    return calls


def _coord() -> IdentificationCoordinator:
    coord = IdentificationCoordinator.__new__(IdentificationCoordinator)
    coord._restart_subtitle_download = AsyncMock()
    coord._cancel_subtitle_download = AsyncMock()
    coord._start_tv_subtitle_prefetch = AsyncMock()
    return coord


async def _seed(tmp_path, **kw) -> int:
    (tmp_path / "title_t00.mkv").write_text("")
    fields = dict(
        drive_id="E:",
        volume_label="MYTHBUSTERS_D5",
        content_type=ContentType.TV,
        state=JobState.REVIEW_NEEDED,
        staging_path=str(tmp_path),
        detected_title="Manchester City - Season 2004/05",
        tmdb_id=_MANCHESTER_ID,
        tmdb_name="Manchester City - Season 2004/05",
    )
    fields.update(kw)
    async with _unit_session_factory() as session:
        job = DiscJob(**fields)
        session.add(job)
        await session.commit()
        return job.id


async def _get(job_id) -> DiscJob:
    async with _unit_session_factory() as session:
        return await session.get(DiscJob, job_id)


@pytest.mark.unit
class TestExplicitTmdbIdUpdatesTmdbName:
    async def test_picked_id_takes_its_tmdb_name(self, tmp_path, display_names):
        job_id = await _seed(tmp_path)

        await _coord().re_identify(job_id, "MythBusters", "tv", season=1, tmdb_id=_MYTHBUSTERS_ID)

        job = await _get(job_id)
        assert job.tmdb_id == _MYTHBUSTERS_ID
        assert job.tmdb_name == "MythBusters"
        assert job.detected_title == "MythBusters"
        assert job.classification_source == "manual_correction"
        assert display_names == [(_MYTHBUSTERS_ID, ContentType.TV)]

    async def test_user_title_is_kept_when_it_differs_from_tmdb(self, tmp_path, display_names):
        """The lookup fills tmdb_name only; the title the user typed stays theirs."""
        job_id = await _seed(tmp_path)

        await _coord().re_identify(
            job_id, "Mythbusters (2004)", "tv", season=1, tmdb_id=_MYTHBUSTERS_ID
        )

        job = await _get(job_id)
        assert job.tmdb_name == "MythBusters"
        assert job.detected_title == "Mythbusters (2004)"

    async def test_failed_lookup_clears_the_stale_name(self, tmp_path, display_names):
        """No name for the new id: the rejected show's name must not survive."""
        job_id = await _seed(tmp_path)

        await _coord().re_identify(job_id, "Some Show", "tv", season=1, tmdb_id=555)

        job = await _get(job_id)
        assert job.tmdb_id == 555
        assert job.tmdb_name is None
        assert job.detected_title == "Some Show"

    async def test_same_id_keeps_its_name_when_lookup_fails(self, tmp_path, display_names):
        """A season-only refinement re-sends the same id; an offline lookup must not
        blank a name that already belongs to that id."""
        job_id = await _seed(
            tmp_path,
            detected_title="Some Show",
            tmdb_id=555,
            tmdb_name="Some Show",
        )

        await _coord().re_identify(job_id, "Some Show", "tv", season=2, tmdb_id=555)

        assert (await _get(job_id)).tmdb_name == "Some Show"

    async def test_movie_pick_looks_up_the_movie_name(self, tmp_path, display_names):
        """A movie correction asks the movie endpoint for the id's title."""
        job_id = await _seed(
            tmp_path,
            content_type=ContentType.MOVIE,
            detected_title="Wrong Movie",
            tmdb_id=777,
            tmdb_name="Wrong Movie",
        )

        await _coord().re_identify(job_id, "MythBusters", "movie", tmdb_id=_MYTHBUSTERS_ID)

        job = await _get(job_id)
        assert job.tmdb_name == "MythBusters"
        assert display_names == [(_MYTHBUSTERS_ID, ContentType.MOVIE)]
