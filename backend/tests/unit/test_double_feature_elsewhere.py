"""What a disc of two films looks like outside the review (#1012)."""

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.discdb_exporter import _derive_title_type
from app.core.discord_notifier import build_template_context
from app.database import get_session
from app.main import app
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.disc_contribution_queue import _derive_assignment
from tests.unit.conftest import _unit_session_factory


def _job(**kw) -> DiscJob:
    return DiscJob(
        drive_id="E:",
        volume_label="ATLANTIS",
        content_type=ContentType.MOVIE,
        state=JobState.COMPLETED,
        detected_title="Atlantis: The Lost Empire",
        **kw,
    )


def _titles(job_id=1) -> list[DiscTitle]:
    filed = {
        "duration_seconds": 5400,
        "state": TitleState.COMPLETED,
        "is_selected": True,
        "job_id": job_id,
    }
    return [
        DiscTitle(title_index=18, organized_to="/a.mkv", **filed),
        DiscTitle(
            title_index=15,
            organized_to="/b.mkv",
            film_title="Milo's Return",
            film_year=2003,
            **filed,
        ),
    ]


def test_exports_never_call_the_second_film_a_cut_of_the_first():
    own, other = _titles()
    assert _derive_title_type(own, ContentType.MOVIE, None) == "MainMovie"
    assert _derive_title_type(other, ContentType.MOVIE, None) is None
    assert _derive_assignment(_job(), own)[0] == "main_movie"
    assert _derive_assignment(_job(), other) == ("discarded", None, None)


def test_discord_names_both_films():
    assert (
        build_template_context(_job(), 1, _titles())["title"]
        == "Atlantis: The Lost Empire, Milo's Return"
    )
    assert build_template_context(_job(), 1)["title"] == "Atlantis: The Lost Empire"


@pytest.fixture
async def client():
    async def _session():
        async with _unit_session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.pop(get_session)


async def test_history_lists_and_finds_the_other_film(client):
    async with _unit_session_factory() as session:
        job, plain = _job(), _job()
        session.add_all([job, plain])
        await session.commit()
        session.add_all(_titles(job.id))
        await session.commit()
        job_id, plain_id = job.id, plain.id

    rows = {r["id"]: r for r in (await client.get("/api/jobs/history")).json()}
    assert rows[job_id]["other_films"] == ["Milo's Return"]
    assert rows[plain_id]["other_films"] == []
    found = (await client.get("/api/jobs/history", params={"q": "milo"})).json()
    assert [r["id"] for r in found] == [job_id]

    detail = (await client.get(f"/api/jobs/{job_id}/detail")).json()
    assert [(t["title_index"], t["film_title"], t["film_year"]) for t in detail["titles"]] == [
        (15, "Milo's Return", 2003),
        (18, None, None),
    ]
