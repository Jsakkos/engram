"""Hermetic tests for on-disc subtitle dialogue extraction (SPEC-052).

ffprobe/ffmpeg are faked through ``subprocess.run``; the OCR test puts a fake
``tesseract`` script on PATH. No real media, no network.
"""

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from app.matcher import embedded_subtitles as es
from app.matcher.embedded_subtitles import extract_on_disc_dialogue

_REAL_RUN = subprocess.run

LINE = "nunca pensé que volvería a ver esta casa, madre"


def _srt(n: int, *, extra: str = "") -> str:
    blocks = []
    for i in range(n):
        start = f"00:00:{i:02d},000" if i < 60 else f"00:01:{i - 60:02d},000"
        end = f"00:00:{i:02d},900" if i < 60 else f"00:01:{i - 60:02d},900"
        blocks.append(f"{i + 1}\n{start} --> {end}\n<i>{LINE.capitalize()} {i}</i>\n")
    return "\n".join(blocks) + extra


def _probe_json(*streams: dict) -> str:
    return json.dumps({"programs": [], "streams": list(streams)})


class FakeTools:
    """Dispatches ffprobe/ffmpeg commands; anything else runs for real."""

    def __init__(self, *, probe: str, srt: str = "", frames: int = 0, rc: int = 0):
        self.probe = probe
        self.srt = srt
        self.frames = frames
        self.rc = rc
        self.calls: list[list[str]] = []
        self.render_dirs: list[Path] = []

    def __call__(self, cmd, *args, **kwargs):
        cmd = [str(c) for c in cmd]
        tool = Path(cmd[0]).name
        if tool not in ("ffprobe", "ffmpeg"):
            return _REAL_RUN(cmd, *args, **kwargs)
        self.calls.append(cmd)
        if self.rc:
            return subprocess.CompletedProcess(cmd, self.rc, "", "boom")
        if tool == "ffprobe":
            if "stream=width,height" in cmd:
                out = json.dumps({"streams": [{"width": 720, "height": 576}]})
                return subprocess.CompletedProcess(cmd, 0, out, "")
            return subprocess.CompletedProcess(cmd, 0, self.probe, "")
        if "-filter_complex" in cmd:
            out_dir = Path(cmd[-1]).parent
            self.render_dirs.append(out_dir)
            for i in range(1, self.frames + 1):
                (out_dir / f"fr_{i:04d}.png").write_bytes(b"\x89PNG")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        if "-c:s" in cmd and "copy" in cmd:
            Path(cmd[-1]).write_bytes(b"mks")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        return subprocess.CompletedProcess(cmd, 0, self.srt, "")

    def ffmpeg_calls(self) -> list[list[str]]:
        return [c for c in self.calls if Path(c[0]).name == "ffmpeg"]


