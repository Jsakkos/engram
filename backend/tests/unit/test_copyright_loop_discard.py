"""Review: discard a copyright-loop title with a recorded reason (SPEC-054).

Some discs carry an anti-piracy warning loop (job 41/42, 2001: A Space Odyssey,
title 1, 330 s, no audio). Discard already throws it away; these tests pin the
reason that now rides with it: an allowlisted ``discard_reason`` merged into the
title's ``match_details``, accepted on ``/review``, ``/review/batch`` (and so
``/process``), and a loop that is never filed, not even as an extra.
"""

import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.websocket import manager as ws_manager
from app.database import get_session
from app.main import app
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.finalization_coordinator import FinalizationCoordinator
from app.services.job_state_machine import JobStateMachine
from tests.unit.conftest import _unit_session_factory

jm = importlib.import_module("app.services.job_manager")
fc_module = importlib.import_module("app.services.finalization_coordinator")
config_service_module = importlib.import_module("app.services.config_service")
organizer_module = importlib.import_module("app.core.organizer")

SCORES = {"score": 0.12, "vote_count": 1, "target_votes": 5, "runner_ups": []}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(fc_module, "async_session", _unit_session_factory)

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(ws_manager, "broadcast_job_update", _noop)
    monkeypatch.setattr(ws_manager, "broadcast_title_update", _noop)
    # No Discord/terminal callbacks off the shared state machine.
    monkeypatch.setattr(jm.state_machine, "_on_terminal_callbacks", [])
    monkeypatch.setattr(jm.state_machine, "_on_transition_callbacks", [])
    # The job manager waits on its prewarmer before a review; nothing runs here.
    monkeypatch.setattr(jm.job_manager._prewarmer, "cancel_and_wait", AsyncMock())


@pytest.fixture
async def client():
    async def override_get_session():
        async with _unit_session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _coord() -> FinalizationCoordinator:
    broadcaster = MagicMock()
    broadcaster.broadcast_job_completed = AsyncMock()
    broadcaster.broadcast_job_failed = AsyncMock()
    broadcaster.broadcast_job_state_changed = AsyncMock()
    return FinalizationCoordinator(broadcaster, JobStateMachine(broadcaster))


async def _seed_tv(match_details: str | None = json.dumps(SCORES)) -> tuple[int, int, int]:
    """A TV job in review: the loop (title 1) and one unresolved episode (title 2).

    Title 2 stays unresolved so a decision on title 1 never triggers the
    organize sweep: these tests are about what the decision records.
    """
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="/dev/sr0",
            volume_label="SHOW_S1D1",
            content_type=ContentType.TV,
            state=JobState.REVIEW_NEEDED,
            detected_title="Show",
            detected_season=1,
            staging_path="/tmp/staging/job_tv",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        loop = DiscTitle(
            job_id=job.id,
            title_index=1,
            duration_seconds=330,
            file_size_bytes=209_983_488,
            output_filename="/tmp/staging/job_tv/t01.mkv",
            state=TitleState.REVIEW,
            match_details=match_details,
        )
        other = DiscTitle(
            job_id=job.id,
            title_index=2,
            duration_seconds=1320,
            output_filename="/tmp/staging/job_tv/t02.mkv",
            state=TitleState.REVIEW,
        )
        session.add_all([loop, other])
        await session.commit()
        await session.refresh(loop)
        await session.refresh(other)
        return job.id, loop.id, other.id


async def _title(title_id: int) -> DiscTitle:
    async with _unit_session_factory() as session:
        return await session.get(DiscTitle, title_id)


async def _job(job_id: int) -> DiscJob:
    async with _unit_session_factory() as session:
        return await session.get(DiscJob, job_id)


