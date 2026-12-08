"""A disc that lists the same video twice rips it once (#975).

Game of Thrones S1 Blu-ray disc 2 lists each episode as an .mpls playlist (with
chapters) and as the bare .m2ts it plays (no chapters). Both copies ripped, both
matched the same episode, and the conflict ladder re-matched them for minutes.
The rule is the analyst's own content key: same clip set, else same runtime and
exact size. Titles that differ in clips (commentary cuts) are not duplicates.
"""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app.services.config_service as config_service
from app.core.analyst import TitleInfo, find_duplicate_titles
from app.matcher import tmdb_client
from app.models import ContentType, JobState
from app.models.disc_job import TitleState
from tests.unit.test_identify_rip_first_gates import (
    _bare_coord,
    _job_titles,
    _make_analysis,
    _reload_job,
    _seed_identifying_job,
    gate_env,  # noqa: F401 (pytest fixture)
)

GB = 1_000_000_000


def _t(index, seconds, size, chapters, source, segments):
    return TitleInfo(
        index=index,
        duration_seconds=seconds,
        size_bytes=size,
        chapter_count=chapters,
        source_filename=source,
        segment_count=len(segments.split(",")) if segments else 0,
        segment_map=segments,
    )


def got_s1_disc2() -> list[TitleInfo]:
    """The #975 scan's shape: two episodes listed twice, one episode once, extras."""
    return [
        _t(0, 3434, 9_100_000_000, 9, "00800.mpls", "1"),
        _t(1, 3337, 8_800_000_000, 9, "00801.mpls", "2"),
        _t(2, 3540, 9_300_000_000, 9, "00802.mpls", "3"),
        _t(3, 320, 600_000_000, 1, "00010.m2ts", "10"),
        _t(4, 290, 550_000_000, 1, "00011.m2ts", "11"),
        _t(5, 610, 1_100_000_000, 2, "00012.mpls", "12"),
        # The bare clips MakeMKV also lists. Its size estimate for a bare clip
        # can differ from the playlist's, so the clip set is what matches.
        _t(6, 3434, 9_100_200_000, 0, "00001.m2ts", "1"),
        _t(7, 3337, 8_800_100_000, 0, "00002.m2ts", "2"),
    ]


@pytest.mark.unit
class TestFindDuplicateTitles:
    def test_got_disc_drops_the_chapterless_copies(self):
        dupes = {d.index: d for d in find_duplicate_titles(got_s1_disc2())}
        assert set(dupes) == {6, 7}
        assert dupes[6].kept_index == 0
        assert dupes[7].kept_index == 1
        assert "title 0" in dupes[6].reason

    def test_copy_with_chapters_wins_whatever_its_index(self):
        titles = [
            _t(0, 3434, 9 * GB, 0, "00001.m2ts", "1"),
            _t(4, 3434, 9 * GB, 9, "00800.mpls", "1"),
        ]
        [dupe] = find_duplicate_titles(titles)
        assert (dupe.index, dupe.kept_index) == (0, 4)

    def test_same_runtime_and_exact_size_without_clip_info(self):
        titles = [
            _t(0, 1320, 1_234_567_890, 6, "", ""),
            _t(1, 1320, 1_234_567_890, 0, "", ""),
        ]
        [dupe] = find_duplicate_titles(titles)
        assert (dupe.index, dupe.kept_index) == (1, 0)

    def test_same_runtime_different_size_is_not_a_duplicate(self):
        titles = [
            _t(0, 1320, 1_234_567_890, 6, "", ""),
            _t(1, 1320, 1_234_567_891, 6, "", ""),
        ]
        assert find_duplicate_titles(titles) == []

    def test_commentary_cut_with_its_own_clips_is_kept(self):
        titles = [
            _t(0, 3434, 9 * GB, 9, "00800.mpls", "1"),
            _t(1, 3434, 9 * GB + 5, 9, "00801.mpls", "1,40"),
        ]
        assert find_duplicate_titles(titles) == []

    def test_unknown_size_never_matches(self):
        titles = [_t(0, 1320, 0, 6, "", ""), _t(1, 1320, 0, 6, "", "")]
        assert find_duplicate_titles(titles) == []

    def test_excluded_titles_take_no_part(self):
        titles = got_s1_disc2()
        assert {d.index for d in find_duplicate_titles(titles, exclude={6})} == {7}

    def test_preferred_copy_is_kept(self):
        # TheDiscDB names the bare clip as the episode: dropping it would lose
        # the mapping, so the playlist copy goes instead.
        dupes = {d.index: d for d in find_duplicate_titles(got_s1_disc2(), prefer={6})}
        assert set(dupes) == {0, 7}
        assert dupes[0].kept_index == 6


@pytest.fixture
def keep_env(gate_env, monkeypatch):  # noqa: F811
    cfg = SimpleNamespace(extras_policy="keep", backup_before_rip=False, backup_path=None)

    async def fake_get_config():
        return cfg

    monkeypatch.setattr(config_service, "get_config", fake_get_config)
    monkeypatch.setattr(tmdb_client, "fetch_season_episode_runtimes", Mock(return_value=[]))


@pytest.mark.unit
class TestDuplicatesSkippedBeforeRip:
    async def test_got_disc_rips_each_episode_once(self, keep_env):
        label = "GAME_OF_THRONES_S1_D2"
        titles = got_s1_disc2()
        analysis = _make_analysis(ContentType.TV, "Game of Thrones", season=1, tmdb_id=1399)
        job_id = await _seed_identifying_job(label)
        coord = _bare_coord(analysis, titles, label)

        await coord.identify_disc(job_id)

        assert (await _reload_job(job_id)).state == JobState.RIPPING
        rows = {t.title_index: t for t in await _job_titles(job_id)}
        for dupe, kept in ((6, 0), (7, 1)):
            row = rows[dupe]
            assert row.is_selected is False
            assert row.state == TitleState.SKIPPED
            details = json.loads(row.match_details)
            assert details["auto_skipped"] is True
            assert details["duplicate_of"] == kept
            assert f"title {kept}" in details["reason"]
        assert all(rows[i].is_selected for i in (0, 1, 2, 3, 4, 5))

    async def test_movie_disc_is_left_alone(self, keep_env):
        label = "SOME_MOVIE"
        titles = [
            _t(0, 7200, 30 * GB, 24, "00800.mpls", "1"),
            _t(1, 7200, 30 * GB, 0, "00001.m2ts", "1"),
        ]
        analysis = _make_analysis(ContentType.MOVIE, "Some Movie", tmdb_id=42)
        job_id = await _seed_identifying_job(label)
        coord = _bare_coord(analysis, titles, label)

        await coord.identify_disc(job_id)

        rows = await _job_titles(job_id)
        assert all(t.is_selected for t in rows)
