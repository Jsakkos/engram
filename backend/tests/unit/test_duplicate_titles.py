"""Titles that are a second listing of another title's video.

``game_of_thrones_s1d1_uhd.txt`` is a real MakeMKV scan, trimmed like the other
fixtures under tests/fixtures/makemkv_scans/. The disc holds three episodes and
lists each twice: as the playlist the menu plays (00800-00802.mpls, 9 chapters)
and as the bare clip that playlist plays (00045-00047.m2ts, no chapters). Each
pair has one clip, one runtime and one byte size, so ripping the disc as scanned
writes every episode twice: 97 GB for nothing.
"""

from pathlib import Path

import pytest

from app.core.analyst import TitleInfo, _clip_sequence, find_duplicate_titles
from app.core.extractor import MakeMKVExtractor

SCANS = Path(__file__).parent.parent / "fixtures" / "makemkv_scans"


def _scan(name: str) -> list[TitleInfo]:
    extractor = MakeMKVExtractor(makemkv_path=Path("/usr/bin/makemkvcon"))
    titles, _ = extractor._parse_disc_info((SCANS / name).read_text(encoding="utf-8"))
    return sorted(titles, key=lambda t: t.index)


def _title(
    index: int,
    source: str,
    segment_map: str,
    *,
    seconds: int = 3437,
    size: int = 32_265_867_264,
    chapters: int = 0,
) -> TitleInfo:
    return TitleInfo(
        index=index,
        duration_seconds=seconds,
        size_bytes=size,
        chapter_count=chapters,
        source_filename=source,
        segment_map=segment_map,
    )


@pytest.mark.unit
class TestRealScans:
    def test_playlist_and_its_bare_clip_are_one_video(self):
        titles = _scan("game_of_thrones_s1d1_uhd.txt")
        # The playlists (with chapters) are kept, the bare clips are redundant.
        assert find_duplicate_titles(titles) == {5: 1, 6: 4, 7: 2}

    @pytest.mark.parametrize(
        "name",
        [
            "south_park_s6d1_bluray.txt",
            # Seven episodes that all end on one shared clip (14)
            "south_park_s16d2_bluray.txt",
            "for_all_mankind_s1d4_bluray.txt",
            "glass_bluray.txt",
        ],
    )
    def test_blurays_without_a_second_listing(self, name):
        assert find_duplicate_titles(_scan(name)) == {}

    def test_dvd_titles_never_take_part(self):
        """Arrested Development t00 and t01 agree on runtime, byte size and cell
        map, but a DVD's cells are numbered per title, so nothing proves they
        are one video."""
        titles = _scan("arrested_development_s1d1_dvd.txt")
        assert (titles[0].duration_seconds, titles[0].size_bytes, titles[0].segment_map) == (
            titles[1].duration_seconds,
            titles[1].size_bytes,
            titles[1].segment_map,
        )
        assert find_duplicate_titles(titles) == {}


@pytest.mark.unit
class TestSameVideoRule:
    def test_same_clip_cut_to_another_runtime_is_not_a_duplicate(self):
        """Two playlists cut from one clip by in/out points list the same clip."""
        titles = [
            _title(0, "00001.mpls", "47", seconds=3437),
            _title(1, "00002.mpls", "47", seconds=1700),
        ]
        assert find_duplicate_titles(titles) == {}

    def test_same_clips_in_another_order_are_not_a_duplicate(self):
        """An obfuscated disc's decoy playlists shuffle the feature's clips: same
        clips, runtime and size, and only one of them plays in order."""
        titles = [
            _title(0, "00800.mpls", "1,2,3,4", chapters=20),
            _title(1, "00801.mpls", "1,3,2,4", chapters=20),
        ]
        assert find_duplicate_titles(titles) == {}

    def test_same_clip_at_another_size_is_not_a_duplicate(self):
        """A playlist that leaves some of the clip's streams out is smaller."""
        titles = [
            _title(0, "00800.mpls", "47", size=32_265_867_264),
            _title(1, "00047.m2ts", "47", size=30_000_000_000),
        ]
        assert find_duplicate_titles(titles) == {}

    def test_runtime_may_differ_by_a_rounded_second(self):
        titles = [
            _title(0, "00800.mpls", "47", seconds=3437, chapters=9),
            _title(1, "00047.m2ts", "47", seconds=3438),
        ]
        assert find_duplicate_titles(titles) == {1: 0}

    def test_ranges_and_lists_spell_the_same_clips(self):
        titles = [
            _title(0, "00800.mpls", "1-3,7", chapters=9),
            _title(1, "00801.mpls", "1,2,3,7"),
        ]
        assert find_duplicate_titles(titles) == {1: 0}

    @pytest.mark.parametrize("kwargs", [{"size": 0}, {"seconds": 0}], ids=["no size", "no runtime"])
    def test_a_title_without_size_or_runtime_is_not_compared(self, kwargs):
        titles = [_title(0, "00800.mpls", "47", **kwargs), _title(1, "00047.m2ts", "47", **kwargs)]
        assert find_duplicate_titles(titles) == {}

    def test_unreadable_segment_map_is_not_compared(self):
        titles = [_title(0, "00800.mpls", "x"), _title(1, "00047.m2ts", "x")]
        assert find_duplicate_titles(titles) == {}


@pytest.mark.unit
class TestWhichTitleIsKept:
    def test_most_chapters_wins(self):
        titles = [
            _title(0, "00047.m2ts", "47"),
            _title(1, "00802.mpls", "47", chapters=9),
        ]
        assert find_duplicate_titles(titles) == {0: 1}

    def test_playlist_wins_over_bare_clip_on_equal_chapters(self):
        titles = [_title(0, "00047.m2ts", "47"), _title(1, "00802.mpls", "47")]
        assert find_duplicate_titles(titles) == {0: 1}

    def test_lowest_index_wins_last(self):
        titles = [_title(3, "00801.mpls", "47"), _title(2, "00802.mpls", "47")]
        assert find_duplicate_titles(titles) == {3: 2}

    def test_three_listings_keep_one(self):
        titles = [
            _title(0, "00802.mpls", "47", chapters=9),
            _title(1, "00803.mpls", "47", chapters=9),
            _title(2, "00047.m2ts", "47"),
        ]
        assert find_duplicate_titles(titles) == {1: 0, 2: 0}

    def test_preferred_title_is_kept_over_a_better_ranked_one(self):
        """TheDiscDB's episode assignment is bound to the title it typed."""
        titles = _scan("game_of_thrones_s1d1_uhd.txt")
        assert find_duplicate_titles(titles, prefer={5}) == {1: 5, 6: 4, 7: 2}

    def test_excluded_title_is_neither_skipped_nor_kept(self):
        """An already-decided row (a Play All, a title skipped earlier)."""
        titles = _scan("game_of_thrones_s1d1_uhd.txt")
        assert find_duplicate_titles(titles, exclude={1}) == {6: 4, 7: 2}
        assert find_duplicate_titles(titles, exclude={5}) == {6: 4, 7: 2}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("segment_map", "expected"),
    [
        ("47", (47,)),
        ("1,2,3", (1, 2, 3)),
        ("1-3,7", (1, 2, 3, 7)),
        ("3, 1 ,2", (3, 1, 2)),
        ("", ()),
        ("a,b", ()),
        ("1,x", ()),
    ],
)
def test_clip_sequence(segment_map, expected):
    assert _clip_sequence(segment_map) == expected
