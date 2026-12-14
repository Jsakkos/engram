"""Hardware AV1 (av1_vaapi) selection and its libsvtav1 fallback (SPEC-ENC-01).

Loaded by file path like ``test_codec_classifier``: ``app.services``'s
``__init__`` imports the ASR stack, which a codec decision must not depend on.
Every ffmpeg/ffprobe call is faked; no GPU is needed.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

SERVICES = Path(__file__).resolve().parents[2] / "app" / "services"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SERVICES / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


cc = _load("codec_classifier")
eh = _load("encode_hook")

ENCODERS_LISTING = (
    "Encoders:\n"
    " V....D libaom-av1           libaom AV1 (codec av1)\n"
    " V..... libsvtav1            SVT-AV1(Scalable Video Technology for AV1) encoder (codec av1)\n"
    " V....D av1_vaapi            AV1 (VAAPI) (codec av1)\n"
)


def _clear_caches() -> None:
    eh._encoder_accepts.cache_clear()
    eh._rejected_params.cache_clear()
    eh._vaapi_encoder_listed.cache_clear()


def _streams(pix="yuv420p10le"):
    v = {"index": 0, "codec_type": "video", "codec_name": "av1", "pix_fmt": pix}
    return {"streams": [v, {"codec_type": "audio"}, {"codec_type": "subtitle"}]}


class FakeFfmpeg:
    """``subprocess.run`` stand-in.

    ``hw_probe(cmd) -> returncode`` answers the av1_vaapi probe encodes,
    ``encode(cmd) -> returncode`` the real encodes (raise to simulate a timeout).
    """

    def __init__(self, *, listed=True, hw_probe=lambda c: 0, encode=lambda c: 0, pix="yuv420p10le"):
        self.calls: list[list[str]] = []
        self.listed, self.hw_probe, self.encode, self.pix = listed, hw_probe, encode, pix

    def __call__(self, cmd, **kw):
        cmd = list(cmd)
        self.calls.append(cmd)
        joined = " ".join(cmd)
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, json.dumps(_streams(self.pix)), "")
        if cmd[-1] == "-encoders":
            out = ENCODERS_LISTING if self.listed else ENCODERS_LISTING.replace("av1_vaapi", "x")
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if "testsrc" in joined:
            rc = self.hw_probe(cmd) if "av1_vaapi" in joined else 0
            return subprocess.CompletedProcess(cmd, rc, "", "" if rc == 0 else "probe failed")
        if cmd[0] == "ffmpeg" and cmd[-1].endswith(".partial.mkv"):
            rc = self.encode(cmd)
            if rc == 0:
                Path(cmd[-1]).write_bytes(b"x" * 10)
            return subprocess.CompletedProcess(cmd, rc, "", "" if rc == 0 else "GPU hang")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def encodes(self):
        return [c for c in self.calls if c[0] == "ffmpeg" and c[-1].endswith(".partial.mkv")]

    def hw_probes(self):
        return [c for c in self.calls if "testsrc" in " ".join(c) and "av1_vaapi" in c]


class _FakeClassifier:
    def __init__(self, plan):
        self._plan = plan

    def plan_for_file(self, path, context=None):
        return self._plan


@pytest.fixture
def hook(monkeypatch, tmp_path):
    _clear_caches()
    device = tmp_path / "renderD128"
    device.write_bytes(b"")
    monkeypatch.setenv("ENGRAM_ENCODE_HOOK", "1")
    monkeypatch.setenv("ENGRAM_ENCODE_STAGING", str(tmp_path / "stage"))
    monkeypatch.setenv("ENGRAM_ENCODE_VAAPI_DEVICE", str(device))
    monkeypatch.setenv("ENGRAM_ENCODE_HWACCEL", "1")
    monkeypatch.delenv("ENGRAM_CODEC_CLASSIFIER", raising=False)
    monkeypatch.setattr(eh, "_DOMAIN_ROOTS", (str(tmp_path),))
    src = tmp_path / "Show - S01E01.mkv"
    src.write_bytes(b"source")
    yield src, tmp_path
    _clear_caches()


def _use_plan(monkeypatch, plan):
    monkeypatch.setattr(eh, "_load_classifier", lambda: _FakeClassifier(plan))


def _interlaced(pix=None):
    return cc.plan_for_class(cc.INTERLACED, res="sd", source_pix_fmt=pix)


def _grain_plan(res="sd"):
    """A synthetic AV1 plan that *requires* film-grain=4 synthesis.

    No shipped class asks for grain on an SDR AV1 plan since SPEC-048, but the
    hardware gate must still refuse one rather than drop the parameter.
    """
    base = cc.plan_for_class(cc.LIVE_ACTION_CLEAN, res=res)
    req = [(k, "4" if k == "film-grain" else v) for k, v in base.svt_required]
    return dataclasses.replace(base, class_name="synthetic_grain", svt_required=req)


def _clean_hd_8bit():
    return cc.plan_for_class(cc.LIVE_ACTION_CLEAN, res="hd", source_pix_fmt="yuv420p")


def _video_part(cmd):
    """The video arguments of an encode command (between the maps and ``-c:a``)."""
    start = cmd.index("0:s?") + 1
    return cmd[start : cmd.index("-c:a")]


# ---------------------------------------------------------------------------
# Switch and mapping
# ---------------------------------------------------------------------------


def test_hwaccel_is_off_unless_asked_for(monkeypatch):
    monkeypatch.delenv("ENGRAM_ENCODE_HWACCEL", raising=False)
    assert eh.hwaccel_enabled() is False
    args, why = eh._hardware_video_args(_interlaced())
    assert args is None and why == "ENGRAM_ENCODE_HWACCEL=0"
    monkeypatch.setenv("ENGRAM_ENCODE_HWACCEL", "1")
    assert eh.hwaccel_enabled() is True
    monkeypatch.setenv("ENGRAM_ENCODE_HWACCEL", "0")
    assert eh.hwaccel_enabled() is False


@pytest.mark.parametrize("crf,expected", [(22, 69), (23, 72), (24, 75), (27, 85)])
def test_vaapi_quality_mapping(crf, expected):
    assert eh.vaapi_quality(crf) == expected


@pytest.mark.parametrize("crf", range(1, 64))
def test_coarsest_vaapi_frame_never_exceeds_svt_coarsest(crf):
    """B q_idx (ffmpeg: int(1.25 q + 1.25 + 0.5)) <= 4 * CRF, SVT's top-layer q_idx."""
    q = eh.vaapi_quality(crf)
    b = int(abs(eh.VAAPI_B_QFACTOR) * q + eh.VAAPI_B_QOFFSET + 0.5)
    assert b <= 4 * crf