@pytest.fixture
def fake_tesseract(tmp_path, monkeypatch):
    """A ``tesseract`` on PATH that 'reads' a distinct line from every frame."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "tesseract.log"
    script = bin_dir / "tesseract"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--list-langs" ]; then\n'
        "  echo 'List of available languages in \"/fake/\" (2):'\n"
        "  echo eng\n"
        "  echo spa\n"
        "  exit 0\n"
        "fi\n"
        f'echo "$1 $*" >> "{log}"\n'
        'b=$(basename "$1" .png)\n'
        f'echo "{LINE.capitalize()} $b"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return log


def _install(monkeypatch, fake: FakeTools) -> FakeTools:
    monkeypatch.setattr(es.subprocess, "run", fake)
    return fake


@pytest.mark.unit
class TestExtractOnDiscDialogue:
    def test_text_subtitle_stream_is_extracted_and_cleaned(self, monkeypatch, tmp_path):
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json(
                    {"index": 2, "codec_name": "subrip", "tags": {"language": "spa"}},
                    {"index": 3, "codec_name": "dvd_subtitle", "tags": {"language": "spa"}},
                ),
                srt=_srt(30),
            ),
        )
        monkeypatch.setattr(
            es, "_ocr_bitmap_stream", lambda *a, **k: pytest.fail("OCR'd a text-stream file")
        )

        result = extract_on_disc_dialogue(tmp_path / "ep.mkv")

        assert result is not None
        assert result.method == "text"
        assert result.stream_index == 2
        assert result.codec_name == "subrip"
        assert result.language == "es"
        lines = result.text.split("\n")
        assert lines[0] == f"{LINE} 0"  # cleaned: tags stripped, lowercased
        assert "<i>" not in result.text
        assert len(result.text) >= 500
        cmd = fake.ffmpeg_calls()[0]
        # The absolute ffprobe index, bounded to the window.
        assert cmd[cmd.index("-map") + 1] == "0:2"
        assert cmd[cmd.index("-t") + 1] == "300"
        assert cmd[-1] == "pipe:1"

    def test_bitmap_stream_uses_ocr_and_bounds_frames(self, monkeypatch, tmp_path, fake_tesseract):
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json(
                    {"index": 4, "codec_name": "dvd_subtitle", "tags": {"language": "spa"}}
                ),
                frames=450,  # more than the cap: only 400 may be OCR'd
            ),
        )

        result = extract_on_disc_dialogue(tmp_path / "ep.mkv")

        assert result is not None
        assert result.method == "ocr"
        assert result.stream_index == 4
        ocr_calls = fake_tesseract.read_text().splitlines()
        assert 0 < len(ocr_calls) <= es.MAX_OCR_FRAMES
        assert all("-l spa --psm 6" in c for c in ocr_calls)
        render = next(c for c in fake.ffmpeg_calls() if "-filter_complex" in c)
        assert render[render.index("-frames:v") + 1] == str(es.MAX_OCR_FRAMES)
        assert render[render.index("-fps_mode") + 1] == "vfr"
        # Truncated on a cue boundary: every kept line is whole.
        assert len(result.text) <= 20000
        assert all(line.startswith(LINE) for line in result.text.split("\n"))
        # The temp directory is gone on the way out.
        assert fake.render_dirs and not any(d.exists() for d in fake.render_dirs)

    def test_bitmap_temp_dir_removed_when_ocr_yields_nothing(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json({"index": 4, "codec_name": "hdmv_pgs_subtitle"}),
                frames=0,
            ),
        )
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is None
        assert fake.render_dirs and not any(d.exists() for d in fake.render_dirs)

    def test_no_subtitle_stream_returns_none(self, monkeypatch, tmp_path):
        fake = _install(monkeypatch, FakeTools(probe=_probe_json()))
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is None
        assert fake.ffmpeg_calls() == []

    def test_extractor_never_raises(self, monkeypatch, tmp_path):
        video = tmp_path / "ep.mkv"

        # Binary missing.
        def missing(cmd, *a, **k):
            raise FileNotFoundError(cmd[0])

        monkeypatch.setattr(es.subprocess, "run", missing)
        assert extract_on_disc_dialogue(video) is None

        # Timeout.
        def slow(cmd, *a, **k):
            raise subprocess.TimeoutExpired(cmd, 30)

        monkeypatch.setattr(es.subprocess, "run", slow)
        assert extract_on_disc_dialogue(video) is None

        # Non-zero exit.
        _install(monkeypatch, FakeTools(probe=_probe_json(), rc=1))
        assert extract_on_disc_dialogue(video) is None

        # Bad JSON.
        _install(monkeypatch, FakeTools(probe="{not json"))
        assert extract_on_disc_dialogue(video) is None

        # ffprobe fine, ffmpeg missing for the text stream.
        probe = _probe_json({"index": 2, "codec_name": "subrip"})

        def ffmpeg_missing(cmd, *a, **k):
            if Path(cmd[0]).name == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, probe, "")
            raise FileNotFoundError(cmd[0])

        monkeypatch.setattr(es.subprocess, "run", ffmpeg_missing)
        assert extract_on_disc_dialogue(video) is None

        # Anything unexpected is swallowed too.
        def explode(cmd, *a, **k):
            raise RuntimeError("unexpected")

        monkeypatch.setattr(es.subprocess, "run", explode)
        assert extract_on_disc_dialogue(video) is None

    def test_bitmap_without_tesseract_degrades(self, monkeypatch, tmp_path):
        fake = _install(
            monkeypatch,
            FakeTools(probe=_probe_json({"index": 4, "codec_name": "dvd_subtitle"}), frames=5),
        )
        monkeypatch.setattr(es.shutil, "which", lambda name: None)
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is None
        assert fake.ffmpeg_calls() == []  # nothing rendered without an OCR engine

    def test_tagged_language_without_ocr_data_is_skipped(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        """A Japanese track read with Spanish data would be garbage, not dialogue."""
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json(
                    {"index": 4, "codec_name": "dvd_subtitle", "tags": {"language": "jpn"}}
                ),
                frames=50,
            ),
        )
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is None
        assert fake.ffmpeg_calls() == []

    def test_short_dialogue_is_rejected(self, monkeypatch, tmp_path):
        _install(
            monkeypatch,
            FakeTools(probe=_probe_json({"index": 2, "codec_name": "subrip"}), srt=_srt(3)),
        )
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is None

    def test_short_first_stream_falls_through_to_the_next(self, monkeypatch, tmp_path):
        """Chosen by what a stream renders, not by position: a stub track is skipped."""
        probe = _probe_json(
            {"index": 2, "codec_name": "subrip", "tags": {"language": "spa"}},
            {"index": 3, "codec_name": "subrip", "tags": {"language": "spa"}},
        )

        def run(cmd, *a, **k):
            if Path(cmd[0]).name == "ffprobe":
                return subprocess.CompletedProcess(cmd, 0, probe, "")
            mapped = cmd[cmd.index("-map") + 1]
            return subprocess.CompletedProcess(cmd, 0, _srt(2 if mapped == "0:2" else 30), "")

        monkeypatch.setattr(es.subprocess, "run", run)
        result = extract_on_disc_dialogue(tmp_path / "ep.mkv")
        assert result is not None and result.stream_index == 3

    def test_no_cache_data_written(self, monkeypatch, tmp_path, fake_tesseract):
        """The dialogue is a query only: nothing lands in a cache or reference corpus."""
        home = tmp_path / "home"
        (home / ".engram" / "cache" / "data").mkdir(parents=True)
        scratch = tmp_path / "tmp"
        scratch.mkdir()
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(es.tempfile, "tempdir", str(scratch))
        monkeypatch.chdir(work)

        _install(
            monkeypatch,
            FakeTools(probe=_probe_json({"index": 2, "codec_name": "subrip"}), srt=_srt(30)),
        )
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is not None
        _install(
            monkeypatch,
            FakeTools(probe=_probe_json({"index": 4, "codec_name": "dvd_subtitle"}), frames=40),
        )
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is not None

        assert list((home / ".engram" / "cache" / "data").rglob("*")) == []
        assert [p for p in home.rglob("*") if p.is_file()] == []
        assert list(scratch.iterdir()) == []
        assert list(work.iterdir()) == []
