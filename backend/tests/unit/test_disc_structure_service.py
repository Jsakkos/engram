"""Persisting the disc playlist map per job (SPEC-058 T6)."""

import json
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.analyst import TitleInfo
from app.core.disc_structure import DiscStructure, PlaylistInfo, mark_redundant
from app.models import DiscJob, DiscPlaylist, DiscTitle
from app.services import disc_structure_service
from app.services.disc_structure_service import capture, structure_to_rows
from tests.unit.test_disc_structure import _mpls, _seconds, _write_playlist


def _structure(*playlists: PlaylistInfo) -> DiscStructure:
    return DiscStructure(source="bdmv", playlists=mark_redundant(list(playlists)))


def _pl(playlist_id: str, seconds: int, *clips: str) -> PlaylistInfo:
    return PlaylistInfo(playlist_id=playlist_id, duration_seconds=seconds, clip_ids=clips)


def _mapping(rows: list[DiscPlaylist]) -> dict[str, int | None]:
    return {row.playlist_id: row.mapped_title_index for row in rows}


# --- structure_to_rows -------------------------------------------------------


@pytest.mark.unit
class TestStructureToRows:
    def test_title_maps_by_its_own_playlist_id_not_by_a_clip_of_the_same_number(self):
        """Bluey's shape (C9): playlist 00002 plays clips 33,10; clip 00002 is another title."""
        structure = _structure(
            _pl("00002", 165, "00033", "00010"),
            _pl("00040", 440, "00002"),
        )
        titles = [
            TitleInfo(0, 165, 0, 0, source_filename="00002.mpls", segment_map="33,10"),
            TitleInfo(4, 440, 0, 0, source_filename="00002.m2ts", segment_map="2"),
        ]

        rows = structure_to_rows(7, structure, titles)

        assert _mapping(rows) == {"00002": 0, "00040": 4}

    def test_bare_clip_maps_to_the_playlist_playing_exactly_that_clip(self):
        """A single clip also sits inside the play-all; the play-all is not that title."""
        structure = _structure(
            _pl("00001", 1320, "00029", "00028", "00003"),  # play-all, listed first
            _pl("00010", 440, "00029"),
            _pl("00011", 440, "00028"),
        )
        titles = [
            TitleInfo(1, 440, 0, 0, source_filename="00029.m2ts", segment_map="29"),
            TitleInfo(2, 440, 0, 0, source_filename="00028.m2ts"),  # no segment map
        ]

        rows = structure_to_rows(7, structure, titles)

        assert _mapping(rows) == {"00001": None, "00010": 1, "00011": 2}

    def test_segment_map_matches_a_multi_clip_playlist(self):
        structure = _structure(_pl("00800", 5400, "00001", "00002", "00003"))
        titles = [TitleInfo(0, 5400, 0, 0, source_filename="00001.m2ts", segment_map="1-3")]

        rows = structure_to_rows(7, structure, titles)

        assert _mapping(rows) == {"00800": 0}

    def test_playlist_title_whose_playlist_did_not_parse_falls_back_to_its_clips(self):
        structure = _structure(_pl("00801", 600, "00005", "00006"))
        titles = [TitleInfo(3, 600, 0, 0, source_filename="00099.mpls", segment_map="5,6")]

        rows = structure_to_rows(7, structure, titles)

        assert _mapping(rows) == {"00801": 3}

    def test_playlist_id_join_wins_over_a_clip_join_for_the_same_playlist(self):
        structure = _structure(_pl("00300", 600, "00005"))
        titles = [
            TitleInfo(0, 600, 0, 0, source_filename="00005.m2ts"),  # clip join candidate
            TitleInfo(1, 600, 0, 0, source_filename="00300.mpls"),  # playlist id join
        ]

        rows = structure_to_rows(7, structure, titles)

        assert _mapping(rows) == {"00300": 1}

    def test_each_playlist_and_each_title_is_mapped_at_most_once(self):
        structure = _structure(_pl("00010", 440, "00029"), _pl("00011", 440, "00029"))
        titles = [
            TitleInfo(1, 440, 0, 0, source_filename="00029.m2ts"),
            TitleInfo(2, 440, 0, 0, source_filename="00029.m2ts"),
            TitleInfo(5, 440, 0, 0, source_filename="00029.m2ts"),
        ]

        rows = structure_to_rows(7, structure, titles)

        assert _mapping(rows) == {"00010": 1, "00011": 2}

    def test_unmatched_playlist_maps_to_none(self):
        structure = _structure(_pl("00200", 2580, "00050"), _pl("00002", 165, "00033"))
        titles = [TitleInfo(0, 165, 0, 0, source_filename="00002.mpls")]

        rows = structure_to_rows(7, structure, titles)

        assert _mapping(rows) == {"00200": None, "00002": 0}

    def test_dvd_segment_map_never_names_blu_ray_clips(self):
        structure = _structure(_pl("00001", 1320, "00001"))
        titles = [TitleInfo(0, 1320, 0, 0, source_filename="", segment_map="1")]

        assert _mapping(structure_to_rows(7, structure, titles)) == {"00001": None}

    def test_rows_carry_the_playlist_fields_and_preserve_redundant_of(self):
        structure = _structure(
            _pl("00001", 1320, "00029", "00028", "00003"),
            _pl("00010", 440, "00028", "00003"),
        )

        rows = structure_to_rows(7, structure, [])

        assert [r.playlist_id for r in rows] == ["00001", "00010"]
        play_all, fragment = rows
        assert play_all.redundant_of is None
        assert fragment.redundant_of == "00001"
        assert json.loads(play_all.clip_ids) == ["00029", "00028", "00003"]  # playback order
        assert (play_all.job_id, play_all.source, play_all.duration_seconds) == (7, "bdmv", 1320)
        assert play_all.menu_label is None and play_all.menu_label_source is None
        assert all(r.id is None for r in rows)

    def test_persisted_disc_titles_map_like_scanned_titles(self):
        structure = _structure(_pl("00002", 165, "00033", "00010"), _pl("00040", 440, "00002"))
        titles = [
            DiscTitle(job_id=7, title_index=0, duration_seconds=165, source_filename="00002.mpls"),
            DiscTitle(job_id=7, title_index=4, duration_seconds=440, source_filename="00002.m2ts"),
            DiscTitle(job_id=7, title_index=5, duration_seconds=90),  # legacy: no metadata
        ]

        assert _mapping(structure_to_rows(7, structure, titles)) == {"00002": 0, "00040": 4}

    def test_empty_structure_gives_no_rows(self):
        structure = DiscStructure(source="bdmv", playlists=[])
        titles = [TitleInfo(0, 165, 0, 0, source_filename="00002.mpls")]

        assert structure_to_rows(7, structure, titles) == []


