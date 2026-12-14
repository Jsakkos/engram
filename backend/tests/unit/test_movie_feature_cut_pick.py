"""auto_curate picks the cut closest to TMDB runtime among DISTINCT cuts (SPEC-056)."""

from app.core.analyst import TitleInfo, select_movie_main_feature

GB = 1_000_000_000


def _t(i, minutes):
    return TitleInfo(
        index=i, duration_seconds=minutes * 60, size_bytes=minutes * GB // 4, chapter_count=20
    )


def test_theatrical_and_extended_still_review_by_default():
    d = select_movie_main_feature([_t(0, 136), _t(1, 178), _t(2, 5)], 140)
    assert d.needs_review and d.feature_index is None


def test_distinct_cuts_pick_closest_to_runtime_when_enabled():
    d = select_movie_main_feature([_t(0, 136), _t(1, 178), _t(2, 5)], 140, prefer_runtime_cut=True)
    assert not d.needs_review and d.feature_index == 0 and set(d.extra_indices) == {1, 2}


def test_obfuscation_playlists_still_review():
    # Same length within 60 s: playlist obfuscation, choosing one may scramble the film.
    titles = [
        _t(0, 136),
        TitleInfo(
            index=1, duration_seconds=136 * 60 + 20, size_bytes=136 * GB // 4, chapter_count=20
        ),
    ]
    d = select_movie_main_feature(titles, 140, prefer_runtime_cut=True)
    assert d.needs_review


def test_no_runtime_still_reviews():
    d = select_movie_main_feature([_t(0, 136), _t(1, 178)], None, prefer_runtime_cut=True)
    assert d.needs_review
