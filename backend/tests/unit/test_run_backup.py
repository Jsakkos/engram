"""The BACKING_UP phase: copy the disc, then rip from the copy.

The governing rule is that every backup problem degrades to a direct rip from
the drive, which is exactly what the job would have done with the setting off.
Turning backups on must never make a disc less likely to finish. The one
exception is a backup that succeeded but cannot be reconciled against the disc
scan: that parks for review, because the drive has already been released and
the disc may be out of it.

Everything external is patched at its boundary. No makemkvcon is ever launched.
Every job here stays NON-terminal on purpose: a job reaching COMPLETED/FAILED
spawns a Discord notification task that leaks a pooled connection in tests.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from app.core.extractor import BackupResult
from app.models import DiscJob, JobState
from app.models.disc_job import ContentType, DiscTitle, TitleState
from app.services.job_manager import JobManager, job_manager
from app.services.ripping_helpers import expected_native_index
from tests.unit.conftest import _unit_session_factory

_JM = sys.modules["app.services.job_manager"]


@pytest.fixture(autouse=True)
def _quiet_ws(monkeypatch):
    """No websocket traffic, and no real broadcaster fan-out."""
    from app.api.websocket import manager as ws_manager

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(ws_manager, "broadcast_job_update", _noop)
    monkeypatch.setattr(ws_manager, "broadcast_job_state_changed", _noop, raising=False)


@pytest.fixture
def spies(monkeypatch, tmp_path):
    """Patch every boundary _run_backup touches, and hand back the spies."""
    release = AsyncMock(return_value=True)
    run_ripping = AsyncMock(return_value=None)
    backup_disc = AsyncMock(return_value=BackupResult(success=True, dest=tmp_path / "dest"))
    scan_disc = AsyncMock(return_value=([], ""))
    broadcast = AsyncMock(return_value=None)

    monkeypatch.setattr(job_manager, "_release_drive", release)
    monkeypatch.setattr(job_manager, "_run_ripping", run_ripping)
    monkeypatch.setattr(job_manager._extractor, "backup_disc", backup_disc)
    monkeypatch.setattr(job_manager._extractor, "scan_disc", scan_disc)
    monkeypatch.setattr(_JM.event_broadcaster, "broadcast_backup_progress", broadcast)

    # Module-level names are looked up on the module, not through the singleton.
    has_room = MagicMock(return_value=True)
    monkeypatch.setattr(_JM, "has_room_for_backup", has_room)
    monkeypatch.setattr(_JM, "resolve_disc_index", AsyncMock(return_value="disc:0"))

    config = SimpleNamespace(
        makemkv_path="makemkvcon",
        auto_eject_enabled=False,
        # Keeps the REVIEW_NEEDED Discord observer a clean no-op.
        discord_webhook_url=None,
    )
    monkeypatch.setattr("app.services.config_service.get_config", AsyncMock(return_value=config))

    return SimpleNamespace(
        release=release,
        run_ripping=run_ripping,
        backup_disc=backup_disc,
        scan_disc=scan_disc,
        broadcast=broadcast,
        has_room=has_room,
        config=config,
    )


@pytest.fixture
def dest(monkeypatch, tmp_path, spies):
    """The computed backup destination, patched to a tmp path."""
    target = tmp_path / "backups" / "TV" / "Show" / "Disc 1"
    monkeypatch.setattr(_JM, "backup_destination", lambda job, config: target)
    spies.backup_disc.return_value = BackupResult(success=True, dest=target)
    return target


async def _seed(
    *, indices=(0, 1), durations=(2600, 2601), output_indices=None, **job_fields
) -> int:
    """Seed a job with two titles, as a modern disc scan would leave them.

    ``output_index`` is populated on purpose: identification_coordinator sets it
    on every scan, and ``ripping_helpers.expected_native_index`` PREFERS it over
    ``title_index``. A seed that left it None made every resolution site fall
    back to ``title_index`` and so hid the stale-``output_index`` bug entirely.
    """
    async with _unit_session_factory() as session:
        fields = {
            "drive_id": "E:",
            "volume_label": "SHOW_S1_D1",
            "content_type": ContentType.TV,
            "state": JobState.BACKING_UP,
            "detected_title": "Show",
            "detected_season": 1,
            "staging_path": "/tmp/staging/job",
        }
        job = DiscJob(**(fields | job_fields))
        session.add(job)
        await session.commit()
        await session.refresh(job)
        outs = output_indices if output_indices is not None else indices
        for idx, dur, out in zip(indices, durations, outs, strict=True):
            session.add(
                DiscTitle(
                    job_id=job.id,
                    title_index=idx,
                    output_index=out,
                    duration_seconds=dur,
                    file_size_bytes=5 * 1024**3,
                    state=TitleState.PENDING,
                    source_filename=f"0000{idx}.m2ts",
                    segment_map=str(idx + 1),
                )
            )
        await session.commit()
        return job.id


async def _load(job_id: int) -> DiscJob:
    async with _unit_session_factory() as session:
        return await session.get(DiscJob, job_id)


class _ScannedTitle:
    """Shape of extractor.TitleInfo as reconcile_titles reads it.

    ``disc_title`` is MakeMKV's suggested output filename (TINFO attr 27); it is
    what ``output_index`` is derived from, on the disc scan and on the backup
    re-scan alike.
    """

    def __init__(
        self,
        index: int,
        duration: int,
        source_filename: str,
        segment_map: str,
        disc_title: str | None = None,
    ):
        self.index = index
        self.duration_seconds = duration
        self.source_filename = source_filename
        self.segment_map = segment_map
        self.disc_title = f"SHOW_t{index:02d}.mkv" if disc_title is None else disc_title


def _matching_scan():
    return [
        _ScannedTitle(0, 2600, "00000.m2ts", "1"),
        _ScannedTitle(1, 2601, "00001.m2ts", "2"),
    ]


async def _titles(job_id: int) -> list[DiscTitle]:
    async with _unit_session_factory() as session:
        from sqlmodel import select

        rows = (
            (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
            .scalars()
            .all()
        )
        return sorted(rows, key=lambda r: r.id)


class TestFallbackMatrix:
    """Every backup problem degrades to a direct rip, never to a failed job."""

    @pytest.mark.asyncio
    async def test_no_backup_location_configured(self, spies, monkeypatch):
        monkeypatch.setattr(_JM, "backup_destination", lambda job, config: None)
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        assert job.backup_status == "skipped"
        assert job.backup_status_reason == "no backup location is configured"
        assert job.source_spec is None
        assert job.state == JobState.RIPPING
        spies.release.assert_not_called()
        spies.backup_disc.assert_not_called()

    @pytest.mark.asyncio
    async def test_insufficient_space(self, spies, dest, monkeypatch):
        monkeypatch.setattr(_JM, "has_room_for_backup", lambda d, needed: False)
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        assert job.backup_status == "skipped"
        assert "not enough free space" in job.backup_status_reason
        assert job.source_spec is None
        assert job.state == JobState.RIPPING
        spies.release.assert_not_called()
        spies.backup_disc.assert_not_called()

    @pytest.mark.asyncio
    async def test_drive_has_no_resolvable_disc_index(self, spies, dest, monkeypatch):
        monkeypatch.setattr(_JM, "resolve_disc_index", AsyncMock(return_value=None))
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        assert job.backup_status == "skipped"
        assert "could not address drive E:" in job.backup_status_reason
        assert job.source_spec is None
        assert job.state == JobState.RIPPING
        spies.release.assert_not_called()
        spies.backup_disc.assert_not_called()

    @pytest.mark.asyncio
    async def test_backup_itself_failed(self, spies, dest):
        spies.backup_disc.return_value = BackupResult(
            success=False, error_message="disc read error at 43%"
        )
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        assert job.backup_status == "failed"
        assert job.backup_status_reason == "disc read error at 43%"
        # The copy is unusable, so extraction must still read the disc.
        assert job.source_spec is None
        assert job.state == JobState.RIPPING
        spies.release.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_unexpected_error_still_degrades(self, spies, dest):
        spies.backup_disc.side_effect = RuntimeError("kaboom")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        assert job.backup_status == "failed"
        assert "kaboom" in job.backup_status_reason
        assert job.state == JobState.RIPPING
        spies.release.assert_not_called()


class TestSuccess:
    @pytest.mark.asyncio
    async def test_success_redirects_extraction_and_releases_the_drive(self, spies, dest):
        spies.backup_disc.return_value = BackupResult(success=True, dest=dest)
        spies.scan_disc.return_value = (_matching_scan(), "")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        assert job.backup_status == "completed"
        assert job.backup_status_reason is None
        assert job.backup_path == str(dest)
        assert job.source_spec == f"file:{dest}"
        assert job.state == JobState.RIPPING

        spies.release.assert_awaited_once()
        assert spies.release.await_args.args == (job_id, "E:", "Backed up")

    @pytest.mark.asyncio
    async def test_the_backup_is_addressed_by_disc_index_but_locks_as_the_drive(self, spies, dest):
        spies.scan_disc.return_value = (_matching_scan(), "")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        source = spies.backup_disc.await_args.args[0]
        assert source.makemkv_arg == "disc:0"
        # The lock that matters is the physical drive's, not the index's.
        from app.core.disc_source import DiscSource

        assert source.lock_key == DiscSource.parse("E:").lock_key

    @pytest.mark.asyncio
    async def test_an_existing_backup_is_reused_not_recopied(self, spies, dest):
        dest.mkdir(parents=True)
        (dest / "BDMV").mkdir()
        spies.scan_disc.return_value = (_matching_scan(), "")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        spies.backup_disc.assert_not_called()
        # Nothing is about to be written, so the (potentially slow, potentially
        # networked) free-space probe must not run either.
        spies.has_room.assert_not_called()
        job = await _load(job_id)
        assert job.backup_status == "completed"
        assert job.source_spec == f"file:{dest}"
        assert job.state == JobState.RIPPING
        spies.release.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_an_empty_destination_directory_is_not_a_backup(self, spies, dest):
        dest.mkdir(parents=True)
        spies.scan_disc.return_value = (_matching_scan(), "")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        spies.backup_disc.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_remapped_scan_rewrites_the_stored_indices(self, spies, dest):
        # The backup enumerated the same two titles in the other order.
        spies.scan_disc.return_value = (
            [
                _ScannedTitle(7, 2600, "00000.m2ts", "1"),
                _ScannedTitle(9, 2601, "00001.m2ts", "2"),
            ],
            "",
        )
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        async with _unit_session_factory() as session:
            from sqlmodel import select

            rows = (
                (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job_id)))
                .scalars()
                .all()
            )
        assert sorted(r.title_index for r in rows) == [7, 9]
        job = await _load(job_id)
        assert job.state == JobState.RIPPING


class TestDiscsSharingAnIdentity:
    """Discs of one set given the same (wrong) identity compute the same folder."""

    @staticmethod
    def _write_backups(spies):
        """Fill the folder each copy is given, as the extractor would."""
        spies.scan_disc.return_value = (_matching_scan(), "")

        async def copy(source, dest, **kw):
            await asyncio.sleep(0)
            dest.mkdir(parents=True)
            (dest / "disc.iso").write_text(str(kw["job_id"]))
            return BackupResult(success=True, dest=dest)

        spies.backup_disc.side_effect = copy

    @pytest.mark.asyncio
    async def test_discs_copied_together_each_get_a_folder(
        self, spies, dest, tmp_path, monkeypatch
    ):
        # The suite's one shared connection lets a session closing in one job roll
        # back what another has not committed yet; the app's sessions each have one.
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'jobs.db'}")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        for module in ("app.services.job_manager", "app.services.config_service", __name__):
            for name in ("async_session", "_unit_session_factory"):
                if hasattr(sys.modules[module], name):
                    monkeypatch.setattr(sys.modules[module], name, sessions)
        self._write_backups(spies)
        ids = [
            await _seed(drive_id=d, volume_label=f"SET_DISC_{n}", content_hash=f"{n}" * 32)
            for d, n in (("E:", 1), ("F:", 2), ("G:", 4))
        ]

        await asyncio.gather(*(job_manager._run_backup(i) for i in ids))

        paths = [Path((await _load(i)).backup_path) for i in ids]
        # Whichever claims first gets the plain folder; the others add their label.
        labelled = [dest.with_name(f"Disc 1 - SET_DISC_{n}") for n in (1, 2, 4)]
        assert paths.count(dest) == 1
        assert all(p in (dest, own) for p, own in zip(paths, labelled, strict=True))
        assert [(p / "disc.iso").read_text() for p in paths] == [str(i) for i in ids]
        assert not job_manager._backup_claims
        await engine.dispose()

    @pytest.mark.asyncio
    async def test_a_finished_backup_of_another_disc_is_not_adopted(self, spies, dest):
        self._write_backups(spies)
        await job_manager._run_backup(await _seed(volume_label="D1", content_hash="a" * 32))
        second = await _seed(volume_label="D2", content_hash="b" * 32)

        await job_manager._run_backup(second)

        assert spies.backup_disc.await_count == 2
        assert (await _load(second)).source_spec == f"file:{dest.with_name('Disc 1 - D2')}"

    @pytest.mark.asyncio
    async def test_reinserting_either_disc_reuses_its_own_backup(self, spies, dest):
        self._write_backups(spies)
        discs = [{"volume_label": f"D{n}", "content_hash": n * 32} for n in "ab"]
        first = [await _seed(**d) for d in discs]
        for i in first:
            await job_manager._run_backup(i)

        again = [await _seed(**d) for d in discs]
        for i in again:
            await job_manager._run_backup(i)

        assert spies.backup_disc.await_count == 2
        assert [(await _load(i)).backup_path for i in again] == [
            (await _load(i)).backup_path for i in first
        ]

    @pytest.mark.asyncio
    async def test_labels_decide_when_a_fingerprint_is_missing(self, spies, dest):
        self._write_backups(spies)
        await job_manager._run_backup(await _seed(volume_label="D1", content_hash="a" * 32))

        await job_manager._run_backup(await _seed(volume_label="D1"))
        assert spies.backup_disc.await_count == 1
        await job_manager._run_backup(await _seed(volume_label="D2"))
        assert spies.backup_disc.await_count == 2

    @pytest.mark.asyncio
    async def test_discs_with_one_label_fall_back_to_the_job_id(self, spies, dest):
        self._write_backups(spies)
        ids = [await _seed(volume_label="DVD_VIDEO", content_hash=n * 32) for n in "abc"]

        for i in ids:
            await job_manager._run_backup(i)

        assert [Path((await _load(i)).backup_path).name for i in ids] == [
            "Disc 1",
            "Disc 1 - DVD_VIDEO",
            f"Disc 1 - job-{ids[2]}",
        ]

    @pytest.mark.asyncio
    async def test_reinserting_a_disc_filed_by_job_id_reuses_it(self, spies, dest):
        self._write_backups(spies)
        for n in "abc":
            last = await _seed(volume_label="DVD_VIDEO", content_hash=n * 32)
            await job_manager._run_backup(last)

        again = await _seed(volume_label="DVD_VIDEO", content_hash="c" * 32)
        await job_manager._run_backup(again)

        assert spies.backup_disc.await_count == 3
        assert (await _load(again)).backup_path == (await _load(last)).backup_path

    @pytest.mark.asyncio
    async def test_a_disc_that_once_adopted_another_ones_backup_is_copied(self, spies, dest):
        """The rows an earlier version left: both discs recorded the first's folder."""
        self._write_backups(spies)
        await job_manager._run_backup(await _seed(volume_label="D1", content_hash="a" * 32))
        done = {"backup_path": str(dest), "backup_status": "completed"}
        await _seed(volume_label="D2", content_hash="b" * 32, **done)

        again = await _seed(volume_label="D2", content_hash="b" * 32)
        await job_manager._run_backup(again)

        assert spies.backup_disc.await_count == 2
        assert (await _load(again)).backup_path == str(dest.with_name("Disc 1 - D2"))

    @pytest.mark.asyncio
    async def test_a_disc_keeps_its_folder_after_the_plain_name_frees_up(self, spies, dest):
        self._write_backups(spies)
        await job_manager._run_backup(await _seed(volume_label="D1", content_hash="a" * 32))
        await job_manager._run_backup(await _seed(volume_label="D2", content_hash="b" * 32))
        dest.rename(dest.with_name("Corrected"))

        again = await _seed(volume_label="D2", content_hash="b" * 32)
        await job_manager._run_backup(again)

        assert spies.backup_disc.await_count == 2
        assert (await _load(again)).backup_path == str(dest.with_name("Disc 1 - D2"))

    @pytest.mark.asyncio
    async def test_a_corrected_backup_is_not_moved_onto_a_running_copy(self, spies, dest):
        self._write_backups(spies)
        old = dest.with_name("Wrong")
        old.mkdir(parents=True)
        done = {"backup_path": str(old), "backup_status": "completed"}
        corrected = await _seed(volume_label="D1", content_hash="a" * 32, **done)
        spies.config.backup_path = str(dest.parents[2])

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("app.core.backup_paths.backup_destination", lambda job, config: dest)
            claim = _JM._BackupClaim(dest, "b" * 32, "D2")
            mp.setitem(job_manager._backup_claims, 999, claim)
            await job_manager._reconcile_backup_on_terminal(corrected, JobState.COMPLETED)
            assert (await _load(corrected)).backup_path == str(old)
            assert not dest.exists()

            del job_manager._backup_claims[999]
            await job_manager._reconcile_backup_on_terminal(corrected, JobState.COMPLETED)
            assert (await _load(corrected)).backup_path == str(dest)

    @pytest.mark.asyncio
    async def test_a_failed_copy_releases_its_claim(self, spies, dest):
        spies.backup_disc.side_effect = RuntimeError("boom")

        await job_manager._run_backup(await _seed())

        assert not job_manager._backup_claims


