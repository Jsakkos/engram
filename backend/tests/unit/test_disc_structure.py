"""Reading a Blu-ray's own playlist structure (SPEC-058, phase 1).

The MPLS bytes are built here to the BDMV layout (libbluray ``mpls_parse.c``),
not to the parser's expectations: a ``PlayItem`` body is clip stem (5),
codec id (4), reserved (1), multi-angle/connection (1), ``ref_to_STC_id`` (1),
``IN_time`` (4), ``OUT_time`` (4), ``UO_mask_table`` (8), then whatever the
declared length still covers.
"""

import struct
from pathlib import Path

from app.core.analyst import TitleInfo
from app.core.disc_structure import (
    TICKS_PER_SECOND,
    DiscStructure,
    LanguageVariant,
    PlaylistInfo,
    coverage_gaps,
    find_language_variants,
    mark_redundant,
    parse_mpls_bytes,
    read_bdmv,
)

# --- synthetic MPLS builders ------------------------------------------------


def _playitem(
    clip: str,
    in_ticks: int,
    out_ticks: int,
    *,
    codec: bytes = b"M2TS",
    tail: bytes = b"\x00" * 4,
) -> bytes:
    """One ``PlayItem``: ``u16 length`` then a body laid out per BDMV."""
    body = (
        clip.encode("ascii")  # 0-4   clip stem
        + codec  # 5-8   codec identifier
        + b"\x00"  # 9     reserved
        + b"\x01"  # 10    is_multi_angle (bit 4) = 0, connection_condition = 1
        + b"\x00"  # 11    ref_to_STC_id
        + struct.pack(">I", in_ticks)  # 12-15 IN_time
        + struct.pack(">I", out_ticks)  # 16-19 OUT_time
        + b"\xff" * 8  # 20-27 UO_mask_table
        + tail  # rest, skipped by the declared length
    )
    return struct.pack(">H", len(body)) + body


def _seconds(clip: str, start: float, seconds: float, **kw) -> bytes:
    """A PlayItem playing ``seconds`` of ``clip`` from ``start`` seconds."""
    in_t = int(start * TICKS_PER_SECOND)
    return _playitem(clip, in_t, in_t + int(seconds * TICKS_PER_SECOND), **kw)


def _mpls(items: list[bytes], *, version: bytes = b"0200", pad: int = 7) -> bytes:
    """Header (40 bytes) + ``pad`` filler bytes + ``PlayList()``.

    The filler moves ``PlayList()`` away from offset 40 so the reader has to
    honour the header's start address instead of assuming it.
    """
    playlist_body = (
        b"\x00\x00"  # reserved
        + struct.pack(">H", len(items))  # number_of_PlayItems
        + struct.pack(">H", 0)  # number_of_SubPaths
        + b"".join(items)
    )
    playlist = struct.pack(">I", len(playlist_body)) + playlist_body
    playlist_start = 40 + pad
    mark_start = playlist_start + len(playlist)
    header = (
        b"MPLS"
        + version
        + struct.pack(">I", playlist_start)
        + struct.pack(">I", mark_start)
        + struct.pack(">I", 0)  # extension_start
        + b"\x00" * 20  # reserved
    )
    assert len(header) == 40
    # Empty PlayListMark() so mark_start points at something real.
    marks = struct.pack(">I", 2) + struct.pack(">H", 0)
    return header + b"\x00" * pad + playlist + marks


def _write_playlist(root: Path, playlist_id: str, data: bytes) -> None:
    playlist_dir = root / "BDMV" / "PLAYLIST"
    playlist_dir.mkdir(parents=True, exist_ok=True)
    (playlist_dir / f"{playlist_id}.mpls").write_bytes(data)


# --- the fixture itself ----------------------------------------------------