class TestDiscardWithReason:
    """T1: a Discard with the reason records it beside the score breakdown."""

    async def test_reason_is_merged_and_scores_kept(self, client):
        job_id, loop_id, _ = await _seed_tv()

        r = await client.post(
            f"/api/jobs/{job_id}/review",
            json={"title_id": loop_id, "episode_code": "skip", "discard_reason": "copyright_loop"},
        )

        assert r.status_code == 200, r.text
        loop = await _title(loop_id)
        assert loop.state == TitleState.FAILED
        assert loop.matched_episode == "skip"
        details = json.loads(loop.match_details)
        assert details["discard_reason"] == "copyright_loop"
        for key, value in SCORES.items():
            assert details[key] == value

    @pytest.mark.parametrize("existing", [None, "", "not json", "[1, 2]"])
    async def test_missing_or_unreadable_details_become_just_the_reason(self, client, existing):
        job_id, loop_id, _ = await _seed_tv(match_details=existing)

        r = await client.post(
            f"/api/jobs/{job_id}/review",
            json={"title_id": loop_id, "episode_code": "skip", "discard_reason": "copyright_loop"},
        )

        assert r.status_code == 200, r.text
        loop = await _title(loop_id)
        assert json.loads(loop.match_details) == {"discard_reason": "copyright_loop"}
        assert loop.state == TitleState.FAILED

    async def test_a_later_decision_drops_the_stale_reason(self):
        job_id, loop_id, _ = await _seed_tv()
        coord = _coord()
        await coord.apply_review(job_id, loop_id, "skip", discard_reason="copyright_loop")

        # Re-decided as a plain Discard: it must no longer read as a loop.
        await coord.apply_review(job_id, loop_id, "skip")

        details = json.loads((await _title(loop_id)).match_details)
        assert "discard_reason" not in details
        assert details["score"] == SCORES["score"]


class TestDiscardWithoutReason:
    """T2: plain Discard writes no reason and behaves exactly as before."""

    async def test_no_reason_key_is_written(self, client):
        job_id, loop_id, _ = await _seed_tv()

        r = await client.post(
            f"/api/jobs/{job_id}/review", json={"title_id": loop_id, "episode_code": "skip"}
        )

        assert r.status_code == 200, r.text
        loop = await _title(loop_id)
        assert loop.state == TitleState.FAILED
        assert loop.matched_episode == "skip"
        assert json.loads(loop.match_details) == SCORES


class TestValidation:
    """T3: the reason is an allowlist and only rides on a Discard."""

    @pytest.mark.parametrize(
        "body",
        [
            {"episode_code": "skip", "discard_reason": "boring"},
            {"episode_code": "skip", "discard_reason": "Copyright_Loop"},
            {"episode_code": "skip", "discard_reason": ""},
            {"episode_code": "S01E01", "discard_reason": "copyright_loop"},
            {"episode_code": "extra", "discard_reason": "copyright_loop"},
            {"discard_reason": "copyright_loop"},
        ],
    )
    async def test_single_review_rejects(self, client, body):
        job_id, loop_id, _ = await _seed_tv()

        r = await client.post(f"/api/jobs/{job_id}/review", json={"title_id": loop_id, **body})

        assert r.status_code == 422, r.text
        loop = await _title(loop_id)
        assert loop.state == TitleState.REVIEW
        assert json.loads(loop.match_details) == SCORES

    @pytest.mark.parametrize(
        "decision",
        [
            {"episode_code": "skip", "discard_reason": "anything else"},
            {"episode_code": "S01E02", "discard_reason": "copyright_loop"},
        ],
    )
    async def test_batch_and_process_reject(self, client, decision):
        job_id, loop_id, _ = await _seed_tv()

        for path in ("review/batch", "process"):
            r = await client.post(
                f"/api/jobs/{job_id}/{path}",
                json={"decisions": [{"title_id": loop_id, **decision}]},
            )
            assert r.status_code == 422, (path, r.text)
        assert (await _title(loop_id)).state == TitleState.REVIEW


