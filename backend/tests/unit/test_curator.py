"""Unit tests for EpisodeCurator (matcher integration glue).

The audio matcher itself is stubbed; these tests cover the filename-fallback
helpers, confidence-threshold routing, lazy initialization branches, and the
batch driver.
"""

import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.core.curator import EpisodeCurator, MatchResult


@pytest.mark.unit
class TestParseEpisodeFromFilename:
    @pytest.mark.parametrize(
        "name, expected",
        [
            ("Show.S01E03.mkv", "S01E03"),
            ("Show S1E3.mkv", "S01E03"),
            ("Show.1x05.mkv", "S01E05"),
            ("Season 2 Episode 4.mkv", "S02E04"),
            ("random_movie.mkv", None),
        ],
    )
    def test_patterns(self, name, expected):
        assert EpisodeCurator()._parse_episode_from_filename(name) == expected


@pytest.mark.unit
class TestFallbackResult:
    def test_parses_filename_with_code(self, tmp_path):
        result = EpisodeCurator()._fallback_result(tmp_path / "Show.S02E05.mkv")
        assert result.episode_code == "S02E05"
        assert result.confidence == 0.3
        assert result.needs_review is True

    def test_no_code_is_zero_confidence(self, tmp_path):
        result = EpisodeCurator()._fallback_result(tmp_path / "movie.mkv")
        assert result.episode_code is None
        assert result.confidence == 0.0

    def test_parse_disabled_passes_details_through(self, tmp_path):
        result = EpisodeCurator()._fallback_result(
            tmp_path / "Show.S02E05.mkv", parse_filename=False, match_details={"k": 1}
        )
        assert result.episode_code is None
        assert result.match_details == {"k": 1}


@pytest.mark.unit
class TestClassifyResults:
    def test_splits_high_confidence_from_review(self, tmp_path):
        hi = MatchResult(tmp_path / "a", "S01E01", None, 0.9, False)
        lo = MatchResult(tmp_path / "b", "S01E02", None, 0.6, True)
        # High score but flagged for review still goes to the review bucket.
        flagged = MatchResult(tmp_path / "c", "S01E03", None, 0.8, True)

        high, review = EpisodeCurator().classify_results([hi, lo, flagged])
        assert high == [hi]
        assert lo in review and flagged in review


