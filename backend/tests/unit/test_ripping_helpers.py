"""Unit tests for staging-file location and title resolution."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models.disc_job import ContentType, DiscJob, DiscTitle, JobState, TitleState
from app.services.ripping_helpers import (
    build_title_list,
    duplicate_suggested_names,
    find_staging_file,
    find_title_output,
    resolve_title_from_filename,
    title_owns_output,
)
from tests.unit.conftest import _unit_session_factory


@pytest.mark.unit
def test_disc_title_output_index_defaults_to_none():
    """New column: the disc-native _tNN number captured at scan time.

    Must default to None so legacy rows (created before this migration, or by
    call sites that never populate it) fall back to title_index-based matching.
    """
    t = DiscTitle(job_id=1, title_index=0, duration_seconds=100)
    assert t.output_index is None


@pytest.mark.unit
def test_find_staging_file_prefers_output_filename(tmp_path):
    f = tmp_path / "Show_t07.mkv"
    f.write_bytes(b"x")
    job = SimpleNamespace(staging_path=str(tmp_path))
    title = SimpleNamespace(output_filename=str(f), title_index=7, organized_to=None)
    assert find_staging_file(job, title) == f


@pytest.mark.unit
def test_find_staging_file_falls_back_to_organized_to(tmp_path):
    """When the staging file is gone, re-match can read the organized library file."""
    organized = tmp_path / "library" / "Show - S01E14.mkv"
    organized.parent.mkdir()
    organized.write_bytes(b"x")
    job = SimpleNamespace(staging_path=str(tmp_path / "empty_staging"))
    title = SimpleNamespace(
        output_filename=str(tmp_path / "gone.mkv"),  # no longer exists
        title_index=7,
        organized_to=str(organized),
    )
    assert find_staging_file(job, title) == organized


@pytest.mark.unit
def test_find_staging_file_returns_none_when_nothing_found(tmp_path):
    job = SimpleNamespace(staging_path=str(tmp_path / "empty"))
    title = SimpleNamespace(output_filename=None, title_index=3, organized_to=None)
    assert find_staging_file(job, title) is None


@pytest.mark.unit
def test_find_staging_file_glob_prefers_output_index(tmp_path):
    """Same offset scenario as Task 3, but for the glob-fallback path (used
    when output_filename is missing/stale, e.g. re-matching after a restart).
    """
    f = tmp_path / "C1title_t01.mkv"
    f.write_bytes(b"x")
    job = SimpleNamespace(staging_path=str(tmp_path))
    title = SimpleNamespace(output_filename=None, title_index=0, output_index=1, organized_to=None)
    assert find_staging_file(job, title) == f


@pytest.mark.unit
def test_find_staging_file_glob_falls_back_to_title_index_when_output_index_unset(tmp_path):
    f = tmp_path / "Show_t07.mkv"
    f.write_bytes(b"x")
    job = SimpleNamespace(staging_path=str(tmp_path))
    title = SimpleNamespace(
        output_filename=None, title_index=7, output_index=None, organized_to=None
    )
    assert find_staging_file(job, title) == f


# --- resolve_title_from_filename ------------------------------------------
#
# Regression focus (single-track re-rip): a re-rip passes ONLY the re-ripped
# title(s) as ``sorted_titles``. A pre-existing file for a *different* title
# (e.g. ``B1_t00.mkv`` for title 0, sitting in the staging dir) must never be
# positionally mis-mapped onto the lone subset title — its filename carries a
# real title index that isn't in the candidate set, so it is foreign and
# unresolved. Mis-mapping it stamped the re-ripped title with the first track's
# filename and produced a duplicate-episode conflict.


async def _seed(
    indices: list[int], output_indices: list[int | None] | None = None
) -> tuple[int, list[DiscTitle]]:
    """Persist a job with titles at the given title_index values (detached).

    ``output_indices``, when given, must be the same length as ``indices`` and
    sets each title's ``output_index`` (the disc-native "_tNN" number). Defaults
    to all-None (legacy rows with no recorded native number).
    """
    if output_indices is None:
        output_indices = [None] * len(indices)
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="F:",
            volume_label="SHOW_S3D4",
            content_type=ContentType.TV,
            state=JobState.RIPPING,
            staging_path="/tmp/staging",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        titles = []
        for idx, out_idx in zip(indices, output_indices, strict=True):
            t = DiscTitle(
                job_id=job.id,
                title_index=idx,
                output_index=out_idx,
                duration_seconds=2700,
                state=TitleState.RIPPING,
            )
            session.add(t)
            await session.commit()
            await session.refresh(t)
            titles.append(t)
        for t in titles:
            session.expunge(t)
        return job.id, titles


@pytest.mark.unit
async def test_resolve_by_filename_index():
    job_id, titles = await _seed([0, 1, 2, 3])
    async with _unit_session_factory() as session:
        t = await resolve_title_from_filename(Path("E1_t03.mkv"), titles, 4, job_id, session)
    assert t is not None
    assert t.title_index == 3


@pytest.mark.unit
async def test_resolve_foreign_filename_index_not_in_subset_returns_none():
    # Single-track re-rip: subset is only the re-ripped title (index 3). The
    # pre-existing B1_t00.mkv (title 0's file) must NOT resolve to it.
    job_id, titles = await _seed([3])
    async with _unit_session_factory() as session:
        t = await resolve_title_from_filename(Path("B1_t00.mkv"), titles, 1, job_id, session)
    assert t is None


@pytest.mark.unit
async def test_resolve_unparseable_filename_falls_back_positionally():
    # A disc whose output names carry no t<NN> index still resolves via the
    # sequential rip_index fallback (unchanged behavior).
    job_id, titles = await _seed([0, 1])
    async with _unit_session_factory() as session:
        t = await resolve_title_from_filename(Path("weird_name.mkv"), titles, 2, job_id, session)
    assert t is not None
    assert t.title_index == 1


@pytest.mark.unit
async def test_resolve_by_output_index_when_native_numbering_offset():
    """Issue #517: disc has no "t00" — MakeMKV's native numbering starts at 1.

    Scan-order title_index=0 has output_index=1 (from its suggested filename
    "..._t01.mkv"). The ripped file for that title is literally named
    "..._t01.mkv". It must resolve to title_index=0, not to whatever row (if
    any) happens to have title_index==1.
    """
    job_id, titles = await _seed([0, 1], output_indices=[1, 2])
    async with _unit_session_factory() as session:
        t = await resolve_title_from_filename(Path("C1title_t01.mkv"), titles, 1, job_id, session)
    assert t is not None
    assert t.title_index == 0


@pytest.mark.unit
async def test_resolve_falls_back_to_title_index_when_output_index_unset():
    """Legacy rows (output_index=None) keep the old title_index-based matching."""
    job_id, titles = await _seed([0, 1, 2, 3])  # output_index defaults to None
    async with _unit_session_factory() as session:
        t = await resolve_title_from_filename(Path("E1_t03.mkv"), titles, 4, job_id, session)
    assert t is not None
    assert t.title_index == 3


@pytest.mark.unit
def test_build_title_list_reports_a_play_all_row_as_already_decided():
    """Issue #754: identification finalizes a Play All concatenation row as
    COMPLETED + extra + deselected before the rip. The titles_discovered
    broadcast hard-coded every row to "pending", so the dashboard showed the
    3-hour Play All track as queued with a SKIP button, and skip-rip (PENDING
    only) answered 400 to every press."""
    play_all = DiscTitle(
        id=8,
        job_id=1,
        title_index=8,
        duration_seconds=11084,
        file_size_bytes=10_000,
        chapter_count=40,
        state=TitleState.COMPLETED,
        is_selected=False,
        is_extra=True,
        match_details='{"reason": "Play All concatenation title"}',
    )
    episode = DiscTitle(id=2, job_id=1, title_index=2, duration_seconds=1320)

    by_index = {e["title_index"]: e for e in build_title_list([play_all, episode])}

    assert by_index[8]["state"] == "completed"
    assert by_index[8]["is_selected"] is False
    assert by_index[8]["is_extra"] is True
    assert by_index[8]["match_details"] == '{"reason": "Play All concatenation title"}'
    assert by_index[2]["state"] == "pending"
    assert by_index[2]["is_selected"] is True


@pytest.mark.unit
def test_build_title_list_keeps_an_auto_skipped_rows_state_and_reason():
    """A track the short-title filter skipped before the rip must not be
    re-announced as pending, or its SKIP button returns and its reason chip
    disappears."""
    short = DiscTitle(
        id=3,
        job_id=1,
        title_index=3,
        duration_seconds=120,
        state=TitleState.SKIPPED,
        is_selected=False,
        match_details='{"reason": "short", "skipped": true, "auto_skipped": true}',
    )

    (entry,) = build_title_list([short])

    assert entry["state"] == "skipped"
    assert entry["match_details"] == short.match_details


@pytest.mark.unit
def test_build_title_list_names_the_source_playlist_or_clip():
    """A "Same video as title 1 (00802.mpls)" skip reason names a source file,
    so the dashboard needs each row's own to make sense of it."""
    playlist = DiscTitle(
        id=1, job_id=1, title_index=1, duration_seconds=3437, source_filename="00802.mpls"
    )
    dvd_title = DiscTitle(id=2, job_id=1, title_index=2, duration_seconds=1320)

    by_index = {e["title_index"]: e for e in build_title_list([playlist, dvd_title])}

    assert by_index[1]["source_filename"] == "00802.mpls"
    assert "source_filename" not in by_index[2]


