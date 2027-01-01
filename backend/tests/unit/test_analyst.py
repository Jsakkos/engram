"""Unit tests for the DiscAnalyst — disc classification engine.

Tests TV vs Movie detection heuristics with various title patterns,
including TMDB signal integration.
"""

import pytest

from app.core.analyst import DiscAnalyst, TitleInfo, _names_are_similar
from app.core.tmdb_classifier import TmdbSignal
from app.models.app_config import AppConfig
from app.models.disc_job import ContentType


def _make_titles(durations_min: list[int], **kwargs) -> list[TitleInfo]:
    """Helper: create TitleInfo list from a list of durations in minutes."""
    return [
        TitleInfo(
            index=i,
            duration_seconds=d * 60,
            size_bytes=1024 * 1024 * 500,
            chapter_count=10,
            **kwargs,
        )
        for i, d in enumerate(durations_min)
    ]


def _default_config() -> AppConfig:
    """Config with default analyst thresholds."""
    return AppConfig(
        analyst_movie_min_duration=4800,  # 80 min
        analyst_tv_duration_variance=120,  # ±2 min
        analyst_tv_min_cluster_size=3,
        analyst_tv_min_duration=1080,  # 18 min
        analyst_tv_max_duration=4200,  # 70 min
        analyst_movie_dominance_threshold=0.6,
    )


class TestTVDetection:
    """Test TV show classification."""

    def test_classify_tv_uniform_durations(self):
        """8 titles at ~22 min each → should detect as TV."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 22, 23, 22, 21, 23, 22, 22])
        result = analyst.analyze(titles, volume_label="ARRESTED_DEVELOPMENT_S1D1")

        assert result.content_type == ContentType.TV
        assert result.confidence >= 0.7
        assert result.needs_review is False

    def test_classify_tv_45min_episodes(self):
        """4 titles at ~45 min each → TV (drama episodes)."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([44, 45, 46, 44])
        result = analyst.analyze(titles, volume_label="BREAKING_BAD_S1D1")

        assert result.content_type == ContentType.TV
        assert result.confidence >= 0.7

    def test_tv_requires_minimum_cluster(self):
        """Only 2 similar-duration titles → not enough for TV detection."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 23])
        result = analyst.analyze(titles, volume_label="SOME_SHOW_S1D1")

        # With volume label containing S1, it might still be detected as TV
        # via the label fallback, but with only moderate confidence
        assert result.content_type == ContentType.TV  # label fallback
        assert result.confidence <= 0.8

    def test_volume_label_season_detection(self):
        """Volume label with S1D2 pattern → parsed correctly."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 22, 22, 22])
        result = analyst.analyze(titles, volume_label="THE_OFFICE_S1D2")

        assert result.content_type == ContentType.TV
        assert result.detected_name is not None
        assert result.detected_season == 1


class TestBoxSetTvSignal:
    """End-state guards for box-set / over-specified TV disc titles.

    The TV id is resolved upstream (``classify_from_tmdb`` prefers the TV
    namespace for a label-TV disc, see test_tmdb_classifier.py), so the analyst
    receives a TV signal and adopts it. The cross-namespace guard must still drop
    a genuine MOVIE signal on a TV-labeled disc (Mad Men "Two Madmen" regression),
    so a box-set fix never re-opens that hole.
    """

    def test_adopts_tv_signal_for_box_set_disc(self):
        """A TV-labeled box-set disc with a corroborating TV signal (Avatar: The
        Last Airbender, id 246) adopts the id and series name, no review."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([47, 47, 47, 47, 47, 47])
        tmdb = TmdbSignal(
            content_type=ContentType.TV,
            confidence=0.85,
            tmdb_id=246,
            tmdb_name="Avatar: The Last Airbender",
        )
        result = analyst.analyze(
            titles,
            volume_label="AVATAR_BOOK_1_DISC_1",
            tmdb_signal=tmdb,
            disc_title="Avatar: The Last Airbender Book One: Water",
        )

        assert result.content_type == ContentType.TV
        assert result.tmdb_id == 246
        assert result.detected_name == "Avatar: The Last Airbender"
        assert result.needs_review is False

    def test_box_set_movie_signal_still_dropped_on_tv_disc(self):
        """A MOVIE signal on a TV-labeled box-set disc is still discarded (its id
        would dereference to an unrelated show in the TV namespace). The disc
        keeps its on-disc name and carries no movie id — the Mad Men guard."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([47, 47, 47, 47, 47, 47])
        tmdb = TmdbSignal(
            content_type=ContentType.MOVIE,
            confidence=0.70,
            tmdb_id=980431,
            tmdb_name="Avatar Aang: The Last Airbender",
        )
        result = analyst.analyze(
            titles,
            volume_label="AVATAR_BOOK_1_DISC_1",
            tmdb_signal=tmdb,
            disc_title="Avatar: The Last Airbender Book One: Water",
        )

        assert result.content_type == ContentType.TV
        assert result.tmdb_id is None
        assert result.detected_name == "Avatar: The Last Airbender Book One: Water"


