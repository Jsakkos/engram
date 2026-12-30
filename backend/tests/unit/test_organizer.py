"""Unit tests for the Organizer — file naming and organization.

Tests movie/TV naming conventions, conflict resolution, and filename sanitization.
"""

import errno
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.organizer import (
    clean_movie_name,
    move_media_file,
    organize_movie,
    organize_tv_episode,
    organize_tv_extras,
    sanitize_filename,
)


class TestCleanMovieName:
    """Test movie name cleanup."""

    def test_underscores_to_spaces(self):
        assert clean_movie_name("THE_SOCIAL_NETWORK") == "The Social Network"

    def test_removes_disc_identifiers(self):
        assert "Disc" not in clean_movie_name("INCEPTION DISC 1")
        assert "Bluray" not in clean_movie_name("INCEPTION BLURAY")

    def test_title_case_small_words(self):
        result = clean_movie_name("THE LORD OF THE RINGS")
        assert result == "The Lord of the Rings"

    def test_dashes_to_spaces(self):
        result = clean_movie_name("SPIDER-MAN-HOMECOMING")
        assert "Spider" in result


class TestSanitizeFilename:
    """Test filename sanitization."""

    def test_removes_colons(self):
        assert ":" not in sanitize_filename("Star Wars: A New Hope")

    def test_removes_question_marks(self):
        assert "?" not in sanitize_filename("What If?")

    def test_removes_quotes(self):
        assert '"' not in sanitize_filename('She Said "Hello"')

    def test_strips_leading_dots(self):
        result = sanitize_filename("...hidden")
        assert not result.startswith(".")

    def test_preserves_valid_chars(self):
        result = sanitize_filename("Movie Name (2023)")
        assert result == "Movie Name (2023)"


class TestMovieOrganization:
    """Test movie file organization and naming."""

    def test_movie_naming_with_year(self, tmp_path):
        """Movies/Name (Year)/Name (Year).mkv"""
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / "main.mkv").write_bytes(b"x" * 1024)

        library = tmp_path / "library"
        result = organize_movie(
            staging_dir=staging,
            movie_name="Inception",
            year=2010,
            library_path=library,
        )

        assert result["success"] is True
        dest = result["main_file"]
        assert dest.name == "Inception (2010).mkv"
        assert dest.parent.name == "Inception (2010)"

    def test_movie_naming_without_year(self, tmp_path):
        """Movies/Name/Name.mkv when no year."""
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / "main.mkv").write_bytes(b"x" * 1024)

        library = tmp_path / "library"
        result = organize_movie(
            staging_dir=staging,
            movie_name="Inception",
            library_path=library,
        )

        assert result["success"] is True
        assert result["main_file"].name == "Inception.mkv"

    def test_movie_no_mkv_files(self, tmp_path):
        """Empty staging dir → error."""
        staging = tmp_path / "staging"
        staging.mkdir()

        result = organize_movie(
            staging_dir=staging,
            movie_name="Nothing",
            library_path=tmp_path / "library",
        )

        assert result["success"] is False
        assert "No video files" in result["error"]

    def test_conflict_skip(self, tmp_path):
        """Existing file + skip mode → no overwrite."""
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / "main.mkv").write_bytes(b"new content")

        library = tmp_path / "library"
        dest_dir = library / "Test Movie"
        dest_dir.mkdir(parents=True)
        (dest_dir / "Test Movie.mkv").write_bytes(b"existing")

        result = organize_movie(
            staging_dir=staging,
            movie_name="Test Movie",
            library_path=library,
            conflict_resolution="skip",
        )

        assert result["success"] is True
        assert result.get("skipped") is True
        # Original file should be preserved
        assert (dest_dir / "Test Movie.mkv").read_bytes() == b"existing"

    def test_special_characters_stripped(self, tmp_path):
        """Colons, question marks stripped from names."""
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / "main.mkv").write_bytes(b"x" * 1024)

        library = tmp_path / "library"
        result = organize_movie(
            staging_dir=staging,
            movie_name="Star Wars: A New Hope?",
            year=1977,
            library_path=library,
        )

        assert result["success"] is True
        # No colons or question marks in the filename itself
        filename = result["main_file"].name
        assert ":" not in filename
        assert "?" not in filename


