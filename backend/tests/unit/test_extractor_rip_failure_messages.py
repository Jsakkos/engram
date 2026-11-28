"""Rip failures explain themselves (#939, #932).

#939: with ``-r`` makemkvcon reports every error as a ``MSG:`` line on stdout,
so a failure message built from stderr ended at the colon. The message now
quotes the exit code and the last things MakeMKV said, and rip.log records each
command's argv, output and exit code.

#932: makemkvcon can exit 0 having written nothing. The rip reported success,
and a movie went on to the organizer, which failed with a bare "No video files
found in staging directory". The rip itself now fails, naming what happened.

The robot-mode lines are shaped like real makemkvcon output (the same MSG
layout the licence tests use), not captured from either reporter's disc.
"""

import asyncio
import io
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.extractor import (
    MakeMKVExtractor,
    format_no_output_failure,
    format_rip_failure,
    makemkv_message_tail,
)
from app.core.media_formats import describe_staging_contents

BANNER = 'MSG:1005,0,1,"MakeMKV v2.0.0 linux(x64-release) started","%1 started","MakeMKV v2.0.0"'
SAVE_FAILED = (
    'MSG:5003,0,2,"Failed to save title 3 to file /staging/B1_t03.mkv",'
    '"Failed to save title %1 to file %2","3","/staging/B1_t03.mkv"'
)
COPY_FAILED = (
    'MSG:5037,516,2,"Copy complete. 0 titles saved, 1 failed.",'
    '"Copy complete. %1 titles saved, %2 failed.","0","1"'
)
NOTHING_SAVED = (
    'MSG:5036,516,1,"Copy complete. 0 titles saved.","Copy complete. %1 titles saved.","0"'
)


class _FakeProc:
    """A finished makemkvcon: its output is all buffered, then it exits ``rc``."""

    def __init__(self, lines: list[str], rc: int):
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self.stderr = None
        self.returncode: int | None = None
        self._rc = rc

    def wait(self, timeout=None):
        self.returncode = self._rc
        return self._rc

    def poll(self):
        return self.returncode

    def terminate(self):
        pass

    kill = terminate


def _rip(
    tmp_path: Path,
    lines: list[str],
    rc: int,
    *,
    title_indices=None,
    writes: tuple[str, ...] = (),
    log_append: bool = False,
    popen_calls: list | None = None,
    skipped: set[int] | None = None,
):
    out = tmp_path / "staging"
    out.mkdir(exist_ok=True)
    log_dir = tmp_path / "logs"

    def fake_popen(cmd, **kwargs):
        if popen_calls is not None:
            popen_calls.append((cmd, kwargs))
        for name in writes:
            (out / name).write_bytes(b"x" * 1024)
        return _FakeProc(lines, rc)

    ext = MakeMKVExtractor(Path("/usr/local/bin/makemkvcon"))
    if skipped:
        for idx in skipped:
            ext.skip_title_index(7, idx)
    with patch("app.core.extractor.subprocess.Popen", side_effect=fake_popen):
        result = asyncio.run(
            ext.rip_titles(
                "dev:/dev/sr0",
                out,
                title_indices=title_indices,
                log_dir=log_dir,
                job_id=7,
                log_append=log_append,
            )
        )
    return result, out, log_dir


@pytest.mark.unit
class TestMessageTail:
    def test_quotes_last_messages_and_skips_the_banner(self):
        tail = makemkv_message_tail([BANNER, "PRGV:1,2,65536", SAVE_FAILED, COPY_FAILED])
        assert tail == [
            "Failed to save title 3 to file /staging/B1_t03.mkv",
            "Copy complete. 0 titles saved, 1 failed.",
        ]

    def test_includes_plain_text_lines(self):
        # stderr is merged into stdout, so a library error arrives as plain text.
        tail = makemkv_message_tail([BANNER, "libmmbd: failed to load libaacs.so"])
        assert tail == ["libmmbd: failed to load libaacs.so"]

    def test_keeps_the_last_distinct_messages_up_to_the_limit(self):
        lines = [f'MSG:2003,0,1,"Error {i}","%1","x"' for i in range(5)] + [
            'MSG:2003,0,1,"Error 4","%1","x"'
        ]
        assert makemkv_message_tail(lines, limit=3) == ["Error 2", "Error 3", "Error 4"]

    def test_ignores_disc_info_lines(self):
        # Disc-supplied text must not be quoted as MakeMKV's diagnosis.
        assert makemkv_message_tail(['TINFO:0,2,0,"Failed to open disc"', BANNER]) == []


@pytest.mark.unit
class TestFailureMessages:
    def test_rip_failure_names_title_exit_code_and_messages(self):
        msg = format_rip_failure(3, 1, [BANNER, SAVE_FAILED, COPY_FAILED])
        assert "title 3" in msg
        assert "exit code 1" in msg
        assert "Copy complete. 0 titles saved, 1 failed." in msg
        assert "rip.log" in msg

    def test_rip_failure_with_no_output_says_so(self):
        msg = format_rip_failure(None, 1, [])
        assert "the disc (all titles)" in msg
        assert "no message" in msg

    def test_crash_exit_is_named(self):
        assert "SIGSEGV" in format_rip_failure(3, -11, [])

    def test_no_dashes(self):
        msg = format_rip_failure(3, 1, [SAVE_FAILED]) + format_no_output_failure(
            [3], 0, [], Path("/nowhere")
        )
        assert "—" not in msg and "–" not in msg


