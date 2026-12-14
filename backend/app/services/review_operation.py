"""Non-blocking review Process operations (SPEC-052).

``POST /api/jobs/{id}/review/batch`` and ``/process-matched`` run the organize
inside the request. A Blu-ray title crossing local staging onto a network share
is a ~25 minute copy, so a reverse proxy answers ``504 Gateway Time-out`` while
the copy is still running and will succeed. ``POST /api/jobs/{id}/process``
instead answers ``202`` at once and runs the same proven paths here, in a
background task, recording which stage the work is in.

The registry is in memory and bounded (the last ``MAX_OPERATIONS``): there is
no DB migration, so a backend restart forgets every record and
``GET /api/jobs/{id}/operation`` answers ``status: "unknown"``; the client then
falls back to the job's own state.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Literal

from app import database as _db
from app.core.log_context import with_job_log_context
from app.models import DiscJob
from app.models.disc_job import ContentType, JobState

logger = logging.getLogger(__name__)

MAX_OPERATIONS = 20

OperationStatus = Literal["running", "succeeded", "failed"]
OperationStage = Literal["queued", "submitting", "processing", "organizing", "finalizing", "done"]


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class ReviewOperation:
    """One Process request's lifecycle. Serialized as-is by the GET endpoint."""

    operation_id: str
    job_id: int
    status: str = "running"
    stage: str = "queued"
    message: str = "Queued"
    decision_count: int = 0
    started_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    finished_at: str | None = None
    error: str | None = None
    # The job's state once the operation ended, so the client can tell "done,
    # job completed" from "done, conflicts left the job in review".
    job_state: str | None = None
    result: dict | None = None

    def snapshot(self) -> dict:
        return asdict(self)

    @property
    def terminal(self) -> bool:
        return self.status in ("succeeded", "failed")


def unknown_operation(job_id: int, operation_id: str | None = None) -> dict:
    """What GET answers when no record exists (e.g. after a backend restart)."""
    return {
        "operation_id": operation_id,
        "job_id": job_id,
        "status": "unknown",
        "stage": "unknown",
        "message": "No operation record (the backend may have restarted)",
        "decision_count": 0,
        "started_at": None,
        "updated_at": None,
        "finished_at": None,
        "error": None,
        "job_state": None,
        "result": None,
    }


