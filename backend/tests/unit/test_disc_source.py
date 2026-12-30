"""Unit tests for the DiscSource value object."""

from dataclasses import FrozenInstanceError
from unittest.mock import patch

import pytest

from app.core.disc_source import DiscSource, SourceKind, parse_drive_listing, resolve_disc_index


class TestParse:
    def test_bare_drive_letter_is_a_drive(self):
        s = DiscSource.parse("E:")
        assert s.kind is SourceKind.DRIVE
        assert s.spec == "dev:E:"

    def test_dev_prefixed_drive_passes_through(self):
        s = DiscSource.parse("dev:E:")
        assert s.kind is SourceKind.DRIVE
        assert s.spec == "dev:E:"

    def test_linux_device_is_a_drive(self):
        s = DiscSource.parse("/dev/sr0")
        assert s.kind is SourceKind.DRIVE
        assert s.spec == "dev:/dev/sr0"

    def test_disc_index_is_a_drive(self):
        s = DiscSource.parse("disc:0")
        assert s.kind is SourceKind.DRIVE
        assert s.spec == "disc:0"

    def test_file_spec_is_a_backup(self, tmp_path):
        s = DiscSource.parse(f"file:{tmp_path}")
        assert s.kind is SourceKind.BACKUP
        assert s.spec == f"file:{tmp_path}"

    def test_iso_spec_is_an_iso(self, tmp_path):
        iso = tmp_path / "disc.iso"
        s = DiscSource.parse(f"iso:{iso}")
        assert s.kind is SourceKind.ISO
        assert s.spec == f"iso:{iso}"

    def test_windows_path_in_file_spec_survives_the_colon(self):
        # "file:D:\\backups\\x" must not be split on the drive-letter colon.
        s = DiscSource.parse("file:D:\\backups\\Inception (2010)")
        assert s.kind is SourceKind.BACKUP
        assert s.value == "D:\\backups\\Inception (2010)"

    def test_empty_spec_is_rejected(self):
        with pytest.raises(ValueError):
            DiscSource.parse("")


class TestPhysicality:
    def test_drive_is_physical(self):
        assert DiscSource.parse("E:").is_physical is True

    def test_backup_is_not_physical(self):
        assert DiscSource.parse("file:/backups/x").is_physical is False

    def test_iso_is_not_physical(self):
        assert DiscSource.parse("iso:/backups/x.iso").is_physical is False


class TestLockKey:
    def test_drive_forms_share_one_lock_key(self):
        assert DiscSource.parse("E:").lock_key == DiscSource.parse("dev:E:").lock_key

    def test_trailing_separator_does_not_split_the_lock(self):
        assert DiscSource.parse("dev:E:\\").lock_key == DiscSource.parse("E:").lock_key

    def test_a_backup_does_not_share_a_drive_lock(self):
        drive = DiscSource.parse("E:")
        backup = DiscSource.parse("file:E:\\backups\\x")
        assert backup.lock_key != drive.lock_key

    def test_two_backups_at_the_same_path_share_a_lock(self):
        a = DiscSource.parse("file:/backups/x")
        b = DiscSource.parse("file:/backups/x")
        assert a.lock_key == b.lock_key


class TestForDriveIndex:
    """A drive addressed by its resolved MakeMKV disc index.

    ``makemkvcon backup`` accepts only ``disc:N``, but the resulting source
    still names one physical drive, so it has to lock like one.
    """

    def test_makemkv_arg_is_the_disc_index_form(self):
        s = DiscSource.for_drive_index("E:", "disc:0")
        assert s.makemkv_arg == "disc:0"
        assert s.spec == "disc:0"

    def test_lock_key_matches_the_plain_drive_form(self):
        # The whole point: a backup addressed as disc:0 must contend with a
        # scan of the same drive addressed as dev:E:, or two makemkvcon
        # processes stall each other on one drive.
        assert (
            DiscSource.parse("E:").lock_key == DiscSource.for_drive_index("E:", "disc:0").lock_key
        )

    def test_lock_key_normalizes_the_drive_form_it_was_given(self):
        keys = {
            DiscSource.for_drive_index(d, "disc:0").lock_key
            for d in ("E:", "dev:E:", "dev:E:\\", "E:\\")
        }
        assert keys == {DiscSource.parse("E:").lock_key}

    def test_a_different_drive_keeps_its_own_lock(self):
        a = DiscSource.for_drive_index("E:", "disc:0")
        b = DiscSource.for_drive_index("F:", "disc:1")
        assert a.lock_key != b.lock_key

    def test_linux_device_resolves_and_locks_like_its_drive(self):
        s = DiscSource.for_drive_index("/dev/sr0", "disc:2")
        assert s.makemkv_arg == "disc:2"
        assert s.lock_key == DiscSource.parse("/dev/sr0").lock_key

    def test_is_still_physical(self):
        assert DiscSource.for_drive_index("E:", "disc:0").is_physical is True
        assert DiscSource.for_drive_index("E:", "disc:0").kind is SourceKind.DRIVE

    def test_bare_index_is_accepted(self):
        assert DiscSource.for_drive_index("E:", "3").makemkv_arg == "disc:3"

    def test_stays_frozen(self):
        s = DiscSource.for_drive_index("E:", "disc:0")
        with pytest.raises(FrozenInstanceError):
            s.value = "9"  # type: ignore[misc]

    def test_a_non_drive_source_is_rejected(self):
        with pytest.raises(ValueError):
            DiscSource.for_drive_index("file:/backups/x", "disc:0")

    def test_an_empty_index_is_rejected(self):
        with pytest.raises(ValueError):
            DiscSource.for_drive_index("E:", "disc:")


