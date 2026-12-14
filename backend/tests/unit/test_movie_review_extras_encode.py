# Fixtures (cfg, _patch_session_and_ws, job_manager_module) are imported from
# sibling test modules, which pyflakes reads as unused / redefined.
# ruff: noqa: F401, F811
"""SPEC-050: the movie review and file-as-extras paths reach the encode hook,
and a multi-decision movie batch is refused instead of silently half-applied.

SPEC-049 wired ``encode_hook.after_organize`` into ``_finalize_ripped_movie``.
``apply_review`` (the review page's Select) and ``_file_movie_as_extras_locked``
still filed movies and completed the job without it. These pin both: once per
file written, only on a real success, after the title state is durable,
fail-open, and guarded against a concurrent save during the encode await.
"""

import asyncio
import importlib
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.models import DiscJob, JobState
from app.models.disc_job import DiscTitle, TitleState
from app.services import encode_hook
from tests.unit.conftest import _unit_session_factory
from tests.unit.test_movie_bonus_disc import _job, _library_cfg, _seed, _titles, cfg
from tests.unit.test_movie_review_conflict import (
    _make_coord,
    _patch_session_and_ws,
    job_manager_module,
)

organizer_module = importlib.import_module("app.core.organizer")

FEATURE_MIN = 136.0
EXTRA_MIN = 2.5


@pytest.fixture
def hook_calls(monkeypatch):
    calls: list[tuple[str, dict | None]] = []

    def _hook(final_path, *, context=None, loop=None, forced_class=None):
        assert loop is not None
        calls.append((final_path, context))

    monkeypatch.setattr(encode_hook, "after_organize", _hook)
    return calls


def _organize_returning(monkeypatch, result: dict) -> Mock:
    organize = Mock(return_value=result)
    monkeypatch.setattr(organizer_module.movie_organizer, "organize", organize)
    return organize


def _success(main, extras: dict | None = None) -> dict:
    return {
        "success": True,
        "main_file": main,
        "extras": list((extras or {}).values()),
        "extras_mapping": extras or {},
        "error": None,
    }


async def _seed_review_feature_and_extra(tmp_path):
    """Feature (t00) in review plus one held extra (t05), as extras_policy "ask" leaves it."""
    return await _seed(
        tmp_path,
        state=JobState.REVIEW_NEEDED,
        specs=[
            (0, FEATURE_MIN, 3000, TitleState.REVIEW, False, True),
            (5, EXTRA_MIN, 100, TitleState.REVIEW, True, False),
        ],
    )


async def _seed_matrix(tmp_path):
    """The SPEC-050 disc: the feature twice, then three short featurettes."""
    return await _seed(
        tmp_path,
        state=JobState.REVIEW_NEEDED,
        specs=[
            (0, FEATURE_MIN, 3000, TitleState.REVIEW, False, True),
            (1, FEATURE_MIN, 2990, TitleState.REVIEW, False, False),
            (2, 2.15, 100, TitleState.REVIEW, True, False),
            (3, 2.53, 110, TitleState.REVIEW, True, False),
            (4, 2.57, 120, TitleState.REVIEW, True, False),
        ],
    )