@pytest.mark.unit
class TestDescribeStaging:
    def test_missing(self, tmp_path):
        assert "does not exist" in describe_staging_contents(tmp_path / "nope")

    def test_empty(self, tmp_path):
        assert "is empty" in describe_staging_contents(tmp_path)

    def test_lists_non_video_files(self, tmp_path):
        for i in range(7):
            (tmp_path / f"f{i}.tmp").write_text("x")
        text = describe_staging_contents(tmp_path)
        assert "7 other entries" in text
        assert "f0.tmp" in text
        assert "and 2 more" in text


@pytest.mark.unit
class TestRipNonZeroExit:
    def test_error_carries_msg_lines_not_empty_stderr(self, tmp_path):
        """#939: the failure must not end at the colon."""
        result, _, _ = _rip(tmp_path, [BANNER, SAVE_FAILED, COPY_FAILED], 1, title_indices=[3])
        assert result.success is False
        assert "exit code 1" in result.error_message
        assert "Failed to save title 3" in result.error_message
        assert not result.error_message.rstrip().endswith(":")

    def test_stderr_is_merged_and_decoded_as_utf8(self, tmp_path):
        calls: list = []
        _rip(tmp_path, [BANNER], 0, title_indices=[3], writes=("B1_t03.mkv",), popen_calls=calls)
        _cmd, kwargs = calls[0]
        assert kwargs["stderr"] is subprocess.STDOUT
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"


@pytest.mark.unit
class TestRipLog:
    def test_rip_log_has_argv_output_and_exit_code(self, tmp_path):
        _, _, log_dir = _rip(tmp_path, [BANNER, COPY_FAILED], 1, title_indices=[3])
        log = (log_dir / "rip.log").read_text(encoding="utf-8")
        assert "# argv: " in log
        assert "makemkvcon -r --noscan" in log
        assert "dev:/dev/sr0 3" in log
        assert COPY_FAILED in log
        assert "# exit code: 1" in log

    def test_append_keeps_the_earlier_pass(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "rip.log").write_text("FIRST PASS", encoding="utf-8")
        _rip(tmp_path, [BANNER], 1, title_indices=[3], log_append=True)
        log = (log_dir / "rip.log").read_text(encoding="utf-8")
        assert log.startswith("FIRST PASS")
        assert "# exit code: 1" in log

    def test_default_replaces(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "rip.log").write_text("OLD JOB", encoding="utf-8")
        _rip(tmp_path, [BANNER], 1, title_indices=[3])
        assert "OLD JOB" not in (log_dir / "rip.log").read_text(encoding="utf-8")


@pytest.mark.unit
class TestRipCleanExitWithNoOutput:
    """#932: exit 0 with nothing written is a failed rip."""

    def test_nothing_written_fails_with_explanation(self, tmp_path):
        result, out, _ = _rip(tmp_path, [BANNER, NOTHING_SAVED], 0)
        assert result.success is False
        assert result.output_files == []
        msg = result.error_message
        assert "without writing any video file" in msg
        assert "exit code 0" in msg
        assert "is empty" in msg
        assert "Copy complete. 0 titles saved." in msg

    def test_names_the_requested_titles(self, tmp_path):
        result, _, _ = _rip(tmp_path, [BANNER], 0, title_indices=[2, 5])
        assert "title(s) 2, 5" in result.error_message

    def test_non_mkv_output_is_listed(self, tmp_path):
        result, _, _ = _rip(tmp_path, [BANNER], 0, writes=("B1_t00.mkv.tmp",))
        assert result.success is False
        assert "B1_t00.mkv.tmp" in result.error_message

    def test_a_written_file_is_still_success(self, tmp_path):
        result, out, _ = _rip(tmp_path, [BANNER], 0, writes=("B1_t00.mkv",))
        assert result.success is True
        assert [p.name for p in result.output_files] == ["B1_t00.mkv"]

    def test_every_title_skipped_is_not_a_failure(self, tmp_path):
        # No makemkvcon ran, so "wrote nothing" says nothing about the disc.
        calls: list = []
        result, _, _ = _rip(
            tmp_path, [BANNER], 0, title_indices=[3], skipped={3}, popen_calls=calls
        )
        assert calls == []
        assert result.success is True

    def test_rerip_beside_earlier_titles_stays_a_success(self, tmp_path):
        # The caller fails the whole job on a non-stalled failure, so a re-rip or
        # per-title fallback that wrote nothing must not discard titles an
        # earlier pass ripped. The fileless title is caught downstream instead.
        out = tmp_path / "staging"
        out.mkdir()
        (out / "B1_t00.mkv").write_bytes(b"x" * 1024)
        result, _, _ = _rip(tmp_path, [BANNER, NOTHING_SAVED], 0, title_indices=[3])
        assert result.success is True

    def test_message_names_the_folder_not_its_full_path(self, tmp_path):
        # The error reaches Discord; the home directory must not.
        result, out, _ = _rip(tmp_path, [BANNER], 0)
        assert out.name in result.error_message
        assert str(out.parent) not in result.error_message