# ---------------------------------------------------------------------------
# Eligibility: the hardware never silently drops what a plan requires
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "plan,eligible",
    [
        (cc.plan_for_class(cc.INTERLACED, res="sd"), True),
        (cc.plan_for_class(cc.INTERLACED, res="hd"), True),
        (cc.plan_for_class(cc.ANIMATION, res="hd"), True),
        (cc.plan_for_class(cc.LIVE_ACTION_CLEAN, res="sd"), True),  # film-grain=0 (SPEC-048)
        (cc.plan_for_class(cc.LIVE_ACTION_CLEAN, res="hd"), True),
        (cc.plan_for_class(cc.LIVE_ACTION_CLEAN, res="uhd"), True),
        (cc.plan_for_class(cc.HDR, res="hd"), False),
        (cc.plan_for_class(cc.LIVE_ACTION_GRAINY, res="hd"), False),  # HEVC
        (_grain_plan(), False),  # a plan that *requires* synthesis
        (None, False),
    ],
)
def test_hardware_eligibility(plan, eligible):
    assert (eh._hardware_ineligible(plan) is None) is eligible


def test_film_grain_reason_is_named():
    why = eh._hardware_ineligible(_grain_plan())
    assert "film-grain=4" in why


def test_vaapi_args_shape_8bit_and_10bit():
    args8 = eh._vaapi_video_args(_interlaced(pix="yuv420p"))
    vf = args8[args8.index("-vf") + 1]
    assert vf == f"{cc.DEINTERLACE_FILTER},format=nv12,hwupload"  # CPU filter first
    assert args8[args8.index("-c:v") + 1] == "av1_vaapi"
    assert args8[args8.index("-rc_mode") + 1] == "CQP"
    assert args8[args8.index("-global_quality") + 1] == str(eh.vaapi_quality(24))
    for svt_only in ("-crf", "-preset", "-svtav1-params", "-low_power"):
        assert svt_only not in args8
    args10 = eh._vaapi_video_args(_interlaced(pix="yuv420p10le"), low_power=True)
    assert "format=p010" in args10[args10.index("-vf") + 1]
    assert args10[args10.index("-low_power") + 1] == "1"


