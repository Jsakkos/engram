"""Pre-rip duplicate-title skip, wired through identify_disc.

A Blu-ray title that is a second listing of another title's video is marked
SKIPPED before the rip, in the same state as the short-title skip, so the card
says why and the un-skip still works. The rule itself is covered in
test_duplicate_titles.py; this file pins the wiring, on the real scan of a disc
that lists each of its three episodes twice (titles 1, 2, 4 as playlists and
5, 7, 6 as their bare clips, plus two short extras, 0 and 3).
"""

import json

import pytest

from app.core.discdb_classifier import DiscDbTitleMapping
from app.models import JobState
from app.models.disc_job import ContentType, TitleState
from tests.unit.test_duplicate_titles import _scan
from tests.unit.test_identify_rip_first_gates import (
    _bare_coord,
    _job_titles,
    _make_analysis,
    _reload_job,
    _seed_identifying_job,
    gate_env,  # noqa: F401 (pytest fixture)
)
from tests.unit.test_identify_short_title_skip import short_env  # noqa: F401 (pytest fixture)

_LABEL = "GOTUHD_S1_D1"
_DUPLICATE_OF = {5: 1, 6: 4, 7: 2}


@pytest.fixture
def dup_env(short_env):  # noqa: F811
    """``short_env`` with the season's TMDB runtimes (the disc's episodes run 55 to 62 min)."""
    short_env.runtimes.return_value = [62, 56, 58, 56, 55, 53, 58, 59, 57, 53]
    return short_env


async def _identify(*, tmdb_id=1399, mappings=None):
    job_id = await _seed_identifying_job(_LABEL)
    analysis = _make_analysis(ContentType.TV, "Game of Thrones", season=1, tmdb_id=tmdb_id)
    coord = _bare_coord(analysis, _scan("game_of_thrones_s1d1_uhd.txt"), _LABEL)
    if mappings is not None:
        coord._get_discdb_mappings = lambda job_id: mappings
    await coord.identify_disc(job_id)
    return job_id, coord


def _details(title) -> dict:
    return json.loads(title.match_details)


@pytest.mark.unit
class TestDuplicateTitleSkip:
    async def test_second_listings_are_skipped_before_rip(self, dup_env):
        job_id, coord = await _identify()

        titles = {t.title_index: t for t in await _job_titles(job_id)}
        for index, kept in _DUPLICATE_OF.items():
            assert titles[index].state == TitleState.SKIPPED
            assert titles[index].is_selected is False
            details = _details(titles[index])
            assert details["duplicate_of"] == kept
            assert details["auto_skipped"] is True
            assert details["skipped"] is True
        assert _details(titles[5])["reason"] == "Same video as title 1 (00802.mpls)"

        # The episodes themselves rip, once each.
        for index in (1, 2, 4):
            assert titles[index].state == TitleState.PENDING
            assert titles[index].is_selected is True
            assert titles[index].match_details is None
        assert (await _reload_job(job_id)).state == JobState.RIPPING
        coord._run_ripping.assert_awaited_once_with(job_id)

    async def test_short_filter_still_runs_and_ignores_the_duplicates(self, dup_env):
        """The two extras go by the short-title rule, with their own reason, and
        every skip is announced to the dashboard."""
        job_id, _ = await _identify()

        titles = {t.title_index: t for t in await _job_titles(job_id)}
        for index in (0, 3):
            assert titles[index].state == TitleState.SKIPPED
            details = _details(titles[index])
            assert "duplicate_of" not in details
            assert details["reason"].startswith("Short track")
        assert [state for state, _ in dup_env.title_updates] == ["skipped"] * 5

    @pytest.mark.parametrize("policy", ["keep", "ask"])
    async def test_duplicates_are_skipped_whatever_the_extras_policy(self, dup_env, policy):
        """A second copy of an episode is not an extra: only the short-title skip
        waits for ``extras_policy == "skip"``."""
        dup_env.cfg.extras_policy = policy
        job_id, _ = await _identify()

        titles = {t.title_index: t for t in await _job_titles(job_id)}
        skipped = sorted(i for i, t in titles.items() if t.state == TitleState.SKIPPED)
        assert skipped == [5, 6, 7]
        assert all(titles[i].is_selected for i in (0, 1, 2, 3, 4))

    async def test_title_typed_by_thediscdb_is_the_one_kept(self, dup_env):
        """TheDiscDB's assignment is bound to the title its contributor typed,
        here the bare clip, so that listing rips and the playlist is skipped."""
        mappings = [DiscDbTitleMapping(index=5, title_type="Episode", season=1, episode=3)]
        job_id, _ = await _identify(mappings=mappings)

        titles = {t.title_index: t for t in await _job_titles(job_id)}
        assert titles[5].state == TitleState.PENDING
        assert titles[1].state == TitleState.SKIPPED
        assert _details(titles[1])["duplicate_of"] == 5
        assert _details(titles[1])["reason"] == "Same video as title 5 (00047.m2ts)"

    async def test_gate_b_tmdb_lookup_failed_rips_everything(self, dup_env):
        """Gate B (TV detected, TMDB lookup failed) rips permissively by design:
        the pre-rip skips do not run."""
        job_id, coord = await _identify(tmdb_id=None)

        coord._run_ripping.assert_awaited_once_with(job_id)
        titles = await _job_titles(job_id)
        assert all(t.state == TitleState.PENDING and t.is_selected for t in titles)
