"""Hermetic tests for on-disc subtitle dialogue extraction (SPEC-052).

ffprobe, ffmpeg and tesseract are all faked through ``subprocess.run``; OCR
tests also fake ``shutil.which`` so tesseract "is installed". No fake binary is
put on PATH (an extensionless shell script cannot run on Windows CI). No real
media, no network.
"""

import json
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
    """Dispatches ffprobe/ffmpeg/tesseract commands; anything else runs for real.

    ``tesseract --list-langs`` reports ``eng`` and ``spa``; an OCR call 'reads'
    a distinct line of dialogue from every frame (``LINE`` + frame basename).
    """

    def __init__(
        self,
        *,
        probe: str,
        srt: str = "",
        frames: int = 0,
        rc: int = 0,
        langs: str = "eng\nspa",
        audio_probe: str = '{"streams": []}',
    ):
        self.probe = probe
        self.srt = srt
        self.frames = frames
        self.rc = rc
        self.langs = langs
        self.audio_probe = audio_probe
        self.calls: list[list[str]] = []
        self.timeouts: list[float | None] = []
        self.render_dirs: list[Path] = []

    def __call__(self, cmd, *args, **kwargs):
        cmd = [str(c) for c in cmd]
        tool = Path(cmd[0]).name
        if tool not in ("ffprobe", "ffmpeg", "tesseract"):
            return _REAL_RUN(cmd, *args, **kwargs)
        self.calls.append(cmd)
        self.timeouts.append(kwargs.get("timeout"))
        if tool == "tesseract":
            if "--list-langs" in cmd:
                out = f'List of available languages in "/fake/" ({len(self.langs.split())}):\n{self.langs}\n'
                return subprocess.CompletedProcess(cmd, 0, out, "")
            frame = Path(cmd[1]).stem
            return subprocess.CompletedProcess(cmd, 0, f"{LINE.capitalize()} {frame}\n", "")
        if self.rc:
            return subprocess.CompletedProcess(cmd, self.rc, "", "boom")
        if tool == "ffprobe":
            if "stream=width,height" in cmd:
                out = json.dumps({"streams": [{"width": 720, "height": 576}]})
                return subprocess.CompletedProcess(cmd, 0, out, "")
            if "a:0" in cmd:
                return subprocess.CompletedProcess(cmd, 0, self.audio_probe, "")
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

    def ocr_calls(self) -> list[list[str]]:
        """tesseract invocations that OCR a frame (not ``--list-langs``)."""
        return [c for c in self.calls if Path(c[0]).name == "tesseract" and "--list-langs" not in c]


@pytest.fixture
def fake_tesseract(monkeypatch):
    """tesseract 'is installed': ``shutil.which`` finds it, and FakeTools answers it.

    Each test installs its own FakeTools (with its own probe), which handles the
    tesseract calls and records them; assert on ``FakeTools.ocr_calls()``.
    """
    monkeypatch.setattr(
        es.shutil, "which", lambda name: "tesseract" if name == "tesseract" else None
    )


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
        ocr_calls = fake.ocr_calls()
        assert 0 < len(ocr_calls) <= es.MAX_OCR_FRAMES
        assert all(c[-4:] == ["-l", "spa", "--psm", "6"] for c in ocr_calls)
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
                probe=_probe_json(
                    {"index": 4, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "spa"}}
                ),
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
        assert [c for c in fake.calls if Path(c[0]).name == "tesseract"] == []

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
            FakeTools(
                probe=_probe_json(
                    {"index": 4, "codec_name": "dvd_subtitle", "tags": {"language": "spa"}}
                ),
                frames=40,
            ),
        )
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is not None

        assert list((home / ".engram" / "cache" / "data").rglob("*")) == []
        assert [p for p in home.rglob("*") if p.is_file()] == []
        assert list(scratch.iterdir()) == []
        assert list(work.iterdir()) == []


