"""Every movie organize path that files a video hands it to the encode hook.

TV organization has always called ``encode_hook.after_organize`` once a title's
state is committed. The three movie paths (the rip tail, the single-select review,
and "file as extras") filed untouched masters and never queued an encode. These
tests pin the call on each success branch, the zero-call branches (skip,
FILE_EXISTS, failure, discard), the commit-before-hook ordering, the batch
delegation, and fail-open behaviour.

The hook is always a ``Mock`` (or the real function with the hook disabled): no
ffmpeg ever runs, and every "library" path is a ``tmp_path`` the organizer mock
merely reports.

The SPEC-049 class at the end (``TestMovieEncodeHook``) pins the same contract
from the fork lineage, plus the SPEC-047 guard: a concurrent save that finished
the job during the encode await owns its state.
"""

import asyncio
import importlib
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlmodel import select

from app.api.websocket import manager as ws_manager
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services import encode_hook
from app.services.finalization_coordinator import _movie_encode_targets
from app.services.job_manager import job_manager
from tests.unit import test_movie_review_conflict as _review_conflict
from tests.unit.conftest import _unit_session_factory
from tests.unit.test_movie_review_conflict import (
    _file_exists_result,
    _make_coord,
    _seed_ripped_movie,
)

# Shared pytest fixtures (the session/ws patch is autouse). Bound by assignment
# rather than imported, so test parameters naming them are not F811 shadowing.
_patch_session_and_ws = _review_conflict._patch_session_and_ws
conflict_default = _review_conflict.conflict_default
job_manager_module = _review_conflict.job_manager_module

organizer_module = importlib.import_module("app.core.organizer")
encode_hook_module = importlib.import_module("app.services.encode_hook")