# --- MakeMKV output names without a "_tNN" suffix (#958) -----------------
#
# MakeMKV's output name comes from a user-editable template (default
# ``{NAME1}{-:CMNT1}{-:DT}{title:+DFLT}{_t:N2}``). With the ``_t`` part removed,
# or when the label is empty, a title is written as ``B1.mkv`` or ``t00.mkv``.
# The scan's TINFO attr 27 names the file exactly, so it is recorded as
# ``DiscTitle.suggested_filename`` and every recogniser accepts it.


@pytest.mark.unit
def test_disc_title_suggested_filename_defaults_to_none():
    t = DiscTitle(job_id=1, title_index=0, duration_seconds=100)
    assert t.suggested_filename is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "suggested, output_index, title_index, name, expected",
    [
        # Unnumbered name (#958): recognised only by its exact suggested name.
        ("B1.mkv", None, 0, "B1.mkv", True),
        ("B1.mkv", None, 0, "b1.MKV", True),
        ("B1.mkv", None, 0, "B2.mkv", False),
        # An unnumbered title does not claim another file's "_t00" by its
        # scan-order fallback number.
        ("B1.mkv", None, 0, "Other_t00.mkv", False),
        # Label prefix with spaces and a DVD cell comment (#946's naming).
        (
            "SCOOBY DOO WHERE ARE YOU DISC 1-C1_t01.mkv",
            1,
            0,
            "SCOOBY DOO WHERE ARE YOU DISC 1-C1_t01.mkv",
            True,
        ),
        # Numbered suggestion: the native number still matches a renamed label.
        ("SHOW-C1_t01.mkv", 1, 0, "Renamed-C1_t01.mkv", True),
        ("SHOW-C1_t01.mkv", 1, 0, "SHOW-C1_t00.mkv", False),
        # Empty label: MakeMKV writes a bare "t00.mkv" (no underscore).
        ("t00.mkv", 0, 0, "t00.mkv", True),
        # Legacy row with no suggestion: native number only, underscore optional.
        (None, None, 3, "E1_t03.mkv", True),
        (None, None, 3, "t03.mkv", True),
        (None, None, 3, "B1.mkv", False),
    ],
)
def test_title_owns_output(suggested, output_index, title_index, name, expected):
    title = SimpleNamespace(
        suggested_filename=suggested, output_index=output_index, title_index=title_index
    )
    assert title_owns_output(title, name) is expected