# ---------------------------------------------------------------------------
# End to end through after_organize
# ---------------------------------------------------------------------------


def test_eligible_plan_encodes_on_av1_vaapi(hook, monkeypatch, caplog):
    src, _ = hook
    _use_plan(monkeypatch, _interlaced())
    fake = FakeFfmpeg()
    monkeypatch.setattr(eh.subprocess, "run", fake)
    with caplog.at_level(logging.INFO):
        eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    video = _video_part(cmd)
    assert video[video.index("-c:v") + 1] == "av1_vaapi"
    assert "Encoding hook: encoder=av1_vaapi (hardware)" in caplog.text


def test_low_power_entrypoint_is_tried_second(hook, monkeypatch):
    src, _ = hook
    _use_plan(monkeypatch, _interlaced())
    fake = FakeFfmpeg(hw_probe=lambda c: 0 if "-low_power" in c else 1)
    monkeypatch.setattr(eh.subprocess, "run", fake)
    eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    assert cmd[cmd.index("-low_power") + 1] == "1"
    assert len(fake.hw_probes()) == 2


@pytest.mark.parametrize(
    "kw,reason",
    [
        ({"hw_probe": lambda c: 1}, "probe encode failed"),
        ({"hw_probe": lambda c: 255}, "hardware check interrupted"),
        ({"listed": False}, "not listed by ffmpeg -encoders"),
    ],
)
def test_unusable_hardware_falls_back_to_libsvtav1(hook, monkeypatch, caplog, kw, reason):
    src, tmp = hook
    _use_plan(monkeypatch, _interlaced())
    fake = FakeFfmpeg(**kw)
    monkeypatch.setattr(eh.subprocess, "run", fake)
    with caplog.at_level(logging.INFO):
        eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    assert cmd[cmd.index("-c:v") + 1] == "libsvtav1"
    assert "av1_vaapi" not in cmd
    assert "Encoding hook: encoder=libsvtav1 (fallback: " in caplog.text
    assert reason in caplog.text
    assert all(f["source"] != str(src) for f in eh.failures_snapshot())


def test_missing_render_node_falls_back(hook, monkeypatch, caplog, tmp_path):
    src, _ = hook
    monkeypatch.setenv("ENGRAM_ENCODE_VAAPI_DEVICE", str(tmp_path / "nope"))
    _use_plan(monkeypatch, _interlaced())
    fake = FakeFfmpeg()
    monkeypatch.setattr(eh.subprocess, "run", fake)
    with caplog.at_level(logging.INFO):
        eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    assert cmd[cmd.index("-c:v") + 1] == "libsvtav1"
    assert "is not present in the container" in caplog.text
    assert fake.hw_probes() == []


def test_failed_hardware_encode_is_redone_on_libsvtav1(hook, monkeypatch, caplog):
    src, tmp = hook
    _use_plan(monkeypatch, _interlaced())
    fake = FakeFfmpeg(encode=lambda c: 1 if "av1_vaapi" in c else 0)
    monkeypatch.setattr(eh.subprocess, "run", fake)
    with caplog.at_level(logging.INFO):
        eh.after_organize(str(src))
    first, second = fake.encodes()
    assert "av1_vaapi" in first
    assert second[second.index("-c:v") + 1] == "libsvtav1"
    out = eh.encode_destination(src, tmp / "stage")
    assert out.exists()
    assert "re-encoding with libsvtav1" in caplog.text
    assert all(f["source"] != str(src) for f in eh.failures_snapshot())