class TestRemapRewritesTheRipTarget:
    """A remap must move ``output_index`` too, or files land on the wrong rows.

    ``ripping_helpers.expected_native_index`` PREFERS ``output_index`` over
    ``title_index``, and every site that maps a produced ``..._tNN.mkv`` back
    onto a ``DiscTitle`` goes through it. So these assertions are deliberately
    on ``expected_native_index``, not on ``title_index``: rewriting only the
    latter leaves the resolution path reading the stale disc-scan number, which
    is the silent mis-file this whole module exists to prevent.
    """

    @pytest.mark.asyncio
    async def test_a_swapped_pair_does_not_invert_onto_each_other(self, spies, dest):
        # The backup enumerated the two titles in the opposite order: the
        # content of scan-index 0 is the backup's title 1 and vice versa.
        spies.scan_disc.return_value = (
            [
                _ScannedTitle(0, 2601, "00001.m2ts", "2"),
                _ScannedTitle(1, 2600, "00000.m2ts", "1"),
            ],
            "",
        )
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        rows = await _titles(job_id)
        by_source = {r.source_filename: r for r in rows}
        a, b = by_source["00000.m2ts"], by_source["00001.m2ts"]
        # Row A's content is title 1 in the backup, row B's is title 0.
        assert (a.title_index, b.title_index) == (1, 0)
        # Without the output_index rewrite these would still read (0, 1), and
        # LABEL_t01.mkv (A's content) would resolve onto row B.
        assert expected_native_index(a) == 1
        assert expected_native_index(b) == 0

    @pytest.mark.asyncio
    async def test_a_scan_with_no_suggested_filename_falls_back_to_title_index(self, spies, dest):
        spies.scan_disc.return_value = (
            [
                _ScannedTitle(7, 2600, "00000.m2ts", "1", disc_title=""),
                _ScannedTitle(9, 2601, "00001.m2ts", "2", disc_title=""),
            ],
            "",
        )
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        rows = await _titles(job_id)
        assert [r.output_index for r in rows] == [None, None]
        # None is the legitimate fallback case, not a stale number.
        assert sorted(expected_native_index(r) for r in rows) == [7, 9]

    @pytest.mark.asyncio
    async def test_an_identical_scan_still_refreshes_the_native_numbers(self, spies, dest):
        # Same order, same durations, same disc structure: reconcile_titles
        # reports IDENTICAL. But the backup suggests different _tNN numbers,
        # and _is_identical deliberately does not compare disc_title, so the
        # refresh has to happen unconditionally at the caller.
        spies.scan_disc.return_value = (
            [
                _ScannedTitle(0, 2600, "00000.m2ts", "1", disc_title="SHOW_t04.mkv"),
                _ScannedTitle(1, 2601, "00001.m2ts", "2", disc_title="SHOW_t05.mkv"),
            ],
            "",
        )
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        rows = await _titles(job_id)
        assert [r.title_index for r in rows] == [0, 1]
        assert [expected_native_index(r) for r in rows] == [4, 5]

    @pytest.mark.asyncio
    async def test_an_offset_numbered_backup_keeps_its_native_numbers(self, spies, dest):
        # Issue #517: a disc whose native _tNN does not equal its scan index.
        # Clearing output_index instead of recomputing it would fall back to
        # title_index and look for the wrong files.
        spies.scan_disc.return_value = (
            [
                _ScannedTitle(0, 2600, "00000.m2ts", "1", disc_title="SHOW_t01.mkv"),
                _ScannedTitle(1, 2601, "00001.m2ts", "2", disc_title="SHOW_t02.mkv"),
            ],
            "",
        )
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        rows = await _titles(job_id)
        assert [expected_native_index(r) for r in rows] == [1, 2]


