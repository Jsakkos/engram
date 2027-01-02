"""A film listed about 200 times with its clips shuffled is ripped once (#1009).

The titles are a reduced copy of a real Ender's Game scan: 193 feature-length
playlists, 192 of them the same 15 clips in 192 different orders, all with the same
length, size and chapter count.
"""

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import app.services.config_service as config_service
import app.services.identification_coordinator as idc
from app.core.analyst import DiscAnalyst, TitleInfo, find_duplicate_movie_titles
from app.core.extractor import MakeMKVExtractor
from app.core.playlist_obfuscation import (
    MAX_FEATURES_TO_RIP,
    PlaylistTitle,
    clip_order,
    decide_playlists,
    find_scrambled_copies,
)
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from tests.unit.conftest import _unit_session_factory
from tests.unit.test_identify_rip_first_gates import (
    _bare_coord,
    _job_titles,
    _make_analysis,
    _reload_job,
    _seed_identifying_job,
    gate_env,  # noqa: F401 (pytest fixture)
)
from tests.unit.test_movie_always_review import _finalize, _organize_ok
from tests.unit.test_movie_review_conflict import (
    _make_coord,
    _patch_session_and_ws,  # noqa: F401 (autouse fixture)
    job_manager_module,  # noqa: F401 (pytest fixture)
)

MIN = 80 * 60
ORDERS = {
    1: ("00005.mpls", "513,501,504,510,502,514,505,507,511,508,509,506,503,515,512"),
    2: ("00010.mpls", "513,501,504,510,502,514,505,507,511,506,509,508,503,515,512"),
    3: ("00016.mpls", "513,501,504,510,505,502,514,507,508,509,506,503,511,515,512"),
    4: ("00017.mpls", "513,501,504,510,502,514,505,507,508,503,506,511,509,515,512"),
    5: ("00020.mpls", "513,501,504,510,505,514,502,507,508,503,509,506,511,515,512"),
}


def _title(index, seconds, size, chapters, source, segments, pick=False):
    return TitleInfo(
        index=index,
        duration_seconds=seconds,
        size_bytes=size,
        chapter_count=chapters,
        source_filename=source,
        segment_count=len(segments.split(",")),
        segment_map=segments,
        makemkv_pick=pick,
    )


def enders_game(pick: int | None = None) -> list[TitleInfo]:
    return [
        _title(0, 134, 326012928, 2, "00003.mpls", "6,7"),
        *(_title(i, 6828, 36492023808, 16, src, m, i == pick) for i, (src, m) in ORDERS.items()),
        # The odd one out: a minute longer, with a clip of its own.
        _title(
            90,
            6888,
            36567840768,
            13,
            "00449.mpls",
            "513,3770,508,514,503,507,505,510,501,506,502,504,515,511,509,512",
        ),
        _title(91, 465, 1111246848, 4, "00451.mpls", "9,87,88,89"),
    ]


def _playlists(titles):
    return [
        PlaylistTitle(t.index, t.duration_seconds, t.segment_map, t.makemkv_pick) for t in titles
    ]