class TestFromJob:
    def test_source_spec_wins_when_present(self):
        job = _FakeJob(drive_id="E:", source_spec="file:/backups/x")
        s = DiscSource.from_job(job)
        assert s.kind is SourceKind.BACKUP
        assert s.value == "/backups/x"

    def test_legacy_row_falls_back_to_drive_id(self):
        job = _FakeJob(drive_id="E:", source_spec=None)
        s = DiscSource.from_job(job)
        assert s.kind is SourceKind.DRIVE
        assert s.spec == "dev:E:"

    def test_import_drive_id_without_source_spec_is_rejected(self):
        # A manual-import job has no MakeMKV source at all; asking for one is a bug.
        job = _FakeJob(drive_id="import", source_spec=None)
        with pytest.raises(ValueError):
            DiscSource.from_job(job)


class _FakeJob:
    def __init__(self, drive_id: str, source_spec: str | None):
        self.drive_id = drive_id
        self.source_spec = source_spec


# Real makemkvcon -r --noscan info disc:9999 output shape. DRV lines are:
# DRV:index,visible,enabled,flags,"drive name","disc name","device"
_LISTING = (
    'DRV:0,2,999,1,"BD-RE HL-DT-ST BH16NS40 1.05","THE_SWEETEST_THING","E:"\n'
    'DRV:1,0,999,0,"","",""\n'
    'DRV:2,2,999,1,"HL-DT-ST DVDRAM GH24","INCEPTION","F:"\n'
    "TCOUNT:0\n"
)


class TestParseDriveListing:
    def test_maps_device_to_index(self):
        assert parse_drive_listing(_LISTING) == {"E:": 0, "F:": 2}

    def test_ignores_empty_drive_slots(self):
        assert "" not in parse_drive_listing(_LISTING)

    def test_empty_output_maps_nothing(self):
        assert parse_drive_listing("") == {}

    def test_malformed_line_is_skipped_not_raised(self):
        assert parse_drive_listing('DRV:garbage\nDRV:0,2,999,1,"n","d","E:"\n') == {"E:": 0}


class TestResolveDiscIndex:
    @pytest.mark.asyncio
    async def test_resolves_a_known_drive(self):
        with patch("app.core.disc_source._run_drive_listing", return_value=_LISTING):
            assert await resolve_disc_index("E:", makemkv_path="mmk") == "disc:0"

    @pytest.mark.asyncio
    async def test_case_insensitive_on_windows_letters(self):
        with patch("app.core.disc_source._run_drive_listing", return_value=_LISTING):
            assert await resolve_disc_index("e:", makemkv_path="mmk") == "disc:0"

    @pytest.mark.asyncio
    async def test_unknown_drive_returns_none(self):
        with patch("app.core.disc_source._run_drive_listing", return_value=_LISTING):
            assert await resolve_disc_index("Z:", makemkv_path="mmk") is None

    @pytest.mark.asyncio
    async def test_subprocess_failure_returns_none(self):
        with patch("app.core.disc_source._run_drive_listing", side_effect=OSError("boom")):
            assert await resolve_disc_index("E:", makemkv_path="mmk") is None


class TestStr:
    def test_a_drive_renders_as_its_spec(self):
        assert str(DiscSource.parse("E:")) == "dev:E:"

    def test_a_backup_renders_as_its_spec(self):
        assert str(DiscSource.parse("file:/b/x")) == "file:/b/x"

    def test_an_iso_renders_as_its_own_scheme_not_the_makemkv_arg(self):
        # str() is for humans reading logs, so it shows what the user picked;
        # makemkv_arg is what the subprocess needs.
        assert str(DiscSource.parse("iso:/b/x.iso")) == "iso:/b/x.iso"


class TestBackupImage:
    """A DVD's backup folder holds one ISO, which MakeMKV must be pointed at."""

    def test_a_folder_holding_one_iso_is_read_through_it(self, tmp_path):
        (tmp_path / "Movie.iso").write_bytes(b"x")
        s = DiscSource.for_backup(tmp_path)
        assert s.makemkv_arg == f"file:{tmp_path / 'Movie.iso'}"
        assert s.spec == f"file:{tmp_path}"

    @pytest.mark.parametrize("structure", ["BDMV", "VIDEO_TS"])
    def test_a_disc_structure_wins_over_an_iso_beside_it(self, tmp_path, structure):
        (tmp_path / structure).mkdir()
        (tmp_path / "extra.iso").write_bytes(b"x")
        assert DiscSource.for_backup(tmp_path).makemkv_arg == f"file:{tmp_path}"

    def test_no_image_or_several_leave_the_folder_as_the_source(self, tmp_path):
        assert DiscSource.for_backup(tmp_path).makemkv_arg == f"file:{tmp_path}"
        (tmp_path / "a.iso").write_bytes(b"x")
        (tmp_path / "b.iso").write_bytes(b"x")
        assert DiscSource.for_backup(tmp_path).makemkv_arg == f"file:{tmp_path}"

    def test_a_missing_folder_is_left_to_makemkv_to_report(self, tmp_path):
        gone = tmp_path / "gone"
        assert DiscSource.for_backup(gone).makemkv_arg == f"file:{gone}"