def _episode_mappings():
    """TheDiscDB's mappings for the seeded disc, bound to the DISC scan:
    title 0 (00000.m2ts) is episode 1, title 1 (00001.m2ts) episode 2."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    return [
        DiscDbTitleMapping(
            index=i,
            title_type="Episode",
            episode_title=f"Episode {i + 1}",
            season=1,
            episode=i + 1,
            episodes=[i + 1],
            duration_seconds=2600 + i,
            source_file=f"0000{i}.m2ts",
            segment_map=str(i + 1),
        )
        for i in (0, 1)
    ]


async def _store_mappings(job_id: int, mappings, *, in_memory: bool = True) -> None:
    """As identification leaves them: in memory and persisted on the job."""
    import json
    from dataclasses import asdict

    if in_memory:
        job_manager._matching.set_discdb_mappings(job_id, mappings)
    async with _unit_session_factory() as session:
        job = await session.get(DiscJob, job_id)
        job.discdb_mappings_json = json.dumps([asdict(m) for m in mappings])
        session.add(job)
        await session.commit()


def _swapped_scan():
    # The backup enumerated the two titles in the opposite order, as MakeMKV
    # does when the backup's directory lists its playlists unsorted (ext4).
    return (
        [
            _ScannedTitle(0, 2601, "00001.m2ts", "2"),
            _ScannedTitle(1, 2600, "00000.m2ts", "1"),
        ],
        "",
    )


class TestRemapRenumbersTheDiscDbMappings:
    """TheDiscDB's mappings are keyed by title_index too, so a remap must move
    them with the rows. Matching pairs them by ``m.index == title.title_index``
    (and the MainMovie pick does the same), so a mapping left on the disc
    scan's number names whichever title the backup put there, at full
    confidence."""

    @staticmethod
    async def _episode_by_source(job_id: int) -> dict[str, int]:
        """Each row's source file and the episode its title_index now maps to."""
        by_index = {m.index: m.episode for m in job_manager._matching.get_discdb_mappings(job_id)}
        return {r.source_filename: by_index.get(r.title_index) for r in await _titles(job_id)}

    @pytest.mark.asyncio
    async def test_a_swapped_pair_keeps_each_episode_on_its_own_title(self, spies, dest):
        spies.scan_disc.return_value = _swapped_scan()
        job_id = await _seed()
        await _store_mappings(job_id, _episode_mappings())

        await job_manager._run_backup(job_id)

        # Without the remap these read {00000: 2, 00001: 1}: each title
        # named as the other's episode.
        assert await self._episode_by_source(job_id) == {"00000.m2ts": 1, "00001.m2ts": 2}

    @pytest.mark.asyncio
    async def test_the_persisted_mappings_are_renumbered_too(self, spies, dest):
        import json

        spies.scan_disc.return_value = _swapped_scan()
        job_id = await _seed()
        await _store_mappings(job_id, _episode_mappings())

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        stored = {m["source_file"]: m["index"] for m in json.loads(job.discdb_mappings_json)}
        assert stored == {"00000.m2ts": 1, "00001.m2ts": 0}

    @pytest.mark.asyncio
    async def test_mappings_only_on_disk_are_renumbered_into_memory(self, spies, dest):
        # The stored mappings are the source; memory gets the renumbered ones.
        spies.scan_disc.return_value = _swapped_scan()
        job_id = await _seed()
        await _store_mappings(job_id, _episode_mappings(), in_memory=False)

        await job_manager._run_backup(job_id)

        assert await self._episode_by_source(job_id) == {"00000.m2ts": 1, "00001.m2ts": 2}

    @pytest.mark.asyncio
    async def test_a_failed_commit_leaves_memory_as_the_rows_are(self, spies, dest, monkeypatch):
        # The reconcile commit fails once: the rows and stored mappings roll
        # back, and memory must not run ahead of them, or the next backup
        # pass renumbers the mappings a second time.
        from sqlalchemy.ext.asyncio import AsyncSession

        spies.scan_disc.return_value = _swapped_scan()
        job_id = await _seed()
        await _store_mappings(job_id, _episode_mappings())

        remap = job_manager._remap_discdb_mappings
        real_commit = AsyncSession.commit
        armed = []

        def remap_then_fail(job, mapping):
            armed.append(True)
            return remap(job, mapping)

        async def commit(session):
            if armed:
                armed.clear()
                raise OSError("disk I/O error")
            return await real_commit(session)

        monkeypatch.setattr(job_manager, "_remap_discdb_mappings", remap_then_fail)
        monkeypatch.setattr(AsyncSession, "commit", commit)
        try:
            await job_manager._run_backup(job_id)
        except OSError:
            # The injected commit failure may propagate; this test only checks
            # that the in-memory mappings were left un-renumbered.
            pass

        assert [m.index for m in job_manager._matching.get_discdb_mappings(job_id)] == [0, 1]
        assert {
            m.source_file: m.index for m in job_manager._matching.get_discdb_mappings(job_id)
        } == {
            "00000.m2ts": 0,
            "00001.m2ts": 1,
        }

        monkeypatch.setattr(job_manager, "_remap_discdb_mappings", remap)
        await job_manager._run_backup(job_id)

        assert await self._episode_by_source(job_id) == {"00000.m2ts": 1, "00001.m2ts": 2}

    @pytest.mark.asyncio
    async def test_an_identical_scan_leaves_the_mappings_alone(self, spies, dest):
        import json

        spies.scan_disc.return_value = (_matching_scan(), "")
        job_id = await _seed()
        await _store_mappings(job_id, _episode_mappings())
        before = (await _load(job_id)).discdb_mappings_json

        await job_manager._run_backup(job_id)

        assert (await _load(job_id)).discdb_mappings_json == before
        assert [m.index for m in job_manager._matching.get_discdb_mappings(job_id)] == [0, 1]
        assert json.loads(before)[0]["index"] == 0

    @pytest.mark.asyncio
    async def test_a_mapping_with_no_stored_row_is_dropped(self, spies, dest):
        # Index 5 names no stored title, so the remap has no entry for it.
        from app.core.discdb_classifier import DiscDbTitleMapping

        spies.scan_disc.return_value = _swapped_scan()
        job_id = await _seed()
        stray = DiscDbTitleMapping(index=5, title_type="Extra", episode_title="Stray")
        await _store_mappings(job_id, [*_episode_mappings(), stray])

        await job_manager._run_backup(job_id)

        mappings = job_manager._matching.get_discdb_mappings(job_id)
        assert sorted(m.index for m in mappings) == [0, 1]
        assert "Stray" not in {m.episode_title for m in mappings}

    @pytest.mark.asyncio
    async def test_a_job_without_mappings_still_remaps_its_rows(self, spies, dest):
        spies.scan_disc.return_value = _swapped_scan()
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        rows = await _titles(job_id)
        assert {r.source_filename: r.title_index for r in rows} == {
            "00000.m2ts": 1,
            "00001.m2ts": 0,
        }
        assert job_manager._matching.get_discdb_mappings(job_id) == []
        assert (await _load(job_id)).discdb_mappings_json is None


