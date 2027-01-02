"""Custom MakeMKV conversion profile (.mmcp.xml) support (#993).

When ``AppConfig.makemkv_profile_path`` is set, Engram passes
``--profile=<path>`` to ``makemkvcon`` on scans and rips (before the command
verb) so track-selection rules in the user's profile are honoured. When unset
(the default), the flag is omitted completely.

makemkvcon 1.18.3 ignores a profile it can't open or parse: it exits 0 and prints
MSG:5014 where it would print MSG:5015. Engram leaves a missing file out, and
reports either case on the job.
"""

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.config_models import ConfigUpdate, validate_config_update
from app.core.extractor import (
    MakeMKVExtractor,
    _build_rip_commands,
    _build_scan_command,
    _profile_flag,
    _usable_profile,
)
from app.core.makemkv_command import FLATPAK_APP_ID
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
    async def test_scan_disc_passes_profile_flag(self, tmp_path):
        profile = _write_profile(tmp_path)
        cmd = await _scan_argv(MakeMKVExtractor(Path("mmk"), profile_path=str(profile)))
        _assert_profile_before(cmd, "info", str(profile))

    @pytest.mark.asyncio
    async def test_scan_runs_without_a_missing_profile(self, tmp_path):
        missing = tmp_path / "gone.mmcp.xml"
        cmd = await _scan_argv(MakeMKVExtractor(Path("mmk"), profile_path=str(missing)))
        _assert_no_profile(cmd)


def _write_profile(folder: Path) -> Path:
    profile = folder / "custom.mmcp.xml"
    profile.write_text("<profile/>", encoding="utf-8")
    return profile


async def _scan_argv(ex: MakeMKVExtractor) -> list[str]:
    with patch("app.core.extractor.subprocess.Popen") as popen:
        proc = popen.return_value
        proc.stdout = io.StringIO("")
        proc.stderr = io.StringIO("")
        proc.returncode = 0
        await ex.scan_disc("dev:E:")
    return popen.call_args.args[0]


@pytest.mark.unit
class TestUsableProfile:
    def test_none_configured_is_not_a_problem(self):
        assert _usable_profile("mmk", "  ") == ("", None)

    def test_existing_file_is_used(self, tmp_path):
        profile = str(_write_profile(tmp_path))
        assert _usable_profile("mmk", f" {profile} ") == (profile, None)

    def test_missing_file_and_directory_are_left_out(self, tmp_path):
        for path in (tmp_path / "gone.mmcp.xml", tmp_path):
            usable, problem = _usable_profile("mmk", str(path))
            assert usable == ""
            assert str(path) in problem

    def test_flatpak_that_cannot_be_granted_the_file_is_left_out(self):
        """A ':' in the path makes the Flatpak grant raise; that must not reach the scan."""
        with patch("app.core.extractor.os.path.isfile", return_value=True):
            usable, problem = _usable_profile(FLATPAK_APP_ID, "/p/a:b.mmcp.xml")
        assert usable == ""
        assert "flatpak can't grant" in problem

    def test_flatpak_is_granted_the_file(self):
        with patch("app.core.makemkv_command.os.path.abspath", side_effect=lambda p: p):
            cmd = _build_scan_command(
                FLATPAK_APP_ID, "dev:/dev/sr0", profile_path="/p/custom.mmcp.xml"
            )
        assert "--filesystem=/p/custom.mmcp.xml" in cmd
        _assert_profile_before(cmd, "info", "/p/custom.mmcp.xml")


@pytest.mark.unit
class TestRipReportsProfile:
    WITHOUT = 'MSG:5014,131072,2,"Saving 1 titles into directory file:///out"\n'
    WITH = (
        'MSG:5015,131072,4,"Saving 1 titles into directory file:///out '
        "using profile 'Default' from file 'x'\"\n"
    )

    async def _rip(self, tmp_path: Path, profile: str, line: str):
        out = tmp_path / "out"
        ex = MakeMKVExtractor(Path("mmk"), min_title_length=0, profile_path=profile)

        def start(cmd, **_kwargs):
            (out / "t_t00.mkv").write_bytes(b"x")
            proc = MagicMock(stdout=io.StringIO(line), returncode=0)
            proc.poll.return_value = 0
            return proc

        with patch("app.core.extractor.subprocess.Popen", side_effect=start) as popen:
            result = await ex.rip_titles("dev:E:", out, [0])
        assert result.success
        return result, popen.call_args.args[0]

    @pytest.mark.asyncio
    async def test_applied_profile_has_no_note(self, tmp_path):
        profile = str(_write_profile(tmp_path))
        result, cmd = await self._rip(tmp_path, profile, self.WITH)
        _assert_profile_before(cmd, "mkv", profile)
        assert result.profile_note is None

    @pytest.mark.asyncio
    async def test_missing_profile_is_left_out_and_reported(self, tmp_path):
        missing = str(tmp_path / "gone.mmcp.xml")
        result, cmd = await self._rip(tmp_path, missing, self.WITHOUT)
        _assert_no_profile(cmd)
        assert result.profile_note == f"Profile file not found: {missing}"

    @pytest.mark.asyncio
    async def test_profile_makemkv_ignored_is_reported(self, tmp_path):
        profile = str(_write_profile(tmp_path))
        result, _ = await self._rip(tmp_path, profile, self.WITHOUT)
        assert result.profile_note == f"MakeMKV could not use the profile: {profile}"

    @pytest.mark.asyncio
    async def test_no_profile_configured_has_no_note(self, tmp_path):
        result, _ = await self._rip(tmp_path, "", self.WITHOUT)
        assert result.profile_note is None


@pytest.mark.unit
class TestJobNote:
    @pytest.mark.asyncio
    async def test_note_is_stored_shown_in_detail_and_cleared(self):
        from app.api.routes import build_job_detail
        from app.models import DiscJob
        from app.services.job_manager import job_manager

        async with _unit_session_factory() as session:
            job = DiscJob(drive_id="E:", volume_label="DISC")
            session.add(job)
            await session.commit()
            job_id = job.id

        for note in ("Profile file not found: /p/gone.mmcp.xml", None):
            await job_manager._record_profile_note(job_id, note)
            async with _unit_session_factory() as session:
                detail = await build_job_detail(await session.get(DiscJob, job_id), session)
            assert detail["makemkv_profile_note"] == note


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

    @pytest.mark.asyncio
    async def test_null_column_reads_as_empty_in_api(self):
        """A NULL left on an upgraded database must not turn GET /api/config into a 500."""
        from app.api.routes import get_config as get_config_route

        config = AppConfig()
        config.makemkv_profile_path = None
        with patch("app.services.config_service.get_config", return_value=config):
            assert (await get_config_route()).makemkv_profile_path == ""