def test_fixture_puts_in_and_out_time_at_bytes_12_and_16():
    """Guard the builder: a fixture that mirrors a wrong parser proves nothing."""
    item = _playitem("00029", 0x01020304, 0x0A0B0C0D)
    length = struct.unpack(">H", item[:2])[0]
    body = item[2:]
    assert length == len(body)
    assert body[0:5] == b"00029"
    assert body[5:9] == b"M2TS"
    assert struct.unpack(">I", body[12:16])[0] == 0x01020304
    assert struct.unpack(">I", body[16:20])[0] == 0x0A0B0C0D


# --- parse_mpls_bytes ------------------------------------------------------


def test_two_clips_give_ordered_clip_ids_and_summed_duration():
    data = _mpls([_seconds("00001", 0, 600), _seconds("00002", 12.5, 300)])

    assert parse_mpls_bytes(data, "00029") == PlaylistInfo(
        playlist_id="00029", clip_ids=("00001", "00002"), duration_seconds=900
    )


def test_clip_order_is_playback_order_not_sorted():
    data = _mpls([_seconds("00007", 0, 60), _seconds("00003", 0, 60)])

    info = parse_mpls_bytes(data, "00100")

    assert info is not None
    assert info.clip_ids == ("00007", "00003")


def test_fractional_duration_floors_rather_than_rounds():
    # 599.9 s + 0.9 s = 600.8 s: rounding would give 601.
    items = [
        _playitem("00001", 0, int(599.9 * TICKS_PER_SECOND)),
        _playitem("00002", 90_000, 90_000 + int(0.9 * TICKS_PER_SECOND)),
    ]
    info = parse_mpls_bytes(_mpls(items), "00001")

    assert info is not None
    assert info.duration_seconds == 600


def test_declared_length_is_honoured_past_the_known_fields():
    """A longer PlayItem (angles, STN table) must not shift the next item."""
    items = [
        _seconds("00001", 0, 100, tail=b"\xab" * 37),
        _seconds("00002", 0, 50),
    ]
    info = parse_mpls_bytes(_mpls(items), "00010")

    assert info is not None
    assert info.clip_ids == ("00001", "00002")
    assert info.duration_seconds == 150


def test_fmts_codec_and_version_0300_are_accepted():
    data = _mpls([_seconds("00004", 0, 120, codec=b"FMTS")], version=b"0300")

    info = parse_mpls_bytes(data, "00004")

    assert info is not None
    assert info.clip_ids == ("00004",)
    assert info.duration_seconds == 120


def test_not_an_mpls_file_is_none():
    assert parse_mpls_bytes(b"NOTMPLS" + b"\x00" * 64, "00001") is None


def test_header_shorter_than_40_bytes_is_none():
    assert parse_mpls_bytes(b"MPLS0200" + b"\x00" * 20, "00001") is None


def test_playlist_start_outside_the_buffer_is_none():
    data = bytearray(_mpls([_seconds("00001", 0, 60)]))
    data[8:12] = struct.pack(">I", len(data) + 100)

    assert parse_mpls_bytes(bytes(data), "00001") is None


def test_truncated_body_is_none_not_an_exception():
    data = _mpls([_seconds("00001", 0, 600), _seconds("00002", 0, 300)])

    for cut in (45, 52, 60, len(data) - 30):
        assert parse_mpls_bytes(data[:cut], "00001") is None, cut


def test_garbage_after_a_valid_header_is_none():
    header = _mpls([])[:40]
    for garbage in (b"\xff" * 64, b"\x00\x00\x00\x08" + b"\xff" * 60):
        assert parse_mpls_bytes(header + garbage, "00001") is None


def test_playitem_body_shorter_than_20_bytes_is_none():
    short = b"00001M2TS\x00\x01\x00" + b"\x00" * 4  # 16 bytes, OUT_time missing
    item = struct.pack(">H", len(short)) + short

    assert parse_mpls_bytes(_mpls([item]), "00001") is None


def test_wrong_codec_identifier_is_none():
    data = _mpls([_seconds("00001", 0, 600, codec=b"XXXX")])

    assert parse_mpls_bytes(data, "00001") is None