# --- capture -----------------------------------------------------------------


@pytest.fixture
def session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


def _job(session: Session, **fields) -> DiscJob:
    job = DiscJob(drive_id="/dev/sr0", volume_label="TEST_DISC", **fields)
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def _disc_tree(root: Path) -> Path:
    """A disc tree: a logo stub, a play-all of two episodes, each episode, a lost 43-min title.

    The 20 s ``00000`` stub is stored like any playlist that parses (C15): deciding
    it is not content is the consumer's duration floor, not the capture's.
    """
    _write_playlist(root, "00000", _mpls([_seconds("00099", 0, 20)]))  # logo stub, kept
    _write_playlist(root, "00001", _mpls([_seconds("00010", 0, 1320), _seconds("00011", 0, 1320)]))
    _write_playlist(root, "00002", _mpls([_seconds("00010", 0, 1320)]))
    _write_playlist(root, "00003", _mpls([_seconds("00011", 0, 1320)]))
    _write_playlist(root, "00200", _mpls([_seconds("00050", 0, 2580)]))
    return root


TITLES = [
    TitleInfo(0, 1320, 0, 0, source_filename="00002.mpls", segment_map="10"),
    TitleInfo(1, 1320, 0, 0, source_filename="00003.mpls", segment_map="11"),
]


def _stored(session: Session, job_id: int) -> list[DiscPlaylist]:
    return list(
        session.exec(
            select(DiscPlaylist)
            .where(DiscPlaylist.job_id == job_id)
            .order_by(DiscPlaylist.playlist_id)
        )
    )