class TestTVOrganization:
    """Test TV episode organization and naming."""

    def test_tv_naming(self, tmp_path):
        """TV/Show/Season XX/Show - SXXEXX.mkv"""
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 1024)

        library = tmp_path / "library"
        result = organize_tv_episode(
            source_file=source,
            show_name="The Office",
            episode_code="S01E01",
            library_path=library,
        )

        assert result["success"] is True
        dest = result["final_path"]
        assert dest.name == "The Office - S01E01.mkv"
        assert "Season 01" in str(dest)
        assert "The Office" in str(dest)

    def test_tvdb_ordering_is_never_projected(self, tmp_path, monkeypatch):
        """A TheTVDB-numbered job's code is already the output number."""

        def _boom(*args, **kwargs):
            raise AssertionError("project_episode must not run for a tvdb job")

        monkeypatch.setattr("app.core.episode_ordering.project_episode", _boom)
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 1024)

        result = organize_tv_episode(
            source_file=source,
            show_name="The Office",
            episode_code="S01E01",
            library_path=tmp_path / "library",
            ordering="tvdb",
            tmdb_id="1618",
        )

        assert result["success"] is True
        assert result["final_path"].name == "The Office - S01E01.mkv"

    def test_tv_invalid_episode_code(self, tmp_path):
        """Invalid episode code → error."""
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 1024)

        result = organize_tv_episode(
            source_file=source,
            show_name="Test",
            episode_code="INVALID",
            library_path=tmp_path / "library",
        )

        assert result["success"] is False
        assert "Invalid episode code" in result["error"]

    def test_tv_conflict_skip(self, tmp_path):
        """Existing episode + skip → no overwrite."""
        source = tmp_path / "source.mkv"
        source.write_bytes(b"new")

        library = tmp_path / "library"
        dest_dir = library / "Test Show" / "Season 01"
        dest_dir.mkdir(parents=True)
        (dest_dir / "Test Show - S01E01.mkv").write_bytes(b"existing")

        result = organize_tv_episode(
            source_file=source,
            show_name="Test Show",
            episode_code="S01E01",
            library_path=library,
            conflict_resolution="skip",
        )

        assert result["success"] is True
        assert result.get("skipped") is True