def test_out_before_in_is_none():
    data = _mpls([_playitem("00001", 90_000, 45_000)])

    assert parse_mpls_bytes(data, "00001") is None


# --- read_bdmv -------------------------------------------------------------


def test_read_bdmv_keeps_playlist_00000_beside_the_others(tmp_path):
    """00000 can be the feature (EYES_WIDE_SHUT: 9541 s, ``t00 src=00000.mpls``)."""
    _write_playlist(tmp_path, "00000", _mpls([_seconds("00050", 0, 9541)]))
    _write_playlist(tmp_path, "00200", _mpls([_seconds("00001", 0, 2580)]))

    structure = read_bdmv(tmp_path)

    assert structure is not None
    assert structure.source == "bdmv"
    assert [p.playlist_id for p in structure.playlists] == ["00000", "00200"]
    assert structure.playlists[0].duration_seconds == 9541
    assert structure.playlists[0].clip_ids == ("00050",)
    assert structure.playlists[1].duration_seconds == 2580
    assert structure.playlists[1].clip_ids == ("00001",)


def test_a_short_00000_is_read_but_the_duration_floor_keeps_it_out_of_gaps(tmp_path):
    """A logo/warning 00000 is filtered by ``min_seconds``, not by its id."""
    _write_playlist(tmp_path, "00000", _mpls([_seconds("00099", 0, 5)]))
    _write_playlist(tmp_path, "00200", _mpls([_seconds("00001", 0, 2580)]))

    structure = read_bdmv(tmp_path)

    assert structure is not None
    assert [(p.playlist_id, p.duration_seconds) for p in structure.playlists] == [
        ("00000", 5),
        ("00200", 2580),
    ]
    gaps = coverage_gaps(structure, [], min_seconds=300)
    assert [p.playlist_id for p in gaps] == ["00200"]


def test_read_bdmv_ignores_unreadable_playlists(tmp_path):
    _write_playlist(tmp_path, "00001", b"garbage")
    _write_playlist(tmp_path, "00002", _mpls([_seconds("00002", 0, 1200)]))

    structure = read_bdmv(tmp_path)

    assert structure is not None
    assert [p.playlist_id for p in structure.playlists] == ["00002"]


def test_read_bdmv_without_a_playlist_dir_is_none(tmp_path):
    (tmp_path / "BDMV").mkdir()

    assert read_bdmv(tmp_path) is None


def test_read_bdmv_with_only_unreadable_playlists_is_none(tmp_path):
    _write_playlist(tmp_path, "00001", b"MPLS")
    _write_playlist(tmp_path, "00000", b"garbage")

    assert read_bdmv(tmp_path) is None


def test_read_bdmv_on_a_missing_root_is_none(tmp_path):
    assert read_bdmv(tmp_path / "nowhere") is None


# --- mark_redundant (fragment tagging) -------------------------------------


def _pl(playlist_id: str, *clips: str, seconds: int = 1300, redundant_of=None) -> PlaylistInfo:
    return PlaylistInfo(
        playlist_id=playlist_id,
        duration_seconds=seconds,
        clip_ids=tuple(clips),
        redundant_of=redundant_of,
    )


def _by_id(playlists: list[PlaylistInfo]) -> dict[str, str | None]:
    return {p.playlist_id: p.redundant_of for p in playlists}


def test_episodes_inside_a_play_all_are_tagged_and_the_play_all_is_not():
    marked = mark_redundant(
        [
            _pl("00001", "00011"),
            _pl("00002", "00012"),
            _pl("00003", "00013"),
            _pl("00010", "00011", "00012", "00013", seconds=3900),
        ]
    )

    assert _by_id(marked) == {
        "00001": "00010",
        "00002": "00010",
        "00003": "00010",
        "00010": None,
    }
    assert [p.is_redundant for p in marked] == [True, True, True, False]