def test_timed_out_hardware_encode_is_not_redone(hook, monkeypatch):
    src, _ = hook
    _use_plan(monkeypatch, _interlaced())

    def encode(cmd):
        if "av1_vaapi" in cmd:
            raise subprocess.TimeoutExpired(cmd, eh.ENCODE_TIMEOUT_SECONDS)
        return 0

    fake = FakeFfmpeg(encode=encode)
    monkeypatch.setattr(eh.subprocess, "run", fake)
    eh.after_organize(str(src))
    (only,) = fake.encodes()  # the hardware attempt, and no CPU re-run after it
    assert "av1_vaapi" in only
    assert any(f["source"] == str(src) for f in eh.failures_snapshot())
    eh.dismiss_failure(str(src))


def test_film_grain_plan_stays_on_cpu_even_with_hwaccel_on(hook, monkeypatch, caplog):
    src, _ = hook
    _use_plan(monkeypatch, _grain_plan())
    fake = FakeFfmpeg()
    monkeypatch.setattr(eh.subprocess, "run", fake)
    with caplog.at_level(logging.INFO):
        eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    assert cmd[cmd.index("-c:v") + 1] == "libsvtav1"
    assert "film-grain=4" in cmd[cmd.index("-svtav1-params") + 1]
    assert "requires film-grain=4 synthesis" in caplog.text
    assert fake.hw_probes() == []


def test_live_action_clean_encodes_on_av1_vaapi(hook, monkeypatch, caplog):
    """SPEC-048: clean live action (8-bit HD) takes the hardware ladder end to end."""
    src, _ = hook
    _use_plan(monkeypatch, _clean_hd_8bit())
    fake = FakeFfmpeg(pix="yuv420p")
    monkeypatch.setattr(eh.subprocess, "run", fake)
    with caplog.at_level(logging.INFO):
        eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    video = _video_part(cmd)
    assert video[video.index("-c:v") + 1] == "av1_vaapi"
    assert video[video.index("-vf") + 1] == "format=nv12,hwupload"
    assert video[video.index("-rc_mode") + 1] == "CQP"
    assert video[video.index("-global_quality") + 1] == str(eh.vaapi_quality(24))
    assert "-svtav1-params" not in cmd
    assert "Encoding hook: encoder=av1_vaapi (hardware)" in caplog.text


def test_live_action_clean_with_hwaccel_off_stays_on_libsvtav1(hook, monkeypatch):
    src, _ = hook
    monkeypatch.setenv("ENGRAM_ENCODE_HWACCEL", "0")
    _use_plan(monkeypatch, _clean_hd_8bit())
    fake = FakeFfmpeg(pix="yuv420p")
    monkeypatch.setattr(eh.subprocess, "run", fake)
    eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    assert cmd[cmd.index("-c:v") + 1] == "libsvtav1"
    assert "film-grain=0" in cmd[cmd.index("-svtav1-params") + 1].split(":")
    assert "av1_vaapi" not in cmd


def test_hwaccel_off_keeps_eligible_plan_on_cpu(hook, monkeypatch):
    src, _ = hook
    monkeypatch.setenv("ENGRAM_ENCODE_HWACCEL", "0")
    _use_plan(monkeypatch, _interlaced())
    fake = FakeFfmpeg()
    monkeypatch.setattr(eh.subprocess, "run", fake)
    eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    assert cmd[cmd.index("-c:v") + 1] == "libsvtav1"
    assert not any(c[-1] == "-encoders" for c in fake.calls)


def test_kill_switch_is_byte_identical_with_hwaccel_on(hook, monkeypatch):
    src, tmp = hook
    monkeypatch.setenv("ENGRAM_CODEC_CLASSIFIER", "0")
    monkeypatch.setattr(
        eh, "_load_classifier", lambda: pytest.fail("classifier loaded despite kill switch")
    )
    fake = FakeFfmpeg()
    monkeypatch.setattr(eh.subprocess, "run", fake)
    eh.after_organize(str(src))
    (cmd,) = fake.encodes()
    assert _video_part(cmd) == [
        "-c:v",
        "libsvtav1",
        "-crf",
        "22",
        "-preset",
        "6",
        "-svtav1-params",
        "tune=0:lp=4",
    ]
    # Nothing hardware-related was even asked.
    assert not any(c[-1] == "-encoders" for c in fake.calls)
    assert not any("testsrc" in " ".join(c) for c in fake.calls)
