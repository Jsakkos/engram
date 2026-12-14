"""SPEC-058 T9: the movie feature pick consults the disc's own playlist map.

Two consequences, both evidence only and both only when the map was read:
feature candidates that are one content in different audio languages go to
review, and a review reason gains a note naming content playlists no scanned
title accounts for. A disc without a map decides exactly as before.
"""

import json
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.analyst import (
    TitleInfo,
    mark_language_variants,
    select_movie_main_feature,
)
from app.core.disc_structure import DiscStructure, PlaylistInfo
from app.models.disc_job import ContentType, DiscJob, DiscTitle, JobState
from app.services.disc_structure_service import (
    rows_to_structure,
    structure_to_rows,
    title_infos,
)
from tests.unit.conftest import _unit_session_factory

FEATURE = 7200  # 120 min
BITRATE = 4_000_000  # bytes/s; equal across titles so the bitrate filter keeps all

VARIANT_REASON = (
    "This disc carries the same content in more than one language (eng, deu). "
    "Pick the copy to keep; nothing is discarded automatically."
)
MULTI_REASON = (
    "Multiple feature-length titles found. "
    "Please select the correct version (theatrical, extended, etc.)."
)
LOST_NOTE = (
    "The disc has playlist(s) 00200 (43 min) with no ripped track — "
    "check for a lost title before filing."
)


def _title(index, seconds, playlist, clips, languages, *, source=None):
    return TitleInfo(
        index=index,
        duration_seconds=seconds,
        size_bytes=seconds * BITRATE,
        chapter_count=20,
        source_filename=source or f"{playlist}.mpls",
        segment_map=clips,
        audio_languages=list(languages),
    )


def _german_and_english():
    """One feature in two languages plus a short bonus track."""
    return [
        _title(0, FEATURE, "00010", "1,2", ["eng"]),
        _title(1, FEATURE, "00011", "1,2", ["deu"]),
        _title(2, 900, "00050", "50", ["eng"]),
    ]


def _structure(*, lost=True):
    playlists = [
        PlaylistInfo("00010", FEATURE, ("00001", "00002")),
        PlaylistInfo("00011", FEATURE, ("00001", "00002")),
        PlaylistInfo("00050", 900, ("00050",)),
    ]
    if lost:
        playlists.append(PlaylistInfo("00200", 2580, ("00300",)))
    return DiscStructure(source="bdmv", playlists=playlists)


def _decision_tuple(d):
    return asdict(d)


# --- language-variant review -------------------------------------------------


@pytest.mark.parametrize("prefer_runtime_cut", [False, True])
def test_language_variants_go_to_review(prefer_runtime_cut):
    titles = _german_and_english()
    decision = select_movie_main_feature(
        titles,
        120,
        prefer_runtime_cut=prefer_runtime_cut,
        structure=_structure(lost=False),
    )

    assert decision.feature_index is None
    assert decision.needs_review is True
    assert decision.candidate_indices == [0, 1]
    # Only the non-candidate is an extra: neither language copy is dropped.
    assert decision.extra_indices == [2]
    assert decision.review_reason == VARIANT_REASON
    assert decision.no_feature is False


@pytest.mark.parametrize("prefer_runtime_cut", [False, True])
def test_without_structure_language_variants_decide_as_today(prefer_runtime_cut):
    titles = _german_and_english()
    today = select_movie_main_feature(titles, 120, prefer_runtime_cut=prefer_runtime_cut)

    assert today.review_reason == MULTI_REASON
    assert today.candidate_indices == [0, 1]


@pytest.mark.parametrize("prefer_runtime_cut", [False, True])
def test_same_language_twins_decide_exactly_as_without_structure(prefer_runtime_cut):
    """C6: same content AND the same languages is obfuscation, not a variant."""
    titles = [
        _title(0, FEATURE, "00010", "1,2", ["eng"]),
        _title(1, FEATURE, "00011", "1,2", ["eng"]),
        _title(2, 900, "00050", "50", ["eng"]),
    ]
    structure = _structure(lost=False)

    with_map = select_movie_main_feature(
        titles, 120, prefer_runtime_cut=prefer_runtime_cut, structure=structure
    )
    without = select_movie_main_feature(titles, 120, prefer_runtime_cut=prefer_runtime_cut)

    assert _decision_tuple(with_map) == _decision_tuple(without)
    assert with_map.review_reason == MULTI_REASON