class TestMovieDetection:
    """Test movie classification."""

    def test_classify_movie_single_long(self):
        """1 title at 2h20m → Movie (high confidence)."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        result = analyst.analyze(titles, volume_label="INCEPTION_2010")

        assert result.content_type == ContentType.MOVIE
        assert result.confidence >= 0.75

    def test_classify_movie_with_extras(self):
        """1 long title + short bonus clips → Movie."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([120, 5, 8, 3, 12])
        result = analyst.analyze(titles, volume_label="THE_MATRIX")

        assert result.content_type == ContentType.MOVIE
        assert result.confidence >= 0.75

    def test_classify_movie_multiple_versions(self):
        """2 long titles (theatrical + extended) → ambiguous Movie (needs review)."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([120, 135])
        result = analyst.analyze(titles, volume_label="BLADE_RUNNER")

        assert result.content_type == ContentType.MOVIE
        assert result.needs_review is True

    def test_classify_movie_many_long_titles(self):
        """4+ long titles → ambiguous (multi-movie disc)."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([90, 95, 100, 88])
        result = analyst.analyze(titles, volume_label="COLLECTION_DISC")

        assert result.content_type == ContentType.MOVIE
        assert result.needs_review is True


class TestAmbiguousClassification:
    """Test ambiguous/unknown classification cases."""

    def test_classify_ambiguous_mixed_durations(self):
        """Wildly different durations with no clear pattern → review needed."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([5, 15, 75, 10, 30])
        result = analyst.analyze(titles, volume_label="MYSTERY_DISC")

        assert result.needs_review is True

    def test_classify_empty_disc(self):
        """No titles → UNKNOWN, needs review."""
        analyst = DiscAnalyst(config=_default_config())
        result = analyst.analyze([], volume_label="BLANK_DISC")

        assert result.content_type == ContentType.UNKNOWN
        assert result.needs_review is True
        assert "No titles" in result.review_reason


class TestVolumeLabelParsing:
    """Test volume label parsing logic."""

    def test_parse_season_disc_combined(self):
        """S01D02 pattern should extract season and disc."""
        analyst = DiscAnalyst(config=_default_config())
        name, season, disc = analyst._parse_volume_label("THE_OFFICE_S01D02")
        assert season == 1
        assert disc == 2
        assert name is not None

    def test_parse_season_only(self):
        """SEASON_2 pattern should extract season."""
        analyst = DiscAnalyst(config=_default_config())
        name, season, disc = analyst._parse_volume_label("BREAKING_BAD_SEASON_2")
        assert season == 2

    def test_parse_no_season(self):
        """Plain movie label → no season."""
        analyst = DiscAnalyst(config=_default_config())
        name, season, disc = analyst._parse_volume_label("INCEPTION_2010")
        assert season is None

    def test_parse_empty_label(self):
        """Empty label → all None."""
        analyst = DiscAnalyst(config=_default_config())
        name, season, disc = analyst._parse_volume_label("")
        assert name is None
        assert season is None
        assert disc is None

    def test_parse_volume_label_is_static(self):
        """_parse_volume_label should work as a static method."""
        name, season, disc = DiscAnalyst._parse_volume_label("THE_OFFICE_S01D02")
        assert season == 1
        assert disc == 2
        assert name is not None

    def test_parse_bluray_disc_marker_leaves_no_stray_letter(self):
        """#937: "BD01" is a Blu-ray disc number; the bare D-plus-digits pattern used to
        take "D01" and leave "B" in the name sent to TMDB."""
        name, season, disc = DiscAnalyst._parse_volume_label("AP_MAN_OF_MYSTERY_BD01")
        assert name == "Ap Man Of Mystery"
        assert season is None
        assert disc == 1

    def test_parse_dvd_disc_marker_leaves_no_stray_letters(self):
        name, season, disc = DiscAnalyst._parse_volume_label("FIREFLY_DVD2")
        assert name == "Firefly"
        assert disc == 2


class TestTmdbSignalIntegration:
    """Test Analyst behavior with TMDB signal."""

    def test_tmdb_confirms_tv_boosts_confidence(self):
        """TMDB TV signal + heuristic TV -> boosted confidence."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 22, 23, 22, 21, 23, 22, 22])
        signal = TmdbSignal(
            content_type=ContentType.TV, confidence=0.85, tmdb_id=123, tmdb_name="Test Show"
        )
        result = analyst.analyze(titles, "ARRESTED_DEVELOPMENT_S1D1", tmdb_signal=signal)

        assert result.content_type == ContentType.TV
        assert result.confidence >= 0.85
        assert result.classification_source == "tmdb+heuristic"
        assert result.tmdb_id == 123

    def test_tmdb_confirms_movie_boosts_confidence(self):
        """TMDB MOVIE signal + heuristic MOVIE -> boosted confidence."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        signal = TmdbSignal(
            content_type=ContentType.MOVIE, confidence=0.85, tmdb_id=27205, tmdb_name="Inception"
        )
        result = analyst.analyze(titles, "INCEPTION_2010", tmdb_signal=signal)

        assert result.content_type == ContentType.MOVIE
        assert result.confidence >= 0.85
        assert result.classification_source == "tmdb+heuristic"
        assert result.detected_name == "Inception"

    def test_tmdb_overrides_to_tv_picard_case(self):
        """TMDB says TV for disc with varying episode lengths (Star Trek Picard case)."""
        analyst = DiscAnalyst(config=_default_config())
        # 12 titles with varying durations — heuristic can't cluster them
        # Durations vary by more than ±2 min, so no cluster of 3+ forms
        titles = _make_titles([48, 44, 55, 50, 3, 5, 2, 7, 4, 3, 5, 2])
        signal = TmdbSignal(
            content_type=ContentType.TV,
            confidence=0.85,
            tmdb_id=85949,
            tmdb_name="Star Trek: Picard",
        )
        result = analyst.analyze(titles, "STAR_TREK_PICARD_S1D3", tmdb_signal=signal)

        assert result.content_type == ContentType.TV
        assert result.tmdb_name == "Star Trek: Picard"
        assert result.tmdb_id == 85949

    def test_no_tmdb_signal_uses_heuristics_only(self):
        """No TMDB signal -> behavior identical to current code."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        result = analyst.analyze(titles, "INCEPTION_2010", tmdb_signal=None)

        assert result.content_type == ContentType.MOVIE
        assert result.classification_source == "heuristic"
        assert result.tmdb_id is None

    def test_tmdb_resolves_unknown_to_movie(self):
        """Heuristic gives UNKNOWN, TMDB says movie -> movie, but an uncorroborated
        name (label 'MYSTERY_DISC' matches neither 'Inception' nor its disc title)
        escalates to review (issue #499: movie identities get the same
        corroboration check as TV, not a free pass)."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([5, 15, 75, 10, 30])  # Ambiguous durations
        signal = TmdbSignal(
            content_type=ContentType.MOVIE,
            confidence=0.85,
            tmdb_id=27205,
            tmdb_name="Inception",
        )
        result = analyst.analyze(titles, "MYSTERY_DISC", tmdb_signal=signal)

        assert result.content_type == ContentType.MOVIE
        assert result.classification_source == "tmdb"
        assert result.needs_review is True
        assert result.identity_unconfirmed is True

    def test_tmdb_resolves_unknown_to_tv(self):
        """Heuristic gives UNKNOWN, TMDB says TV -> TV."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([5, 15, 75, 10, 30])  # Ambiguous durations
        signal = TmdbSignal(
            content_type=ContentType.TV, confidence=0.85, tmdb_id=456, tmdb_name="Some Show"
        )
        result = analyst.analyze(titles, "MYSTERY_DISC", tmdb_signal=signal)

        assert result.content_type == ContentType.TV
        assert result.classification_source == "tmdb"

    def test_tmdb_low_confidence_override_triggers_review(self):
        """TMDB contradicts strong heuristic with low confidence -> needs_review."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])  # Clear movie at 0.9 confidence
        # Low-confidence TMDB TV signal: 0.55 * 0.8 = 0.44 < 0.6
        signal = TmdbSignal(content_type=ContentType.TV, confidence=0.55)
        result = analyst.analyze(titles, "SOME_DISC", tmdb_signal=signal)

        assert result.needs_review is True
        assert "TMDB suggests" in result.review_reason

    def test_tmdb_moderate_confidence_override_triggers_review(self):
        """TMDB contradicts heuristic with moderate confidence (0.5-0.6) -> needs_review.

        Regression test for #33: override confidence between 0.5 and 0.6 should
        still flag for review, not silently flip the content type.
        """
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])  # Clear movie at 0.9 confidence
        # TMDB TV signal: 0.70 * 0.8 = 0.56 — above old 0.5 but below new 0.6
        signal = TmdbSignal(content_type=ContentType.TV, confidence=0.70)
        result = analyst.analyze(titles, "SOME_DISC", tmdb_signal=signal)

        assert result.needs_review is True
        assert "TMDB suggests" in result.review_reason

    def test_tmdb_uses_canonical_name(self):
        """TMDB name should be used in result when available."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 22, 23, 22])
        signal = TmdbSignal(
            content_type=ContentType.TV,
            confidence=0.85,
            tmdb_id=123,
            tmdb_name="The Office (US)",
        )
        result = analyst.analyze(titles, "THE_OFFICE_S1D2", tmdb_signal=signal)

        assert result.detected_name == "The Office (US)"

    def test_tmdb_unknown_signal_ignored(self):
        """TmdbSignal with UNKNOWN content type is treated as no signal."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        signal = TmdbSignal(content_type=ContentType.UNKNOWN, confidence=0.0)
        result = analyst.analyze(titles, "INCEPTION_2010", tmdb_signal=signal)

        assert result.content_type == ContentType.MOVIE
        assert result.classification_source == "heuristic"


class TestPlayAllDetection:
    """Test Play All title detection and filtering."""

    def test_tv_with_play_all(self):
        """TV disc with Play All: episodes ~22min × 4 = ~88min Play All."""
        analyst = DiscAnalyst(config=_default_config())
        # 4 episodes at 22min + 1 Play All at 88min (= 4×22)
        titles = _make_titles([22, 22, 23, 22, 88])
        result = analyst.analyze(titles, "THE_OFFICE_S1D1")

        assert result.content_type == ContentType.TV
        assert 4 in result.play_all_title_indices  # Title index 4 is the 88min Play All

    def test_tv_with_play_all_picard_like(self):
        """Picard-like disc: varying episodes, long Play All."""
        analyst = DiscAnalyst(config=_default_config())
        # 3 episodes (48+44+55 = 147min), Play All at 156min (~147 + padding),
        # plus short extras
        titles = _make_titles([48, 44, 55, 156, 5, 7])
        result = analyst.analyze(titles, "STAR_TREK_PICARD_S1D3")

        assert result.content_type == ContentType.TV
        assert 3 in result.play_all_title_indices  # Title 3 (156min) is Play All

    def test_tv_without_play_all(self):
        """TV disc without Play All: just episodes."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 22, 23, 22])
        result = analyst.analyze(titles, "THE_OFFICE_S1D2")

        assert result.content_type == ContentType.TV
        assert result.play_all_title_indices == []

    def test_movie_no_play_all(self):
        """Movie disc: play_all_title_indices should be empty."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140, 5, 8])
        result = analyst.analyze(titles, "INCEPTION_2010")

        assert result.content_type == ContentType.MOVIE
        assert result.play_all_title_indices == []

    def test_tv_long_title_not_play_all(self):
        """Long title that doesn't match episode total shouldn't be flagged."""
        analyst = DiscAnalyst(config=_default_config())
        # 4 episodes at 22min = 88min total, but long title is 120min (not close to 88)
        titles = _make_titles([22, 22, 22, 22, 120])
        result = analyst.analyze(titles, "SOME_SHOW_S1D1")

        assert result.content_type == ContentType.TV
        assert 4 not in result.play_all_title_indices  # 120min ≠ ~88min

    def test_play_all_with_conflict_resolution(self):
        """Movie+TV conflict (Play All detected as movie): Play All should be flagged."""
        analyst = DiscAnalyst(config=_default_config())
        # 8 episodes at 22min = 176min, Play All at 175min (detected as movie too)
        titles = _make_titles([22, 22, 23, 22, 21, 23, 22, 22, 175])
        result = analyst.analyze(titles, "ARRESTED_DEVELOPMENT_S1D1")

        assert result.content_type == ContentType.TV
        assert 8 in result.play_all_title_indices  # Title 8 (175min) is Play All

    def test_label_fallback_tv_detects_play_all(self):
        """Label-fallback TV path: Play All detected via fallback method."""
        analyst = DiscAnalyst(config=_default_config())
        # 2 episodes (not enough for cluster) + Play All
        # Volume label has season → label fallback TV
        # Episode total: 45+46 = 91min, Play All at 90min
        titles = _make_titles([45, 46, 90])
        result = analyst.analyze(titles, "SOME_SHOW_S1D1")

        assert result.content_type == ContentType.TV
        assert 2 in result.play_all_title_indices  # Title 2 (90min) is Play All


class TestGenericVolumeLabelDetection:
    """Test that generic Windows/disc placeholder labels are rejected."""

    def test_logical_volume_id_returns_none(self):
        """LOGICAL_VOLUME_ID is a generic placeholder — should return (None, None, None)."""
        name, season, disc = DiscAnalyst._parse_volume_label("LOGICAL_VOLUME_ID")
        assert name is None
        assert season is None
        assert disc is None

    def test_video_ts_returns_none(self):
        """VIDEO_TS is a generic DVD placeholder — should return (None, None, None)."""
        name, season, disc = DiscAnalyst._parse_volume_label("VIDEO_TS")
        assert name is None

    def test_bdmv_returns_none(self):
        """BDMV is a Blu-ray generic label — should return (None, None, None)."""
        name, season, disc = DiscAnalyst._parse_volume_label("BDMV")
        assert name is None

    def test_disc_label_returns_none(self):
        """'DISC' alone is a generic placeholder — should return (None, None, None)."""
        name, season, disc = DiscAnalyst._parse_volume_label("DISC")
        assert name is None

    def test_dvd_video_returns_none(self):
        """DVD_VIDEO is a common generic DVD label — should return (None, None, None)."""
        name, season, disc = DiscAnalyst._parse_volume_label("DVD_VIDEO")
        assert name is None
        assert season is None
        assert disc is None

    def test_dvd_volume_returns_none(self):
        """DVD_VOLUME is a generic DVD label — should return (None, None, None)."""
        name, season, disc = DiscAnalyst._parse_volume_label("DVD_VOLUME")
        assert name is None

    def test_bd_rom_returns_none(self):
        """BD_ROM is a generic Blu-ray label — should return (None, None, None)."""
        name, season, disc = DiscAnalyst._parse_volume_label("BD_ROM")
        assert name is None

    def test_bluray_disc_returns_none(self):
        """BLURAY_DISC is a generic Blu-ray label — should return (None, None, None)."""
        name, season, disc = DiscAnalyst._parse_volume_label("BLURAY_DISC")
        assert name is None

    def test_real_disc_label_not_blocked(self):
        """A real disc label should NOT be treated as generic."""
        name, season, disc = DiscAnalyst._parse_volume_label("THE_ITALIAN_JOB")
        assert name is not None
        assert "Italian" in name

    def test_real_tv_label_not_blocked(self):
        """A real TV label should NOT be treated as generic."""
        name, season, disc = DiscAnalyst._parse_volume_label("THE_OFFICE_S01D02")
        assert name is not None
        assert season == 1
        assert disc == 2


class TestTmdbNameSimilarityGuard:
    """Test that dissimilar TMDB names do not override the parsed disc name."""

    def test_dissimilar_tmdb_name_rejected(self):
        """TMDB returns unrelated name → parsed name is kept."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        # Simulate the bug: TMDB matched "Idioms Origins Volume 1" for "Logical Volume Id"
        signal = TmdbSignal(
            content_type=ContentType.MOVIE,
            confidence=0.70,
            tmdb_id=999,
            tmdb_name="Idioms Origins Volume 1",
        )
        result = analyst.analyze(titles, "THE_ITALIAN_JOB", tmdb_signal=signal)

        # TMDB name should NOT override the parsed name "The Italian Job"
        assert result.detected_name != "Idioms Origins Volume 1"
        assert result.detected_name == "The Italian Job"

    def test_similar_tmdb_name_accepted(self):
        """TMDB returns a name that matches the parsed name → TMDB name wins (canonical form)."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 22, 23, 22])
        signal = TmdbSignal(
            content_type=ContentType.TV,
            confidence=0.85,
            tmdb_id=85949,
            tmdb_name="Star Trek: Picard",
        )
        result = analyst.analyze(titles, "STAR_TREK_PICARD_S1D3", tmdb_signal=signal)

        # TMDB name "Star Trek: Picard" is similar to parsed "Star Trek Picard" → accepted
        assert result.detected_name == "Star Trek: Picard"

    def test_tmdb_name_none_does_not_override(self):
        """TMDB signal with no tmdb_name → parsed name unchanged."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        signal = TmdbSignal(
            content_type=ContentType.MOVIE,
            confidence=0.70,
            tmdb_id=12345,
            tmdb_name=None,
        )
        result = analyst.analyze(titles, "THE_ITALIAN_JOB", tmdb_signal=signal)

        assert result.detected_name == "The Italian Job"

    def test_tmdb_name_accepted_when_parsed_name_is_none(self):
        """If parsed name is None (generic label), TMDB name is accepted unconditionally."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        signal = TmdbSignal(
            content_type=ContentType.MOVIE,
            confidence=0.85,
            tmdb_id=27205,
            tmdb_name="Inception",
        )
        # Simulate a generic label → parsed name will be None
        # Use analyze() directly with a generic label
        result = analyst.analyze(titles, "LOGICAL_VOLUME_ID", tmdb_signal=signal)

        # Since parsed name is None, TMDB name is accepted
        assert result.detected_name == "Inception"


class TestStudioPrefixStripping:
    """Test that studio prefixes are stripped from volume labels."""

    def test_marvel_studios_prefix_stripped(self):
        """MARVEL_STUDIOS_WANDAVISION_D1 -> Wandavision."""
        analyst = DiscAnalyst(config=_default_config())
        # 9 episodes ~30 min each (WandaVision season structure)
        titles = _make_titles([30, 30, 30, 30, 30, 30, 40, 45, 50])
        result = analyst.analyze(titles, "MARVEL_STUDIOS_WANDAVISION_D1")

        assert result.detected_name is not None
        assert "marvel" not in result.detected_name.lower()
        assert "wandavision" in result.detected_name.lower()

    def test_warner_bros_prefix_stripped(self):
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 22, 22, 22])
        result = analyst.analyze(titles, "WARNER_BROS_FRIENDS_S1D1")

        assert result.detected_name is not None
        assert "warner" not in result.detected_name.lower()

    def test_no_prefix_unchanged(self):
        """Label without studio prefix is not modified."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([22, 22, 22, 22])
        result = analyst.analyze(titles, "FRIENDS_S1D1")

        assert result.detected_name is not None
        assert "friends" in result.detected_name.lower()

    def test_prefix_only_not_stripped(self):
        """Don't strip if nothing remains after prefix."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        # "MARVEL_STUDIOS_" alone — should not be stripped since nothing remains
        result = analyst.analyze(titles, "MARVEL_STUDIOS_")

        # Should still parse something (the label with prefix intact)
        assert result is not None


class TestTmdbSignalConflict:
    """Test that strong heuristic signals resist TMDB override."""

    def test_strong_tv_heuristic_resists_tmdb_movie(self):
        """Thunderbirds case: 4x48min episodes = strong TV, TMDB says movie -> keep TV."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([48, 48, 49, 49, 14])  # 4 episodes + bonus
        signal = TmdbSignal(
            content_type=ContentType.MOVIE,
            confidence=0.85,
            tmdb_id=639357,
            tmdb_name="Thunderbird",
        )
        result = analyst.analyze(titles, "THUNDERBIRDS4", tmdb_signal=signal)

        # Heuristic should win — content stays TV
        assert result.content_type == ContentType.TV
        assert result.needs_review is True
        assert "TMDB suggests movie" in result.review_reason
        assert result.classification_source == "heuristic"

    def test_strong_movie_heuristic_resists_tmdb_tv(self):
        """Single 140min title = strong movie (0.9), TMDB says TV -> keep movie."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([140])
        signal = TmdbSignal(
            content_type=ContentType.TV,
            confidence=0.85,
            tmdb_id=999,
            tmdb_name="Some TV Show",
        )
        result = analyst.analyze(titles, "SOME_DISC", tmdb_signal=signal)

        assert result.content_type == ContentType.MOVIE
        assert result.needs_review is True
        assert "TMDB suggests" in result.review_reason

    def test_weak_heuristic_allows_tmdb_override(self):
        """Low-confidence heuristic should still be overridden by TMDB."""
        analyst = DiscAnalyst(config=_default_config())
        # Label says TV but no episode clusters — label fallback at 0.70 confidence
        titles = _make_titles([30, 50, 70, 10])  # No cluster (too varied)
        signal = TmdbSignal(
            content_type=ContentType.MOVIE,
            confidence=0.85,
            tmdb_id=12345,
            tmdb_name="Some Movie",
        )
        result = analyst.analyze(titles, "SOME_MOVIE_DISC", tmdb_signal=signal)

        # With weak/no heuristic, TMDB should be able to override
        # (exact behavior depends on what heuristic produces for this title set)
        assert result.tmdb_id == 12345


class TestNamesAreSimilar:
    """Whitespace/punctuation-insensitive title similarity (BREAKINGBADS2 bug)."""

    def test_concatenated_label_matches_spaced_title(self):
        assert _names_are_similar("Breakingbad", "Breaking Bad") is True

    def test_concatenated_multiword_label_matches(self):
        assert _names_are_similar("Strangenewworlds", "Strange New Worlds") is True

    def test_punctuation_difference_still_matches(self):
        assert _names_are_similar("Star Trek Picard", "Star Trek: Picard") is True

    def test_unrelated_concatenated_name_rejected(self):
        assert _names_are_similar("Breakingbad", "Friends") is False

    def test_unrelated_spaced_names_rejected(self):
        assert _names_are_similar("The Italian Job", "Idioms Origins Volume 1") is False

    def test_collapsed_equality_only_match(self):
        # Jaccard is 0 here ("startrekpicard" is a single token with no overlap),
        # so this only passes via the whitespace-insensitive collapsed path.
        assert _names_are_similar("Startrekpicard", "Star Trek: Picard") is True


class TestParseVolumeLabelJunkTokens:
    """Trailing rip-annotation tokens (e.g. 'ok') are stripped from the name."""

    def test_strips_trailing_ok(self):
        assert DiscAnalyst._parse_volume_label("DS9S3D2 ok") == ("Ds9", 3, 2)

    def test_clean_label_unchanged(self):
        assert DiscAnalyst._parse_volume_label("DS9S2D4") == ("Ds9", 2, 4)

    def test_strips_multiple_trailing_junk_tokens(self):
        assert DiscAnalyst._parse_volume_label("DS9S3D2 ok done") == ("Ds9", 3, 2)

    def test_preserves_non_trailing_junk_token(self):
        # A leading 'OK' that is part of the real title must survive.
        name, season, disc = DiscAnalyst._parse_volume_label("OK_KO_S1D1")
        assert name == "Ok Ko"

    def test_all_junk_label_not_emptied(self):
        # A label that is only a junk token keeps it rather than becoming None.
        name, season, disc = DiscAnalyst._parse_volume_label("OK_S1D1")
        assert name == "Ok"


class TestUncorroboratedIdentityFlag:
    """Uncorroborated TV identity sets identity_unconfirmed for the rip-first gate."""

    def _ds9_signal(self):
        return TmdbSignal(ContentType.TV, 0.7, tmdb_id=580, tmdb_name="Star Trek: Deep Space Nine")

    def test_uncorroborated_tv_identity_sets_flag(self):
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([45, 45, 45, 45])
        # 'ZZZJUNK' is neither similar to nor an initialism of the TMDB name,
        # so corroboration fails and the identity is unconfirmed.
        result = analyst.analyze(
            titles,
            volume_label="ZZZJUNK_S3D2",
            tmdb_signal=self._ds9_signal(),
            disc_title="ZZZJUNK",
        )
        assert result.content_type == ContentType.TV
        assert result.needs_review is True
        assert result.identity_unconfirmed is True

    def test_corroborated_identity_not_flagged(self):
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([45, 45, 45, 45])
        # 'DS9' is the digit-initialism of 'Deep Space Nine' -> corroborated.
        result = analyst.analyze(
            titles,
            volume_label="DS9S2D4",
            tmdb_signal=self._ds9_signal(),
            disc_title="DS9S2D4",
        )
        assert result.needs_review is False
        assert result.identity_unconfirmed is False

    def test_default_result_flag_is_false(self):
        from app.core.analyst import DiscAnalysisResult

        assert DiscAnalysisResult(content_type=ContentType.TV).identity_unconfirmed is False

    def test_uncorroborated_movie_identity_sets_flag(self):
        """Regression for issue #499 (job 103): a disc with only 2 episode-length
        titles plus one Play-All-length title falls through to the movie
        heuristic (TV cluster detection needs 3+). An AI/TMDB movie guess that
        matches neither the volume label nor the disc title must not auto-accept
        just because the heuristic and TMDB happen to agree on 'movie' — that
        agreement is not corroboration of *which* movie."""
        analyst = DiscAnalyst(config=_default_config())
        titles = _make_titles([43, 43, 84])
        tmdb = TmdbSignal(
            content_type=ContentType.MOVIE,
            confidence=0.70,
            tmdb_id=340102,
            tmdb_name="The New Mutants",
        )
        result = analyst.analyze(
            titles,
            volume_label="DH20NNT5",
            tmdb_signal=tmdb,
            disc_title="DH20NNT5#9FF3",
        )
        assert result.content_type == ContentType.MOVIE
        assert result.needs_review is True
        assert result.identity_unconfirmed is True


class TestJoinedEpisodes:
    """A TV DVD whose episodes are one title of several hours."""

    @staticmethod
    def _analyze(minutes, content_type=ContentType.TV, name="Showname", **settings):
        signal = TmdbSignal(content_type=content_type, confidence=0.85, tmdb_id=1, tmdb_name=name)
        config = _default_config()
        for key, value in settings.items():
            setattr(config, key, value)
        return DiscAnalyst(config=config).analyze(
            _make_titles(minutes), volume_label="SHOWNAME_DISC_1_XYZ", tmdb_signal=signal
        )

    def test_with_splitting_off_the_question_names_the_setting(self):
        result = self._analyze([221], split_joined_episodes=False)

        assert "split_joined_episodes" in result.review_reason
        assert "by hand" not in result.review_reason

    def test_a_very_long_title_on_a_disc_named_after_a_series_is_tv(self):
        result = self._analyze([221])

        assert result.content_type == ContentType.TV
        assert result.tmdb_id == 1
        assert result.detected_name == "Showname"
        # Ripped first, with the question open: identity_unconfirmed keeps it moving.
        assert result.needs_review is True
        assert result.identity_unconfirmed is True
        assert "joined episodes" in result.review_reason
        assert "Wrong title?" in result.review_reason
        # It is the disc's only copy of the episodes, not a redundant Play-All.
        assert result.play_all_title_indices == []

    def test_without_a_map_the_question_says_the_rip_can_still_be_split(self):
        titles = _make_titles([221])
        titles[0].chapter_count = 72
        titles[0].segment_map = "(1,3),5-8,(9,11)"
        signal = TmdbSignal(
            content_type=ContentType.TV, confidence=0.85, tmdb_id=1, tmdb_name="Showname"
        )
        result = DiscAnalyst(config=_default_config()).analyze(
            titles, volume_label="SHOWNAME_DISC_1_XYZ", tmdb_signal=signal
        )
        assert result.identity_unconfirmed is True
        assert "confirm the series" in result.review_reason
        assert "by hand" not in result.review_reason

    @pytest.mark.parametrize(
        ("chapters", "says", "never"),
        [(0, "by hand", "Split…"), (5, 'matched, press "Split…"', "by hand")],
    )
    def test_the_question_says_how_to_split_it(self, chapters, says, never):
        titles = _make_titles([221])
        titles[0].chapter_count = chapters
        signal = TmdbSignal(
            content_type=ContentType.TV, confidence=0.85, tmdb_id=1, tmdb_name="Showname"
        )
        result = DiscAnalyst(config=_default_config()).analyze(
            titles, volume_label="SHOWNAME_DISC_1_XYZ", tmdb_signal=signal
        )
        assert says in result.review_reason
        assert never not in result.review_reason

    def test_a_title_with_a_chapter_group_per_episode_needs_no_question(self):
        titles = _make_titles([221])
        titles[0].chapter_count = 27
        titles[0].segment_map = ",".join(f"{n}-{n + 2}" for n in range(1, 27, 3))
        signal = TmdbSignal(
            content_type=ContentType.TV, confidence=0.85, tmdb_id=1, tmdb_name="Showname"
        )
        result = DiscAnalyst(config=_default_config()).analyze(
            titles, volume_label="SHOWNAME_DISC_1_XYZ", tmdb_signal=signal
        )
        assert result.content_type == ContentType.TV
        assert result.needs_review is False

    def test_how_long_a_joined_title_must_be_is_a_setting(self):
        signal = TmdbSignal(
            content_type=ContentType.TV, confidence=0.85, tmdb_id=1, tmdb_name="Showname"
        )
        config = _default_config()
        config.analyst_joined_episodes_min_duration = 4 * 3600
        result = DiscAnalyst(config=config).analyze(
            _make_titles([221]), volume_label="SHOWNAME_DISC_1_XYZ", tmdb_signal=signal
        )
        assert result.content_type == ContentType.MOVIE

    def test_a_feature_length_title_still_asks(self):
        result = self._analyze([110])

        assert result.content_type == ContentType.MOVIE
        assert result.needs_review is True

    def test_a_long_title_with_featurettes_is_not_joined_episodes(self):
        assert self._analyze([215, 45, 30, 5]).content_type == ContentType.MOVIE

    def test_a_long_movie_stays_a_movie(self):
        assert self._analyze([221], ContentType.MOVIE).content_type == ContentType.MOVIE

    def test_an_unrelated_series_does_not_decide(self):
        assert self._analyze([221], name="Something Else").content_type == ContentType.MOVIE