def test_a_run_must_be_contiguous_and_in_order():
    marked = mark_redundant(
        [
            _pl("00001", "00011", "00013"),  # skips 00012
            _pl("00002", "00013", "00012"),  # reversed
            _pl("00010", "00011", "00012", "00013", seconds=3900),
        ]
    )

    assert _by_id(marked) == {"00001": None, "00002": None, "00010": None}


def test_two_playlists_playing_the_same_run_tag_neither():
    marked = mark_redundant([_pl("00800", "00005"), _pl("00801", "00005")])

    assert _by_id(marked) == {"00800": None, "00801": None}


def test_a_chain_names_the_longest_playlist_and_never_tags_it():
    marked = mark_redundant(
        [
            _pl("00001", "00011"),
            _pl("00002", "00011", "00012", seconds=2600),
            _pl("00003", "00011", "00012", "00013", seconds=3900),
        ]
    )

    assert _by_id(marked) == {"00001": "00003", "00002": "00003", "00003": None}


def test_mark_redundant_recomputes_a_stale_tag_and_keeps_input_order():
    marked = mark_redundant([_pl("00002", "00012", redundant_of="00099"), _pl("00001", "00011")])

    assert [p.playlist_id for p in marked] == ["00002", "00001"]
    assert _by_id(marked) == {"00002": None, "00001": None}


def test_read_bdmv_tags_fragments(tmp_path):
    _write_playlist(tmp_path, "00001", _mpls([_seconds("00011", 0, 1300)]))
    _write_playlist(
        tmp_path, "00010", _mpls([_seconds("00011", 0, 1300), _seconds("00012", 0, 1300)])
    )

    structure = read_bdmv(tmp_path)

    assert structure is not None
    assert _by_id(structure.playlists) == {"00001": "00010", "00010": None}
    assert structure.by_clip("00012").playlist_id == "00010"
    assert structure.by_clip("00099") is None


# --- find_language_variants ------------------------------------------------


def _title(
    index: int,
    *,
    seconds: int = 5400,
    source: str = "",
    segments: str = "",
    audio: list[str | None] | None = None,
) -> TitleInfo:
    return TitleInfo(
        index=index,
        duration_seconds=seconds,
        size_bytes=30_000_000_000,
        chapter_count=24,
        source_filename=source,
        segment_map=segments,
        audio_languages=list(audio or []),
    )


def test_same_clips_different_audio_is_one_language_variant():
    titles = [
        _title(0, source="00800.mpls", segments="1,2", audio=["eng"]),
        _title(1, source="00801.mpls", segments="1,2", audio=["deu"]),
    ]

    assert find_language_variants(titles) == [
        LanguageVariant(title_indices=(0, 1), languages=(("eng",), ("deu",)))
    ]


def test_same_content_and_same_languages_is_no_variant():
    titles = [
        _title(0, source="00800.mpls", segments="1,2", audio=["eng", "deu"]),
        _title(1, source="00801.mpls", segments="1,2", audio=["deu", "eng"]),
    ]

    assert find_language_variants(titles) == []


def test_unrelated_runtimes_are_no_variant():
    titles = [
        _title(0, seconds=5400, audio=["eng"]),
        _title(1, seconds=1320, audio=["deu"]),
    ]

    assert find_language_variants(titles) == []


def test_different_clips_with_different_audio_are_no_variant():
    titles = [
        _title(0, source="00800.mpls", segments="1,2", audio=["eng"]),
        _title(1, source="00801.mpls", segments="3,4", audio=["deu"]),
    ]

    assert find_language_variants(titles) == []


def test_without_a_segment_map_matching_runtime_is_the_content_key():
    titles = [
        _title(0, seconds=5400, audio=["eng"]),
        _title(1, seconds=5400, audio=["fre"]),
        _title(2, seconds=600, audio=["eng"]),
    ]

    assert find_language_variants(titles) == [
        LanguageVariant(title_indices=(0, 1), languages=(("eng",), ("fre",)))
    ]