@pytest.mark.unit
def test_find_title_output_finds_unnumbered_file(tmp_path):
    (tmp_path / "A1.mkv").write_bytes(b"x")
    target = tmp_path / "B1.mkv"
    target.write_bytes(b"x")
    title = SimpleNamespace(suggested_filename="B1.mkv", output_index=None, title_index=1)
    assert find_title_output(tmp_path, title) == target


@pytest.mark.unit
def test_find_title_output_none_when_absent(tmp_path):
    (tmp_path / "A1.mkv").write_bytes(b"x")
    title = SimpleNamespace(suggested_filename="B1.mkv", output_index=None, title_index=1)
    assert find_title_output(tmp_path, title) is None


@pytest.mark.unit
def test_find_staging_file_finds_unnumbered_name(tmp_path):
    f = tmp_path / "B1.mkv"
    f.write_bytes(b"x")
    job = SimpleNamespace(staging_path=str(tmp_path))
    title = SimpleNamespace(
        output_filename=None,
        suggested_filename="B1.mkv",
        title_index=0,
        output_index=None,
        organized_to=None,
    )
    assert find_staging_file(job, title) == f


async def _seed_named(names: list[str | None]) -> tuple[int, list[DiscTitle]]:
    job_id, titles = await _seed(list(range(len(names))))
    async with _unit_session_factory() as session:
        for t, name in zip(titles, names, strict=True):
            row = await session.get(DiscTitle, t.id)
            row.suggested_filename = name
            row.output_index = None
            session.add(row)
            t.suggested_filename = name
        await session.commit()
    return job_id, titles


