"""Non-blocking review Process: POST /jobs/{id}/process + GET /jobs/{id}/operation (SPEC-052)."""

import asyncio
import importlib

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.websocket import manager as ws_manager
from app.database import get_session
from app.main import app
from app.models import DiscJob
from app.models.disc_job import ContentType, JobState
from app.services.review_operation import ReviewOperationRegistry, review_operations
from tests.unit.conftest import _unit_session_factory

jm = importlib.import_module("app.services.job_manager")


async def _seed_job(**kwargs) -> DiscJob:
    defaults = dict(
        drive_id="D:",
        volume_label="TEST_DISC",
        content_type=ContentType.TV,
        state=JobState.REVIEW_NEEDED,
        detected_title="Test Show",
        detected_season=1,
        staging_path="/tmp/staging/job_1",
    )
    defaults.update(kwargs)
    async with _unit_session_factory() as session:
        job = DiscJob(**defaults)
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return job


@pytest.fixture
async def client():
    async def override_get_session():
        async with _unit_session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
async def clean_registry():
    review_operations.reset()
    yield
    # Let any still-running operation task finish so it cannot leak into the next test.
    pending = list(review_operations._tasks)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    review_operations.reset()


@pytest.fixture
def ws_messages(monkeypatch):
    sent: list[dict] = []

    async def _capture(message: dict) -> None:
        sent.append(message)

    monkeypatch.setattr(ws_manager, "broadcast", _capture)
    return sent


@pytest.fixture
def fake_jm(monkeypatch):
    """Stub the job manager's review entry points, recording every call."""
    calls: dict[str, list] = {"batch": [], "process": []}
    gate = {"batch": None, "process": None, "process_error": None}

    async def _batch(job_id, decisions):
        calls["batch"].append((job_id, decisions))
        if gate["batch"] is not None:
            await gate["batch"].wait()

    async def _process(job_id):
        calls["process"].append(job_id)
        if gate["process"] is not None:
            await gate["process"].wait()
        if gate["process_error"] is not None:
            raise gate["process_error"]
        return {"organized": 1, "conflicts": 0, "unresolved": 0}

    monkeypatch.setattr(jm.job_manager, "apply_review_batch", _batch)
    monkeypatch.setattr(jm.job_manager, "process_matched_titles", _process)
    return calls, gate


async def _wait_terminal(client, job_id, operation_id, timeout=5.0) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        r = await client.get(f"/api/jobs/{job_id}/operation", params={"operation_id": operation_id})
        assert r.status_code == 200
        body = r.json()
        if body["status"] in ("succeeded", "failed"):
            return body
        assert loop.time() < deadline, f"operation never finished: {body}"
        await asyncio.sleep(0.01)


async def _wait_stage(client, job_id, stage, timeout=5.0) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        body = (await client.get(f"/api/jobs/{job_id}/operation")).json()
        if body["stage"] == stage:
            return body
        assert loop.time() < deadline, f"never reached {stage}: {body}"
        await asyncio.sleep(0.01)


DECISIONS = [{"title_id": 1, "episode_code": "S01E01"}, {"title_id": 2, "episode_code": "extra"}]


class TestProcessReturnsImmediately:
    async def test_202_before_job_manager_is_awaited(self, client, fake_jm, ws_messages):
        calls, gate = fake_jm
        gate["batch"] = asyncio.Event()  # never set until we say so: awaiting it hangs
        job = await _seed_job()

        r = await asyncio.wait_for(
            client.post(f"/api/jobs/{job.id}/process", json={"decisions": DECISIONS}), timeout=5
        )

        assert r.status_code == 202
        body = r.json()
        assert body["status"] == "running"
        assert body["job_id"] == job.id
        assert body["operation_id"]
        # The batch is still blocked: the response did not wait on it.
        assert not gate["batch"].is_set()
        assert calls["process"] == []

        await _wait_stage(client, job.id, "submitting")
        gate["batch"].set()
        done = await _wait_terminal(client, job.id, body["operation_id"])
        assert done["status"] == "succeeded"
        assert done["decision_count"] == 2
        assert calls["batch"] == [
            (
                job.id,
                [
                    {**d, "edition": None, "conflict_resolution": None, "discard_reason": None}
                    for d in DECISIONS
                ],
            )
        ]
        assert calls["process"] == [job.id]

    async def test_duplicate_while_running_is_409_with_existing_id(
        self, client, fake_jm, ws_messages
    ):
        calls, gate = fake_jm
        gate["batch"] = asyncio.Event()
        job = await _seed_job()

        first = await client.post(f"/api/jobs/{job.id}/process", json={"decisions": DECISIONS})
        second = await client.post(f"/api/jobs/{job.id}/process", json={"decisions": DECISIONS})

        assert first.status_code == 202
        assert second.status_code == 409
        assert second.json()["operation_id"] == first.json()["operation_id"]

        gate["batch"].set()
        await _wait_terminal(client, job.id, first.json()["operation_id"])
        # Exactly one organize ran.
        assert len(calls["batch"]) == 1
        assert calls["process"] == [job.id]

    async def test_completed_job_returns_terminal_snapshot(self, client, fake_jm, ws_messages):
        calls, _ = fake_jm
        job = await _seed_job(state=JobState.COMPLETED)

        r = await client.post(f"/api/jobs/{job.id}/process", json={"decisions": DECISIONS})

        assert r.status_code == 202
        assert r.json()["status"] == "succeeded"
        assert r.json()["stage"] == "done"
        assert calls == {"batch": [], "process": []}

    async def test_job_not_in_review_is_400(self, client, fake_jm, ws_messages):
        job = await _seed_job(state=JobState.RIPPING)
        r = await client.post(f"/api/jobs/{job.id}/process", json={"decisions": DECISIONS})
        assert r.status_code == 400

    async def test_unknown_job_is_404(self, client, fake_jm, ws_messages):
        r = await client.post("/api/jobs/9999/process", json={"decisions": DECISIONS})
        assert r.status_code == 404