class ReviewOperationRegistry:
    """Bounded registry of Process operations, at most one running per job."""

    def __init__(self, max_operations: int = MAX_OPERATIONS) -> None:
        self._max = max_operations
        self._ops: OrderedDict[str, ReviewOperation] = OrderedDict()
        # Strong references: asyncio keeps only weak ones to running tasks.
        self._tasks: set[asyncio.Task] = set()

    # --- lookup ---------------------------------------------------------

    def active_for(self, job_id: int) -> ReviewOperation | None:
        for op in reversed(self._ops.values()):
            if op.job_id == job_id and not op.terminal:
                return op
        return None

    def get(self, job_id: int, operation_id: str | None = None) -> ReviewOperation | None:
        if operation_id is not None:
            op = self._ops.get(operation_id)
            return op if op is not None and op.job_id == job_id else None
        for op in reversed(self._ops.values()):
            if op.job_id == job_id:
                return op
        return None

    def reset(self) -> None:
        """Forget every record (tests). Running tasks are left to finish."""
        self._ops.clear()

    # --- creation -------------------------------------------------------

    def _register(self, op: ReviewOperation) -> None:
        self._ops[op.operation_id] = op
        # Evict the oldest finished records first; a running one is never dropped,
        # or its job would lose its one-active-operation guard.
        while len(self._ops) > self._max:
            victim = next((k for k, v in self._ops.items() if v.terminal), None)
            if victim is None:
                break
            del self._ops[victim]

    def record_terminal(self, job_id: int, job_state: str, message: str) -> ReviewOperation:
        """Register an already-finished operation (job completed/organizing at POST)."""
        now = _now()
        op = ReviewOperation(
            operation_id=uuid.uuid4().hex,
            job_id=job_id,
            status="succeeded",
            stage="done",
            message=message,
            started_at=now,
            updated_at=now,
            finished_at=now,
            job_state=job_state,
        )
        self._register(op)
        return op

    def start(self, job_id: int, decisions: list[dict]) -> ReviewOperation:
        """Register a running operation and spawn its task. Never awaits.

        The caller must have checked ``active_for`` first; there is no await
        between that check and this call, so two requests cannot both pass it.
        """
        op = ReviewOperation(
            operation_id=uuid.uuid4().hex,
            job_id=job_id,
            decision_count=len(decisions),
        )
        self._register(op)
        task = asyncio.create_task(with_job_log_context(job_id, self._run(op, list(decisions))))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return op

    # --- execution ------------------------------------------------------

    async def _update(
        self,
        op: ReviewOperation,
        *,
        stage: str | None = None,
        message: str | None = None,
        status: str | None = None,
        error: str | None = None,
    ) -> None:
        if stage is not None:
            op.stage = stage
        if message is not None:
            op.message = message
        if status is not None:
            op.status = status
        if error is not None:
            op.error = error
        op.updated_at = _now()
        if op.terminal and op.finished_at is None:
            op.finished_at = op.updated_at
        try:
            from app.services.job_manager import event_broadcaster

            await event_broadcaster.broadcast_operation_progress(
                op.job_id,
                operation_id=op.operation_id,
                status=op.status,
                stage=op.stage,
                message=op.message,
                error=op.error,
            )
        except Exception:
            # A dead socket must not fail the organize; GET is the backstop.
            logger.warning("operation_progress broadcast failed", exc_info=True)

    @staticmethod
    async def _job_snapshot(job_id: int) -> tuple[JobState | None, ContentType | None, str | None]:
        # A fresh session every time: the request's session closed with the 202.
        async with _db.async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job is None:
                return None, None, None
            return job.state, job.content_type, job.error_message

    async def _run(self, op: ReviewOperation, decisions: list[dict]) -> None:
        from app.services.job_manager import job_manager

        job_id = op.job_id
        try:
            state, content_type, _ = await self._job_snapshot(job_id)
            if state is None:
                raise ValueError("Job not found")

            # (1) Decisions, through the proven batch path. For a movie that path
            # is single-title (SPEC-050): one decision, applied via apply_review;
            # the route already refused a multi-decision movie batch.
            if decisions:
                if state != JobState.REVIEW_NEEDED:
                    raise ValueError("Job is not awaiting review")
                await self._update(
                    op,
                    stage="submitting",
                    message=f"Submitting {len(decisions)} selection(s)",
                )
                await job_manager.apply_review_batch(job_id, decisions)

            # (2) Remaining matched titles. Resolving the last title makes the
            # batch finalize the job inline, so it may already have left review.
            await self._update(op, stage="processing", message="Checking remaining titles")
            state, content_type, _ = await self._job_snapshot(job_id)
            if (
                state == JobState.REVIEW_NEEDED
                and content_type != ContentType.MOVIE  # process_matched_titles is TV-only
            ):
                await self._update(op, stage="organizing", message="Organizing matched titles")
                op.result = await job_manager.process_matched_titles(job_id)

            # (3) Report where the job ended up.
            await self._update(op, stage="finalizing", message="Reading final job state")
            state, _, job_error = await self._job_snapshot(job_id)
            op.job_state = state.value if state is not None else None
            if state == JobState.FAILED:
                await self._update(
                    op,
                    stage="done",
                    status="failed",
                    message="Job failed during organization",
                    error=job_error or "Job failed during organization",
                )
                return
            message = {
                JobState.COMPLETED: "Job completed",
                JobState.ORGANIZING: "Another organize pass is still running",
                JobState.REVIEW_NEEDED: "Processed; some titles still need review",
            }.get(state, "Processed")
            await self._update(op, stage="done", status="succeeded", message=message)
        except ValueError as e:
            logger.warning(f"Process operation {op.operation_id} refused: {e}")
            await self._finish_failed(op, str(e))
        except Exception as e:
            logger.error(f"Process operation {op.operation_id} failed: {e}", exc_info=True)
            await self._finish_failed(op, str(e) or type(e).__name__)

    async def _finish_failed(self, op: ReviewOperation, error: str) -> None:
        try:
            state, _, _ = await self._job_snapshot(op.job_id)
            op.job_state = state.value if state is not None else None
        except Exception:
            logger.warning("Could not read job state after a failed operation", exc_info=True)
        await self._update(
            op, stage="done", status="failed", message="Processing failed", error=error
        )


review_operations = ReviewOperationRegistry()