@pytest.mark.unit
class TestOcrDeadline:
    """The OCR-stage deadline bounds every call, not only the gaps between them."""

    def test_deadline_expired_on_entry_runs_no_ocr_work(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        monkeypatch.setattr(es, "OCR_SOFT_DEADLINE_SECONDS", 0)
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json(
                    {"index": 4, "codec_name": "dvd_subtitle", "tags": {"language": "spa"}}
                ),
                frames=40,
            ),
        )
        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is None
        assert fake.ffmpeg_calls() == []
        assert fake.ocr_calls() == []

    def test_expired_deadline_inside_stream_makes_no_subprocess_call(self, monkeypatch, tmp_path):
        fake = _install(monkeypatch, FakeTools(probe=_probe_json(), frames=40))
        stream = es._SubStream(4, "dvd_subtitle", "es")
        lines = es._ocr_bitmap_stream(
            tmp_path / "ep.mkv",
            stream,
            ffmpeg_path="ffmpeg",
            ffprobe_path="ffprobe",
            tesseract="tesseract",
            lang="spa",
            window_seconds=300,
            deadline=es.time.monotonic() - 1,
            name="ep.mkv",
        )
        assert lines == []
        assert fake.calls == []

    def test_call_timeouts_are_bounded_by_remaining_budget(self, monkeypatch, tmp_path):
        now = 1000.0
        monkeypatch.setattr(es.time, "monotonic", lambda: now)
        fake = _install(monkeypatch, FakeTools(probe=_probe_json(), frames=5))
        stream = es._SubStream(4, "dvd_subtitle", "es")
        lines = es._ocr_bitmap_stream(
            tmp_path / "ep.mkv",
            stream,
            ffmpeg_path="ffmpeg",
            ffprobe_path="ffprobe",
            tesseract="tesseract",
            lang="spa",
            window_seconds=300,
            deadline=now + 7.5,
            name="ep.mkv",
        )
        assert len(lines) == 5
        # copy, canvas probe, render, then one OCR call per frame.
        assert len(fake.calls) == 3 + 5
        assert fake.timeouts == [7.5] * len(fake.calls)

    def test_no_deadline_keeps_fixed_timeouts(self, monkeypatch, tmp_path):
        fake = _install(monkeypatch, FakeTools(probe=_probe_json()))
        assert es._run_quiet(["ffmpeg", "-version"], "probe", "ep.mkv")
        assert es._ocr_frame("tesseract", tmp_path / "fr_0001.png", "spa")
        assert fake.timeouts == [es.CALL_TIMEOUT_SECONDS, es.CALL_TIMEOUT_SECONDS]


@pytest.mark.unit
class TestOcrLanguageSelection:
    """Which traineddata an untagged bitmap track is read with (SPEC-052)."""

    def test_every_disc_language_we_ship_has_a_traineddata(self):
        assert es._TESSERACT_LANGS["es"] == "spa"
        assert es._TESSERACT_LANGS["de"] == "deu"
        assert es._TESSERACT_LANGS["fr"] == "fra"
        assert es._TESSERACT_LANGS["it"] == "ita"
        assert es._TESSERACT_LANGS["ja"] == "jpn"

    def test_untagged_track_reads_with_the_files_audio_language(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json({"index": 4, "codec_name": "dvd_subtitle"}),
                frames=20,
                langs="eng\nspa\ndeu",
                audio_probe=_probe_json({"index": 1, "tags": {"language": "ger"}}),
            ),
        )

        extract_on_disc_dialogue(tmp_path / "ep.mkv")

        ocr_calls = fake.ocr_calls()
        assert ocr_calls, "an untagged German disc must still be OCR'd"
        assert all(c[c.index("-l") + 1] == "deu" for c in ocr_calls)

    def test_untagged_track_with_an_unmapped_audio_language_is_skipped(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        """Korean audio is known, so Spanish data would be confident garbage."""
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json({"index": 4, "codec_name": "dvd_subtitle"}),
                frames=20,
                langs="eng\nspa",
                audio_probe=_probe_json({"index": 1, "tags": {"language": "kor"}}),
            ),
        )

        result = extract_on_disc_dialogue(tmp_path / "ep.mkv")

        assert result is None
        assert fake.ocr_calls() == []

    def test_a_tagged_stream_beats_the_audio_language(self, monkeypatch, tmp_path, fake_tesseract):
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json(
                    {"index": 4, "codec_name": "dvd_subtitle", "tags": {"language": "spa"}}
                ),
                frames=20,
                langs="eng\nspa\ndeu",
                audio_probe=_probe_json({"index": 1, "tags": {"language": "deu"}}),
            ),
        )

        extract_on_disc_dialogue(tmp_path / "ep.mkv")

        ocr_calls = fake.ocr_calls()
        assert all(c[c.index("-l") + 1] == "spa" for c in ocr_calls)

    def test_audio_probe_failure_is_silent(self, monkeypatch, tmp_path, fake_tesseract):
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json({"index": 4, "codec_name": "dvd_subtitle"}),
                frames=20,
                audio_probe="{not json",
            ),
        )

        # An unreadable audio probe must not cost the extraction when the caller
        # knows the show's language: it degrades to the hint.
        result = extract_on_disc_dialogue(tmp_path / "ep.mkv", language_hint="es")
        assert result is not None and result.method == "ocr"
        assert all(c[c.index("-l") + 1] == "spa" for c in fake.ocr_calls())
        assert es._probe_audio_language(Path("x.mkv"), "ffprobe", "ep.mkv") is None

    def test_nothing_known_about_the_language_means_no_ocr(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        """No tag, unreadable audio probe, no hint: never guess a language."""
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json({"index": 4, "codec_name": "dvd_subtitle"}),
                frames=20,
                audio_probe="{not json",
            ),
        )

        assert extract_on_disc_dialogue(tmp_path / "ep.mkv") is None
        assert fake.ocr_calls() == []

    def test_language_hint_is_used_when_the_file_has_no_audio_language(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json({"index": 4, "codec_name": "dvd_subtitle"}),
                frames=20,
                langs="eng\nspa\ndeu",
                audio_probe=_probe_json({"index": 1, "tags": {}}),
            ),
        )

        extract_on_disc_dialogue(tmp_path / "ep.mkv", language_hint="de")

        ocr_calls = fake.ocr_calls()
        assert ocr_calls and all(c[c.index("-l") + 1] == "deu" for c in ocr_calls)

    def test_the_audio_language_outranks_the_show_language(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        """The file's own audio is evidence about the file; the show's language is not."""
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json({"index": 4, "codec_name": "dvd_subtitle"}),
                frames=20,
                langs="eng\nspa\ndeu\nfra",
                audio_probe=_probe_json({"index": 1, "tags": {"language": "ger"}}),
            ),
        )

        extract_on_disc_dialogue(tmp_path / "ep.mkv", language_hint="fr")

        ocr_calls = fake.ocr_calls()
        assert all(c[c.index("-l") + 1] == "deu" for c in ocr_calls)

    def test_a_stream_in_the_expected_language_is_tried_first(
        self, monkeypatch, tmp_path, fake_tesseract
    ):
        """Commentary tracks can sit before the dialogue; the tag breaks the tie."""
        fake = _install(
            monkeypatch,
            FakeTools(
                probe=_probe_json(
                    {"index": 2, "codec_name": "subrip", "tags": {"language": "eng"}},
                    {"index": 5, "codec_name": "subrip", "tags": {"language": "deu"}},
                ),
                srt=_srt(30),
                audio_probe=_probe_json({"index": 1, "tags": {"language": "ger"}}),
            ),
        )

        extract_on_disc_dialogue(tmp_path / "ep.mkv", language_hint="de")

        mapped = [c[c.index("-map") + 1] for c in fake.ffmpeg_calls() if "-map" in c]
        assert mapped and mapped[0] == "0:5"