@pytest.mark.unit
class TestMatchSingleFile:
    async def test_fallback_when_matcher_unavailable(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        f = tmp_path / "Show.S01E04.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: False)

        result = await curator.match_single_file(f, "Show", 1)
        assert result.needs_review is True
        assert result.episode_code == "S01E04"  # recovered from filename

    async def test_unknown_season_with_no_candidate_seasons_falls_back(self, tmp_path, monkeypatch):
        # Season unknown + no seasons have references → filename fallback (needs review).
        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "Show.S01E04.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [])

        result = await curator.match_single_file(f, "Show", None)
        assert result.needs_review is True
        assert result.episode_code == "S01E04"  # recovered from filename

    async def test_high_confidence_match(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        f = tmp_path / "ep.mkv"
        f.write_text("")
        mock_matcher = Mock()
        mock_matcher.identify_episode.return_value = {
            "season": 1,
            "episode": 3,
            "confidence": 0.95,
            "match_details": {"votes": 10},
            "runner_ups": [{"episode": "S01E04"}],
        }
        curator._matcher = mock_matcher
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        result = await curator.match_single_file(f, "Show", 1)
        assert result.episode_code == "S01E03"
        assert result.confidence == 0.95
        assert result.needs_review is False
        assert result.match_details["votes"] == 10
        assert result.match_details["runner_ups"] == [{"episode": "S01E04"}]

    async def test_low_confidence_match_needs_review(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        f = tmp_path / "ep.mkv"
        f.write_text("")
        mock_matcher = Mock()
        mock_matcher.identify_episode.return_value = {
            "season": 1,
            "episode": 2,
            "confidence": 0.6,
        }
        curator._matcher = mock_matcher
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        result = await curator.match_single_file(f, "Show", 1)
        assert result.episode_code == "S01E02"
        assert result.needs_review is True

    async def test_no_match_falls_back_preserving_details(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        f = tmp_path / "ep.mkv"
        f.write_text("")
        mock_matcher = Mock()
        mock_matcher.identify_episode.return_value = {
            "episode": None,
            "match_details": {"reason": "no votes"},
        }
        curator._matcher = mock_matcher
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        result = await curator.match_single_file(f, "Show", 1)
        assert result.needs_review is True
        assert result.match_details == {"reason": "no votes"}

    async def test_matcher_exception_falls_back(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        f = tmp_path / "Show.S03E07.mkv"
        f.write_text("")
        mock_matcher = Mock()
        mock_matcher.identify_episode.side_effect = RuntimeError("boom")
        curator._matcher = mock_matcher
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        result = await curator.match_single_file(f, "Show", 3)
        assert result.needs_review is True
        assert result.episode_code == "S03E07"  # filename fallback


@pytest.mark.unit
class TestMatchAcrossSeasons:
    """Unknown-season import: search every candidate season, keep the best match."""

    async def test_dispatches_when_season_unknown(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "ep.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)
        sentinel = MatchResult(f, "S04E02", None, 0.8, False)

        async def fake_across(fp, series, *a, **k):
            return sentinel

        monkeypatch.setattr(curator, "_match_across_seasons", fake_across)
        result = await curator.match_single_file(f, "Show", None)
        assert result is sentinel

    async def test_known_season_does_not_dispatch(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        curator._matcher = Mock()
        f = tmp_path / "ep.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        async def boom(*a, **k):
            raise AssertionError("should not search all seasons when season is known")

        monkeypatch.setattr(curator, "_match_across_seasons", boom)

        async def fake_prepass(**k):
            return None

        monkeypatch.setattr(curator, "_chromaprint_prepass", fake_prepass)
        sentinel = MatchResult(f, "S02E01", None, 0.9, False)

        async def fake_asr(*a, **k):
            return sentinel

        monkeypatch.setattr(curator, "_run_asr_identify", fake_asr)
        result = await curator.match_single_file(f, "Show", 2)
        assert result is sentinel

    async def test_picks_highest_confidence_across_seasons(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "ep.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [1, 2, 3])

        canned = {
            1: MatchResult(f, None, None, 0.0, True),
            2: MatchResult(f, "S02E05", None, 0.92, False),
            3: MatchResult(f, "S03E01", None, 0.6, True),
        }

        async def fake_single(fp, series, season, *a, **k):
            return canned[season]

        monkeypatch.setattr(curator, "match_single_file", fake_single)
        result = await curator._match_across_seasons(f, "Show")
        assert result.episode_code == "S02E05"
        assert result.confidence == 0.92

    async def test_no_match_in_any_season_falls_back(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "Show.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [1, 2])

        async def fake_single(fp, series, season, *a, **k):
            return MatchResult(fp, None, None, 0.0, True)

        monkeypatch.setattr(curator, "match_single_file", fake_single)
        result = await curator._match_across_seasons(f, "Show")
        assert result.episode_code is None
        assert result.needs_review is True

    async def test_refusal_in_every_season_keeps_the_reason(self, tmp_path, monkeypatch):
        from app.matcher.subtitle_utils import REFERENCES_UNREADABLE_ERROR_CODE

        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "title_01.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [1, 2])
        refusal = {
            "error": REFERENCES_UNREADABLE_ERROR_CODE,
            "usable_references": 1,
            "total_references": 1,
        }

        async def fake_single(fp, series, season, *a, **k):
            return MatchResult(fp, None, None, 0.0, True, match_details=dict(refusal))

        monkeypatch.setattr(curator, "match_single_file", fake_single)
        result = await curator._match_across_seasons(f, "Show")
        assert result.episode_code is None
        assert result.needs_review is True
        assert result.match_details == refusal

    async def test_refusal_reports_the_season_with_unreadable_references(
        self, tmp_path, monkeypatch
    ):
        """When every season refuses for different reasons, the reviewer message must
        name the damaged season ("could not be read"), not whichever season happened
        to be checked last (a small season reads as "too few subtitles")."""
        from app.matcher.subtitle_utils import REFERENCES_UNREADABLE_ERROR_CODE

        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "title_01.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [1, 2])
        damaged = {
            "error": REFERENCES_UNREADABLE_ERROR_CODE,
            "usable_references": 1,
            "total_references": 37,
        }
        small = {
            "error": REFERENCES_UNREADABLE_ERROR_CODE,
            "usable_references": 1,
            "total_references": 1,
        }
        canned = {1: damaged, 2: small}

        async def fake_single(fp, series, season, *a, **k):
            return MatchResult(fp, None, None, 0.0, True, match_details=dict(canned[season]))

        monkeypatch.setattr(curator, "match_single_file", fake_single)
        result = await curator._match_across_seasons(f, "Show")
        assert result.match_details == damaged

    async def test_a_real_match_in_another_season_still_wins(self, tmp_path, monkeypatch):
        from app.matcher.subtitle_utils import REFERENCES_UNREADABLE_ERROR_CODE

        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "title_01.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [1, 2])
        canned = {
            1: MatchResult(
                f, None, None, 0.0, True, match_details={"error": REFERENCES_UNREADABLE_ERROR_CODE}
            ),
            2: MatchResult(f, "S02E03", None, 0.9, False),
        }

        async def fake_single(fp, series, season, *a, **k):
            return canned[season]

        monkeypatch.setattr(curator, "match_single_file", fake_single)
        result = await curator._match_across_seasons(f, "Show")
        assert result.episode_code == "S02E03"

    async def test_refusal_is_dropped_when_another_season_could_be_read(
        self, tmp_path, monkeypatch
    ):
        from app.matcher.subtitle_utils import REFERENCES_UNREADABLE_ERROR_CODE

        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "title_01.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [1, 2])
        canned = {
            1: MatchResult(
                f, None, None, 0.0, True, match_details={"error": REFERENCES_UNREADABLE_ERROR_CODE}
            ),
            2: MatchResult(f, None, None, 0.0, True, match_details={"score": 0.0}),
        }

        async def fake_single(fp, series, season, *a, **k):
            return canned[season]

        monkeypatch.setattr(curator, "match_single_file", fake_single)
        result = await curator._match_across_seasons(f, "Show")
        assert result.episode_code is None
        assert result.match_details is None

    async def test_no_candidate_seasons_falls_back(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._matcher = Mock()
        f = tmp_path / "Show.S01E04.mkv"
        f.write_text("")
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [])
        result = await curator._match_across_seasons(f, "Show")
        assert result.needs_review is True
        assert result.episode_code == "S01E04"  # filename fallback


@pytest.mark.unit
class TestCandidateSeasons:
    def test_enumerates_seasons_from_downloaded_srts(self, tmp_path):
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        curator._matcher = Mock()
        curator._matcher.show_name = "The Expanse"
        data_dir = tmp_path / "data" / "The Expanse"
        data_dir.mkdir(parents=True)
        (data_dir / "The Expanse - S01E01.srt").write_text("")
        (data_dir / "The Expanse - S01E02.srt").write_text("")
        (data_dir / "The Expanse - S03E05.srt").write_text("")

        assert curator._candidate_seasons("The Expanse") == [1, 3]

    def test_falls_back_to_tmdb_season_count(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path  # empty: no manifest, no SRTs
        curator._matcher = Mock()
        curator._matcher.show_name = "The Expanse"
        curator._current_show_id = "999"
        monkeypatch.setattr("app.matcher.tmdb_client.get_number_of_seasons", lambda show_id: 6)
        assert curator._candidate_seasons("The Expanse") == [1, 2, 3, 4, 5, 6]


@pytest.mark.unit
class TestMatchFiles:
    async def test_no_series_name_all_fallback(self, tmp_path):
        files = [tmp_path / "Show.S01E01.mkv", tmp_path / "Show.S01E02.mkv"]
        results = await EpisodeCurator().match_files(files, series_name=None)
        assert len(results) == 2
        assert all(r.needs_review for r in results)

    async def test_matcher_unavailable_uses_fallback_and_reports_progress(
        self, tmp_path, monkeypatch
    ):
        curator = EpisodeCurator()
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: False)
        files = [tmp_path / "a.mkv", tmp_path / "b.mkv"]
        seen: list[tuple[int, int]] = []

        results = await curator.match_files(
            files, series_name="Show", progress_callback=lambda c, t: seen.append((c, t))
        )
        assert len(results) == 2
        assert seen == [(1, 2), (2, 2)]

    async def test_success_path_reports_progress(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        async def fake_single(fp, series, season, tmdb_id=None):
            return MatchResult(fp, "S01E01", None, 0.9, False)

        monkeypatch.setattr(curator, "match_single_file", fake_single)
        seen: list[tuple[int, int]] = []

        results = await curator.match_files(
            [tmp_path / "a.mkv"], "Show", 1, progress_callback=lambda c, t: seen.append((c, t))
        )
        assert results[0].confidence == 0.9
        assert seen == [(1, 1)]

    async def test_per_file_exception_falls_back(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        async def boom(fp, series, season):
            raise RuntimeError("x")

        monkeypatch.setattr(curator, "match_single_file", boom)
        results = await curator.match_files([tmp_path / "a.mkv"], "Show", 1)
        assert len(results) == 1
        assert results[0].needs_review is True


@pytest.mark.unit
class TestEnsureInitialized:
    def test_short_circuit_when_show_unchanged(self):
        curator = EpisodeCurator()
        curator._initialized = True
        curator._current_show = "Show"
        curator._matcher = object()
        assert curator._ensure_initialized("Show") is True

        curator._matcher = None
        assert curator._ensure_initialized("Show") is False

    def test_init_success_resolves_canonical_name(self, tmp_path):
        curator = EpisodeCurator()
        with (
            patch("app.matcher.episode_identification.EpisodeMatcher") as MockMatcher,
            patch("app.matcher.tmdb_client.fetch_show_id", return_value=123),
            patch(
                "app.matcher.tmdb_client.fetch_show_details",
                return_value={"name": "Canonical Show"},
            ),
            patch(
                "app.services.config_service.get_config_sync",
                return_value=SimpleNamespace(
                    subtitles_cache_path=str(tmp_path / "cache"),
                    max_concurrent_matches=2,
                ),
            ),
        ):
            ok = curator._ensure_initialized("Show")

        assert ok is True
        assert curator._matcher is not None
        _, kwargs = MockMatcher.call_args
        assert kwargs["show_name"] == "Canonical Show"

    def test_init_default_cache_when_no_config(self, tmp_path):
        curator = EpisodeCurator()
        with (
            patch("app.matcher.episode_identification.EpisodeMatcher"),
            patch("app.matcher.tmdb_client.fetch_show_id", return_value=None),
            patch("app.services.config_service.get_config_sync", return_value=None),
            patch("app.core.curator.Path.home", return_value=tmp_path),
        ):
            ok = curator._ensure_initialized("Show")

        assert ok is True
        assert curator._cache_dir == tmp_path / ".engram" / "cache"

    def test_init_failure_returns_false(self, tmp_path):
        curator = EpisodeCurator()
        with (
            patch(
                "app.matcher.episode_identification.EpisodeMatcher",
                side_effect=RuntimeError("boom"),
            ),
            patch("app.matcher.tmdb_client.fetch_show_id", return_value=None),
            patch(
                "app.services.config_service.get_config_sync",
                return_value=SimpleNamespace(subtitles_cache_path=str(tmp_path)),
            ),
        ):
            ok = curator._ensure_initialized("Show")

        assert ok is False
        assert curator._matcher is None

    def test_import_error_returns_false(self):
        curator = EpisodeCurator()
        with patch.dict(sys.modules, {"app.matcher.episode_identification": None}):
            ok = curator._ensure_initialized("Show")
        assert ok is False


@pytest.mark.unit
class TestLLMFallback:
    @pytest.mark.asyncio
    async def test_disabled_in_config_skips_llm(self, tmp_path):
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.core.curator import EpisodeCurator, MatchResult

        curator = EpisodeCurator()
        curator._matcher = MagicMock()
        curator._matcher.identify_episode.return_value = {
            "season": 1,
            "episode": 3,
            "confidence": 0.5,
            "score": 0.5,
            "match_details": {},
            "runner_ups": [],
        }
        curator._cache_dir = tmp_path
        curator._initialized = True
        curator._current_show = "Test"

        fake_config = MagicMock(ai_episode_matching_enabled=False, ai_api_key="k")
        with (
            patch(
                "app.services.config_service.get_config", new=AsyncMock(return_value=fake_config)
            ),
            patch(
                "app.matcher.llm_episode_matcher.match_episode_via_llm", new=AsyncMock()
            ) as mock_llm,
        ):
            result = await curator.match_single_file(tmp_path / "x.mkv", "Test", 1)

        assert isinstance(result, MatchResult)
        mock_llm.assert_not_called()

    @pytest.mark.asyncio
    async def test_low_confidence_triggers_llm_and_attaches_suggestion(self, tmp_path):
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.core.curator import EpisodeCurator
        from app.matcher.llm_episode_matcher import LLMEpisodeMatch

        curator = EpisodeCurator()
        curator._matcher = MagicMock()
        curator._matcher.identify_episode.return_value = {
            "season": 1,
            "episode": 3,
            "confidence": 0.4,
            "score": 0.4,
            "match_details": {},
            "runner_ups": [],
        }
        curator._matcher.transcribe_full = MagicMock(return_value="x" * 600)
        curator._cache_dir = tmp_path
        curator._initialized = True
        curator._current_show = "Test"

        fake_config = MagicMock(
            ai_episode_matching_enabled=True,
            ai_api_key="k",
            ai_provider="gemini",
            tmdb_api_key="t",
        )

        llm = LLMEpisodeMatch(
            episode=5,
            confidence=0.92,
            reasoning="r",
            runner_up=None,
            model="gemini-2.5-flash-lite",
        )

        with (
            patch(
                "app.services.config_service.get_config", new=AsyncMock(return_value=fake_config)
            ),
            patch("app.matcher.tmdb_client.fetch_show_id", return_value="1234"),
            patch("app.core.curator.match_episode_via_llm", new=AsyncMock(return_value=llm)),
        ):
            result = await curator.match_single_file(tmp_path / "x.mkv", "Test", 1)

        assert result.needs_review is True
        assert result.match_details["llm_suggestion"]["episode"] == 5
        assert result.match_details["llm_suggestion"]["confidence"] == 0.92
        assert result.match_details["llm_suggestion"]["model"] == "gemini-2.5-flash-lite"

    @pytest.mark.asyncio
    async def test_high_confidence_skips_llm(self, tmp_path):
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.core.curator import EpisodeCurator

        curator = EpisodeCurator()
        curator._matcher = MagicMock()
        curator._matcher.identify_episode.return_value = {
            "season": 1,
            "episode": 3,
            "confidence": 0.92,
            "score": 0.9,
            "match_details": {},
            "runner_ups": [],
        }
        curator._cache_dir = tmp_path
        curator._initialized = True
        curator._current_show = "Test"

        fake_config = MagicMock(ai_episode_matching_enabled=True, ai_api_key="k")
        with (
            patch(
                "app.services.config_service.get_config", new=AsyncMock(return_value=fake_config)
            ),
            patch("app.core.curator.match_episode_via_llm", new=AsyncMock()) as mock_llm,
        ):
            result = await curator.match_single_file(tmp_path / "x.mkv", "Test", 1)

        assert result.needs_review is False
        mock_llm.assert_not_called()

    @pytest.mark.asyncio
    async def test_reuses_existing_transcript_no_double_asr(self, tmp_path):
        """When the primary matcher already produced a transcript (full-file
        fallback), curator should pass it through without re-running Whisper."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.core.curator import EpisodeCurator
        from app.matcher.llm_episode_matcher import LLMEpisodeMatch

        curator = EpisodeCurator()
        curator._matcher = MagicMock()
        curator._matcher.identify_episode.return_value = {
            "season": 1,
            "episode": 3,
            "confidence": 0.4,
            "score": 0.4,
            "match_details": {},
            "runner_ups": [],
            "transcript": "primary already transcribed this " * 30,
        }
        # Sentinel — if curator calls transcribe_full, the test fails
        curator._matcher.transcribe_full = MagicMock(
            side_effect=AssertionError("should not re-transcribe")
        )
        curator._cache_dir = tmp_path
        curator._initialized = True
        curator._current_show = "Test"

        fake_config = MagicMock(
            ai_episode_matching_enabled=True,
            ai_api_key="k",
            ai_provider="gemini",
            tmdb_api_key="t",
        )
        llm = LLMEpisodeMatch(
            episode=5, confidence=0.9, reasoning="r", runner_up=None, model="gemini-2.5-flash-lite"
        )
        with (
            patch(
                "app.services.config_service.get_config", new=AsyncMock(return_value=fake_config)
            ),
            patch("app.matcher.tmdb_client.fetch_show_id", return_value="1234"),
            patch(
                "app.core.curator.match_episode_via_llm", new=AsyncMock(return_value=llm)
            ) as mock_llm,
        ):
            result = await curator.match_single_file(tmp_path / "x.mkv", "Test", 1)

        assert result.match_details["llm_suggestion"]["episode"] == 5
        curator._matcher.transcribe_full.assert_not_called()
        # The transcript that reached the LLM should be the one from the primary
        passed_transcript = mock_llm.call_args.kwargs["transcript"]
        assert passed_transcript.startswith("primary already transcribed this")


@pytest.mark.unit
class TestSuggestEpisodeViaLLM:
    """The no-subtitles fallback entry point: ASR-transcribe the ripped file and
    match the transcript against the TMDB synopsis — no reference subtitles."""

    @pytest.mark.asyncio
    async def test_returns_llm_suggestion_without_subtitles(self, tmp_path):
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.core.curator import EpisodeCurator
        from app.matcher.llm_episode_matcher import LLMEpisodeMatch

        curator = EpisodeCurator()
        curator._matcher = MagicMock()
        curator._matcher.transcribe_full = MagicMock(return_value="x" * 600)
        curator._cache_dir = tmp_path
        # Pre-initialized for "Test" so _ensure_initialized short-circuits to True
        # without any TMDB calls (matcher is present).
        curator._initialized = True
        curator._current_show = "Test"

        fake_config = MagicMock(
            ai_episode_matching_enabled=True,
            ai_api_key="k",
            ai_provider="gemini",
            tmdb_api_key="t",
        )
        llm = LLMEpisodeMatch(
            episode=7,
            confidence=0.88,
            reasoning="from the transcript",
            runner_up=None,
            model="gemini-2.5-flash-lite",
        )
        with (
            patch(
                "app.services.config_service.get_config", new=AsyncMock(return_value=fake_config)
            ),
            patch("app.matcher.tmdb_client.fetch_show_id", return_value="1234"),
            patch("app.core.curator.match_episode_via_llm", new=AsyncMock(return_value=llm)),
        ):
            details = await curator.suggest_episode_via_llm(
                file_path=tmp_path / "x.mkv", series_name="Test", season=1
            )

        assert details is not None
        assert details["llm_suggestion"]["episode"] == 7
        assert details["llm_suggestion"]["confidence"] == 0.88

    @pytest.mark.asyncio
    async def test_returns_none_when_matcher_unavailable(self, tmp_path, monkeypatch):
        from app.core.curator import EpisodeCurator

        curator = EpisodeCurator()
        # Matcher can't initialize (e.g. import failure) → no suggestion possible.
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show: False)

        details = await curator.suggest_episode_via_llm(
            file_path=tmp_path / "x.mkv", series_name="Test", season=1
        )
        assert details is None

    @pytest.mark.asyncio
    async def test_suggest_episode_via_llm_uses_explicit_transcript(self, tmp_path):
        """Dialogue read from the file's own subtitle track replaces ASR."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.core.curator import EpisodeCurator
        from app.matcher.llm_episode_matcher import LLMEpisodeMatch

        curator = EpisodeCurator()
        curator._matcher = MagicMock()
        curator._matcher.transcribe_full = MagicMock(
            side_effect=AssertionError("should not transcribe")
        )
        curator._cache_dir = tmp_path
        curator._initialized = True
        curator._current_show = "Test"

        fake_config = MagicMock(
            ai_episode_matching_enabled=True,
            ai_api_key="k",
            ai_provider="gemini",
            tmdb_api_key="t",
        )
        llm = LLMEpisodeMatch(episode=4, confidence=0.7, reasoning="r", runner_up=None, model="m")
        on_disc = "maría y josé viajan a belén\n" * 30
        with (
            patch(
                "app.services.config_service.get_config", new=AsyncMock(return_value=fake_config)
            ),
            patch("app.matcher.tmdb_client.fetch_show_id", return_value="1234"),
            patch(
                "app.core.curator.match_episode_via_llm", new=AsyncMock(return_value=llm)
            ) as mock_llm,
        ):
            details = await curator.suggest_episode_via_llm(
                file_path=tmp_path / "x.mkv", series_name="Test", season=1, transcript=on_disc
            )

        assert details["llm_suggestion"]["episode"] == 4
        curator._matcher.transcribe_full.assert_not_called()
        assert mock_llm.call_args.kwargs["transcript"] == on_disc


def _canonical_cp_hit():
    return {
        "season": 1,
        "episode": 3,
        "confidence": 0.95,
        "tier": "canonical",
        "match_details": {"match_source": "chromaprint"},
    }


@pytest.mark.unit
class TestChromaprintPrepassNamespace:
    """Fingerprint packs are keyed by TMDB numbering; a TVDB job must not use them."""

    def _curator(self, tmp_path, monkeypatch):
        curator = EpisodeCurator()
        curator._matcher = Mock()
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)
        calls = []

        async def fake_prepass(**k):
            calls.append(k)
            return _canonical_cp_hit()

        monkeypatch.setattr(curator, "_chromaprint_prepass", fake_prepass)
        asr = MatchResult(tmp_path / "ep.mkv", "S01E05", None, 0.8, False, {"src": "asr"})

        async def fake_asr(*a, **k):
            return asr

        monkeypatch.setattr(curator, "_run_asr_identify", fake_asr)
        return curator, calls, asr

    @pytest.mark.asyncio
    async def test_tmdb_job_accepts_canonical_chromaprint_hit(self, tmp_path, monkeypatch):
        curator, calls, _asr = self._curator(tmp_path, monkeypatch)
        result = await curator.match_single_file(tmp_path / "ep.mkv", "Show", 1)
        assert calls
        assert result.episode_code == "S01E03"
        assert result.match_details.get("chromaprint_accepted") is True

    @pytest.mark.asyncio
    async def test_tvdb_job_skips_chromaprint_prepass(self, tmp_path, monkeypatch):
        from app.core.episode_namespace import NAMESPACE_TVDB, namespace_context

        curator, calls, asr = self._curator(tmp_path, monkeypatch)
        with namespace_context(NAMESPACE_TVDB):
            result = await curator.match_single_file(tmp_path / "ep.mkv", "Show", 1)
        assert calls == []
        assert result is asr
        assert "chromaprint_vs_asr_conflict" not in (result.match_details or {})


@pytest.mark.unit
class TestAudioLanguageRefusal:
    """A track whose audio is all another language is parked, not guessed (#241)."""

    @staticmethod
    def _curator(tmp_path, monkeypatch, plan):
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        matcher = Mock()
        matcher.audio_plan.return_value = plan
        curator._matcher = matcher
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        async def no_prepass(**k):
            return None

        monkeypatch.setattr(curator, "_chromaprint_prepass", no_prepass)
        f = tmp_path / "ep.mkv"
        f.write_text("")
        return curator, matcher, f

    async def test_foreign_audio_returns_language_refusal_without_asr(self, tmp_path, monkeypatch):
        from app.matcher.audio_streams import AudioPlan

        curator, matcher, f = self._curator(
            tmp_path, monkeypatch, AudioPlan("foreign", None, ["ja"])
        )
        result = await curator.match_single_file(f, "Show", 1)

        assert result.episode_code is None
        assert result.needs_review is True
        assert result.confidence == 0.0
        assert result.match_details["error"] == "audio_language_unsupported"
        assert result.match_details["audio_languages"] == ["ja"]
        assert "only audio is Japanese" in result.match_details["message"]
        matcher.identify_episode.assert_not_called()

    async def test_message_names_every_distinct_language(self, tmp_path, monkeypatch):
        from app.matcher.audio_streams import AudioPlan

        curator, _, f = self._curator(
            tmp_path, monkeypatch, AudioPlan("foreign", None, ["ja", "ja", None, "de"])
        )
        result = await curator.match_single_file(f, "Show", 1)
        assert "only audio is Japanese and German," in result.match_details["message"]

    async def test_no_audio_returns_its_own_refusal(self, tmp_path, monkeypatch):
        from app.matcher.audio_streams import AudioPlan

        curator, matcher, f = self._curator(tmp_path, monkeypatch, AudioPlan("no_audio"))
        result = await curator.match_single_file(f, "Show", 1)
        assert result.match_details["error"] == "audio_language_unsupported"
        assert result.match_details["message"].startswith("This track has no audio")
        matcher.identify_episode.assert_not_called()

    async def test_chromaprint_hit_wins_over_foreign_audio(self, tmp_path, monkeypatch):
        from app.matcher.audio_streams import AudioPlan

        curator, matcher, f = self._curator(
            tmp_path, monkeypatch, AudioPlan("foreign", None, ["ja"])
        )

        async def hit(**k):
            return {
                "season": 1,
                "episode": 4,
                "confidence": 0.99,
                "tier": "canonical",
                "match_details": {},
            }

        monkeypatch.setattr(curator, "_chromaprint_prepass", hit)
        result = await curator.match_single_file(f, "Show", 1)
        assert result.episode_code == "S01E04"
        matcher.audio_plan.assert_not_called()

    @pytest.mark.parametrize("verdict", ["unprobed", "untagged", "match"])
    async def test_usable_audio_runs_asr_as_today(self, tmp_path, monkeypatch, verdict):
        from app.matcher.audio_streams import AudioPlan

        curator, matcher, f = self._curator(tmp_path, monkeypatch, AudioPlan(verdict))
        matcher.identify_episode.return_value = {
            "season": 1,
            "episode": 3,
            "confidence": 0.95,
            "match_details": {},
        }
        result = await curator.match_single_file(f, "Show", 1)
        assert result.episode_code == "S01E03"
        matcher.identify_episode.assert_called_once()

    async def test_across_seasons_refuses_once(self, tmp_path, monkeypatch):
        from app.matcher.audio_streams import AudioPlan

        curator, matcher, f = self._curator(
            tmp_path, monkeypatch, AudioPlan("foreign", None, ["ja"])
        )
        monkeypatch.setattr(curator, "_candidate_seasons", lambda show: [1, 2, 3])
        result = await curator.match_single_file(f, "Show", None)
        assert result.match_details["error"] == "audio_language_unsupported"
        assert matcher.audio_plan.call_count == 1
        matcher.identify_episode.assert_not_called()


@pytest.mark.unit
def test_refusal_message_ignores_commentary_languages():
    from app.matcher.audio_streams import AudioPlan
    from app.matcher.subtitle_utils import language_refusal_details

    plan = AudioPlan("foreign", None, ["ja", "en"], usable_languages=["ja"])
    details = language_refusal_details(plan)
    assert "only audio is Japanese," in details["message"]
    assert "English," not in details["message"].split("by English")[0]
    assert details["audio_languages"] == ["ja", "en"]
    assert details["usable_audio_languages"] == ["ja"]


@pytest.mark.unit
class TestMatchLanguageLadder:
    """A show matched in its own language: each track picks its language (#241, phase 2)."""

    @staticmethod
    def _curator(tmp_path, monkeypatch, streams):
        from app.core.match_language import current_match_language
        from app.matcher.audio_streams import AudioStream, plan_audio

        audio = [AudioStream(i, lang, "", 2, i == 0, False) for i, lang in enumerate(streams)]
        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        matcher = Mock()
        matcher.audio_plan.side_effect = lambda f, language=None: plan_audio(
            audio, language or current_match_language()
        )
        seen = []

        def identify(video_file, *args):
            # Runs in a worker thread: the language reaches it through the context.
            plan = matcher.audio_plan(video_file)
            seen.append((current_match_language(), plan.stream.audio_index))
            return {"season": 1, "episode": 3, "confidence": 0.95, "match_details": {}}

        matcher.identify_episode.side_effect = identify
        curator._matcher = matcher
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        async def no_prepass(**k):
            return None

        monkeypatch.setattr(curator, "_chromaprint_prepass", no_prepass)
        f = tmp_path / "ep.mkv"
        f.write_text("")
        return curator, matcher, f, seen

    async def _match(self, curator, f, language):
        from app.core.match_language import match_language_context

        with match_language_context(language):
            return await curator.match_single_file(f, "Babylon Berlin", 1)

    async def test_english_dub_preferred_over_original_language(self, tmp_path, monkeypatch):
        # English first: a dubbed disc stays on the English path.
        curator, _, f, seen = self._curator(tmp_path, monkeypatch, ["de", "en"])
        result = await self._match(curator, f, "de")
        assert result.episode_code == "S01E03"
        assert seen == [("en", 1)]

    async def test_original_first_language_prefers_its_own_stream(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.matcher.audio_streams.ORIGINAL_FIRST_LANGUAGES", frozenset({"de"}))
        curator, _, f, seen = self._curator(tmp_path, monkeypatch, ["en", "de"])
        result = await self._match(curator, f, "de")
        assert result.episode_code == "S01E03"
        assert seen == [("de", 1)]

    async def test_show_language_only_matches_in_it(self, tmp_path, monkeypatch):
        curator, _, f, seen = self._curator(tmp_path, monkeypatch, ["de"])
        await self._match(curator, f, "de")
        assert seen == [("de", 0)]

    async def test_english_dub_only_matches_in_english(self, tmp_path, monkeypatch):
        curator, _, f, seen = self._curator(tmp_path, monkeypatch, ["en"])
        await self._match(curator, f, "de")
        assert seen == [("en", 0)]

    async def test_untagged_audio_tries_the_show_language(self, tmp_path, monkeypatch):
        curator, _, f, seen = self._curator(tmp_path, monkeypatch, [None])
        await self._match(curator, f, "de")
        assert seen == [("de", 0)]

    async def test_neither_language_names_both(self, tmp_path, monkeypatch):
        curator, matcher, f, seen = self._curator(tmp_path, monkeypatch, ["ja"])
        result = await self._match(curator, f, "de")
        details = result.match_details
        assert details["error"] == "audio_language_unsupported"
        assert details["match_language"] == "de"
        assert (
            "only audio is Japanese, and Engram matches this show by German or English"
            in (details["message"])
        )
        assert seen == []

    async def test_english_job_unchanged(self, tmp_path, monkeypatch):
        curator, matcher, f, seen = self._curator(tmp_path, monkeypatch, ["de", "en"])
        await self._match(curator, f, "en")
        assert seen == [("en", 1)]
        assert matcher.audio_plan.call_args_list[0].args == (f,)


@pytest.mark.unit
class TestUnspacedScriptReview:
    """A confident match in ja/zh/th still goes to a person (maintainer decision 2)."""

    @staticmethod
    def _curator(tmp_path, monkeypatch, confidence):
        from app.matcher.audio_streams import AudioPlan

        curator = EpisodeCurator()
        curator._cache_dir = tmp_path
        matcher = Mock()
        matcher.audio_plan.return_value = AudioPlan("unprobed")
        matcher.identify_episode.return_value = {
            "season": 1,
            "episode": 3,
            "confidence": confidence,
            "match_details": {"score": 0.2},
        }
        curator._matcher = matcher
        monkeypatch.setattr(curator, "_ensure_initialized", lambda show, tmdb_id=None: True)

        async def no_prepass(**k):
            return None

        curator.llm_calls = []

        async def no_llm(**k):
            curator.llm_calls.append(k)
            return None

        monkeypatch.setattr(curator, "_chromaprint_prepass", no_prepass)
        monkeypatch.setattr(curator, "_maybe_add_llm_suggestion", no_llm)
        f = tmp_path / "ep.mkv"
        f.write_text("")
        return curator, f

    @pytest.mark.parametrize("language", ["ja", "zh", "th"])
    async def test_confident_unspaced_match_is_held(self, tmp_path, monkeypatch, language):
        from app.core.match_language import match_language_context

        curator, f = self._curator(tmp_path, monkeypatch, 0.97)
        with match_language_context(language):
            result = await curator.match_single_file(f, "Show", 1)
        assert result.episode_code == "S01E03"
        assert result.needs_review is True
        assert result.match_details["uncalibrated_language"] == language

    async def test_a_match_held_only_for_its_script_skips_the_llm(self, tmp_path, monkeypatch):
        # The hold pre-fills the match; a full-file Whisper pass plus an AI call
        # would only second-guess it.
        from app.core.match_language import match_language_context

        curator, f = self._curator(tmp_path, monkeypatch, 0.97)
        with match_language_context("ja"):
            result = await curator.match_single_file(f, "Show", 1)
        assert result.needs_review is True
        assert curator.llm_calls == []

    async def test_a_low_confidence_unspaced_match_still_asks_the_llm(self, tmp_path, monkeypatch):
        from app.core.match_language import match_language_context

        curator, f = self._curator(tmp_path, monkeypatch, 0.4)
        with match_language_context("ja"):
            await curator.match_single_file(f, "Show", 1)
        assert len(curator.llm_calls) == 1

    @pytest.mark.parametrize("language", ["de", "en"])
    async def test_spaced_scripts_file_as_before(self, tmp_path, monkeypatch, language):
        from app.core.match_language import match_language_context

        curator, f = self._curator(tmp_path, monkeypatch, 0.97)
        with match_language_context(language):
            result = await curator.match_single_file(f, "Show", 1)
        assert result.needs_review is False
        assert "uncalibrated_language" not in result.match_details

    async def test_low_confidence_unspaced_match_stays_rematchable(self, tmp_path, monkeypatch):
        from app.core.match_language import match_language_context

        curator, f = self._curator(tmp_path, monkeypatch, 0.4)
        with match_language_context("ja"):
            result = await curator.match_single_file(f, "Show", 1)
        assert result.needs_review is True
        assert "uncalibrated_language" not in result.match_details