class TestOperationRecord:
    async def test_get_reflects_stage_transitions_and_failure_error(
        self, client, fake_jm, ws_messages
    ):
        calls, gate = fake_jm
        gate["process"] = asyncio.Event()
        gate["process_error"] = RuntimeError("destination share went away")
        job = await _seed_job()

        op_id = (
            await client.post(f"/api/jobs/{job.id}/process", json={"decisions": DECISIONS})
        ).json()["operation_id"]
        organizing = await _wait_stage(client, job.id, "organizing")
        assert organizing["status"] == "running"
        assert organizing["finished_at"] is None

        gate["process"].set()
        done = await _wait_terminal(client, job.id, op_id)
        assert done["status"] == "failed"
        assert done["stage"] == "done"
        assert done["error"] == "destination share went away"
        assert done["finished_at"] is not None
        assert done["job_state"] == "review_needed"

    async def test_failed_job_marks_operation_failed_with_job_error(
        self, client, fake_jm, ws_messages, monkeypatch
    ):
        job = await _seed_job()

        async def _process_fails_job(job_id):
            async with _unit_session_factory() as s:
                row = await s.get(DiscJob, job_id)
                row.state = JobState.FAILED
                row.error_message = "Failed to organize files: disk full"
                await s.commit()
            return {}

        monkeypatch.setattr(jm.job_manager, "process_matched_titles", _process_fails_job)
        op_id = (await client.post(f"/api/jobs/{job.id}/process", json={})).json()["operation_id"]
        done = await _wait_terminal(client, job.id, op_id)
        assert done["status"] == "failed"
        assert "disk full" in done["error"]

    async def test_unknown_after_restart(self, client):
        r = await client.get("/api/jobs/123/operation")
        assert r.status_code == 200
        assert r.json()["status"] == "unknown"
        assert r.json()["stage"] == "unknown"

    async def test_ws_operation_progress_is_flat_with_every_key(self, client, fake_jm, ws_messages):
        job = await _seed_job()
        op_id = (
            await client.post(f"/api/jobs/{job.id}/process", json={"decisions": DECISIONS})
        ).json()["operation_id"]
        await _wait_terminal(client, job.id, op_id)

        ops = [m for m in ws_messages if m.get("type") == "operation_progress"]
        assert ops, "no operation_progress broadcast"
        for m in ops:
            assert set(m) == {
                "type",
                "job_id",
                "operation_id",
                "status",
                "stage",
                "message",
                "error",
            }
            assert m["job_id"] == job.id
            assert m["operation_id"] == op_id
        assert [m["stage"] for m in ops] == [
            "submitting",
            "processing",
            "organizing",
            "finalizing",
            "done",
        ]
        assert ops[-1]["status"] == "succeeded"
        assert ops[-1]["error"] is None

    async def test_registry_is_bounded_and_keeps_running_ops(self):
        reg = ReviewOperationRegistry(max_operations=3)
        for i in range(5):
            reg.record_terminal(i, "completed", "done")
        assert len(reg._ops) == 3
        assert reg.get(0) is None
        assert reg.get(4) is not None


class TestMovieSingleTitleRule:
    async def test_multi_decision_movie_batch_is_refused(self, client, fake_jm, ws_messages):
        calls, _ = fake_jm
        job = await _seed_job(content_type=ContentType.MOVIE)
        r = await client.post(
            f"/api/jobs/{job.id}/process",
            json={"decisions": [{"title_id": 1}, {"title_id": 2, "episode_code": "skip"}]},
        )
        assert r.status_code == 422
        assert "single-title" in r.json()["detail"]
        assert calls == {"batch": [], "process": []}
        assert (await client.get(f"/api/jobs/{job.id}/operation")).json()["status"] == "unknown"

    async def test_single_movie_decision_skips_tv_process_sweep(self, client, fake_jm, ws_messages):
        calls, _ = fake_jm
        job = await _seed_job(content_type=ContentType.MOVIE)
        r = await client.post(
            f"/api/jobs/{job.id}/process",
            json={"decisions": [{"title_id": 7, "edition": "Extended"}]},
        )
        assert r.status_code == 202
        await _wait_terminal(client, job.id, r.json()["operation_id"])
        assert len(calls["batch"]) == 1
        assert calls["batch"][0][1][0]["title_id"] == 7
        # process_matched_titles organizes as TV; it must never run for a movie.
        assert calls["process"] == []
