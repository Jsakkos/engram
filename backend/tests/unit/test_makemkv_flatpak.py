"""The MakeMKV Flatpak is run as makemkvcon, never through its GUI launcher (#955).

The Flatpak's exported launcher (``.../exports/bin/com.makemkv.MakeMKV``) starts
the MakeMKV GUI and hands it every argument, so executing that path with
makemkvcon arguments opens a GUI window instead of running a scan, rip or
probe. Each invocation must instead go through ``flatpak run
--command=makemkvcon``; the launcher path itself must never be executed.

The sandbox writes a path it hasn't been granted to its own private storage, so
every host path a command reads or writes is granted with ``--filesystem=``.
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core.disc_source import _run_drive_listing
from app.core.extractor import (
    MakeMKVExtractor,
    _build_backup_command,
    _build_rip_commands,
    _build_scan_command,
)
from app.core.makemkv_command import FLATPAK_APP_ID, makemkvcon_argv, source_paths

SYSTEM_LAUNCHER = "/var/lib/flatpak/exports/bin/com.makemkv.MakeMKV"
USER_LAUNCHER = "/home/u/.local/share/flatpak/exports/bin/com.makemkv.MakeMKV"
FLATPAK_RUN = ["flatpak", "run", "--die-with-parent"]
FLATPAK_COMMAND = ["--command=makemkvcon", "com.makemkv.MakeMKV"]
FLATPAK_MAKEMKVCON = [*FLATPAK_RUN, *FLATPAK_COMMAND]


def _flatpak_grants(cmd: list[str]) -> list[str]:
    """Assert ``cmd`` runs the Flatpak's makemkvcon; return the paths it grants."""
    assert cmd[: len(FLATPAK_RUN)] == FLATPAK_RUN, cmd
    end = cmd.index(FLATPAK_COMMAND[0])
    assert cmd[end : end + len(FLATPAK_COMMAND)] == FLATPAK_COMMAND, cmd
    options = cmd[len(FLATPAK_RUN) : end]
    assert all(o.startswith("--filesystem=") for o in options), cmd
    # The GUI launcher itself is never executed, nor passed along.
    assert SYSTEM_LAUNCHER not in cmd, cmd
    return [o.removeprefix("--filesystem=") for o in options]


# The Flatpak exists only on Linux: granting a path resolves it with the host's
# os.path, which on Windows prepends a drive letter (``D:\srv``) that the grant
# guard then refuses for its ':' and '\'.
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="Flatpak grants are POSIX paths")