@pytest.mark.unit
class TestRules:
    def test_clip_order(self):
        assert clip_order("3,1-2, 7") == (3, 1, 2, 7)
        assert clip_order(None) == clip_order("") == clip_order("1,x") == ()

    def test_shuffled_copies_are_found(self):
        assert find_scrambled_copies(_playlists(enders_game()), min_duration=MIN) == set(ORDERS)

    def test_three_orders_are_not_enough(self):
        titles = _playlists(enders_game()[:4])
        assert find_scrambled_copies(titles, min_duration=MIN) == set()
        assert decide_playlists(titles, min_duration=MIN) is None

    def test_short_shuffled_titles_do_not_count(self):
        titles = [PlaylistTitle(i, 300, m) for i, (_, m) in ORDERS.items()]
        assert find_scrambled_copies(titles, min_duration=MIN) == set()

    def test_genuine_cuts_rip_as_before(self):
        cuts = [
            PlaylistTitle(0, 7000, "1,2,3"),
            PlaylistTitle(1, 7300, "1,4,2,3"),
            PlaylistTitle(2, 7600, "1,4,2,5,3"),
        ]
        assert decide_playlists(cuts, min_duration=MIN) is None

    def test_no_signal_holds_and_says_why(self):
        decision = decide_playlists(_playlists(enders_game()), min_duration=MIN)
        assert decision.skip == {}
        assert "lists the movie 5 times" in decision.hold_reason
        assert "Java" not in decision.hold_reason

    def test_missing_java_is_named(self):
        decision = decide_playlists(_playlists(enders_game()), min_duration=MIN, java_missing=True)
        assert "Install Java and re-insert the disc" in decision.hold_reason

    def test_makemkv_pick_skips_every_other_feature(self):
        decision = decide_playlists(_playlists(enders_game(pick=3)), min_duration=MIN)
        assert set(decision.skip) == {1, 2, 4, 5, 90}
        assert decision.picked_by == "makemkv"

    def test_two_picks_settle_nothing(self):
        titles = enders_game(pick=3)
        titles[1].makemkv_pick = True
        assert decide_playlists(_playlists(titles), min_duration=MIN).hold_reason

    def test_thediscdb_beats_makemkv(self):
        decision = decide_playlists(
            _playlists(enders_game(pick=3)), min_duration=MIN, main_movie={2}
        )
        assert set(decision.skip) == {1, 3, 4, 5, 90}
        assert decision.picked_by == "discdb"

    def test_a_discarded_pick_is_not_ripped_again(self):
        decision = decide_playlists(
            _playlists(enders_game(pick=3)),
            min_duration=MIN,
            rejected_orders={clip_order(ORDERS[3][1])},
        )
        assert "discarded before" in decision.hold_reason

    def test_too_many_features_of_any_kind_hold(self):
        films = [PlaylistTitle(i, 6000 + i, str(i)) for i in range(MAX_FEATURES_TO_RIP + 1)]
        assert "11 feature-length titles" in decide_playlists(films, min_duration=MIN).hold_reason
        assert decide_playlists(films[:-1], min_duration=MIN) is None

    def test_movie_duplicates_need_the_same_order_and_size(self):
        order = ORDERS[1][1]
        titles = [
            _title(0, 6828, 100, 16, "00005.mpls", order),
            _title(1, 6828, 100, 0, "00006.mpls", order),
            _title(2, 6828, 100, 16, "00010.mpls", ORDERS[2][1]),
            _title(3, 6828, 101, 16, "00011.mpls", order),
        ]
        assert [(d.index, d.kept_index) for d in find_duplicate_movie_titles(titles)] == [(1, 0)]

    def test_featurettes_do_not_make_it_a_tv_season(self):
        config = SimpleNamespace(
            analyst_movie_min_duration=MIN,
            analyst_tv_min_duration=18 * 60,
            analyst_tv_max_duration=70 * 60,
            analyst_tv_duration_variance=120,
            analyst_tv_min_cluster_size=3,
            analyst_movie_dominance_threshold=0.6,
            analyst_joined_episodes_min_duration=4 * 3600,
        )
        featurettes = [_title(100 + i, 1500 + i, 10**9, 2, "", str(900 + i)) for i in range(4)]
        result = DiscAnalyst(config).analyze(enders_game() + featurettes, "ENDERS_GAME")
        assert result.content_type == ContentType.MOVIE


@pytest.mark.unit
class TestScanOutput:
    def test_only_the_main_feature_comment_is_a_pick(self):
        out = "\n".join(
            [
                "TCOUNT:2",
                'TINFO:0,9,0,"1:53:48"',
                'TINFO:0,49,0,"FPL_MainFeature"',
                'TINFO:1,9,0,"1:53:48"',
                'TINFO:1,49,0,"some other comment"',
            ]
        )
        titles, _ = MakeMKVExtractor()._parse_disc_info(out)
        assert [t.makemkv_pick for t in titles] == [True, False]

    async def test_marks_survive_a_scan_that_reports_progress(self):
        """Scans run with ``--progress=-same`` (#1031), so progress lines surround the data."""
        out = (
            'PRGC:5018,0,"Scanning"\nPRGV:10,10,65536\nTCOUNT:2\n'
            'TINFO:0,9,0,"1:53:48"\nPRGV:20,20,65536\nTINFO:0,49,0,"FPL_MainFeature"\n'
            'TINFO:1,9,0,"1:53:48"\nPRGV:65536,65536,65536\n'
        )
        with patch("app.core.extractor.subprocess.Popen") as popen:
            popen.return_value.returncode = 0
            popen.return_value.stdout = io.StringIO(out)
            titles, _ = await MakeMKVExtractor(Path("makemkvcon64.exe")).scan_disc("E:", job_id=7)
        assert [t.makemkv_pick for t in titles] == [True, False]

    async def test_missing_java_is_remembered_per_job(self):
        """MSG:3345 as the Ender's Game log has it; the next scan clears it."""
        out = (
            'MSG:3345,131072,1,"This disc requires Java runtime (JRE), but none was found.",'
            '"","https://www.makemkv.com/bdjava/"\nTCOUNT:1\nTINFO:0,9,0,"1:53:48"\n'
        )
        extractor = MakeMKVExtractor(Path("makemkvcon64.exe"))
        with patch("app.core.extractor.subprocess.Popen") as popen:
            popen.return_value.returncode = 0
            popen.return_value.stdout = io.StringIO(out)
            await extractor.scan_disc("E:", job_id=7)
            assert extractor.java_was_missing(7)
            assert not extractor.java_was_missing(8)
            popen.return_value.stdout = io.StringIO(out.split("\n", 1)[1])
            await extractor.scan_disc("E:", job_id=7)
        assert not extractor.java_was_missing(7)