def test_auto_curate_still_resolves_distinct_cuts_with_a_map():
    """C6: prefer_runtime_cut keeps its pick on a disc without language variants."""
    titles = [
        _title(0, FEATURE, "00010", "1,2", ["eng", "deu"]),
        _title(1, FEATURE + 1200, "00011", "1,3,2", ["eng", "deu"]),
    ]
    structure = DiscStructure(
        source="bdmv",
        playlists=[
            PlaylistInfo("00010", FEATURE, ("00001", "00002")),
            PlaylistInfo("00011", FEATURE + 1200, ("00001", "00003", "00002")),
        ],
    )

    with_map = select_movie_main_feature(titles, 120, prefer_runtime_cut=True, structure=structure)
    without = select_movie_main_feature(titles, 120, prefer_runtime_cut=True)

    assert with_map.feature_index == 0
    assert _decision_tuple(with_map) == _decision_tuple(without)


def test_single_candidate_is_untouched_by_a_variant_among_extras():
    """A featurette in two languages does not turn a one-feature disc into a review."""
    titles = [
        _title(0, FEATURE, "00010", "1,2", ["eng"]),
        _title(1, 900, "00050", "50", ["eng"]),
        _title(2, 900, "00051", "50", ["deu"]),
    ]
    structure = DiscStructure(
        source="bdmv",
        playlists=[
            PlaylistInfo("00010", FEATURE, ("00001", "00002")),
            PlaylistInfo("00050", 900, ("00050",)),
            PlaylistInfo("00051", 900, ("00050",)),
        ],
    )

    with_map = select_movie_main_feature(titles, 120, structure=structure)

    assert with_map.feature_index == 0
    assert with_map.needs_review is False
    assert _decision_tuple(with_map) == _decision_tuple(select_movie_main_feature(titles, 120))


# --- playlist-loss warning ---------------------------------------------------


def test_lost_playlist_note_is_appended_to_the_review_reason():
    decision = select_movie_main_feature(_german_and_english(), 120, structure=_structure())

    assert decision.review_reason == f"{VARIANT_REASON} {LOST_NOTE}"


def _english_twins():
    """Two same-language copies of the feature (obfuscation) plus the bonus track."""
    return [
        _title(0, FEATURE, "00010", "1,2", ["eng"]),
        _title(1, FEATURE, "00011", "1,2", ["eng"]),
        _title(2, 900, "00050", "50", ["eng"]),
    ]


def test_lost_playlist_note_appends_to_the_multi_cut_reason():
    titles = _english_twins()
    decision = select_movie_main_feature(titles, 120, structure=_structure())

    assert decision.review_reason == f"{MULTI_REASON} {LOST_NOTE}"
    assert decision.candidate_indices == [0, 1]


def test_lost_playlist_note_appends_to_the_bonus_disc_reason():
    titles = [_title(0, 900, "00050", "50", ["eng"])]
    structure = DiscStructure(
        source="bdmv",
        playlists=[
            PlaylistInfo("00050", 900, ("00050",)),
            PlaylistInfo("00200", 2580, ("00300",)),
        ],
    )

    decision = select_movie_main_feature(titles, 120, structure=structure)
    plain = select_movie_main_feature(titles, 120)

    assert decision.no_feature is True
    assert decision.review_reason == f"{plain.review_reason} {LOST_NOTE}"


def test_no_note_without_a_review():
    """The note only ever appends; it never makes a decision need review."""
    titles = [_title(0, FEATURE, "00010", "1,2", ["eng"]), _title(1, 900, "00050", "50", ["eng"])]

    decision = select_movie_main_feature(titles, 120, structure=_structure())

    assert decision.needs_review is False
    assert decision.review_reason is None
    assert decision.feature_index == 0


def test_no_note_without_a_structure():
    titles = [
        _title(0, FEATURE, "00010", "1,2", ["eng"]),
        _title(1, FEATURE, "00011", "1,2", ["eng"]),
    ]

    assert select_movie_main_feature(titles, 120).review_reason == MULTI_REASON


def test_no_note_when_every_content_playlist_is_accounted_for():
    titles = _english_twins()

    decision = select_movie_main_feature(titles, 120, structure=_structure(lost=False))

    assert decision.review_reason == MULTI_REASON


def test_a_scanned_but_unripped_title_is_not_a_lost_title():
    """Coverage is measured against the whole scan, not only what was ripped."""
    ripped = _english_twins()[:2]
    skipped = [_english_twins()[2], _title(5, 2580, "00200", "300", ["eng"])]

    decision = select_movie_main_feature(
        ripped, 120, structure=_structure(), scanned_titles=[*ripped, *skipped]
    )

    assert decision.review_reason == MULTI_REASON