class TestBatchRecordsReason:
    """T5: a /review/batch decision carries and records the reason."""

    async def test_batch_decision_records_reason(self, client):
        job_id, loop_id, other_id = await _seed_tv()

        r = await client.post(
            f"/api/jobs/{job_id}/review/batch",
            json={
                "decisions": [
                    {
                        "title_id": loop_id,
                        "episode_code": "skip",
                        "discard_reason": "copyright_loop",
                    },
                    {"title_id": other_id, "episode_code": "skip"},
                ]
            },
        )

        assert r.status_code == 200, r.text
        loop = await _title(loop_id)
        other = await _title(other_id)
        assert loop.state == TitleState.FAILED
        assert json.loads(loop.match_details)["discard_reason"] == "copyright_loop"
        assert json.loads(loop.match_details)["score"] == SCORES["score"]
        # The plain Discard beside it records nothing.
        assert other.state == TitleState.FAILED
        assert other.match_details is None

    async def test_tv_loop_is_never_organized(self, client, monkeypatch):
        # Every title discarded: the sweep runs and must not organize the loop.
        job_id, loop_id, other_id = await _seed_tv()
        organize = MagicMock()
        monkeypatch.setattr(organizer_module, "organize_tv_extras", organize)
        monkeypatch.setattr(organizer_module, "organize_tv_episode", organize)
        monkeypatch.setattr(fc_module, "check_library_writable", lambda _root: None)

        r = await client.post(
            f"/api/jobs/{job_id}/review/batch",
            json={
                "decisions": [
                    {
                        "title_id": loop_id,
                        "episode_code": "skip",
                        "discard_reason": "copyright_loop",
                    },
                    {"title_id": other_id, "episode_code": "skip"},
                ]
            },
        )

        assert r.status_code == 200, r.text
        organize.assert_not_called()
        loop = await _title(loop_id)
        assert loop.state == TitleState.FAILED
        assert loop.organized_to is None
        assert not loop.is_extra


# ---------------------------------------------------------------------------
# T4: movies. The real organizer files into a tmp library, so "not in Extras/"
# is checked on disk, not inferred from a mock.
# ---------------------------------------------------------------------------


@pytest.fixture
def movie_env(tmp_path, monkeypatch):
    staging_root = tmp_path / "staging"
    job_dir = staging_root / "job_2001"
    job_dir.mkdir(parents=True)
    library = tmp_path / "library" / "movies"
    library.mkdir(parents=True)
    cfg = SimpleNamespace(
        library_movies_path=str(library),
        library_tv_path=str(tmp_path / "library" / "tv"),
        naming_movie_format="{title} ({year})",
        naming_movie_file_format="",
        staging_path=str(staging_root),
        import_watch_path="",
    )
    monkeypatch.setattr(config_service_module, "get_config_sync", lambda: cfg)

    async def _cfg():
        return SimpleNamespace(conflict_resolution_default="ask", always_review=False)

    monkeypatch.setattr(config_service_module, "get_config", _cfg)
    # Encoding is out of scope; the hook is fail-open and must not run here.
    monkeypatch.setattr(fc_module.encode_hook, "after_organize", lambda *a, **k: None)
    return SimpleNamespace(job_dir=job_dir, library=library)


async def _seed_movie(job_dir, *, feature_details: str | None = None):
    """2001 (1968): the feature (title 0), the 330 s loop (title 1), a held extra."""
    feature = job_dir / "2001_t00.mkv"
    loop = job_dir / "2001_t01.mkv"
    extra = job_dir / "2001_t02.mkv"
    for f in (feature, loop, extra):
        f.write_bytes(b"x" * 16)
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="/dev/sr0",
            volume_label="2001_A_SPACE_ODYSSEY",
            content_type=ContentType.MOVIE,
            state=JobState.REVIEW_NEEDED,
            detected_title="2001: A Space Odyssey",
            tmdb_name="2001: A Space Odyssey",
            tmdb_year=1968,
            staging_path=str(job_dir),
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        rows = [
            DiscTitle(
                job_id=job.id,
                title_index=0,
                duration_seconds=8940,
                is_selected=True,
                output_filename=str(feature),
                state=TitleState.REVIEW,
                match_details=feature_details,
            ),
            DiscTitle(
                job_id=job.id,
                title_index=1,
                duration_seconds=330,
                file_size_bytes=209_983_488,
                output_filename=str(loop),
                state=TitleState.REVIEW,
                match_details=json.dumps(SCORES),
            ),
            # Held for keep/discard under extras_policy "ask" (#773): kept on Select.
            DiscTitle(
                job_id=job.id,
                title_index=2,
                duration_seconds=900,
                is_extra=True,
                output_filename=str(extra),
                state=TitleState.REVIEW,
            ),
        ]
        session.add_all(rows)
        await session.commit()
        for row in rows:
            await session.refresh(row)
        return job.id, rows[0].id, rows[1].id, rows[2].id