@pytest.mark.unit
class TestCapture:
    def test_completed_backup_is_read_and_rows_are_committed(self, session, tmp_path):
        backup = _disc_tree(tmp_path / "backup")
        job = _job(session, backup_status="completed", backup_path=str(backup))

        written = capture(session, job, TITLES)

        assert written == 5
        session.expire_all()  # read back what was committed, not the identity map
        rows = _stored(session, job.id)
        assert [(r.playlist_id, r.mapped_title_index, r.redundant_of) for r in rows] == [
            ("00000", None, None),
            ("00001", None, None),
            ("00002", 0, "00001"),
            ("00003", 1, "00001"),
            ("00200", None, None),
        ]

    def test_recapture_replaces_the_jobs_rows_and_leaves_other_jobs_alone(self, session, tmp_path):
        backup = _disc_tree(tmp_path / "backup")
        job = _job(session, backup_status="completed", backup_path=str(backup))
        other = _job(session, backup_status="completed", backup_path=str(backup))
        capture(session, other, [])

        capture(session, job, TITLES)
        capture(session, job, TITLES)

        assert len(_stored(session, job.id)) == 5
        assert len(_stored(session, other.id)) == 5

    def test_mount_root_is_read_when_there_is_no_completed_backup(self, session, tmp_path):
        mount = _disc_tree(tmp_path / "mnt")
        job = _job(session)

        assert capture(session, job, TITLES, mount_root=mount) == 5

    def test_completed_backup_is_preferred_over_the_mount(self, session, tmp_path):
        backup = tmp_path / "backup"
        _write_playlist(backup, "00007", _mpls([_seconds("00070", 0, 600)]))
        mount = _disc_tree(tmp_path / "mnt")
        job = _job(session, backup_status="completed", backup_path=str(backup))

        assert capture(session, job, TITLES, mount_root=mount) == 1
        assert [r.playlist_id for r in _stored(session, job.id)] == ["00007"]

    def test_unreadable_backup_falls_through_to_the_mount(self, session, tmp_path):
        mount = _disc_tree(tmp_path / "mnt")
        job = _job(session, backup_status="completed", backup_path=str(tmp_path / "gone"))

        assert capture(session, job, TITLES, mount_root=mount) == 5

    @pytest.mark.parametrize("status", [None, "pending", "failed", "skipped"])
    def test_backup_that_did_not_complete_is_not_read(self, session, tmp_path, status):
        backup = _disc_tree(tmp_path / "backup")
        job = _job(session, backup_status=status, backup_path=str(backup))

        assert capture(session, job, TITLES) == 0
        assert _stored(session, job.id) == []

    def test_no_tree_available_returns_zero_and_logs_why(self, session, monkeypatch):
        job = _job(session)
        logged: list[str] = []
        monkeypatch.setattr(
            disc_structure_service.logger, "info", lambda msg, *a, **k: logged.append(msg)
        )

        assert capture(session, job, TITLES) == 0
        assert _stored(session, job.id) == []
        assert len(logged) == 1 and "unavailable" in logged[0]

    def test_tree_without_playlists_returns_zero(self, session, tmp_path):
        job = _job(session, backup_status="completed", backup_path=str(tmp_path))

        assert capture(session, job, TITLES, mount_root=tmp_path) == 0

    def test_job_without_an_id_returns_zero(self, session, tmp_path):
        mount = _disc_tree(tmp_path / "mnt")
        job = DiscJob(drive_id="/dev/sr0")

        assert capture(session, job, TITLES, mount_root=mount) == 0
        assert list(session.exec(select(DiscPlaylist))) == []

    def test_a_failed_commit_returns_zero_rolls_back_and_does_not_raise(
        self, session, tmp_path, monkeypatch
    ):
        mount = _disc_tree(tmp_path / "mnt")
        job = _job(session)
        job_id = job.id

        def broken_commit():
            raise OperationalError("COMMIT", {}, Exception("database is locked"))

        monkeypatch.setattr(session, "commit", broken_commit)

        assert capture(session, job, TITLES, mount_root=mount) == 0
        monkeypatch.undo()
        assert _stored(session, job_id) == []

    def test_an_unexpected_reader_error_returns_zero(self, session, tmp_path, monkeypatch):
        job = _job(session)

        def explode(_root):
            raise RuntimeError("reader bug")

        monkeypatch.setattr(disc_structure_service, "read_bdmv", explode)

        assert capture(session, job, TITLES, mount_root=tmp_path) == 0