@pytest.mark.unit
class TestMakemkvconArgv:
    def test_system_flatpak_launcher(self):
        assert makemkvcon_argv(SYSTEM_LAUNCHER) == FLATPAK_MAKEMKVCON

    def test_user_flatpak_launcher(self):
        assert makemkvcon_argv(USER_LAUNCHER) == FLATPAK_MAKEMKVCON

    def test_app_id_is_the_launchers_name(self):
        assert FLATPAK_APP_ID == Path(SYSTEM_LAUNCHER).name

    @posix_only
    def test_grants_each_path_once_before_the_command(self):
        argv = makemkvcon_argv(SYSTEM_LAUNCHER, ["/srv/staging", "/srv/b", "/srv/staging"])
        assert argv == [
            *FLATPAK_RUN,
            "--filesystem=/srv/staging",
            "--filesystem=/srv/b",
            *FLATPAK_COMMAND,
        ]

    @posix_only
    def test_a_path_with_spaces_is_one_argument(self):
        argv = makemkvcon_argv(SYSTEM_LAUNCHER, ["/srv/My Rips/Show (2020)"])
        assert "--filesystem=/srv/My Rips/Show (2020)" in argv

    @posix_only
    def test_relative_paths_are_granted_absolute(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert _flatpak_grants(makemkvcon_argv(SYSTEM_LAUNCHER, ["rips"])) == [
            str(tmp_path / "rips")
        ]

    @pytest.mark.parametrize(
        "path",
        [
            "/srv/staging:ro",
            "/srv/staging:create",
            "/srv/Show: The Movie",
            "/srv/back\\slash",
        ],
    )
    def test_refuses_a_path_flatpak_would_misread(self, path):
        with pytest.raises(ValueError, match="can't be given access"):
            makemkvcon_argv(SYSTEM_LAUNCHER, [path])

    @pytest.mark.parametrize(
        "path",
        [
            "/usr/bin/makemkvcon",
            r"C:\Program Files (x86)\MakeMKV\makemkvcon64.exe",
            # A wrapper script named makemkvcon runs as itself.
            "/home/u/bin/makemkvcon",
            # A lookalike name is not the launcher.
            "/tmp/com.makemkv.MakeMKV.sh",
        ],
    )
    def test_other_paths_run_as_themselves(self, path):
        assert makemkvcon_argv(path) == [path]

    def test_other_paths_take_no_grants(self):
        # Not even the ':' check applies: this is plain makemkvcon.
        assert makemkvcon_argv("C:/MakeMKV/makemkvcon64.exe", ["E:\\rips"]) == [
            "C:/MakeMKV/makemkvcon64.exe"
        ]

    @pytest.mark.parametrize(
        ("spec", "paths"),
        [
            ("file:/srv/backups/Show/disc-1", ["/srv/backups/Show/disc-1"]),
            ("file:/srv/isos/movie.iso", ["/srv/isos/movie.iso"]),
            ("dev:/dev/sr0", []),
            ("disc:0", []),
        ],
    )
    def test_source_paths(self, spec, paths):
        assert source_paths(spec) == paths


@pytest.mark.unit
class TestEveryInvocationGoesThroughFlatpak:
    def test_scan_of_a_drive_grants_nothing(self):
        cmd = _build_scan_command(SYSTEM_LAUNCHER, "dev:/dev/sr0")
        assert _flatpak_grants(cmd) == []
        assert cmd[len(FLATPAK_MAKEMKVCON) :] == _build_scan_command("mmk", "dev:/dev/sr0")[1:]

    @posix_only
    def test_scan_of_a_backup_grants_it(self):
        cmd = _build_scan_command(SYSTEM_LAUNCHER, "file:/srv/backups/disc-1")
        assert _flatpak_grants(cmd) == ["/srv/backups/disc-1"]
        assert cmd[-1] == "file:/srv/backups/disc-1"

    @posix_only
    def test_rip_all_pass_grants_the_output_folder(self):
        [(_, cmd)] = _build_rip_commands(SYSTEM_LAUNCHER, "dev:/dev/sr0", "/srv/staging/j1", None)
        assert _flatpak_grants(cmd) == ["/srv/staging/j1"]

    @posix_only
    def test_rip_per_title_from_a_backup_grants_source_and_output(self):
        cmds = _build_rip_commands(
            SYSTEM_LAUNCHER, "file:/srv/backups/disc-1", "/srv/staging/j1", [1, 3]
        )
        for _, cmd in cmds:
            assert _flatpak_grants(cmd) == ["/srv/backups/disc-1", "/srv/staging/j1"]

    def test_rip_to_a_folder_flatpak_cannot_grant_fails_loudly(self):
        with pytest.raises(ValueError):
            _build_rip_commands(SYSTEM_LAUNCHER, "dev:/dev/sr0", "/srv/a:ro", None)

    @posix_only
    def test_backup_grants_the_destinations_folder(self):
        cmd = _build_backup_command(SYSTEM_LAUNCHER, "disc:0", "/srv/backups/Show/disc-1.partial")
        assert _flatpak_grants(cmd) == ["/srv/backups/Show"]

    def test_drive_listing(self):
        with patch("app.core.disc_source.subprocess.run") as run:
            run.return_value = MagicMock(stdout="")
            _run_drive_listing(SYSTEM_LAUNCHER)
        assert _flatpak_grants(run.call_args.args[0]) == []

    def test_version_probe(self):
        from app.api.validation import _probe_makemkv_version

        with patch("app.api.validation.subprocess.run") as run:
            run.return_value = MagicMock(stdout="", stderr="")
            _probe_makemkv_version(SYSTEM_LAUNCHER)
        assert _flatpak_grants(run.call_args.args[0]) == []

    def test_validity_check_and_probe(self):
        from app.api.validation import _validate_makemkv_binary

        with patch("app.api.validation.subprocess.run") as run:
            run.return_value = MagicMock(
                stdout="Use: makemkvcon [switches] Command [Parameters]", stderr=""
            )
            result = _validate_makemkv_binary(SYSTEM_LAUNCHER)
        assert result.found is True
        assert result.path == SYSTEM_LAUNCHER
        assert run.call_count == 2  # the no-arg validity check, then the version probe
        for call in run.call_args_list:
            assert _flatpak_grants(call.args[0]) == []

    def test_detection_keeps_the_launcher_path_and_never_executes_it(self, tmp_path):
        from app.api import validation

        launcher = tmp_path / "exports" / "bin" / "com.makemkv.MakeMKV"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("")
        with (
            patch.object(validation.shutil, "which", return_value=None),
            patch.object(validation, "_get_makemkv_search_paths", return_value=[str(launcher)]),
            patch("app.api.validation.subprocess.run") as run,
        ):
            run.return_value = MagicMock(
                stdout="Use: makemkvcon [switches] Command [Parameters]", stderr=""
            )
            result = validation.detect_makemkv()
        assert result.found is True
        assert result.path == str(launcher)
        assert run.call_count == 2
        for call in run.call_args_list:
            argv = call.args[0]
            assert argv[: len(FLATPAK_MAKEMKVCON)] == FLATPAK_MAKEMKVCON
            assert str(launcher) not in argv

    def test_linux_search_paths_keep_the_flatpak(self):
        from app.api import validation

        with patch.object(validation.sys, "platform", "linux"):
            assert SYSTEM_LAUNCHER in validation._get_makemkv_search_paths()

    @pytest.mark.asyncio
    @posix_only
    async def test_scan_disc_runs_flatpak_makemkvcon(self):
        ex = MakeMKVExtractor(makemkv_path=Path(SYSTEM_LAUNCHER), min_title_length=120)
        with patch("app.core.extractor.subprocess.Popen") as popen:
            proc = popen.return_value
            proc.communicate.return_value = ("", "")
            proc.returncode = 0
            await ex.scan_disc("file:/srv/backups/disc-1")
        assert _flatpak_grants(popen.call_args.args[0]) == ["/srv/backups/disc-1"]


@pytest.mark.unit
class TestNonFlatpakCommandsAreUnchanged:
    def test_scan(self):
        assert _build_scan_command("/usr/bin/makemkvcon", "file:/srv/b")[0:2] == [
            "/usr/bin/makemkvcon",
            "-r",
        ]

    def test_rip(self):
        for _, cmd in _build_rip_commands("/usr/bin/makemkvcon", "file:/srv/b", "/srv/s", [1]):
            assert cmd[0:2] == ["/usr/bin/makemkvcon", "-r"]
            assert not any(a.startswith("--filesystem") for a in cmd)

    def test_backup(self):
        cmd = _build_backup_command("/usr/bin/makemkvcon", "disc:0", "/srv/b/x.partial")
        assert cmd[0:2] == ["/usr/bin/makemkvcon", "-r"]


@pytest.mark.unit
class TestAllowlistStillRefusesOtherBinaries:
    """``flatpak`` is run only for the launcher; the allowlist is unchanged."""

    @pytest.mark.parametrize(
        "path",
        ["/usr/bin/flatpak", "/bin/sh", "/tmp/com.makemkv.MakeMKV.sh", "/opt/makemkv"],
    )
    def test_validate_endpoint_refuses_without_running_anything(self, path):
        from app.api.validation import ValidationRequest, validate_makemkv

        with patch("app.api.validation.subprocess.run") as run:
            result = asyncio.run(validate_makemkv(ValidationRequest(path=path)))
        assert result.valid is False
        assert "MakeMKV executable" in result.error
        run.assert_not_called()

    def test_probe_refuses_flatpak_itself(self):
        from app.api.validation import _probe_makemkv_version

        with patch("app.api.validation.subprocess.run") as run:
            _probe_makemkv_version("/usr/bin/flatpak")
        run.assert_not_called()