async def _snapshot(job_id: int) -> dict:
    """What a fresh session sees: proves state was committed before the hook ran."""
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, job_id)
        rows = (
            (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
            .scalars()
            .all()
        )
        return {
            "job_state": job.state,
            "titles": {t.id: (t.state, t.organized_to) for t in rows},
        }


@pytest.fixture
def hook(monkeypatch):
    """Patch the shared hook with a Mock that snapshots the DB on every call.

    The hook runs in ``asyncio.to_thread``; the snapshot is scheduled back onto
    the loop the caller passed as ``loop=``, which is idle while it awaits.
    """
    snapshots: list[dict] = []
    state: dict = {"job_id": None}

    def _side_effect(path, *, context=None, loop=None):
        assert isinstance(loop, asyncio.AbstractEventLoop)
        if state["job_id"] is not None:
            fut = asyncio.run_coroutine_threadsafe(_snapshot(state["job_id"]), loop)
            snapshots.append(fut.result(timeout=10))

    m = Mock(side_effect=_side_effect)
    m.snapshots = snapshots
    m.watch = lambda job_id: state.__setitem__("job_id", job_id)
    # The module object is shared: job_manager and finalization_coordinator both
    # call ``encode_hook.after_organize`` through it.
    monkeypatch.setattr(encode_hook_module, "after_organize", m)
    return m


def _paths(hook_mock) -> list[str]:
    return [c.args[0] for c in hook_mock.call_args_list]


def _ctx(hook_mock, path) -> dict:
    for c in hook_mock.call_args_list:
        if c.args[0] == path:
            return c.kwargs["context"]
    raise AssertionError(f"hook not called for {path}")


def _success(main: Path, mapping: dict | None = None) -> dict:
    mapping = mapping or {}
    return {
        "success": True,
        "main_file": main,
        "extras": list(mapping.values()),
        "extras_mapping": mapping,
        "error": None,
    }


async def _load_titles(*ids):
    async with _unit_session_factory() as session:
        return [await session.get(DiscTitle, i) for i in ids]


async def _load_job(job_id):
    async with _unit_session_factory() as session:
        return await session.get(DiscJob, job_id)


# --------------------------------------------------------------------------- #
# Rip tail: JobManager._finalize_ripped_movie
# --------------------------------------------------------------------------- #


async def _finalize(jm, job_id, tmp_path, **kw):
    await jm.job_manager._finalize_ripped_movie(
        job_id, tmp_path, "HAIRSPRAY_DISC1", "Hairspray", **kw
    )


class TestRipTail:
    async def test_feature_and_every_filed_extra_are_queued_after_commit(
        self, tmp_path, monkeypatch, conflict_default, job_manager_module, hook
    ):
        job_id, title_id, extra_id = await _seed_ripped_movie(tmp_path, with_extra=True)
        main = tmp_path / "staging-lib" / "Hairspray (2007).mkv"
        extra_dest = tmp_path / "staging-lib" / "Extras" / "Extra 1.mkv"
        # A file the folder scan swept in with no DiscTitle row behind it.
        orphan_dest = tmp_path / "staging-lib" / "Extras" / "Extra 2.mkv"
        organize = Mock(
            return_value=_success(main, {"title_t01.mkv": extra_dest, "stray_t09.mkv": orphan_dest})
        )
        monkeypatch.setattr(organizer_module.movie_organizer, "organize", organize)
        hook.watch(job_id)

        await _finalize(job_manager_module, job_id, tmp_path)

        assert _paths(hook) == [str(main), str(extra_dest), str(orphan_dest)]
        assert _ctx(hook, str(main))["is_extra"] is False
        assert _ctx(hook, str(main))["content_type"] == "movie"
        assert _ctx(hook, str(main))["duration_seconds"] == 6967
        assert _ctx(hook, str(extra_dest))["is_extra"] is True
        assert _ctx(hook, str(extra_dest))["duration_seconds"] == 900
        # No row: the feature's hint, flagged as an extra.
        assert _ctx(hook, str(orphan_dest))["is_extra"] is True
        assert _ctx(hook, str(orphan_dest))["duration_seconds"] == 6967

        # Title rows were durable when the hook ran; the completion came after.
        first = hook.snapshots[0]
        assert first["titles"][title_id] == (TitleState.COMPLETED, str(main))
        assert first["titles"][extra_id] == (TitleState.COMPLETED, str(extra_dest))
        assert first["job_state"] != JobState.COMPLETED
        assert (await _load_job(job_id)).state == JobState.COMPLETED

    async def test_a_path_reported_twice_is_queued_once(
        self, tmp_path, monkeypatch, conflict_default, job_manager_module, hook
    ):
        job_id, _, _ = await _seed_ripped_movie(tmp_path, with_extra=True)
        main = tmp_path / "lib" / "Hairspray (2007).mkv"
        monkeypatch.setattr(
            organizer_module.movie_organizer,
            "organize",
            Mock(return_value=_success(main, {"title_t01.mkv": main})),
        )

        await _finalize(job_manager_module, job_id, tmp_path)

        assert _paths(hook) == [str(main)]

    async def test_import_branch_through_organize_movie(
        self, tmp_path, monkeypatch, conflict_default, job_manager_module, hook
    ):
        job_id, _, _ = await _seed_ripped_movie(tmp_path, with_extra=True)
        main = tmp_path / "lib" / "Hairspray (2007).mkv"
        extra_dest = tmp_path / "lib" / "Extras" / "Extra 1.mkv"
        organize = Mock(return_value=_success(main, {"title_t01.mkv": extra_dest}))
        monkeypatch.setattr(job_manager_module, "organize_movie", organize)
        folder_scan = Mock(side_effect=AssertionError("library-mode organizer used"))
        monkeypatch.setattr(organizer_module.movie_organizer, "organize", folder_scan)

        await _finalize(job_manager_module, job_id, tmp_path, import_files=True)

        assert organize.called
        assert _paths(hook) == [str(main), str(extra_dest)]

    @pytest.mark.parametrize(
        "result",
        [
            {"success": True, "skipped": True, "main_file": None, "extras_mapping": {}},
            _file_exists_result(),
            {"success": False, "error": "disk full", "main_file": None, "extras_mapping": {}},
        ],
        ids=["skipped", "file_exists", "failed"],
    )
    async def test_no_filed_file_means_no_hook_call(
        self, tmp_path, monkeypatch, conflict_default, job_manager_module, hook, result
    ):
        job_id, _, _ = await _seed_ripped_movie(tmp_path, with_extra=True)
        monkeypatch.setattr(organizer_module.movie_organizer, "organize", Mock(return_value=result))

        await _finalize(job_manager_module, job_id, tmp_path)

        hook.assert_not_called()

    async def test_real_hook_disabled_is_fail_open(
        self, tmp_path, monkeypatch, conflict_default, job_manager_module
    ):
        """The call site relies on after_organize's own fail-open contract."""
        monkeypatch.setenv("ENGRAM_ENCODE_HOOK", "0")
        real = Mock(wraps=encode_hook_module.after_organize)
        monkeypatch.setattr(encode_hook_module, "after_organize", real)
        job_id, _, _ = await _seed_ripped_movie(tmp_path)
        main = tmp_path / "lib" / "Hairspray (2007).mkv"
        monkeypatch.setattr(
            organizer_module.movie_organizer, "organize", Mock(return_value=_success(main))
        )

        await _finalize(job_manager_module, job_id, tmp_path)

        assert real.call_count == 1
        assert (await _load_job(job_id)).state == JobState.COMPLETED


# --------------------------------------------------------------------------- #
# Review: FinalizationCoordinator.apply_review / apply_review_batch
# --------------------------------------------------------------------------- #


async def _seed_review(tmp_path, *, drive_id="/dev/sr0") -> tuple[int, int, int, int]:
    """A movie in review: feature pick, a held kept-extra, and an unselected cut."""
    files = {}
    for name in ("t00.mkv", "t01.mkv", "t02.mkv"):
        files[name] = tmp_path / name
        files[name].write_bytes(b"x")
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id=drive_id,
            volume_label="HAIRSPRAY_DISC1",
            content_type=ContentType.MOVIE,
            state=JobState.REVIEW_NEEDED,
            detected_title="Hairspray",
            tmdb_name="Hairspray",
            tmdb_year=2007,
            staging_path=str(tmp_path),
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        feature = DiscTitle(
            job_id=job.id,
            title_index=0,
            duration_seconds=6967,
            is_selected=True,
            output_filename=str(files["t00.mkv"]),
            state=TitleState.REVIEW,
        )
        kept = DiscTitle(
            job_id=job.id,
            title_index=1,
            duration_seconds=600,
            is_extra=True,
            output_filename=str(files["t01.mkv"]),
            state=TitleState.REVIEW,
        )
        cut = DiscTitle(
            job_id=job.id,
            title_index=2,
            duration_seconds=6900,
            output_filename=str(files["t02.mkv"]),
            state=TitleState.MATCHED,
        )
        session.add_all([feature, kept, cut])
        await session.commit()
        for t in (feature, kept, cut):
            await session.refresh(t)
        return job.id, feature.id, kept.id, cut.id


class TestApplyReview:
    async def test_feature_and_kept_extra_are_queued_after_commit(
        self, tmp_path, monkeypatch, conflict_default, hook
    ):
        job_id, feature_id, kept_id, cut_id = await _seed_review(tmp_path)
        main = tmp_path / "lib" / "Hairspray (2007).mkv"
        extra_dest = tmp_path / "lib" / "Extras" / "Extra 1.mkv"
        monkeypatch.setattr(
            organizer_module.movie_organizer,
            "organize",
            Mock(return_value=_success(main, {"t01.mkv": extra_dest})),
        )
        hook.watch(job_id)

        await _make_coord().apply_review(job_id, feature_id)

        assert _paths(hook) == [str(main), str(extra_dest)]
        assert _ctx(hook, str(main))["is_extra"] is False
        assert _ctx(hook, str(extra_dest))["is_extra"] is True
        assert _ctx(hook, str(extra_dest))["duration_seconds"] == 600
        # Never the deleted, unselected cut.
        assert str(tmp_path / "t02.mkv") not in _paths(hook)
        snap = hook.snapshots[0]
        assert snap["titles"][feature_id][1] == str(main)
        assert snap["titles"][kept_id][1] == str(extra_dest)
        assert snap["job_state"] == JobState.ORGANIZING
        assert (await _load_job(job_id)).state == JobState.COMPLETED

    async def test_import_branch_through_organize_movie(
        self, tmp_path, monkeypatch, conflict_default, hook
    ):
        job_id, feature_id, _, _ = await _seed_review(tmp_path, drive_id="import")
        main = tmp_path / "lib" / "Hairspray (2007).mkv"
        extra_dest = tmp_path / "lib" / "Extras" / "Extra 1.mkv"
        organize = Mock(return_value=_success(main, {"t01.mkv": extra_dest}))
        monkeypatch.setattr(organizer_module, "organize_movie", organize)

        await _make_coord().apply_review(job_id, feature_id)

        assert organize.called
        assert _paths(hook) == [str(main), str(extra_dest)]

    @pytest.mark.parametrize(
        "result",
        [
            {"success": True, "skipped": True, "main_file": None, "extras_mapping": {}},
            _file_exists_result(),
            {"success": False, "error": "disk full", "main_file": None, "extras_mapping": {}},
        ],
        ids=["skipped", "file_exists", "failed"],
    )
    async def test_no_filed_file_means_no_hook_call(
        self, tmp_path, monkeypatch, conflict_default, hook, result
    ):
        job_id, feature_id, _, _ = await _seed_review(tmp_path)
        monkeypatch.setattr(organizer_module.movie_organizer, "organize", Mock(return_value=result))

        await _make_coord().apply_review(job_id, feature_id)

        hook.assert_not_called()

    async def test_discard_never_reaches_the_hook(
        self, tmp_path, monkeypatch, conflict_default, hook
    ):
        job_id, feature_id, _, _ = await _seed_review(tmp_path)
        organize = Mock(side_effect=AssertionError("organized on discard"))
        monkeypatch.setattr(organizer_module.movie_organizer, "organize", organize)

        await _make_coord().apply_review(job_id, feature_id, episode_code="skip")

        hook.assert_not_called()

    async def test_batch_delegates_and_queues_the_feature_once(
        self, tmp_path, monkeypatch, conflict_default, hook
    ):
        job_id, feature_id, _, _ = await _seed_review(tmp_path)
        main = tmp_path / "lib" / "Hairspray (2007).mkv"
        monkeypatch.setattr(
            organizer_module.movie_organizer, "organize", Mock(return_value=_success(main))
        )

        decision = {"title_id": feature_id, "episode_code": None, "edition": None}
        # SPEC-050 (fork lineage): a multi-decision movie batch is refused outright
        # rather than applying the first decision and dropping the rest, so the
        # duplicate never reaches a second encode.
        with pytest.raises(ValueError, match="single-title"):
            await _make_coord().apply_review_batch(job_id, [decision, dict(decision)])
        hook.assert_not_called()
        assert (await _load_job(job_id)).state == JobState.REVIEW_NEEDED

        await _make_coord().apply_review_batch(job_id, [decision])

        assert _paths(hook) == [str(main)]
        assert (await _load_job(job_id)).state == JobState.COMPLETED

    async def test_real_hook_disabled_is_fail_open(self, tmp_path, monkeypatch, conflict_default):
        monkeypatch.setenv("ENGRAM_ENCODE_HOOK", "0")
        real = Mock(wraps=encode_hook_module.after_organize)
        monkeypatch.setattr(encode_hook_module, "after_organize", real)
        job_id, feature_id, _, _ = await _seed_review(tmp_path)
        main = tmp_path / "lib" / "Hairspray (2007).mkv"
        monkeypatch.setattr(
            organizer_module.movie_organizer, "organize", Mock(return_value=_success(main))
        )

        await _make_coord().apply_review(job_id, feature_id)

        assert real.call_count == 1
        assert (await _load_job(job_id)).state == JobState.COMPLETED


# --------------------------------------------------------------------------- #
# File as extras: FinalizationCoordinator.file_movie_as_extras
# --------------------------------------------------------------------------- #


class TestFileMovieAsExtras:
    async def test_every_moved_destination_is_queued_after_commit(
        self, tmp_path, monkeypatch, conflict_default, hook
    ):
        job_id, feature_id, kept_id, cut_id = await _seed_review(tmp_path)
        extras_dir = tmp_path / "lib" / "Hairspray (2007)" / "Extras"
        moved = {
            str(tmp_path / "t00.mkv"): extras_dir / "Extra 1.mkv",
            str(tmp_path / "t01.mkv"): extras_dir / "Extra 2.mkv",
            str(tmp_path / "t02.mkv"): extras_dir / "Extra 3.mkv",
        }
        monkeypatch.setattr(
            organizer_module,
            "organize_movie_extras",
            Mock(
                return_value={
                    "success": True,
                    "extras_dir": extras_dir,
                    "moved": moved,
                    "error": None,
                }
            ),
        )
        hook.watch(job_id)

        count = await _make_coord().file_movie_as_extras(job_id)

        assert count == 3
        assert _paths(hook) == [str(d) for d in moved.values()]
        assert all(c.kwargs["context"]["is_extra"] is True for c in hook.call_args_list)
        assert _ctx(hook, str(extras_dir / "Extra 1.mkv"))["duration_seconds"] == 6967
        snap = hook.snapshots[0]
        assert snap["titles"][feature_id][1] == str(extras_dir / "Extra 1.mkv")
        assert snap["titles"][cut_id][1] == str(extras_dir / "Extra 3.mkv")
        assert snap["job_state"] == JobState.ORGANIZING
        assert (await _load_job(job_id)).state == JobState.COMPLETED

    async def test_partial_failure_queues_only_the_moved_file(
        self, tmp_path, monkeypatch, conflict_default, hook
    ):
        """A later extra failed after the first one landed: the landed one is filed
        and must be encoded; the job still ends FAILED."""
        job_id, feature_id, kept_id, cut_id = await _seed_review(tmp_path)
        extras_dir = tmp_path / "lib" / "Hairspray (2007)" / "Extras"
        dest = extras_dir / "Extra 1.mkv"
        monkeypatch.setattr(
            organizer_module,
            "organize_movie_extras",
            Mock(
                return_value={
                    "success": False,
                    "extras_dir": extras_dir,
                    "moved": {str(tmp_path / "t00.mkv"): dest},
                    "error": "disk full",
                }
            ),
        )
        hook.watch(job_id)

        await _make_coord().file_movie_as_extras(job_id)

        assert _paths(hook) == [str(dest)]
        assert _ctx(hook, str(dest))["is_extra"] is True
        assert _ctx(hook, str(dest))["duration_seconds"] == 6967
        snap = hook.snapshots[0]
        assert snap["titles"][feature_id] == (TitleState.COMPLETED, str(dest))
        assert snap["titles"][kept_id][1] is None and snap["titles"][cut_id][1] is None
        assert snap["job_state"] == JobState.ORGANIZING
        assert (await _load_job(job_id)).state == JobState.FAILED

    async def test_failed_result_with_nothing_moved_means_no_hook_call(
        self, tmp_path, monkeypatch, conflict_default, hook
    ):
        """A config error (no library root) returns success=False with moved={}."""
        job_id, *_ = await _seed_review(tmp_path)
        monkeypatch.setattr(
            organizer_module,
            "organize_movie_extras",
            Mock(
                return_value={
                    "success": False,
                    "extras_dir": None,
                    "moved": {},
                    "error": "Movies library path is not configured",
                }
            ),
        )

        await _make_coord().file_movie_as_extras(job_id)

        hook.assert_not_called()
        assert (await _load_job(job_id)).state == JobState.FAILED

    async def test_crashed_organizer_means_no_hook_call(
        self, tmp_path, monkeypatch, conflict_default, hook
    ):
        job_id, *_ = await _seed_review(tmp_path)
        monkeypatch.setattr(
            organizer_module, "organize_movie_extras", Mock(side_effect=OSError("boom"))
        )

        await _make_coord().file_movie_as_extras(job_id)

        hook.assert_not_called()


# --------------------------------------------------------------------------- #
# The shared target builder
# --------------------------------------------------------------------------- #


class TestMovieEncodeTargets:
    def _job(self):
        return DiscJob(
            drive_id="/dev/sr0",
            volume_label="X",
            content_type=ContentType.MOVIE,
            detected_title="Hairspray",
            tmdb_id=2976,
            tmdb_year=2007,
        )

    def test_no_main_file_and_no_extras_is_empty(self):
        assert _movie_encode_targets(self._job(), None, None, {}, []) == {}

    def test_falsy_destinations_are_dropped_and_duplicates_collapse(self, tmp_path):
        feature = DiscTitle(job_id=1, title_index=0, duration_seconds=100)
        main = tmp_path / "m.mkv"
        targets = _movie_encode_targets(
            self._job(), feature, main, {"a.mkv": None, "b.mkv": main}, [feature]
        )
        assert list(targets) == [str(main)]
        assert targets[str(main)]["tmdb_id"] == 2976


# --------------------------------------------------------------------------- #
# SPEC-049 (fork lineage): rip tail via the module-level job_manager singleton
# --------------------------------------------------------------------------- #

jm_mod = importlib.import_module("app.services.job_manager")

MOVIE = "The Matrix"


@pytest.fixture
def _quiet(monkeypatch):
    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(ws_manager, "broadcast_title_update", _noop)
    monkeypatch.setattr(ws_manager, "broadcast_job_update", _noop)
    monkeypatch.setattr(jm_mod.state_machine, "_on_terminal_callbacks", [])
    monkeypatch.setattr(job_manager, "_send_discord_notification_for_state", _noop)


@pytest.fixture
def hook_calls(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def _hook(final_path, *, context=None, loop=None, forced_class=None):
        calls.append((final_path, {"context": context, "loop": loop}))

    monkeypatch.setattr(encode_hook, "after_organize", _hook)
    return calls


def _organize_returning(monkeypatch, result: dict) -> None:
    monkeypatch.setattr(jm_mod.movie_organizer, "organize", lambda *a, **k: result)


async def _seed(tmp_path) -> tuple[int, int]:
    staged = tmp_path / "title_t00.mkv"
    staged.write_bytes(b"x")
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="/dev/sr0",
            volume_label="THE_MATRIX",
            content_type=ContentType.MOVIE,
            state=JobState.RIPPING,
            detected_title=MOVIE,
            tmdb_name=MOVIE,
            tmdb_id="603",
            tmdb_year=1999,
            staging_path=str(tmp_path),
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        title = DiscTitle(
            job_id=job.id,
            title_index=0,
            duration_seconds=8160,
            is_selected=True,
            output_filename=str(staged),
            state=TitleState.MATCHED,
            video_resolution="1080p",
        )
        session.add(title)
        await session.commit()
        await session.refresh(title)
        return job.id, title.id


async def _spec049_finalize(job_id, tmp_path):
    await job_manager._finalize_ripped_movie(job_id, tmp_path, "THE_MATRIX", MOVIE)
    async with _unit_session_factory() as session:
        return await session.get(DiscJob, job_id)


def _spec049_success(final: str, extras: dict | None = None) -> dict:
    return {
        "success": True,
        "main_file": final,
        "extras": list((extras or {}).values()),
        "extras_mapping": extras or {},
        "error": None,
    }


@pytest.mark.unit
@pytest.mark.usefixtures("_quiet")
class TestMovieEncodeHook:
    async def test_success_calls_hook_once_with_final_path(self, tmp_path, monkeypatch, hook_calls):
        job_id, _ = await _seed(tmp_path)
        final = str(tmp_path / "lib" / "The Matrix (1999)" / "The Matrix (1999).mkv")
        _organize_returning(monkeypatch, _spec049_success(final))

        job = await _spec049_finalize(job_id, tmp_path)

        assert [c[0] for c in hook_calls] == [final]
        ctx = hook_calls[0][1]["context"]
        assert ctx["content_type"] == "movie"
        assert ctx["detected_title"] == MOVIE
        assert str(ctx["tmdb_id"]) == "603"
        assert ctx["tmdb_year"] == 1999
        assert hook_calls[0][1]["loop"] is not None
        assert job.state == JobState.COMPLETED

    async def test_extras_are_encoded_too_like_the_tv_path(self, tmp_path, monkeypatch, hook_calls):
        job_id, _ = await _seed(tmp_path)
        final = str(tmp_path / "lib" / "M (1999)" / "M (1999).mkv")
        extra = str(tmp_path / "lib" / "M (1999)" / "Extras" / "M (1999) - Extra 1.mkv")
        _organize_returning(monkeypatch, _spec049_success(final, {"title_t05.mkv": extra}))

        await _spec049_finalize(job_id, tmp_path)

        assert [c[0] for c in hook_calls] == [final, extra]

    async def test_skip_branch_does_not_call_hook(self, tmp_path, monkeypatch, hook_calls):
        job_id, _ = await _seed(tmp_path)
        _organize_returning(
            monkeypatch,
            {"success": True, "skipped": True, "main_file": None, "extras_mapping": {}},
        )

        job = await _spec049_finalize(job_id, tmp_path)

        assert hook_calls == []
        assert job.state == JobState.COMPLETED

    async def test_file_exists_branch_does_not_call_hook(self, tmp_path, monkeypatch, hook_calls):
        job_id, _ = await _seed(tmp_path)
        _organize_returning(
            monkeypatch,
            {
                "success": False,
                "error": "File already exists: /lib/The Matrix (1999).mkv",
                "error_code": "FILE_EXISTS",
                "main_file": None,
                "extras_mapping": {},
            },
        )

        job = await _spec049_finalize(job_id, tmp_path)

        assert hook_calls == []
        assert job.state == JobState.REVIEW_NEEDED

    async def test_failure_branch_does_not_call_hook(self, tmp_path, monkeypatch, hook_calls):
        job_id, _ = await _seed(tmp_path)
        _organize_returning(
            monkeypatch,
            {"success": False, "error": "disk full", "main_file": None, "extras_mapping": {}},
        )

        job = await _spec049_finalize(job_id, tmp_path)

        assert hook_calls == []
        assert job.state == JobState.FAILED

    async def test_hook_raising_does_not_fail_the_job(self, tmp_path, monkeypatch):
        job_id, title_id = await _seed(tmp_path)
        final = tmp_path / "lib" / "The Matrix (1999).mkv"
        final.parent.mkdir(parents=True)
        final.write_bytes(b"feature")
        _organize_returning(monkeypatch, _spec049_success(str(final)))

        def _boom(*a, **k):
            raise RuntimeError("encoder exploded")

        monkeypatch.setattr(encode_hook, "after_organize", _boom)

        job = await _spec049_finalize(job_id, tmp_path)

        assert job.state == JobState.COMPLETED
        assert job.final_path == str(final)
        assert final.read_bytes() == b"feature"
        async with _unit_session_factory() as session:
            assert (await session.get(DiscTitle, title_id)).state == TitleState.COMPLETED

    async def test_hook_runs_after_title_completed_is_committed(self, tmp_path, monkeypatch):
        """Read the DB from inside the hook: the title must already be durable."""
        job_id, title_id = await _seed(tmp_path)
        final = str(tmp_path / "lib" / "The Matrix (1999).mkv")
        _organize_returning(monkeypatch, _spec049_success(final))
        seen: list[tuple] = []

        async def _read():
            async with _unit_session_factory() as session:
                t = await session.get(DiscTitle, title_id)
                j = await session.get(DiscJob, job_id)
                return t.state, t.organized_to, j.state

        def _hook(final_path, *, context=None, loop=None, forced_class=None):
            seen.append(asyncio.run_coroutine_threadsafe(_read(), loop).result(timeout=10))

        monkeypatch.setattr(encode_hook, "after_organize", _hook)

        job = await _spec049_finalize(job_id, tmp_path)

        # Title committed COMPLETED before the encode; the job completes only after it.
        assert seen == [(TitleState.COMPLETED, final, JobState.ORGANIZING)]
        assert job.state == JobState.COMPLETED

    async def test_concurrent_completion_during_encode_is_not_overwritten(
        self, tmp_path, monkeypatch
    ):
        """SPEC-047 guard: a save that finished the job mid-encode owns its state."""
        job_id, _ = await _seed(tmp_path)
        _organize_returning(monkeypatch, _spec049_success(str(tmp_path / "lib" / "M.mkv")))

        async def _concurrent_save():
            async with _unit_session_factory() as session:
                j = await session.get(DiscJob, job_id)
                j.state = JobState.REVIEW_NEEDED
                j.review_reason = "set by a concurrent save"
                await session.commit()

        def _hook(final_path, *, context=None, loop=None, forced_class=None):
            asyncio.run_coroutine_threadsafe(_concurrent_save(), loop).result(timeout=10)

        monkeypatch.setattr(encode_hook, "after_organize", _hook)

        job = await _spec049_finalize(job_id, tmp_path)

        assert job.state == JobState.REVIEW_NEEDED
        assert job.review_reason == "set by a concurrent save"