@pytest.mark.unit
class TestTVOrderingProjection:
    """Output ordering (#200) is a filename-only projection applied at organize
    time. The canonical episode_code arg is untouched; only the on-disk numbers
    change. matched_episode in the DB stays canonical (verified at a higher
    layer in the finalization invariant test)."""

    def test_aired_default_uses_canonical_without_projecting(self, tmp_path):
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)
        with patch("app.core.episode_ordering.project_episode") as proj:
            result = organize_tv_episode(
                source_file=source,
                show_name="Firefly",
                episode_code="S01E11",
                library_path=tmp_path / "library",
            )
        assert result["success"] is True
        assert result["final_path"].name == "Firefly - S01E11.mkv"
        # aired is the identity case — the projection must not even be invoked.
        assert proj.call_count == 0

    def test_dvd_projects_episode_number(self, tmp_path):
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)
        # Canonical S01E11 ("Serenity") -> DVD S01E01.
        with patch("app.core.episode_ordering.project_episode", return_value=(1, 1)) as proj:
            result = organize_tv_episode(
                source_file=source,
                show_name="Firefly",
                episode_code="S01E11",
                library_path=tmp_path / "library",
                tmdb_id="1437",
                ordering="dvd",
            )
        assert result["success"] is True
        assert result["final_path"].name == "Firefly - S01E01.mkv"
        proj.assert_called_once()
        # called with the CANONICAL season/episode parsed from episode_code
        args = proj.call_args[0]
        assert args[1] == "dvd" and args[2] == 1 and args[3] == 11

    def test_projection_can_change_season_folder(self, tmp_path):
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)
        with patch("app.core.episode_ordering.project_episode", return_value=(2, 5)):
            result = organize_tv_episode(
                source_file=source,
                show_name="Show",
                episode_code="S01E03",
                library_path=tmp_path / "library",
                tmdb_id="42",
                ordering="dvd",
            )
        dest = result["final_path"]
        assert dest.name == "Show - S02E05.mkv"
        assert "Season 02" in str(dest)

    def test_no_tmdb_id_skips_projection(self, tmp_path):
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)
        with patch("app.core.episode_ordering.project_episode") as proj:
            result = organize_tv_episode(
                source_file=source,
                show_name="Firefly",
                episode_code="S01E11",
                library_path=tmp_path / "library",
                tmdb_id=None,
                ordering="dvd",
            )
        assert result["final_path"].name == "Firefly - S01E11.mkv"
        assert proj.call_count == 0

    def test_a_combined_track_projects_every_part(self, tmp_path):
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)
        # Canonical S01E01-E02 -> DVD S01E05-E06: both parts projected, one season.
        with patch(
            "app.core.episode_ordering.project_episode", side_effect=[(1, 5), (1, 6)]
        ) as proj:
            result = organize_tv_episode(
                source_file=source,
                show_name="Show",
                episode_code="S01E01-E02",
                library_path=tmp_path / "library",
                tmdb_id="42",
                ordering="dvd",
            )
        assert result["success"] is True
        assert result["final_path"].name == "Show - S01E05-E06.mkv"
        assert proj.call_count == 2

    def test_a_projection_splitting_seasons_keeps_the_canonical_numbering(self, tmp_path):
        """A filename carries one season, so a split projection is not usable.

        The loop used to reassign the season on every part, leaving whichever
        season the LAST episode landed in to name the whole file — quietly filing
        a combined track under a season most of its episodes are not in.
        """
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)
        with patch("app.core.episode_ordering.project_episode", side_effect=[(1, 12), (2, 1)]):
            result = organize_tv_episode(
                source_file=source,
                show_name="Show",
                episode_code="S01E01-E02",
                library_path=tmp_path / "library",
                tmdb_id="42",
                ordering="dvd",
            )
        assert result["success"] is True
        dest = result["final_path"]
        # Neither the last part's season (2) nor its numbering — the canonical
        # code, which at least describes the file honestly.
        assert dest.name == "Show - S01E01-E02.mkv"
        assert "Season 01" in str(dest)

    def test_projection_identity_when_no_group(self, tmp_path):
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)
        # project_episode returns the input unchanged when no DVD group exists.
        with patch("app.core.episode_ordering.project_episode", return_value=(1, 11)):
            result = organize_tv_episode(
                source_file=source,
                show_name="Firefly",
                episode_code="S01E11",
                library_path=tmp_path / "library",
                tmdb_id="1437",
                ordering="dvd",
            )
        assert result["final_path"].name == "Firefly - S01E11.mkv"

    def test_projection_logs_renumbering_and_annotates_file_exists_conflict(
        self, tmp_path, caplog
    ):
        """Regression for #1008: DVD projection must log and explain FILE_EXISTS."""
        import logging

        library = tmp_path / "library"
        existing = (
            library
            / "Teenage Mutant Ninja Turtles"
            / "Season 04"
            / "Teenage Mutant Ninja Turtles - S04E01.mkv"
        )
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"already-there")

        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)

        with (
            caplog.at_level(logging.INFO, logger="app.core.organizer"),
            patch("app.core.episode_ordering.project_episode", return_value=(4, 1)),
        ):
            result = organize_tv_episode(
                source_file=source,
                show_name="Teenage Mutant Ninja Turtles",
                episode_code="S03E13",
                library_path=library,
                conflict_resolution="ask",
                tmdb_id="160",
                ordering="dvd",
            )

        assert result["success"] is False
        assert result["error_code"] == "FILE_EXISTS"
        assert "projected from S03E13 to S04E01 via dvd ordering" in result["error"]
        assert "Projected S03E13 -> S04E01 (ordering=dvd)" in caplog.text

    def test_file_exists_without_projection_has_no_projection_note(self, tmp_path):
        library = tmp_path / "library"
        existing = library / "Show" / "Season 03" / "Show - S03E13.mkv"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"already-there")

        source = tmp_path / "source.mkv"
        source.write_bytes(b"x" * 16)

        result = organize_tv_episode(
            source_file=source,
            show_name="Show",
            episode_code="S03E13",
            library_path=library,
            conflict_resolution="ask",
            tmdb_id="160",
            ordering="aired",
        )
        assert result["success"] is False
        assert result["error_code"] == "FILE_EXISTS"
        assert "projected" not in result["error"]