class TestUnreconcilableBackup:
    """A good copy that cannot be lined up parks for review, never guesses."""

    @pytest.mark.asyncio
    async def test_empty_scan_parks_for_review(self, spies, dest):
        spies.scan_disc.return_value = ([], "")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        assert str(dest) in job.review_reason
        assert "safe" in job.review_reason
        # The backup succeeded, so the source is still the copy and the drive
        # was still released.
        assert job.source_spec == f"file:{dest}"
        spies.release.assert_awaited_once()
        spies.run_ripping.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_raising_scan_is_treated_as_an_empty_one(self, spies, dest):
        spies.scan_disc.side_effect = OSError("backup folder vanished")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        job = await _load(job_id)
        assert job.state == JobState.REVIEW_NEEDED
        spies.run_ripping.assert_not_called()


class TestProgressThrottling:
    @pytest.mark.asyncio
    async def test_sub_percent_callbacks_are_collapsed(self, spies, dest):
        percentages = [0.1, 0.2, 0.9, 1.0, 1.4, 1.9, 2.0, 2.5, 3.0]

        async def _fake_backup(source, target, progress_callback=None, log_dir=None, job_id=0):
            for pct in percentages:
                progress_callback(pct)
            return BackupResult(success=True, dest=target)

        spies.backup_disc.side_effect = _fake_backup
        spies.scan_disc.return_value = (_matching_scan(), "")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        # One message per whole percent crossed: 0, 1, 2, 3.
        assert spies.broadcast.call_count == 4

    @pytest.mark.asyncio
    async def test_a_repeated_or_backwards_percentage_says_nothing_new(self, spies, dest):
        # MakeMKV re-reports the current percent, and a multi-pass copy can even
        # step backwards. Neither is news, so neither reaches the wire.
        async def _fake_backup(source, target, progress_callback=None, log_dir=None, job_id=0):
            for pct in (5.0, 5.0, 5.7, 3.0, 0.0, 5.9):
                progress_callback(pct)
            return BackupResult(success=True, dest=target)

        spies.backup_disc.side_effect = _fake_backup
        spies.scan_disc.return_value = (_matching_scan(), "")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        assert spies.broadcast.call_count == 1

    @pytest.mark.asyncio
    async def test_progress_is_reported_in_bytes_against_the_disc_estimate(self, spies, dest):
        async def _fake_backup(source, target, progress_callback=None, log_dir=None, job_id=0):
            progress_callback(50.0)
            return BackupResult(success=True, dest=target)

        spies.backup_disc.side_effect = _fake_backup
        spies.scan_disc.return_value = (_matching_scan(), "")
        job_id = await _seed()

        await job_manager._run_backup(job_id)

        total = 2 * 5 * 1024**3
        assert spies.broadcast.call_args.args == (job_id, total // 2, total)


class TestExistingBackupProbe:
    def test_a_missing_path_is_not_a_backup(self, tmp_path):
        assert _JM._has_existing_backup(tmp_path / "nope") is False

    def test_a_file_is_not_a_backup(self, tmp_path):
        f = tmp_path / "x"
        f.write_text("hi")
        assert _JM._has_existing_backup(f) is False

    def test_a_non_empty_directory_is_a_backup(self, tmp_path):
        d = tmp_path / "d"
        (d / "BDMV").mkdir(parents=True)
        assert _JM._has_existing_backup(d) is True

    def test_an_unreadable_destination_answers_false(self, monkeypatch, tmp_path):
        d = tmp_path / "d"
        d.mkdir()

        def _boom(self):
            raise OSError("permission denied")

        monkeypatch.setattr(Path, "iterdir", _boom)
        assert _JM._has_existing_backup(d) is False


class TestHoldsDiscInDrive:
    """Whether a job in a disc-required state really has the disc loaded.

    This is the decision the disc-insert guard consumes to decide if a new disc
    is refused. It matters because the backup phase releases the drive the
    moment the copy finishes, so a RIPPING job reading the copy must stop
    blocking the tray: otherwise the feature's headline benefit (swap discs in
    minutes rather than hours) does not happen.
    """

    def test_a_rip_from_the_drive_holds_it(self):
        job = DiscJob(drive_id="E:", state=JobState.RIPPING)
        assert JobManager._holds_disc_in_drive(job) is True

    def test_a_rip_from_a_backup_does_not_hold_it(self):
        job = DiscJob(drive_id="E:", state=JobState.RIPPING, source_spec="file:/b/Inception (2010)")
        assert JobManager._holds_disc_in_drive(job) is False

    def test_a_rip_from_an_iso_does_not_hold_it(self):
        job = DiscJob(drive_id="import", state=JobState.RIPPING, source_spec="iso:/b/x.iso")
        assert JobManager._holds_disc_in_drive(job) is False

    def test_a_job_still_copying_holds_it(self):
        # source_spec is only pointed at the copy once the copy has COMPLETED,
        # so a BACKING_UP job reports the drive it is reading and still blocks.
        job = DiscJob(drive_id="E:", state=JobState.BACKING_UP)
        assert JobManager._holds_disc_in_drive(job) is True

    def test_a_finished_copy_stops_holding_it_before_the_state_moves(self):
        # The window between _release_drive and _enter_ripping: the copy is done
        # and the tray is open, but the job is still BACKING_UP. Answering from
        # the state alone said "holding", which would cancel a succeeded backup
        # on an eject and refuse a genuinely new disc in the empty drive.
        job = DiscJob(
            drive_id="E:",
            state=JobState.BACKING_UP,
            source_spec="file:/b/Show/Season 01/S01D01",
        )
        assert JobManager._holds_disc_in_drive(job) is False

    def test_an_unresolvable_source_is_assumed_to_hold_it(self):
        # Refusing a second job is the safe side of the guess.
        job = DiscJob(drive_id="", state=JobState.RIPPING)
        assert JobManager._holds_disc_in_drive(job) is True


class TestEjectDuringBackup:
    """A user must be able to get their disc back out of a long copy.

    A full-disc backup can run for hours. Before this, the Eject button was
    offered during BACKING_UP but the backend rejected the state, so the button
    was dead for the whole phase.
    """

    @pytest.mark.asyncio
    async def test_ejecting_during_a_backup_cancels_the_job(self, monkeypatch):
        job_id = await _seed()
        cancelled = []

        monkeypatch.setattr(sys.modules["app.core.sentinel"], "eject_disc", lambda drive: True)
        monkeypatch.setattr(
            job_manager, "cancel_job", AsyncMock(side_effect=lambda jid: cancelled.append(jid))
        )
        monkeypatch.setattr(job_manager._drive_monitor, "notify_ejected", MagicMock())

        result = await job_manager.eject_disc_for_job(job_id)

        assert result == {"ejected": True, "action": "job_cancelled"}
        assert cancelled == [job_id]

    @pytest.mark.asyncio
    async def test_a_backup_sourced_rip_has_no_disc_to_eject(self, monkeypatch):
        # The disc came out when the copy finished. Ejecting would open an empty
        # tray and send a second "ripped" notification for one disc.
        job_id = await _seed()
        async with _unit_session_factory() as session:
            job = await session.get(DiscJob, job_id)
            job.state = JobState.RIPPING
            job.source_spec = "file:/b/Show/Season 01/S01D01"
            await session.commit()

        release = AsyncMock()
        monkeypatch.setattr(job_manager, "_release_drive", release)

        with pytest.raises(ValueError, match="already released"):
            await job_manager.eject_disc_for_job(job_id)

        release.assert_not_awaited()


class TestStalledBackupDegrades:
    """A stalled copy falls back to a direct rip instead of failing the job.

    This is the feature's governing rule and it bites hardest here: the disc
    most likely to stall a copy is the scratched one the feature exists for, so
    failing the job would make enabling the setting actively worse than leaving
    it off. backup_disc has no per-operation stall watchdog and defers to this
    job-level one, so this branch is the only fallback the stall case has.
    """

    @pytest.mark.asyncio
    async def test_a_stalled_backup_ends_in_ripping_not_failed(self, monkeypatch):
        job_id = await _seed()
        enter_ripping = AsyncMock()
        monkeypatch.setattr(job_manager, "_enter_ripping", enter_ripping)
        cancel = MagicMock()
        monkeypatch.setattr(job_manager._extractor, "cancel", cancel)

        config = SimpleNamespace(
            timeout_identifying_seconds=0,
            timeout_backing_up_seconds=60,
            timeout_ripping_seconds=0,
            timeout_matching_seconds=0,
            timeout_organizing_seconds=0,
        )
        async with _unit_session_factory() as session:
            job = await session.get(DiscJob, job_id)
            # Idle well past the ceiling.
            job_manager._last_activity[job_id] = 0.0
            await job_manager._watchdog_check_job(job, config, now=10_000.0)

        async with _unit_session_factory() as session:
            job = await session.get(DiscJob, job_id)

        assert job.state is not JobState.FAILED
        assert job.backup_status == "failed"
        assert "stalled" in (job.backup_status_reason or "")
        enter_ripping.assert_awaited_once_with(job_id)
        # The copy must be stopped before the rip starts, or two makemkvcon
        # processes fight over one drive.
        cancel.assert_called_once_with(job_id)


class TestWatchdogDoesNotDoubleRip:
    """A stalled backup must produce exactly one rip, not two.

    Killing only the subprocess left the in-flight _run_backup task alive; it
    would see the cancel flag, return a failed BackupResult, and run its OWN
    fallback. Two fallbacks for one job, and since _enter_ripping has no
    idempotency guard and the state machine allows RIPPING to RIPPING, the
    second spawned a second _run_ripping against the same staging dir.
    """

    @pytest.mark.asyncio
    async def test_the_in_flight_backup_task_is_cancelled_first(self, monkeypatch):
        job_id = await _seed()
        monkeypatch.setattr(job_manager, "_enter_ripping", AsyncMock())
        monkeypatch.setattr(job_manager._extractor, "cancel", MagicMock())

        async def _never_finishes():
            await asyncio.Event().wait()

        task = asyncio.create_task(_never_finishes())
        job_manager._active_jobs[job_id] = task

        config = SimpleNamespace(
            timeout_identifying_seconds=0,
            timeout_backing_up_seconds=60,
            timeout_ripping_seconds=0,
            timeout_matching_seconds=0,
            timeout_organizing_seconds=0,
        )
        async with _unit_session_factory() as session:
            job = await session.get(DiscJob, job_id)
            job_manager._last_activity[job_id] = 0.0
            await job_manager._watchdog_check_job(job, config, now=10_000.0)

        assert task.cancelled() or task.cancelling() or task.done()
        # And it is no longer the registered owner, so its unwind cannot clobber
        # the rip task the fallback installs.
        assert job_manager._active_jobs.get(job_id) is not task
        task.cancel()


class TestPostCopyFailureParksForReview:
    """A failure after the copy degrades to review, never to a direct rip.

    By that point source_spec already points at the copy, so a "direct rip"
    would read it with unreconciled indices: the exact silent mis-file
    reconciliation exists to prevent.
    """

    @pytest.mark.asyncio
    async def test_a_reconcile_error_parks_instead_of_ripping(self, monkeypatch, tmp_path):
        job_id = await _seed()
        dest = tmp_path / "Inception (2010)"

        monkeypatch.setattr(
            job_manager,
            "_copy_disc_to_backup",
            AsyncMock(return_value=("E:", dest)),
        )
        monkeypatch.setattr(job_manager, "_release_drive", AsyncMock(return_value=True))
        monkeypatch.setattr(
            job_manager,
            "_reconcile_backup_titles",
            AsyncMock(side_effect=RuntimeError("database is locked")),
        )
        enter_ripping = AsyncMock()
        monkeypatch.setattr(job_manager, "_enter_ripping", enter_ripping)

        await job_manager._run_backup(job_id)

        async with _unit_session_factory() as session:
            job = await session.get(DiscJob, job_id)

        assert job.state is JobState.REVIEW_NEEDED
        assert "database is locked" in (job.review_reason or "")
        enter_ripping.assert_not_awaited()