@pytest.fixture
def env(gate_env, monkeypatch):  # noqa: F811
    cfg = SimpleNamespace(
        extras_policy="keep",
        backup_before_rip=False,
        backup_path=None,
        analyst_movie_min_duration=MIN,
        always_review=False,
        conflict_resolution_default="ask",
        tmdb_api_key="",
    )
    monkeypatch.setattr(config_service, "get_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr(idc.ws_manager, "broadcast_title_update", AsyncMock())
    return cfg


async def _identify(titles, *, java_missing=False, title="Ender's Game", mappings=(), **flags):
    job_id = await _seed_identifying_job("ENDERS_GAME")
    analysis = _make_analysis(ContentType.MOVIE, title, tmdb_id=80274)
    for name, value in flags.items():
        setattr(analysis, name, value)
    coord = _bare_coord(analysis, titles, "ENDERS_GAME")
    coord._extractor.java_was_missing = lambda _job_id: java_missing
    coord._get_discdb_mappings = lambda _job_id: list(mappings)
    await coord.identify_disc(job_id)
    return job_id, coord


def _selected(rows):
    return [t.title_index for t in rows if t.is_selected and t.state == TitleState.PENDING]


@pytest.mark.unit
class TestIdentify:
    @pytest.mark.parametrize("ambiguous", [True, False])
    async def test_untagged_disc_is_held_before_the_rip(self, env, ambiguous):
        job_id, coord = await _identify(
            enders_game(), java_missing=True, needs_review=ambiguous, is_ambiguous_movie=ambiguous
        )

        job = await _reload_job(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "Install Java" in job.review_reason
        coord._run_ripping.assert_not_awaited()
        held = [
            t.title_index
            for t in await _job_titles(job_id)
            if t.match_details and json.loads(t.match_details).get("playlist_hold")
        ]
        assert held == [1, 2, 3, 4, 5, 90]

    async def test_unreadable_label_is_held_and_still_asks_the_name(self, env):
        job_id, coord = await _identify(enders_game(), title=None)
        job = await _reload_job(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert json.loads(job.identity_prompt_json)["kind"] == "name"
        coord._run_ripping.assert_not_awaited()

    async def test_tagged_disc_rips_the_pick_and_the_extras(self, env):
        job_id, coord = await _identify(
            enders_game(pick=3), needs_review=True, is_ambiguous_movie=True
        )
        rows = await _job_titles(job_id)
        assert _selected(rows) == [0, 3, 91]
        assert json.loads(rows[3].match_details)["playlist_decoys"] == 5
        coord._run_ripping.assert_awaited_once_with(job_id)

    async def test_thediscdb_main_movie_wins_and_needs_no_check(self, env):
        mapping = SimpleNamespace(index=2, title_type="MainMovie")
        job_id, _ = await _identify(enders_game(pick=3), mappings=[mapping])
        rows = await _job_titles(job_id)
        assert _selected(rows) == [0, 2, 91]
        assert rows[2].match_details is None

    async def test_discarded_pick_is_held_on_the_next_insert(self, env):
        job_id, _ = await _identify(enders_game(pick=3))
        async with _unit_session_factory() as s:
            pick = next(t for t in await _job_titles(job_id) if t.title_index == 3)
            row = await s.get(DiscTitle, pick.id)
            row.state = TitleState.MATCHED
            (await s.get(DiscJob, job_id)).state = JobState.REVIEW_NEEDED
            await s.commit()
        await _make_coord().apply_review(job_id, pick.id, "skip")

        again, coord = await _identify(enders_game(pick=3))
        job = await _reload_job(again)
        assert job.state == JobState.REVIEW_NEEDED
        assert "discarded before" in job.review_reason
        coord._run_ripping.assert_not_awaited()

        # Looked at again, it still knows MakeMKV's pick and why that one is out.
        async with _unit_session_factory() as s:
            reason = await coord._settle_movie_playlists(await s.get(DiscJob, again), s)
        assert "discarded before" in reason

        async with _unit_session_factory() as s:
            (await s.get(DiscJob, job_id)).volume_label = "ANOTHER_DISC"
            await s.commit()
            reason = await coord._settle_movie_playlists(await s.get(DiscJob, again), s)
            assert reason is None

    async def test_answering_the_title_keeps_the_disc_held(self, env, monkeypatch):
        job_id, coord = await _identify(enders_game())
        monkeypatch.setattr(coord, "_resolve_missing_tmdb_id", AsyncMock())
        result = await coord.set_name_and_resume(job_id, "Ender's Game", "movie", None)
        assert result["resume_action"] == "await_playlist_pick"
        assert (await _reload_job(job_id)).state == JobState.REVIEW_NEEDED

    async def test_correcting_the_title_keeps_the_disc_held(self, env, monkeypatch):
        job_id, coord = await _identify(enders_game())
        monkeypatch.setattr(idc, "_resolve_tmdb_display_name", lambda *_: "Ender's Game")
        result = await coord.re_identify(job_id, "Ender's Game", "movie", tmdb_id=80274)
        assert result["resume_action"] == "await_playlist_pick"
        job = await _reload_job(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert "lists the movie 5 times" in job.review_reason


@pytest.mark.unit
class TestReview:
    async def test_select_rips_only_that_playlist(self, env):
        job_id, _ = await _identify(enders_game())
        coord = _make_coord()
        coord._start_ripping = AsyncMock()
        chosen = next(t for t in await _job_titles(job_id) if t.title_index == 4)

        await coord.apply_review(job_id, chosen.id, edition="Extended")

        coord._start_ripping.assert_awaited_once_with(job_id)
        rows = await _job_titles(job_id)
        assert _selected(rows) == [0, 4, 91]
        picked = next(t for t in rows if t.title_index == 4)
        assert picked.match_details is None
        assert picked.edition == "Extended"

    async def test_select_refuses_a_bonus_title_as_the_film(self, env):
        job_id, _ = await _identify(enders_game())
        coord = _make_coord()
        coord._start_ripping = AsyncMock()
        rows = await _job_titles(job_id)
        with pytest.raises(ValueError, match="too short to be the film"):
            await coord.apply_review(job_id, rows[0].id)
        coord._start_ripping.assert_not_awaited()
        assert _selected(await _job_titles(job_id)) == _selected(rows)

    async def test_select_is_refused_once_the_disc_was_ripped(self, env):
        job_id, _ = await _identify(enders_game())
        rows = await _job_titles(job_id)
        async with _unit_session_factory() as s:
            row = await s.get(DiscTitle, rows[1].id)
            row.state = TitleState.MATCHED
            s.add(row)
            await s.commit()
        coord = _make_coord()
        coord._start_ripping = AsyncMock()
        with pytest.raises(ValueError, match="already been ripped"):
            await coord.apply_review(job_id, rows[2].id)
        coord._start_ripping.assert_not_awaited()

    async def test_start_refuses_a_held_disc(self, env, job_manager_module):  # noqa: F811
        job_id, _ = await _identify(enders_game())
        with pytest.raises(ValueError, match="Pick the playlist"):
            await job_manager_module.job_manager.start_ripping(job_id)

    @pytest.mark.parametrize("picked_by_makemkv", [True, False])
    async def test_makemkv_pick_waits_for_a_look_before_filing(
        self,
        env,
        tmp_path,
        monkeypatch,
        job_manager_module,  # noqa: F811
        picked_by_makemkv,
    ):
        organize = _organize_ok(monkeypatch, tmp_path / "lib" / "film.mkv")
        rip = tmp_path / "title_t03.mkv"
        rip.write_bytes(b"x")
        details = {"makemkv_main_feature": True, "playlist_decoys": 5}
        async with _unit_session_factory() as s:
            job = DiscJob(
                drive_id="E:",
                volume_label="ENDERS_GAME",
                content_type=ContentType.MOVIE,
                state=JobState.RIPPING,
                detected_title="Ender's Game",
                staging_path=str(tmp_path),
            )
            s.add(job)
            await s.commit()
            await s.refresh(job)
            s.add(
                DiscTitle(
                    job_id=job.id,
                    title_index=3,
                    duration_seconds=6828,
                    output_filename=str(rip),
                    state=TitleState.MATCHED,
                    match_details=json.dumps(details) if picked_by_makemkv else None,
                )
            )
            await s.commit()
            job_id = job.id

        await _finalize(job_manager_module, job_id, tmp_path, monkeypatch)

        job = await _reload_job(job_id)
        if picked_by_makemkv:
            organize.assert_not_called()
            assert job.state == JobState.REVIEW_NEEDED
            assert "MakeMKV picked this playlist over 5" in job.review_reason
        else:
            organize.assert_called_once()
            assert job.state == JobState.COMPLETED