class TestNamingHelpers:
    """format_tv_show_folder, widened placeholders, episode-filename year."""

    def test_show_folder_plex_full(self):
        from app.core.organizer import format_tv_show_folder

        fmt = "{show} ({year}) {{tmdb-{tmdb_id}}}"
        assert format_tv_show_folder(fmt, "Frasier", 1993, "3452") == "Frasier (1993) {tmdb-3452}"

    def test_show_folder_jellyfin_full(self):
        from app.core.organizer import format_tv_show_folder

        fmt = "{show} ({year}) [tmdbid-{tmdb_id}]"
        assert (
            format_tv_show_folder(fmt, "Frasier", 2023, "195241")
            == "Frasier (2023) [tmdbid-195241]"
        )

    def test_show_folder_missing_year_keeps_id(self):
        from app.core.organizer import format_tv_show_folder

        fmt = "{show} ({year}) {{tmdb-{tmdb_id}}}"
        assert format_tv_show_folder(fmt, "Frasier", None, "3452") == "Frasier {tmdb-3452}"

    def test_show_folder_whitespace_only_format_falls_back_to_bare(self):
        # A whitespace-only format must NOT collapse the show-folder level
        # (would file every show flat under the TV root).
        from app.core.organizer import format_tv_show_folder

        assert format_tv_show_folder("   ", "Frasier", 1993, "3452") == "Frasier"

    def test_show_folder_jellyfin_missing_id_strips_tag(self):
        from app.core.organizer import format_tv_show_folder

        fmt = "{show} ({year}) [tmdbid-{tmdb_id}]"
        assert format_tv_show_folder(fmt, "Frasier", 1993, None) == "Frasier (1993)"

    def test_show_folder_missing_both_is_bare(self):
        from app.core.organizer import format_tv_show_folder

        fmt = "{show} ({year}) {{tmdb-{tmdb_id}}}"
        assert format_tv_show_folder(fmt, "Frasier", None, None) == "Frasier"

    def test_show_folder_show_only_format_ignores_extras(self):
        from app.core.organizer import format_tv_show_folder

        assert format_tv_show_folder("{show}", "Frasier", 1993, "3452") == "Frasier"

    def test_show_folder_empty_format_falls_back_to_bare(self):
        # Existing DBs may have backfilled '' for this column; degrade, don't break.
        from app.core.organizer import format_tv_show_folder

        assert format_tv_show_folder("", "Frasier", 1993, "3452") == "Frasier"

    def test_show_folder_default_preserves_internal_double_space(self):
        # Default "{show}" must be byte-identical to pre-feature behavior: a show
        # name that sanitizes to a double space is NOT collapsed (no silent reloc).
        from app.core.organizer import format_tv_show_folder

        assert format_tv_show_folder("{show}", "Tom  Jerry", 1993, "3452") == "Tom  Jerry"

    def test_episode_filename_with_year(self):
        from app.core.organizer import format_episode_filename

        out = format_episode_filename(
            "{show} ({year}) - S{season:02d}E{episode:02d}", "Frasier", 1, 2, year=1993
        )
        assert out == "Frasier (1993) - S01E02"

    def test_episode_filename_year_missing_strips_parens(self):
        from app.core.organizer import format_episode_filename

        out = format_episode_filename(
            "{show} ({year}) - S{season:02d}E{episode:02d}", "Frasier", 1, 2, year=None
        )
        assert out == "Frasier - S01E02"

    def test_episode_filename_default_unchanged(self):
        from app.core.organizer import format_episode_filename

        out = format_episode_filename("{show} - S{season:02d}E{episode:02d}", "Frasier", 1, 2)
        assert out == "Frasier - S01E02"

    def test_episode_filename_plex_tag_with_id(self):
        from app.core.organizer import format_episode_filename

        out = format_episode_filename(
            "{show} {{tmdb-{tmdb_id}}} - S{season:02d}E{episode:02d}",
            "Frasier",
            1,
            2,
            tmdb_id="3452",
        )
        assert out == "Frasier {tmdb-3452} - S01E02"

    def test_episode_filename_plex_tag_missing_id_stripped(self):
        from app.core.organizer import format_episode_filename

        out = format_episode_filename(
            "{show} {{tmdb-{tmdb_id}}} - S{season:02d}E{episode:02d}",
            "Frasier",
            1,
            2,
            tmdb_id=None,
        )
        assert out == "Frasier - S01E02"

    def test_placeholder_sets_validate(self):
        from app.core.organizer import (
            ALLOWED_EPISODE_PLACEHOLDERS,
            ALLOWED_TV_SHOW_PLACEHOLDERS,
            validate_naming_format,
        )

        assert ALLOWED_TV_SHOW_PLACEHOLDERS == {"show", "year", "tmdb_id"}
        assert {"year", "tmdb_id"} <= ALLOWED_EPISODE_PLACEHOLDERS
        assert (
            validate_naming_format(
                "{show} ({year}) {{tmdb-{tmdb_id}}}", ALLOWED_TV_SHOW_PLACEHOLDERS
            )
            is None
        )
        assert (
            validate_naming_format(
                "{show} ({year}) [tmdbid-{tmdb_id}]", ALLOWED_TV_SHOW_PLACEHOLDERS
            )
            is None
        )
        assert (
            validate_naming_format(
                "{show} ({year}) - S{season:02d}E{episode:02d}", ALLOWED_EPISODE_PLACEHOLDERS
            )
            is None
        )
        # Unknown placeholder still rejected.
        assert validate_naming_format("{bogus}", ALLOWED_TV_SHOW_PLACEHOLDERS) is not None


