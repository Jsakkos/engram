"""FFmpeg's folder joins PATH so bare ``ffprobe``/``ffmpeg`` calls find it (#946).

Engram finds FFmpeg off PATH (Settings, or a common install folder such as
``C:\\ffmpeg\\bin``) but runs ``ffprobe`` and ``ffmpeg`` by bare name. When the
folder is not on PATH every call raised ``[WinError 2]`` and no track could be
matched, although the dashboard showed FFmpeg as found.
"""

import os
import shutil
import sys

import pytest

from app.core.ffmpeg_env import expose_ffmpeg_dir


def _make_tool(folder, name):
    suffix = ".exe" if sys.platform == "win32" else ""
    path = folder / f"{name}{suffix}"
    path.write_bytes(b"")
    path.chmod(0o755)
    return path


@pytest.fixture
def isolated_path(monkeypatch, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    return empty


@pytest.mark.unit
def test_adds_the_ffmpeg_folder_so_ffprobe_resolves(tmp_path, isolated_path):
    bin_dir = tmp_path / "ffmpeg" / "bin"
    bin_dir.mkdir(parents=True)
    ffmpeg = _make_tool(bin_dir, "ffmpeg")
    _make_tool(bin_dir, "ffprobe")
    assert shutil.which("ffprobe") is None

    assert expose_ffmpeg_dir(str(ffmpeg)) is True

    assert os.environ["PATH"].split(os.pathsep)[0] == str(bin_dir)
    assert shutil.which("ffprobe") is not None


@pytest.mark.unit
def test_is_idempotent(tmp_path, isolated_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ffmpeg = _make_tool(bin_dir, "ffmpeg")

    expose_ffmpeg_dir(str(ffmpeg))
    assert expose_ffmpeg_dir(str(ffmpeg)) is False

    assert os.environ["PATH"].split(os.pathsep).count(str(bin_dir)) == 1


@pytest.mark.unit
def test_leaves_path_alone_for_a_folder_already_on_it(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ffmpeg = _make_tool(bin_dir, "ffmpeg")
    monkeypatch.setenv("PATH", os.pathsep.join(["/elsewhere", str(bin_dir)]))

    assert expose_ffmpeg_dir(str(ffmpeg)) is False

    assert os.environ["PATH"] == os.pathsep.join(["/elsewhere", str(bin_dir)])


@pytest.mark.unit
@pytest.mark.parametrize("value", [None, "", "   "])
def test_ignores_an_unset_path(value, isolated_path):
    before = os.environ["PATH"]
    assert expose_ffmpeg_dir(value) is False
    assert os.environ["PATH"] == before


@pytest.mark.unit
def test_ignores_a_path_that_does_not_exist(tmp_path, isolated_path):
    before = os.environ["PATH"]
    assert expose_ffmpeg_dir(str(tmp_path / "missing" / "ffmpeg.exe")) is False
    assert os.environ["PATH"] == before


@pytest.mark.unit
async def test_update_config_exposes_a_new_ffmpeg_path(tmp_path, isolated_path, monkeypatch):
    """Changing the FFmpeg path in Settings takes effect without a restart."""
    from app.services import config_service

    seen = []
    monkeypatch.setattr(config_service, "expose_ffmpeg_dir", seen.append)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ffmpeg = _make_tool(bin_dir, "ffmpeg")

    await config_service.update_config(ffmpeg_path=str(ffmpeg))

    assert seen == [str(ffmpeg)]


@pytest.mark.unit
def test_missing_ffprobe_is_reported_as_missing_ffprobe(monkeypatch):
    """[WinError 2] is the executable, not the video: say so (#946)."""
    from app.matcher import episode_identification

    def _no_ffprobe(*_a, **_k):
        raise FileNotFoundError(2, "The system cannot find the file specified")

    monkeypatch.setattr(episode_identification.subprocess, "run", _no_ffprobe)

    with pytest.raises(RuntimeError, match="ffprobe was not found"):
        episode_identification.get_video_duration("E:/Rips/x_t01.mkv", _retries=1)


@pytest.mark.unit
def test_warns_when_ffprobe_is_not_beside_ffmpeg(tmp_path, isolated_path, caplog):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ffmpeg = _make_tool(bin_dir, "ffmpeg")

    with caplog.at_level("WARNING", logger="app.core.ffmpeg_env"):
        expose_ffmpeg_dir(str(ffmpeg))

    assert "ffprobe was not found" in caplog.text


@pytest.mark.unit
def test_no_warning_when_ffprobe_is_beside_ffmpeg(tmp_path, isolated_path, caplog):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ffmpeg = _make_tool(bin_dir, "ffmpeg")
    _make_tool(bin_dir, "ffprobe")

    with caplog.at_level("WARNING", logger="app.core.ffmpeg_env"):
        expose_ffmpeg_dir(str(ffmpeg))

    assert "ffprobe was not found" not in caplog.text