def _library_files(library) -> list[str]:
    """Library-relative file paths, always "/"-separated.

    ``Path.relative_to`` yields "\\"-separated strings on Windows, while these
    assertions are written in POSIX form (".../Extras/..."), so normalising here
    keeps one contract for every call site instead of one fix per assertion.
    """
    return sorted(p.relative_to(library).as_posix() for p in library.rglob("*") if p.is_file())


class TestMovieLoopIsNeverFiled:
    """T4: discard the loop alone, then Select the feature through /review."""

    async def test_select_after_loop_discard(self, client, movie_env):
        job_id, feature_id, loop_id, extra_id = await _seed_movie(movie_env.job_dir)

        r = await client.post(
            f"/api/jobs/{job_id}/review",
            json={"title_id": loop_id, "episode_code": "skip", "discard_reason": "copyright_loop"},
        )
        assert r.status_code == 200, r.text
        # A movie discard is terminal for the title, not the job: still in review.
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

        r = await client.post(f"/api/jobs/{job_id}/review", json={"title_id": feature_id})
        assert r.status_code == 200, r.text

        job = await _job(job_id)
        assert job.state == JobState.COMPLETED, job.error_message
        files = _library_files(movie_env.library)
        folder = "2001 A Space Odyssey (1968)"
        assert any(f.startswith(folder) and f.endswith(".mkv") for f in files), files
        # Exactly the feature plus the one held extra; the loop is nowhere.
        extras = [f for f in files if "/Extras/" in f]
        assert len(extras) == 1, files
        assert len(files) == 2, files

        loop = await _title(loop_id)
        assert loop.state == TitleState.FAILED
        assert loop.organized_to is None
        assert not (movie_env.job_dir / "2001_t01.mkv").exists()
        details = json.loads(loop.match_details)
        # The cleanup's marker is added, the reviewer's reason survives it.
        assert details["reason"] == fc_module.UNSELECTED_BY_USER_REASON
        assert details["discard_reason"] == "copyright_loop"

        extra = await _title(extra_id)
        assert extra.state == TitleState.COMPLETED
        assert extra.organized_to and "/Extras/" in extra.organized_to.replace("\\", "/")

    async def test_conflict_answer_does_not_sweep_the_loop_into_extras(self, client, movie_env):
        # The feature is parked on a library conflict (rip-end FILE_EXISTS): its
        # resolve skips the unselected cleanup and the folder scan files every
        # other rip as an Extra. A copyright-loop discard must not ride along.
        job_id, feature_id, loop_id, extra_id = await _seed_movie(
            movie_env.job_dir,
            feature_details=json.dumps({"error": "file_exists", "message": "exists"}),
        )

        r = await client.post(
            f"/api/jobs/{job_id}/review",
            json={"title_id": loop_id, "episode_code": "skip", "discard_reason": "copyright_loop"},
        )
        assert r.status_code == 200, r.text
        r = await client.post(
            f"/api/jobs/{job_id}/review",
            json={"title_id": feature_id, "conflict_resolution": "overwrite"},
        )
        assert r.status_code == 200, r.text

        assert (await _job(job_id)).state == JobState.COMPLETED
        files = _library_files(movie_env.library)
        assert len([f for f in files if "/Extras/" in f]) == 1, files
        loop = await _title(loop_id)
        assert loop.state == TitleState.FAILED
        assert loop.organized_to is None
        assert json.loads(loop.match_details)["discard_reason"] == "copyright_loop"

    async def test_movie_batch_with_loop_and_feature_is_refused(self, client, movie_env):
        # Movies stay single-title: the loop discard never rides beside the feature.
        job_id, feature_id, loop_id, _ = await _seed_movie(movie_env.job_dir)

        r = await client.post(
            f"/api/jobs/{job_id}/review/batch",
            json={
                "decisions": [
                    {
                        "title_id": loop_id,
                        "episode_code": "skip",
                        "discard_reason": "copyright_loop",
                    },
                    {"title_id": feature_id},
                ]
            },
        )

        assert r.status_code == 422
        assert (await _title(loop_id)).state == TitleState.REVIEW
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