class TestTVDisambiguation:
    """End-to-end folder building with the disambiguating format."""

    @staticmethod
    def _patch_cfg(**over):
        from app.models.app_config import AppConfig

        return patch(
            "app.services.config_service.get_config_sync",
            return_value=AppConfig(**over),
        )

    def test_same_name_twins_land_in_distinct_folders(self, tmp_path):
        lib = tmp_path / "tv"
        plex = "{show} ({year}) {{tmdb-{tmdb_id}}}"
        with self._patch_cfg(naming_tv_show_format=plex):
            s1 = tmp_path / "a.mkv"
            s1.write_bytes(b"x")
            r1 = organize_tv_episode(
                s1, "Frasier", "S01E02", library_path=lib, tmdb_id="3452", year=1993
            )
            s2 = tmp_path / "b.mkv"
            s2.write_bytes(b"x")
            r2 = organize_tv_episode(
                s2, "Frasier", "S01E02", library_path=lib, tmdb_id="195241", year=2023
            )
        assert r1["success"] and r2["success"]
        assert "Frasier (1993) {tmdb-3452}" in str(r1["final_path"])
        assert "Frasier (2023) {tmdb-195241}" in str(r2["final_path"])
        assert r1["final_path"] != r2["final_path"]

    def test_default_format_keeps_bare_folder(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg():  # naming_tv_show_format defaults to "{show}"
            s = tmp_path / "a.mkv"
            s.write_bytes(b"x")
            r = organize_tv_episode(
                s, "Frasier", "S01E02", library_path=lib, tmdb_id="3452", year=1993
            )
        assert r["success"]
        assert r["final_path"] == lib / "Frasier" / "Season 01" / "Frasier - S01E02.mkv"

    def test_missing_year_keeps_id_no_empty_parens(self, tmp_path):
        lib = tmp_path / "tv"
        plex = "{show} ({year}) {{tmdb-{tmdb_id}}}"
        with self._patch_cfg(naming_tv_show_format=plex):
            s = tmp_path / "a.mkv"
            s.write_bytes(b"x")
            r = organize_tv_episode(
                s, "Frasier", "S01E02", library_path=lib, tmdb_id="3452", year=None
            )
        assert r["success"]
        assert r["final_path"] == lib / "Frasier {tmdb-3452}" / "Season 01" / "Frasier - S01E02.mkv"
        assert "()" not in str(r["final_path"])

    def test_episode_filename_year_opt_in(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg(
            naming_tv_show_format="{show} ({year}) {{tmdb-{tmdb_id}}}",
            naming_episode_format="{show} ({year}) - S{season:02d}E{episode:02d}",
        ):
            s = tmp_path / "a.mkv"
            s.write_bytes(b"x")
            r = organize_tv_episode(
                s, "Frasier", "S01E02", library_path=lib, tmdb_id="3452", year=1993
            )
        assert r["success"]
        assert r["final_path"].name == "Frasier (1993) - S01E02.mkv"

    def test_extras_share_show_folder_with_episode(self, tmp_path):
        lib = tmp_path / "tv"
        plex = "{show} ({year}) {{tmdb-{tmdb_id}}}"
        with self._patch_cfg(naming_tv_show_format=plex):
            ep = tmp_path / "e.mkv"
            ep.write_bytes(b"x")
            r_ep = organize_tv_episode(
                ep, "Frasier", "S01E02", library_path=lib, tmdb_id="3452", year=1993
            )
            ex = tmp_path / "x.mkv"
            ex.write_bytes(b"x")
            r_ex = organize_tv_extras(
                ex,
                "Frasier",
                season=1,
                library_path=lib,
                disc_number=1,
                title_index=3,
                tmdb_id="3452",
                year=1993,
            )
        assert r_ep["success"] and r_ex["success"]
        show_dir = str(lib / "Frasier (1993) {tmdb-3452}")
        assert str(r_ep["final_path"]).startswith(show_dir)
        assert str(r_ex["final_path"]).startswith(show_dir)
        assert "Extras" in str(r_ex["final_path"])


class TestMoveMediaFileRollback:
    """Rollback contract for move_media_file (#642).

    shutil.move degrades to copy-then-delete on a failed rename, and if the
    delete also fails (a held handle on Windows), the copy is left behind in
    the library while the caller still sees an exception. These tests prove
    move_media_file leaves the filesystem unchanged on failure instead.
    """

    def test_failed_unlink_leaves_no_destination(self, tmp_path, monkeypatch):
        src = tmp_path / "src.mkv"
        src.write_bytes(b"payload")
        dest_dir = tmp_path / "dest_dir"
        dest_dir.mkdir()
        dest = dest_dir / "dest.mkv"

        real_unlink = os.unlink

        def fake_replace(_src, _dst):
            raise PermissionError(13, "in use")

        def fake_unlink(path):
            # Only the locked source file refuses to unlink; the rollback's
            # own cleanup of the copy it just made must still go through, or
            # this test could never distinguish "rolled back" from "gave up".
            if str(path) == str(src):
                raise PermissionError(13, "in use")
            real_unlink(path)

        monkeypatch.setattr(os, "replace", fake_replace)
        monkeypatch.setattr(os, "unlink", fake_unlink)

        with pytest.raises(OSError):
            move_media_file(src, dest, attempts=1, delay=0)

        assert src.exists() is True
        assert dest.exists() is False

    def test_retries_then_succeeds(self, tmp_path, monkeypatch):
        src = tmp_path / "src.mkv"
        src.write_bytes(b"payload")
        dest_dir = tmp_path / "dest_dir"
        dest_dir.mkdir()
        dest = dest_dir / "dest.mkv"

        real_replace = os.replace
        calls = {"count": 0}

        def flaky_replace(_src, _dst):
            calls["count"] += 1
            if calls["count"] <= 2:
                raise PermissionError(13, "in use")
            return real_replace(_src, _dst)

        monkeypatch.setattr(os, "replace", flaky_replace)

        move_media_file(src, dest, attempts=3, delay=0)

        assert dest.exists() is True
        assert src.exists() is False
        assert calls["count"] == 3

    def test_cross_device_falls_back_immediately(self, tmp_path, monkeypatch):
        import errno

        src = tmp_path / "src.mkv"
        src.write_bytes(b"payload")
        dest_dir = tmp_path / "dest_dir"
        dest_dir.mkdir()
        dest = dest_dir / "dest.mkv"

        calls = {"count": 0}

        def fake_replace(_src, _dst):
            calls["count"] += 1
            raise OSError(errno.EXDEV, "cross-device")

        monkeypatch.setattr(os, "replace", fake_replace)

        move_media_file(src, dest, attempts=3, delay=0)

        assert calls["count"] == 1
        assert dest.exists() is True
        assert src.exists() is False

    @pytest.mark.parametrize(
        "err",
        [
            PermissionError(errno.EPERM, "Operation not permitted"),
            OSError(errno.EOPNOTSUPP, "Operation not supported"),
            PermissionError(errno.EACCES, "Permission denied"),
        ],
    )
    def test_metadata_copy_refused_by_library_mount_still_moves(self, tmp_path, monkeypatch, err):
        """#957: NFS/SMB/ZFS-ACL mounts let the container write a file but not chmod it.

        shutil.copy2 copies the data, then copystat's chmod raises EPERM, and the
        whole organize failed with the movie already sitting in the library. Mode
        bits and timestamps are cosmetic; the move must complete.
        """
        src = tmp_path / "src.mkv"
        src.write_bytes(b"payload" * 100)
        dest_dir = tmp_path / "dest_dir"
        dest_dir.mkdir()
        dest = dest_dir / "dest.mkv"

        def cross_device(_src, _dst):
            raise OSError(errno.EXDEV, "cross-device")

        def refuse_metadata(*_a, **_kw):
            raise err

        real_copyfile = shutil.copyfile

        def posix_copy2(s, d, *_a, **_kw):
            # On Windows, copy2 takes a CopyFile2 fast path that never calls
            # copystat; pin the POSIX shape (data, then metadata) the NAS runs.
            real_copyfile(s, d)
            shutil.copystat(s, d)
            return d

        monkeypatch.setattr(os, "replace", cross_device)
        monkeypatch.setattr(shutil, "copy2", posix_copy2)
        monkeypatch.setattr(shutil, "copystat", refuse_metadata)

        move_media_file(src, dest, attempts=1, delay=0)

        assert dest.read_bytes() == b"payload" * 100
        assert src.exists() is False

    def test_short_copy_keeps_the_source_and_removes_the_copy(self, tmp_path, monkeypatch):
        """The staging rip is deleted only after the library copy is verified whole."""
        src = tmp_path / "src.mkv"
        src.write_bytes(b"payload" * 100)
        dest_dir = tmp_path / "dest_dir"
        dest_dir.mkdir()
        dest = dest_dir / "dest.mkv"

        def cross_device(_src, _dst):
            raise OSError(errno.EXDEV, "cross-device")

        def short_copy(_src, dst, *_a, **_kw):
            Path(dst).write_bytes(b"pay")
            return dst

        monkeypatch.setattr(os, "replace", cross_device)
        monkeypatch.setattr(shutil, "copyfile", short_copy)

        with pytest.raises(OSError):
            move_media_file(src, dest, attempts=1, delay=0)

        assert src.read_bytes() == b"payload" * 100
        assert dest.exists() is False

    def test_failed_rollback_says_so_instead_of_claiming_safe_to_retry(self, tmp_path, monkeypatch):
        """Both unlinks failing is the one case we cannot clean up after.

        The orphan copy survives, so the error must NOT tell the caller this is
        safe to retry: a retry would hit FILE_EXISTS against that very copy,
        which is #642 all over again with a reassuring message on top.
        """
        src = tmp_path / "src.mkv"
        src.write_bytes(b"payload")
        dest_dir = tmp_path / "dest_dir"
        dest_dir.mkdir()
        dest = dest_dir / "dest.mkv"

        def fake_replace(_src, _dst):
            raise PermissionError(13, "in use")

        def fake_unlink(_path):
            raise PermissionError(13, "in use")

        monkeypatch.setattr(os, "replace", fake_replace)
        monkeypatch.setattr(os, "unlink", fake_unlink)

        with pytest.raises(OSError) as excinfo:
            move_media_file(src, dest, attempts=1, delay=0)

        message = str(excinfo.value)
        assert "could NOT be removed" in message
        assert "safe to retry" not in message
        # The orphan really is still there: the message is telling the truth.
        assert dest.exists() is True


class TestSourceContainerIsKept:
    """An import is moved untouched, so its library name keeps its container."""

    def test_tv_mp4_keeps_its_extension(self, tmp_path):
        source = tmp_path / "import" / "episode.MP4"
        source.parent.mkdir()
        source.write_bytes(b"x")

        result = organize_tv_episode(
            source_file=source,
            show_name="The Office",
            episode_code="S01E02",
            library_path=tmp_path / "library",
        )

        assert result["success"] is True
        assert result["final_path"].name == "The Office - S01E02.mp4"

    def test_movie_ts_and_its_extras_keep_their_extensions(self, tmp_path):
        staging = tmp_path / "import"
        staging.mkdir()
        main = staging / "feature.ts"
        main.write_bytes(b"x" * 100)
        extra = staging / "featurette.m4v"
        extra.write_bytes(b"x")

        result = organize_movie(
            staging_dir=main,
            movie_name="Inception",
            year=2010,
            library_path=tmp_path / "library",
            extra_files=[extra],
        )

        assert result["success"] is True
        assert result["main_file"].name == "Inception (2010).ts"
        assert [p.name for p in result["extras"]] == ["Extra 1.m4v"]

    def test_movie_folder_scan_finds_a_lone_mp4(self, tmp_path):
        staging = tmp_path / "import"
        staging.mkdir()
        (staging / "feature.mp4").write_bytes(b"x")

        result = organize_movie(
            staging_dir=staging, movie_name="Inception", library_path=tmp_path / "library"
        )

        assert result["success"] is True
        assert result["main_file"].name == "Inception.mp4"

    def test_tv_extra_keeps_its_extension(self, tmp_path):
        source = tmp_path / "bonus.m2ts"
        source.write_bytes(b"x")

        result = organize_tv_extras(
            source_file=source,
            show_name="Psych",
            season=1,
            library_path=tmp_path / "library",
            title_index=3,
        )

        assert result["success"] is True
        assert result["final_path"].name == "Psych Disc 1 Extra t03.m2ts"


class TestCrossContainerConflicts:
    """S01E01.mkv and S01E01.mp4 are one library slot, not two episodes."""

    def _existing(self, tmp_path, name="Test Show - S01E01.mkv"):
        dest_dir = tmp_path / "library" / "Test Show" / "Season 01"
        dest_dir.mkdir(parents=True)
        (dest_dir / name).write_bytes(b"existing")
        return dest_dir

    def _organize(self, tmp_path, mode):
        source = tmp_path / "incoming.mp4"
        source.write_bytes(b"new")
        return organize_tv_episode(
            source_file=source,
            show_name="Test Show",
            episode_code="S01E01",
            library_path=tmp_path / "library",
            conflict_resolution=mode,
        )

    def test_ask_reports_the_other_container_as_the_conflict(self, tmp_path):
        dest_dir = self._existing(tmp_path)
        result = self._organize(tmp_path, "ask")
        assert result["success"] is False
        assert result["error_code"] == "FILE_EXISTS"
        assert result["existing_path"] == str(dest_dir / "Test Show - S01E01.mkv")
        assert not (dest_dir / "Test Show - S01E01.mp4").exists()

    def test_skip_leaves_both_alone(self, tmp_path):
        dest_dir = self._existing(tmp_path)
        result = self._organize(tmp_path, "skip")
        assert result.get("skipped") is True
        assert sorted(p.name for p in dest_dir.iterdir()) == ["Test Show - S01E01.mkv"]

    def test_overwrite_replaces_the_old_container(self, tmp_path):
        dest_dir = self._existing(tmp_path)
        result = self._organize(tmp_path, "overwrite")
        assert result["success"] is True
        assert sorted(p.name for p in dest_dir.iterdir()) == ["Test Show - S01E01.mp4"]

    def test_rename_versions_past_the_other_container(self, tmp_path):
        dest_dir = self._existing(tmp_path)
        (dest_dir / "Test Show - S01E01 (v2).ts").write_bytes(b"older")
        result = self._organize(tmp_path, "rename")
        assert result["success"] is True
        assert result["final_path"].name == "Test Show - S01E01 (v3).mp4"

    def test_tv_extra_slot_taken_by_another_container(self, tmp_path):
        extras = tmp_path / "library" / "Psych" / "Season 01" / "Extras"
        extras.mkdir(parents=True)
        (extras / "Psych Disc 1 Extra t03.mkv").write_bytes(b"existing")
        source = tmp_path / "bonus.mp4"
        source.write_bytes(b"x")

        result = organize_tv_extras(
            source_file=source,
            show_name="Psych",
            season=1,
            library_path=tmp_path / "library",
            title_index=3,
        )

        assert result["error_code"] == "FILE_EXISTS"
        assert source.exists()


class TestTVEpisodeVariant:
    """Several titles kept for one episode, each named with its variant label (#966)."""

    @staticmethod
    def _patch_cfg(**over):
        from app.models.app_config import AppConfig

        return patch(
            "app.services.config_service.get_config_sync",
            return_value=AppConfig(**over),
        )

    @staticmethod
    def _src(tmp_path, name="a.mkv"):
        s = tmp_path / name
        s.write_bytes(b"x")
        return s

    def test_no_variant_is_byte_identical(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg():
            r = organize_tv_episode(self._src(tmp_path), "Doctor Who", "S01E01", lib, variant=None)
        assert r["final_path"] == lib / "Doctor Who" / "Season 01" / "Doctor Who - S01E01.mkv"

    def test_blank_variant_is_no_variant(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg():
            r = organize_tv_episode(self._src(tmp_path), "Doctor Who", "S01E01", lib, variant="  ")
        assert r["final_path"].name == "Doctor Who - S01E01.mkv"

    def test_variant_is_appended_to_the_stem(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg():
            r = organize_tv_episode(
                self._src(tmp_path), "Doctor Who", "S01E01", lib, variant="Special Edition"
            )
        assert r["final_path"].name == "Doctor Who - S01E01 - Special Edition.mkv"

    def test_part_label_gives_plex_stacking_name(self, tmp_path):
        # #973's stopgap: halves labelled by hand file under Plex's stacked form.
        lib = tmp_path / "tv"
        with self._patch_cfg():
            r = organize_tv_episode(self._src(tmp_path), "House", "S06E01", lib, variant="pt1")
        assert r["final_path"].name == "House - S06E01 - pt1.mkv"

    def test_variant_is_sanitized(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg():
            r = organize_tv_episode(
                self._src(tmp_path), "Show", "S01E01", lib, variant=' {4:3}  "Cut"/x '
            )
        assert r["final_path"].name == "Show - S01E01 - 43 Cutx.mkv"

    def test_variant_and_base_do_not_conflict(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg():
            base = organize_tv_episode(self._src(tmp_path, "a.mkv"), "Show", "S01E01", lib)
            var = organize_tv_episode(
                self._src(tmp_path, "b.mkv"), "Show", "S01E01", lib, variant="Commentary"
            )
        assert base["success"] and var["success"]
        assert base["final_path"] != var["final_path"]
        assert base["final_path"].exists() and var["final_path"].exists()

    def test_same_variant_twice_is_still_a_conflict(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg():
            organize_tv_episode(self._src(tmp_path, "a.mkv"), "Show", "S01E01", lib, variant="SE")
            second = organize_tv_episode(
                self._src(tmp_path, "b.mkv"), "Show", "S01E01", lib, variant="SE"
            )
        assert second["error_code"] == "FILE_EXISTS"

    def test_variant_on_other_container_is_same_slot(self, tmp_path):
        lib = tmp_path / "tv"
        with self._patch_cfg():
            organize_tv_episode(self._src(tmp_path, "a.mkv"), "Show", "S01E01", lib, variant="SE")
            second = organize_tv_episode(
                self._src(tmp_path, "b.mp4"), "Show", "S01E01", lib, variant="SE"
            )
        assert second["error_code"] == "FILE_EXISTS"

    def test_tv_organizer_forwards_variant(self, tmp_path):
        from app.core.organizer import tv_organizer

        lib = tmp_path / "tv"
        with self._patch_cfg(library_tv_path=str(lib)):
            r = tv_organizer.organize(self._src(tmp_path), "Show", "S01E01", variant="pt2")
        assert r["final_path"].name == "Show - S01E01 - pt2.mkv"
