"""Read-only mount of the disc in the drive (SPEC-058 T8).

``subprocess.run`` is always mocked: these tests never mount anything and never
touch a real device.
"""

import subprocess

import pytest

from app.core import disc_structure
from app.core.disc_structure import mount_disc_readonly, unmount_disc


class _Runner:
    """Stands in for ``subprocess.run``: records argv, fails on chosen commands."""

    def __init__(self, fail_on: tuple[str, ...] = (), exc: BaseException | None = None):
        self.calls: list[list[str]] = []
        self.fail_on = fail_on
        self.exc = exc

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        key = " ".join(argv[:2]) if argv[1] == "-l" else argv[0]
        if key in self.fail_on:
            raise self.exc or subprocess.CalledProcessError(32, argv, stderr=b"no medium found")
        return subprocess.CompletedProcess(argv, 0, b"", b"")


@pytest.fixture
def mount_env(tmp_path, monkeypatch):
    point = tmp_path / "engram-disc"
    monkeypatch.setattr(disc_structure, "_MOUNT_POINT", point)
    monkeypatch.setattr(disc_structure, "_mounted_by_us", False)
    monkeypatch.setattr(disc_structure.os.path, "ismount", lambda p: False)

    def install(runner: _Runner) -> _Runner:
        monkeypatch.setattr(disc_structure.subprocess, "run", runner)
        return runner

    return point, install


@pytest.mark.unit
class TestMount:
    def test_mount_failure_returns_none(self, mount_env):
        _, install = mount_env
        runner = install(_Runner(fail_on=("mount",)))

        assert mount_disc_readonly("/dev/sr0") is None
        assert len(runner.calls) == 1
        assert disc_structure._mounted_by_us is False

    def test_timeout_returns_none(self, mount_env):
        _, install = mount_env
        install(_Runner(fail_on=("mount",), exc=subprocess.TimeoutExpired("mount", 30)))

        assert mount_disc_readonly("/dev/sr0") is None

    def test_missing_mount_binary_returns_none(self, mount_env):
        _, install = mount_env
        install(_Runner(fail_on=("mount",), exc=FileNotFoundError("mount")))

        assert mount_disc_readonly("/dev/sr0") is None

    @pytest.mark.parametrize("device", ["E:", "disc:0", "", "sr0"])
    def test_non_device_path_returns_none_without_shelling_out(self, mount_env, device):
        _, install = mount_env
        runner = install(_Runner())

        assert mount_disc_readonly(device) is None
        assert runner.calls == []

    def test_success_mounts_read_only_and_returns_the_mount_point(self, mount_env):
        point, install = mount_env
        runner = install(_Runner())

        assert mount_disc_readonly("/dev/sr1") == point
        assert runner.calls == [["mount", "-o", "ro", "/dev/sr1", str(point)]]
        assert point.is_dir()

    def test_second_capture_while_mounted_returns_none(self, mount_env):
        point, install = mount_env
        runner = install(_Runner())
        assert mount_disc_readonly("/dev/sr0") == point

        assert mount_disc_readonly("/dev/sr1") is None
        assert len(runner.calls) == 1  # the held mount is not mounted over

    def test_a_mount_this_process_did_not_make_is_left_alone(self, mount_env, monkeypatch):
        _, install = mount_env
        runner = install(_Runner())
        monkeypatch.setattr(disc_structure.os.path, "ismount", lambda p: True)

        assert mount_disc_readonly("/dev/sr0") is None
        unmount_disc()
        assert runner.calls == []

    def test_mount_point_that_cannot_be_created_returns_none(self, mount_env, monkeypatch):
        point, install = mount_env
        point.parent.mkdir(parents=True, exist_ok=True)
        point.write_text("a file, not a directory")
        runner = install(_Runner())

        assert mount_disc_readonly("/dev/sr0") is None
        assert runner.calls == []


@pytest.mark.unit
class TestUnmount:
    def test_unmounts_what_it_mounted(self, mount_env):
        point, install = mount_env
        runner = install(_Runner())
        mount_disc_readonly("/dev/sr0")

        unmount_disc()

        assert runner.calls[-1] == ["umount", str(point)]
        assert disc_structure._mounted_by_us is False

    def test_nothing_mounted_is_a_no_op(self, mount_env):
        _, install = mount_env
        runner = install(_Runner())

        unmount_disc()

        assert runner.calls == []

    def test_busy_mount_falls_back_to_a_lazy_unmount(self, mount_env):
        point, install = mount_env
        runner = install(_Runner(fail_on=("umount",)))
        mount_disc_readonly("/dev/sr0")

        unmount_disc()

        assert runner.calls[-2:] == [["umount", str(point)], ["umount", "-l", str(point)]]
        assert disc_structure._mounted_by_us is False

    def test_failures_are_swallowed_and_the_next_call_retries(self, mount_env):
        point, install = mount_env
        runner = install(_Runner(fail_on=("umount", "umount -l")))
        mount_disc_readonly("/dev/sr0")

        unmount_disc()  # no raise
        assert disc_structure._mounted_by_us is True
        assert mount_disc_readonly("/dev/sr0") is None  # still held: not mounted twice

        runner.fail_on = ()
        unmount_disc()
        assert runner.calls[-1] == ["umount", str(point)]
        assert disc_structure._mounted_by_us is False
