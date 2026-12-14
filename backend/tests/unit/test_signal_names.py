"""Signal deaths are named from a fixed POSIX table, not the host's ``signal`` enum.

Windows' ``signal.Signals`` has no SIGKILL, so naming through it silently drops
``(SIGKILL)`` there.  These tests simulate that host table on any platform.

Both modules are loaded by file path, never through ``app.services`` (see
test_codec_classifier.py for why).
"""

from __future__ import annotations

import importlib.util
import signal
import sys
from pathlib import Path

import pytest

SERVICES = Path(__file__).resolve().parents[2] / "app" / "services"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SERVICES / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses resolves the module through sys.modules
    spec.loader.exec_module(mod)
    return mod


cc = _load("codec_classifier")
encode_hook = _load("encode_hook")

SVT_BANNER = "Svt[info]: SVT [version]:\tSVT-AV1 Encoder Lib v2.3.0"


class _WindowsSignals:
    """Stand-in for Windows' ``signal.Signals``: no SIGKILL/SIGHUP/..."""

    def __init__(self, num: int):
        raise ValueError(f"{num} is not a valid Signals")


@pytest.fixture
def windows_signal_table(monkeypatch):
    monkeypatch.setattr(signal, "Signals", _WindowsSignals)


@pytest.mark.parametrize(
    ("num", "expected"),
    [(9, "9 (SIGKILL)"), (15, "15 (SIGTERM)"), (2, "2 (SIGINT)"), (250, "250")],
)
def test_signal_name_does_not_depend_on_the_host_table(windows_signal_table, num, expected):
    assert cc.posix_signal_name(num) == expected


def test_failure_reason_names_sigkill_on_a_windows_signal_table(windows_signal_table):
    reason = encode_hook._failure_reason(-9, SVT_BANNER)
    assert reason == "ffmpeg killed by signal 9 (SIGKILL)"


def test_failure_reason_keeps_the_bare_number_for_an_unknown_signal(windows_signal_table):
    assert encode_hook._failure_reason(-250, "") == "ffmpeg killed by signal 250"