@pytest.mark.unit
class TestApplyReviewEncodes:
    async def test_select_encodes_feature_and_each_extra_written(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        hook_calls,
    ):
        job_id, ids = await _seed_review_feature_and_extra(tmp_path)
        main = tmp_path / "lib" / "The Dark Knight (2008).mkv"
        extra = tmp_path / "lib" / "Extras" / "Extra 1.mkv"
        _organize_returning(monkeypatch, _success(main, {"BONUS_t05.mkv": extra}))

        await _make_coord().apply_review(job_id, ids[0])

        assert [c[0] for c in hook_calls] == [str(main), str(extra)]
        feature_ctx, extra_ctx = hook_calls[0][1], hook_calls[1][1]
        assert feature_ctx["content_type"] == "movie" and feature_ctx["is_extra"] is False
        assert extra_ctx["is_extra"] is True
        assert (await _job(job_id)).state == JobState.COMPLETED

    async def test_discard_does_not_encode(self, tmp_path, monkeypatch, cfg, hook_calls):
        job_id, ids = await _seed_review_feature_and_extra(tmp_path)
        organize = _organize_returning(monkeypatch, _success(tmp_path / "x.mkv"))

        await _make_coord().apply_review(job_id, ids[0], episode_code="skip")

        assert hook_calls == []
        organize.assert_not_called()
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

    async def test_keep_library_copy_skip_does_not_encode(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        hook_calls,
    ):
        job_id, ids = await _seed_review_feature_and_extra(tmp_path)
        _organize_returning(
            monkeypatch,
            {"success": True, "skipped": True, "main_file": None, "extras_mapping": {}},
        )

        await _make_coord().apply_review(job_id, ids[0], conflict_resolution="skip")

        assert hook_calls == []
        assert (await _job(job_id)).state == JobState.COMPLETED

    async def test_file_exists_and_failure_do_not_encode(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        hook_calls,
    ):
        job_id, ids = await _seed_review_feature_and_extra(tmp_path)
        _organize_returning(
            monkeypatch,
            {
                "success": False,
                "error": "File already exists",
                "error_code": "FILE_EXISTS",
                "main_file": None,
                "extras_mapping": {},
            },
        )
        await _make_coord().apply_review(job_id, ids[0])
        assert hook_calls == []
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED

        (tmp_path / "b").mkdir()
        job_id, ids = await _seed_review_feature_and_extra(tmp_path / "b")
        _organize_returning(
            monkeypatch,
            {"success": False, "error": "disk full", "main_file": None, "extras_mapping": {}},
        )
        await _make_coord().apply_review(job_id, ids[0])
        assert hook_calls == []
        assert (await _job(job_id)).state == JobState.FAILED

    async def test_hook_raising_still_completes_and_leaves_files(
        self,
        tmp_path,
        monkeypatch,
        cfg,
    ):
        job_id, ids = await _seed_review_feature_and_extra(tmp_path)
        main = tmp_path / "lib" / "M.mkv"
        main.parent.mkdir(parents=True)
        main.write_bytes(b"feature")
        _organize_returning(monkeypatch, _success(main))

        def _boom(*a, **k):
            raise RuntimeError("encoder exploded")

        monkeypatch.setattr(encode_hook, "after_organize", _boom)

        await _make_coord().apply_review(job_id, ids[0])

        job = await _job(job_id)
        assert job.state == JobState.COMPLETED and job.final_path == str(main)
        assert main.read_bytes() == b"feature"
        assert (await _titles(ids))[0].state == TitleState.COMPLETED

    async def test_encode_runs_after_title_completed_is_committed(
        self,
        tmp_path,
        monkeypatch,
        cfg,
    ):
        job_id, ids = await _seed_review_feature_and_extra(tmp_path)
        main = tmp_path / "lib" / "M.mkv"
        _organize_returning(monkeypatch, _success(main))
        seen: list[tuple] = []

        async def _read():
            async with _unit_session_factory() as session:
                t = await session.get(DiscTitle, ids[0])
                j = await session.get(DiscJob, job_id)
                return t.state, t.organized_to, j.state

        def _hook(final_path, *, context=None, loop=None, forced_class=None):
            seen.append(asyncio.run_coroutine_threadsafe(_read(), loop).result(timeout=10))

        monkeypatch.setattr(encode_hook, "after_organize", _hook)

        await _make_coord().apply_review(job_id, ids[0])

        assert seen == [(TitleState.COMPLETED, str(main), JobState.ORGANIZING)]
        assert (await _job(job_id)).state == JobState.COMPLETED

    async def test_concurrent_save_during_encode_is_not_overwritten(
        self,
        tmp_path,
        monkeypatch,
        cfg,
    ):
        job_id, ids = await _seed_review_feature_and_extra(tmp_path)
        _organize_returning(monkeypatch, _success(tmp_path / "lib" / "M.mkv"))

        async def _concurrent_save():
            async with _unit_session_factory() as session:
                j = await session.get(DiscJob, job_id)
                j.state = JobState.REVIEW_NEEDED
                j.review_reason = "set by a concurrent save"
                await session.commit()

        def _hook(final_path, *, context=None, loop=None, forced_class=None):
            asyncio.run_coroutine_threadsafe(_concurrent_save(), loop).result(timeout=10)

        monkeypatch.setattr(encode_hook, "after_organize", _hook)

        await _make_coord().apply_review(job_id, ids[0])

        job = await _job(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert job.review_reason == "set by a concurrent save"


@pytest.mark.unit
class TestFileAsExtrasEncodes:
    async def test_each_moved_extra_is_encoded_once(self, tmp_path, cfg, hook_calls):
        job_id, ids = await _seed_matrix(tmp_path)
        library = tmp_path / "lib"
        extras_dir = library / "The Dark Knight (2008)" / "Extras"

        with _library_cfg(library):
            count = await _make_coord().file_movie_as_extras(job_id)

        assert count == 5
        assert [c[0] for c in hook_calls] == [
            str(extras_dir / f"Extra {n}.mkv") for n in range(1, 6)
        ]
        assert all(c[1]["is_extra"] is True for c in hook_calls)
        assert (await _job(job_id)).state == JobState.COMPLETED

    async def test_a_title_missing_from_moved_is_not_encoded(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        hook_calls,
    ):
        job_id, ids = await _seed(
            tmp_path,
            state=JobState.REVIEW_NEEDED,
            specs=[
                (2, 2.15, 100, TitleState.REVIEW, True, False),
                (3, 2.53, 110, TitleState.REVIEW, True, False),
            ],
        )
        dest = tmp_path / "lib" / "Extras" / "Extra 1.mkv"
        monkeypatch.setattr(
            organizer_module,
            "organize_movie_extras",
            lambda *a, **k: {
                "success": True,
                "extras_dir": dest.parent,
                "moved": {str(tmp_path / "BONUS_t02.mkv"): dest},
                "error": None,
            },
        )

        await _make_coord().file_movie_as_extras(job_id)

        assert [c[0] for c in hook_calls] == [str(dest)]
        moved, unmoved = await _titles(ids)
        assert moved.state == TitleState.COMPLETED
        assert unmoved.state != TitleState.COMPLETED

    async def test_a_failed_move_fails_the_job_and_encodes_nothing(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        hook_calls,
    ):
        job_id, _ = await _seed(
            tmp_path,
            state=JobState.REVIEW_NEEDED,
            specs=[
                (2, 2.15, 100, TitleState.REVIEW, True, False),
                (3, 2.53, 110, TitleState.REVIEW, True, False),
            ],
        )
        real_move = organizer_module.move_media_file

        def move(src, dest, **kw):
            if src.name == "BONUS_t03.mkv":
                raise OSError("disk full")
            return real_move(src, dest, **kw)

        monkeypatch.setattr(organizer_module, "move_media_file", move)

        with _library_cfg(tmp_path / "lib"):
            await _make_coord().file_movie_as_extras(job_id)

        # The failed move is never encoded. The sibling that did land is filed in
        # the library and a retry skips COMPLETED titles, so it is encoded now or
        # never (upstream's rule, kept on merge); the job still ends FAILED.
        assert not any("BONUS_t03" in c[0] or c[0].endswith("Extra 2.mkv") for c in hook_calls)
        assert len(hook_calls) == 1
        assert hook_calls[0][0].endswith("Extra 1.mkv")
        assert (await _job(job_id)).state == JobState.FAILED

    async def test_hook_raising_still_completes_and_leaves_files(
        self,
        tmp_path,
        monkeypatch,
        cfg,
    ):
        job_id, ids = await _seed_matrix(tmp_path)

        def _boom(*a, **k):
            raise RuntimeError("encoder exploded")

        monkeypatch.setattr(encode_hook, "after_organize", _boom)
        library = tmp_path / "lib"

        with _library_cfg(library):
            await _make_coord().file_movie_as_extras(job_id)

        assert (await _job(job_id)).state == JobState.COMPLETED
        for t in await _titles(ids):
            assert t.state == TitleState.COMPLETED
            assert t.organized_to and Path(t.organized_to).exists()

    async def test_encode_runs_after_titles_are_committed_and_guards_completion(
        self,
        tmp_path,
        monkeypatch,
        cfg,
    ):
        job_id, ids = await _seed(
            tmp_path,
            state=JobState.REVIEW_NEEDED,
            specs=[(2, 2.15, 100, TitleState.REVIEW, True, False)],
        )
        seen: list[tuple] = []

        async def _read_then_finish_elsewhere():
            async with _unit_session_factory() as session:
                t = await session.get(DiscTitle, ids[0])
                j = await session.get(DiscJob, job_id)
                seen.append((t.state, t.organized_to is not None, j.state))
                j.state = JobState.REVIEW_NEEDED
                j.review_reason = "set by a concurrent save"
                await session.commit()

        def _hook(final_path, *, context=None, loop=None, forced_class=None):
            asyncio.run_coroutine_threadsafe(_read_then_finish_elsewhere(), loop).result(timeout=10)

        monkeypatch.setattr(encode_hook, "after_organize", _hook)

        with _library_cfg(tmp_path / "lib"):
            count = await _make_coord().file_movie_as_extras(job_id)

        assert count == 1
        assert seen == [(TitleState.COMPLETED, True, JobState.ORGANIZING)]
        job = await _job(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert job.review_reason == "set by a concurrent save"


@pytest.mark.unit
class TestMovieBatchIsSingleTitle:
    async def test_two_decisions_are_refused_naming_file_as_extras(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        hook_calls,
    ):
        job_id, ids = await _seed_matrix(tmp_path)
        organize = _organize_returning(monkeypatch, _success(tmp_path / "x.mkv"))

        with pytest.raises(ValueError, match="file-as-extras"):
            await _make_coord().apply_review_batch(
                job_id,
                [
                    {"title_id": ids[0], "episode_code": "skip"},
                    {"title_id": ids[2], "episode_code": "extra"},
                ],
            )

        # Nothing applied: no title touched, nothing filed, still in review.
        organize.assert_not_called()
        assert hook_calls == []
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
        for t in await _titles(ids):
            assert t.state == TitleState.REVIEW and t.matched_episode is None
            assert (tmp_path / f"BONUS_t{t.title_index:02d}.mkv").exists()

    async def test_a_single_decision_still_selects_and_files(
        self,
        tmp_path,
        monkeypatch,
        cfg,
        hook_calls,
    ):
        job_id, ids = await _seed_review_feature_and_extra(tmp_path)
        main = tmp_path / "lib" / "M.mkv"
        organize = _organize_returning(monkeypatch, _success(main))

        await _make_coord().apply_review_batch(job_id, [{"title_id": ids[0]}])

        assert organize.call_args.args[0] == tmp_path / "BONUS_t00.mkv"
        assert [c[0] for c in hook_calls] == [str(main)]
        job = await _job(job_id)
        assert job.state == JobState.COMPLETED and job.final_path == str(main)


@pytest.mark.unit
class TestExtrasOnlySequence:
    """The supported "keep the extras, not the feature" flow, at the service layer."""

    async def test_discard_features_then_file_as_extras(self, tmp_path, cfg, hook_calls):
        job_id, ids = await _seed_matrix(tmp_path)
        coord = _make_coord()
        feature_files = [tmp_path / "BONUS_t00.mkv", tmp_path / "BONUS_t01.mkv"]

        for feature_id in ids[:2]:
            await coord.apply_review(job_id, feature_id, episode_code="skip")
        assert (await _job(job_id)).state == JobState.REVIEW_NEEDED
        assert hook_calls == []

        library = tmp_path / "lib"
        extras_dir = library / "The Dark Knight (2008)" / "Extras"
        with _library_cfg(library):
            count = await coord.file_movie_as_extras(job_id)

        assert count == 3
        f0, f1, e2, e3, e4 = await _titles(ids)
        for t in (f0, f1):
            assert t.state == TitleState.FAILED and t.organized_to is None
        for t, n in ((e2, 1), (e3, 2), (e4, 3)):
            assert t.state == TitleState.COMPLETED and t.is_extra is True
            assert t.organized_to == str(extras_dir / f"Extra {n}.mkv")
            assert (extras_dir / f"Extra {n}.mkv").exists()
        # The feature's rips are never moved, and nothing is filed as the movie.
        assert all(f.exists() for f in feature_files)
        assert sorted(p.name for p in extras_dir.iterdir()) == [
            "Extra 1.mkv",
            "Extra 2.mkv",
            "Extra 3.mkv",
        ]
        assert [p.name for p in extras_dir.parent.iterdir()] == ["Extras"]
        assert [c[0] for c in hook_calls] == [str(extras_dir / f"Extra {n}.mkv") for n in (1, 2, 3)]
        assert (await _job(job_id)).state == JobState.COMPLETED