def test_dvd_cell_maps_are_not_a_content_key():
    """DVD segment maps are cell numbers local to each title (#634)."""
    titles = [
        _title(0, seconds=1320, segments="3,4,5,6", audio=["eng"]),
        _title(1, seconds=2700, segments="3,4,5,6", audio=["deu"]),
    ]

    assert find_language_variants(titles) == []


def test_untagged_audio_does_not_make_a_variant():
    titles = [
        _title(0, source="00800.mpls", segments="1", audio=["eng"]),
        _title(1, source="00801.mpls", segments="1", audio=[]),
        _title(2, source="00802.mpls", segments="1", audio=[None, "eng"]),
    ]

    assert find_language_variants(titles) == []


def test_a_variant_group_keeps_every_member_with_its_stream_languages():
    titles = [
        _title(3, source="00801.mpls", segments="1", audio=["deu", None]),
        _title(1, source="00800.mpls", segments="1", audio=["eng"]),
        _title(2, source="00001.m2ts", segments="1", audio=["eng"]),
    ]

    assert find_language_variants(titles) == [
        LanguageVariant(
            title_indices=(1, 2, 3),
            languages=(("eng",), ("eng",), ("deu", None)),
        )
    ]


def test_a_single_title_is_no_variant():
    assert find_language_variants([_title(0, audio=["eng"])]) == []
    assert find_language_variants([]) == []


# --- coverage_gaps ---------------------------------------------------------


def _structure(*playlists: PlaylistInfo) -> DiscStructure:
    return DiscStructure(source="bdmv", playlists=list(playlists))


def test_a_long_playlist_with_no_ripped_title_is_a_gap():
    lost = _pl("00200", "00010", seconds=2580)
    structure = _structure(_pl("00800", "00001", seconds=5400), lost)
    titles = [_title(0, source="00001.m2ts", segments="1")]

    assert coverage_gaps(structure, titles, min_seconds=300) == [lost]


def test_fragments_short_playlists_and_known_clips_are_not_gaps():
    structure = _structure(
        _pl("00001", "00011", seconds=1300, redundant_of="00010"),  # fragment
        _pl("00010", "00011", "00012", seconds=2600),  # clip 00012 is a ripped title
        _pl("00300", "00030", seconds=120),  # menu loop / trailer
        _pl("00400", "00040", seconds=1300),  # ripped as a bare clip
    )
    titles = [
        _title(0, source="00012.m2ts", segments="12"),
        _title(1, source="00040.m2ts", segments="40"),
    ]

    assert coverage_gaps(structure, titles, min_seconds=300) == []


def test_a_title_ripped_from_a_playlist_covers_that_playlist():
    """MakeMKV's source file for a Blu-ray title is usually the .mpls itself."""
    structure = _structure(
        _pl("00800", "00001", "00002", seconds=5400),
        _pl("00801", "00002", "00001", seconds=5400),  # same clips, another order
    )
    titles = [_title(0, source="00800.mpls")]

    assert coverage_gaps(structure, titles) == []


def test_a_titles_segment_map_covers_its_clips():
    structure = _structure(_pl("00500", "00030", seconds=1300))
    titles = [_title(0, source="00900.mpls", segments="29-31")]

    assert coverage_gaps(structure, titles) == []


def test_min_seconds_is_inclusive_and_defaults_to_five_minutes():
    edge = _pl("00200", "00010", seconds=300)
    short = _pl("00201", "00011", seconds=299)
    structure = _structure(edge, short)

    assert coverage_gaps(structure, []) == [edge]
    assert coverage_gaps(structure, [], min_seconds=1000) == []


def test_dvd_cell_maps_do_not_cover_blu_ray_clips():
    structure = _structure(_pl("00200", "00003", seconds=2580))
    titles = [_title(0, source="", segments="3,4,5,6")]

    assert coverage_gaps(structure, titles) == [structure.playlists[0]]
