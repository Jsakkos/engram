"""Custom MakeMKV conversion profile (.mmcp.xml) support (#993).

When ``AppConfig.makemkv_profile_path`` is set, Engram passes
``--profile=<path>`` to ``makemkvcon`` on scans and rips (before the command
verb) so track-selection rules in the user's profile are honoured. When unset
(the default), the flag is omitted completely.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.api.config_models import ConfigUpdate, validate_config_update
from app.core.extractor import (
    MakeMKVExtractor,
    _build_rip_commands,
    _build_scan_command,
    _profile_flag,
)
from app.models.app_config import AppConfig
from app.services import config_transfer as ct
from tests.unit.conftest import _unit_session_factory


def _assert_profile_before(cmd: list[str], verb: str, profile_path: str) -> None:
    flag = f"--profile={profile_path}"
    assert flag in cmd, f"{verb} argv is missing {flag}: {cmd}"
    assert cmd.index(flag) < cmd.index(verb), f"{flag} must precede {verb!r}: {cmd}"


def _assert_no_profile(cmd: list[str]) -> None:
    assert not any(arg.startswith("--profile=") for arg in cmd), f"unexpected --profile: {cmd}"


@pytest.mark.unit
class TestProfileFlag:
    def test_empty_and_whitespace_omit_flag(self):
        assert _profile_flag("") is None
        assert _profile_flag("   ") is None

    def test_strips_surrounding_whitespace(self):
        assert _profile_flag("  /profiles/custom.mmcp.xml  ") == (
            "--profile=/profiles/custom.mmcp.xml"
        )


@pytest.mark.unit
class TestProfileOnCommands:
    PROFILE = "/profiles/my audio profile.mmcp.xml"

    def test_scan_with_profile(self):
        cmd = _build_scan_command("mmk", "dev:E:", profile_path=self.PROFILE)
        _assert_profile_before(cmd, "info", self.PROFILE)

    def test_scan_without_profile(self):
        _assert_no_profile(_build_scan_command("mmk", "dev:E:"))

    def test_rip_all_pass_with_profile(self):
        [(_, cmd)] = _build_rip_commands("mmk", "dev:E:", "/out", None, profile_path=self.PROFILE)
        _assert_profile_before(cmd, "mkv", self.PROFILE)

    def test_rip_per_title_with_profile(self):
        for _, cmd in _build_rip_commands(
            "mmk", "dev:E:", "/out", [1, 3], profile_path=self.PROFILE
        ):
            _assert_profile_before(cmd, "mkv", self.PROFILE)

    def test_rip_without_profile(self):
        [(_, cmd)] = _build_rip_commands("mmk", "dev:E:", "/out", None)
        _assert_no_profile(cmd)

    def test_makemkvcon_argv_receives_profile_path_as_grant(self):
        with patch("app.core.extractor.makemkvcon_argv", return_value=["mmk"]) as argv_mock:
            scan_cmd = _build_scan_command("mmk", "dev:/dev/sr0", profile_path=self.PROFILE)
        assert self.PROFILE in argv_mock.call_args.args[1]
        _assert_profile_before(scan_cmd, "info", self.PROFILE)

        with patch("app.core.extractor.makemkvcon_argv", return_value=["mmk"]) as argv_mock:
            [(_, rip_cmd)] = _build_rip_commands(
                "mmk", "dev:/dev/sr0", "/out", None, profile_path=self.PROFILE
            )
        assert self.PROFILE in argv_mock.call_args.args[1]
        _assert_profile_before(rip_cmd, "mkv", self.PROFILE)


@pytest.mark.unit
class TestExtractorReadsProfile:
    def test_explicit_value_wins(self):
        ex = MakeMKVExtractor(Path("mmk"), profile_path="/p/a.mmcp.xml")
        assert ex.profile_path == "/p/a.mmcp.xml"

    def test_reads_configured_value(self):
        with patch(
            "app.services.config_service.get_config_sync",
            return_value=SimpleNamespace(makemkv_profile_path="/p/b.mmcp.xml"),
        ):
            assert MakeMKVExtractor(Path("mmk")).profile_path == "/p/b.mmcp.xml"

    def test_unset_config_column_falls_back_to_empty(self):
        with patch(
            "app.services.config_service.get_config_sync",
            return_value=SimpleNamespace(makemkv_profile_path=None),
        ):
            assert MakeMKVExtractor(Path("mmk")).profile_path == ""

    @pytest.mark.asyncio
    async def test_scan_disc_passes_profile_flag(self):
        ex = MakeMKVExtractor(makemkv_path=Path("mmk"), profile_path="/p/custom.mmcp.xml")
        with patch("app.core.extractor.subprocess.Popen") as popen:
            proc = popen.return_value
            proc.communicate.return_value = ("", "")
            proc.returncode = 0
            await ex.scan_disc("dev:E:")
        _assert_profile_before(popen.call_args.args[0], "info", "/p/custom.mmcp.xml")


@pytest.mark.unit
class TestConfigFieldAndValidation:
    FIELD = "makemkv_profile_path"

    def test_defaults_and_server_default(self):
        assert getattr(AppConfig(), self.FIELD) == ""
        column = AppConfig.__table__.c[self.FIELD]
        assert str(column.server_default.arg) == "''"

    def test_config_update_and_response_expose_field(self):
        from app.api.routes import ConfigResponse

        assert ConfigUpdate(**{self.FIELD: "/p/a.mmcp.xml"}).model_dump()[self.FIELD] == (
            "/p/a.mmcp.xml"
        )
        assert ConfigUpdate().model_dump()[self.FIELD] is None
        assert self.FIELD in ConfigResponse.model_fields

    def test_settings_transfer_classifies_field(self):
        assert self.FIELD in ct.exportable_fields()
        assert self.FIELD in ct.PATH_FIELDS
        assert self.FIELD in ct.REVIEW_FIELDS

    @pytest.mark.asyncio
    async def test_validate_accepts_empty_to_clear(self):
        out = await validate_config_update({self.FIELD: "   "})
        assert out[self.FIELD] == ""

    @pytest.mark.asyncio
    async def test_validate_normalizes_quoted_mmcp_path(self, tmp_path):
        profile = tmp_path / "custom.mmcp.xml"
        profile.write_text("<profile/>", encoding="utf-8")
        out = await validate_config_update({self.FIELD: f'"{profile}"'})
        assert out[self.FIELD] == str(profile)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["/tmp/profile.xml", "/tmp/profile.txt", "/tmp/not-a-profile"])
    async def test_validate_rejects_non_mmcp_xml_extension(self, bad):
        with pytest.raises(HTTPException) as exc:
            await validate_config_update({self.FIELD: bad})
        assert exc.value.status_code == 422
        assert ".mmcp.xml" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_validate_rejects_directory_named_mmcp_xml(self, tmp_path):
        d = tmp_path / "fake.mmcp.xml"
        d.mkdir()
        with pytest.raises(HTTPException) as exc:
            await validate_config_update({self.FIELD: str(d)})
        assert exc.value.status_code == 422
        assert "directory" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_preview_import_flags_missing_profile_for_review(self, tmp_path):
        async with _unit_session_factory() as session:
            session.add(AppConfig())
            await session.commit()
        missing = str(tmp_path / "missing.mmcp.xml")
        preview = await ct.preview_import(
            {
                "format": "engram-settings",
                "schema_version": 1,
                "engram_version": "0.49.0",
                "includes_secrets": False,
                "settings": {self.FIELD: missing},
            }
        )
        row = next(f for f in preview["fields"] if f["key"] == self.FIELD)
        assert row["status"] == "change"
        assert row["path_missing"] is True
        assert row["needs_review"] is True
        assert row["selected"] is False