@pytest.mark.unit
class TestOcrLanguageMapping:
    """``_ocr_language``: which traineddata a stream is read with, or none at all."""

    def test_known_but_unmapped_audio_language_skips_the_stream(self):
        # Korean is a language we can name but cannot read: Spanish data on Korean
        # subtitles yields confident-looking garbage for the AI matcher.
        assert es._ocr_language(None, {"eng", "spa"}, audio_language="ko") is None

    def test_mapped_audio_language_is_read_in_that_language(self):
        assert es._ocr_language(None, {"eng", "spa", "deu"}, audio_language="de") == "deu"

    def test_no_evidence_at_all_reads_nothing(self):
        # The language is never assumed: no tag, no audio language, no hint.
        assert es._ocr_language(None, {"eng", "spa"}) is None

    def test_the_hint_is_used_when_the_audio_language_is_unknown(self):
        assert es._ocr_language(None, {"eng", "spa", "deu"}, hint="de") == "deu"

    def test_the_audio_language_outranks_the_hint(self):
        assert (
            es._ocr_language(None, {"eng", "spa", "deu", "fra"}, audio_language="de", hint="fr")
            == "deu"
        )

    def test_an_unmapped_hint_reads_nothing(self):
        assert es._ocr_language(None, {"eng", "spa"}, hint="ko") is None

    def test_mapped_language_without_installed_data_is_skipped(self):
        assert es._ocr_language(None, {"eng", "spa"}, audio_language="de") is None

    def test_tagged_unmapped_language_is_skipped(self):
        assert es._ocr_language("ko", {"eng", "spa"}, hint="es") is None

    def test_a_tag_outranks_the_audio_language_and_the_hint(self):
        assert (
            es._ocr_language("de", {"eng", "spa", "deu", "fra"}, audio_language="fr", hint="es")
            == "deu"
        )

    def test_unknown_inventory_tries_the_mapped_language(self):
        # A failing tesseract call yields no text; trying beats skipping here.
        assert es._ocr_language("de", None) == "deu"


@pytest.mark.unit
class TestFfprobeResolution:
    """ffprobe comes from ffmpeg's directory, or from PATH as before."""

    def test_sibling_ffprobe_is_used(self, tmp_path):
        ffmpeg = tmp_path / "ffmpeg"
        ffmpeg.write_text("")
        (tmp_path / "ffprobe").write_text("")

        assert es.ffprobe_path_for(str(ffmpeg)) == str(tmp_path / "ffprobe")

    def test_windows_binary_looks_for_ffprobe_exe(self, tmp_path):
        ffmpeg = tmp_path / "ffmpeg.exe"
        ffmpeg.write_text("")
        (tmp_path / "ffprobe.exe").write_text("")

        assert es.ffprobe_path_for(str(ffmpeg)) == str(tmp_path / "ffprobe.exe")

    def test_missing_sibling_degrades_to_the_bare_name(self, tmp_path):
        ffmpeg = tmp_path / "ffmpeg"
        ffmpeg.write_text("")

        assert es.ffprobe_path_for(str(ffmpeg)) == "ffprobe"

    def test_unresolved_ffmpeg_keeps_the_bare_name(self):
        assert es.ffprobe_path_for(None) == "ffprobe"