# --- annotation --------------------------------------------------------------


def test_mark_language_variants_points_copies_at_the_first_member():
    titles = _german_and_english()
    titles[2].language_variant_of = 7  # stale value is reset

    variants = mark_language_variants(titles)

    assert [v.title_indices for v in variants] == [(0, 1)]
    assert [t.language_variant_of for t in titles] == [None, 0, None]


def test_title_info_defaults_keep_old_constructors_valid():
    t = TitleInfo(index=0, duration_seconds=1, size_bytes=1, chapter_count=0)
    assert t.playlist_id == ""
    assert t.language_variant_of is None


# --- stored rows back into the analyst --------------------------------------


def _disc_title(job_id, info: TitleInfo) -> DiscTitle:
    return DiscTitle(
        job_id=job_id,
        title_index=info.index,
        duration_seconds=info.duration_seconds,
        file_size_bytes=info.size_bytes,
        chapter_count=info.chapter_count,
        source_filename=info.source_filename,
        segment_map=info.segment_map,
        audio_languages=json.dumps(info.audio_languages),
    )


def test_rows_round_trip_into_structure_and_title_infos():
    infos = _german_and_english()
    structure = _structure()
    rows = structure_to_rows(9, structure, infos)

    rebuilt = rows_to_structure(rows)
    assert rebuilt == structure
    assert rows_to_structure([]) is None

    back = title_infos([_disc_title(9, i) for i in infos], rows)
    assert [t.playlist_id for t in back] == ["00010", "00011", "00050"]
    assert [t.audio_languages for t in back] == [["eng"], ["deu"], ["eng"]]
    assert [t.segment_map for t in back] == ["1,2", "1,2", "50"]


# --- JobManager wiring -------------------------------------------------------


def _config():
    return SimpleNamespace(auto_curate=True, tmdb_api_key=None, analyst_movie_min_duration=80 * 60)


async def _seed_movie_job(*, with_rows: bool):
    infos = _german_and_english()
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="/dev/sr0",
            volume_label="FILM",
            content_type=ContentType.MOVIE,
            state=JobState.RIPPING,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        titles = [_disc_title(job.id, i) for i in infos]
        session.add_all(titles)
        if with_rows:
            session.add_all(structure_to_rows(job.id, _structure(), infos))
        await session.commit()
        for t in titles:
            await session.refresh(t)
        return job, titles


async def _resolve(monkeypatch, job, ripped, *, with_session=True):
    from app.services.job_manager import JobManager

    monkeypatch.setattr("app.services.config_service.get_config", AsyncMock(return_value=_config()))
    async with _unit_session_factory() as session:
        return await JobManager._resolve_movie_feature(
            None, job, ripped, session if with_session else None
        )


async def test_resolver_reviews_language_variants_from_stored_rows(monkeypatch):
    job, titles = await _seed_movie_job(with_rows=True)

    decision = await _resolve(monkeypatch, job, titles)

    assert decision.feature_index is None
    assert decision.candidate_indices == [0, 1]
    assert decision.extra_indices == [2]
    assert decision.review_reason == f"{VARIANT_REASON} {LOST_NOTE}"


async def test_resolver_without_rows_decides_as_today(monkeypatch):
    job, titles = await _seed_movie_job(with_rows=False)

    with_session = await _resolve(monkeypatch, job, titles)
    without_session = await _resolve(monkeypatch, job, titles, with_session=False)

    assert _decision_tuple(with_session) == _decision_tuple(without_session)
    assert with_session.review_reason == MULTI_REASON


async def test_resolver_measures_coverage_against_every_scanned_title(monkeypatch):
    """Only the two features were ripped; the scanned bonus still covers its playlist."""
    job, titles = await _seed_movie_job(with_rows=True)
    async with _unit_session_factory() as session:
        session.add(_disc_title(job.id, _title(5, 2580, "00200", "300", ["eng"])))
        await session.commit()

    decision = await _resolve(monkeypatch, job, titles[:2])

    assert decision.review_reason == VARIANT_REASON


async def test_resolver_survives_an_unreadable_map(monkeypatch):
    job, titles = await _seed_movie_job(with_rows=False)

    async def boom(*_a, **_k):
        raise RuntimeError("db gone")

    monkeypatch.setattr("app.services.disc_structure_service.load_playlist_rows", boom)

    decision = await _resolve(monkeypatch, job, titles)

    assert decision.review_reason == MULTI_REASON