@pytest.mark.unit
async def test_resolve_unnumbered_name_by_suggested_filename():
    """#958: "C2.mkv" is the second title, even when it finishes first."""
    job_id, titles = await _seed_named(["C1.mkv", "C2.mkv"])
    async with _unit_session_factory() as session:
        t = await resolve_title_from_filename(Path("C2.mkv"), titles, 1, job_id, session)
    assert t is not None
    assert t.title_index == 1


@pytest.mark.unit
async def test_resolve_suggested_name_wins_over_positional_fallback():
    """A file named for a title outside this rip's subset is foreign, not
    positionally mapped onto the subset's first title."""
    job_id, titles = await _seed_named(["C1.mkv", "C2.mkv"])
    async with _unit_session_factory() as session:
        t = await resolve_title_from_filename(Path("C1.mkv"), titles[1:], 1, job_id, session)
    assert t is None


@pytest.mark.unit
def test_duplicate_suggested_names_flags_shared_names_case_insensitively():
    assert duplicate_suggested_names(["B1.mkv", "b1.MKV", "B2.mkv", "", None]) == {"B1.mkv"}


@pytest.mark.unit
def test_duplicate_suggested_names_empty_for_unique_names():
    assert duplicate_suggested_names(["B1.mkv", "B2.mkv", "Show_t00.mkv"]) == set()


@pytest.mark.unit
def test_shared_suggested_name_is_owned_by_every_title_sharing_it():
    """Pins the behaviour duplicate_suggested_names warns about: by name alone,
    titles sharing a suggestion cannot be told apart."""
    a = SimpleNamespace(suggested_filename="B1.mkv", output_index=None, title_index=0)
    b = SimpleNamespace(suggested_filename="B1.mkv", output_index=None, title_index=1)
    assert title_owns_output(a, "B1.mkv") and title_owns_output(b, "B1.mkv")
