"""Unit tests for the movie naming formatters (issue #576).

Pure-function tests: no database, no filesystem. The organize-level
behavior is covered in tests/pipeline/test_organization_paths.py.
"""

from app.core.organizer import (
    ALLOWED_MOVIE_FILE_PLACEHOLDERS,
    ALLOWED_MOVIE_PLACEHOLDERS,
    format_episode_filename,
    format_movie_filename,
    format_movie_folder,
    format_tv_show_folder,
    validate_naming_format,
)


class TestFormatMovieFolder:
    def test_default_format_with_year(self):
        assert (
            format_movie_folder("{title} ({year})", "Blade Runner", 1982) == "Blade Runner (1982)"
        )

    def test_default_format_without_year_strips_empty_parens(self):
        assert format_movie_folder("{title} ({year})", "Blade Runner", None) == "Blade Runner"

    def test_plex_tmdb_tag(self):
        result = format_movie_folder(
            "{title} ({year}) {{tmdb-{tmdb_id}}}", "Blade Runner", 1982, tmdb_id=78
        )
        assert result == "Blade Runner (1982) {tmdb-78}"

    def test_jellyfin_tmdb_tag(self):
        result = format_movie_folder(
            "{title} ({year}) [tmdbid-{tmdb_id}]", "Blade Runner", 1982, tmdb_id=78
        )
        assert result == "Blade Runner (1982) [tmdbid-78]"

    def test_missing_tmdb_id_strips_empty_tag(self):
        result = format_movie_folder(
            "{title} ({year}) {{tmdb-{tmdb_id}}}", "Blade Runner", 1982, tmdb_id=None
        )
        assert result == "Blade Runner (1982)"

    def test_unknown_placeholder_falls_back_safely(self):
        result = format_movie_folder("{title} {nonsense}", "Blade Runner", 1982)
        assert result == "Blade Runner (1982)"

    def test_no_year_with_tmdb_id_leaves_no_stray_parens(self):
        """The empty-group helper must strip mid-string parens, not just trailing ones."""
        result = format_movie_folder(
            "{title} ({year}) {{tmdb-{tmdb_id}}}", "Blade Runner", None, tmdb_id=78
        )
        assert result == "Blade Runner {tmdb-78}"

    def test_blank_format_falls_back_to_bare_title(self):
        assert format_movie_folder("", "Blade Runner", 1982) == "Blade Runner"
        assert format_movie_folder("   ", "Blade Runner", 1982) == "Blade Runner"


class TestMoviePlaceholderValidation:
    def test_tmdb_id_is_now_allowed(self):
        assert (
            validate_naming_format(
                "{title} ({year}) {{tmdb-{tmdb_id}}}", ALLOWED_MOVIE_PLACEHOLDERS
            )
            is None
        )

    def test_unknown_placeholder_rejected(self):
        error = validate_naming_format("{title} {director}", ALLOWED_MOVIE_PLACEHOLDERS)
        assert error is not None
        assert "director" in error

    def test_path_traversal_rejected(self):
        assert validate_naming_format("../{title}", ALLOWED_MOVIE_PLACEHOLDERS) is not None


class TestFormatMovieFilename:
    DEFAULT = "{title} ({year}) {{edition-{edition}}}"

    def test_default_without_edition_matches_folder_name(self):
        """No edition renders byte-identically to the plain folder format."""
        assert format_movie_filename(self.DEFAULT, "Blade Runner", 1982) == "Blade Runner (1982)"

    def test_default_with_edition_renders_plex_tag(self):
        result = format_movie_filename(self.DEFAULT, "Blade Runner", 1982, edition="Final Cut")
        assert result == "Blade Runner (1982) {edition-Final Cut}"

    def test_edition_hyphen_is_preserved(self):
        """Regression: the edition tag used to be flattened by clean_movie_name."""
        result = format_movie_filename(self.DEFAULT, "Blade Runner", 1982, edition="Director's Cut")
        assert result == "Blade Runner (1982) {edition-Director's Cut}"
        assert "{Edition" not in result

    def test_empty_string_edition_strips_tag(self):
        assert format_movie_filename(self.DEFAULT, "Blade Runner", 1982, edition="") == (
            "Blade Runner (1982)"
        )

    def test_no_year_with_edition_leaves_no_stray_parens(self):
        result = format_movie_filename(self.DEFAULT, "Blade Runner", None, edition="Final Cut")
        assert result == "Blade Runner {edition-Final Cut}"

    def test_tmdb_id_and_edition_together(self):
        result = format_movie_filename(
            "{title} ({year}) {{tmdb-{tmdb_id}}} {{edition-{edition}}}",
            "Blade Runner",
            1982,
            tmdb_id=78,
            edition="Final Cut",
        )
        assert result == "Blade Runner (1982) {tmdb-78} {edition-Final Cut}"

    def test_unknown_placeholder_falls_back_safely(self):
        assert format_movie_filename("{title} {nonsense}", "Blade Runner", 1982) == (
            "Blade Runner (1982)"
        )

    def test_edition_ending_in_hyphen_is_not_swallowed(self):
        """A trailing hyphen used to make the empty-tag regex eat the whole tag."""
        result = format_movie_filename(self.DEFAULT, "Blade Runner", 1982, edition="Cut-")
        assert result == "Blade Runner (1982) {edition-Cut}"

    def test_edition_braces_cannot_break_the_tag(self):
        result = format_movie_filename(self.DEFAULT, "Blade Runner", 1982, edition="Weird}Name")
        assert result == "Blade Runner (1982) {edition-WeirdName}"
        assert result.count("{") == result.count("}")

    def test_edition_of_only_punctuation_strips_the_tag(self):
        assert format_movie_filename(self.DEFAULT, "Blade Runner", 1982, edition="}{") == (
            "Blade Runner (1982)"
        )


class TestDanglingSeparator:
    """An empty placeholder must not leave a dangling " - " separator behind.

    Jellyfin groups movie versions only with the "Movie (2001) - Label" form (it
    ignores Plex's {edition-X}), so a movie with no edition rendered as
    "Movie (2001) -" under that format. See the #966 spec (PR #968, section 10.9).
    """

    JELLYFIN = "{title} ({year}) - {edition}"

    def test_empty_edition_leaves_no_trailing_separator(self):
        assert format_movie_filename(self.JELLYFIN, "Variant Movie", 2001, None, None) == (
            "Variant Movie (2001)"
        )

    def test_empty_string_edition_leaves_no_trailing_separator(self):
        assert format_movie_filename(self.JELLYFIN, "Variant Movie", 2001, edition="") == (
            "Variant Movie (2001)"
        )

    def test_set_edition_keeps_the_separator(self):
        result = format_movie_filename(
            self.JELLYFIN, "Variant Movie", 2001, edition="Director's Cut"
        )
        assert result == "Variant Movie (2001) - Director's Cut"

    def test_no_year_and_no_edition(self):
        assert format_movie_filename(self.JELLYFIN, "Variant Movie", None) == "Variant Movie"

    def test_empty_middle_placeholder_collapses_doubled_separator(self):
        result = format_movie_filename(
            "{title} - {edition} - {year}", "Variant Movie", 2001, edition=None
        )
        assert result == "Variant Movie - 2001"

    def test_empty_leading_placeholder_drops_leading_separator(self):
        assert format_movie_filename("{edition} - {title}", "Variant Movie", 2001) == (
            "Variant Movie"
        )

    def test_empty_placeholder_before_a_later_part_drops_its_separator(self):
        fmt = "{title} - {edition} ({year})"
        assert format_movie_filename(fmt, "Variant Movie", 2001) == "Variant Movie (2001)"
        assert format_movie_filename(fmt, "Variant Movie", 2001, edition="Rogue Cut") == (
            "Variant Movie - Rogue Cut (2001)"
        )

    def test_hyphenated_titles_are_untouched(self):
        assert format_movie_filename(self.JELLYFIN, "Spider-Man", 2002) == "Spider-Man (2002)"
        assert format_movie_folder("{title} ({year})", "Spider-Man", 2002) == "Spider-Man (2002)"

    def test_title_containing_spaced_hyphen_is_untouched(self):
        title = "X-Men - Days of Future Past"
        assert format_movie_filename(self.JELLYFIN, title, 2014) == f"{title} (2014)"
        assert format_movie_filename(self.JELLYFIN, title, 2014, edition="Rogue Cut") == (
            f"{title} (2014) - Rogue Cut"
        )
        assert format_movie_folder("{title} ({year})", title, None) == title

    def test_empty_year_after_separator_in_folder(self):
        assert format_movie_folder("{title} - {year}", "Blade Runner", None) == "Blade Runner"

    def test_episode_format_with_empty_year_leaves_no_trailing_separator(self):
        result = format_episode_filename(
            "{show} - S{season:02d}E{episode:02d} - {year}", "Frasier", 1, 2, year=None
        )
        assert result == "Frasier - S01E02"

    def test_episode_format_with_empty_episode_title(self):
        fmt = "{show} - S{season:02d}E{episode:02d} - {episode_title}"
        assert format_episode_filename(fmt, "Frasier", 1, 2, episode_title=None) == (
            "Frasier - S01E02"
        )
        assert format_episode_filename(fmt, "Frasier", 1, 2, episode_title="") == (
            "Frasier - S01E02"
        )
        assert format_episode_filename(fmt, "Frasier", 1, 2, episode_title="Space Quest") == (
            "Frasier - S01E02 - Space Quest"
        )

    def test_tv_show_folder_with_empty_year(self):
        assert format_tv_show_folder("{show} - {year}", "Frasier", None, None) == "Frasier"


class TestMovieFilePlaceholderValidation:
    def test_edition_allowed_on_file_format_only(self):
        assert (
            validate_naming_format("{title} {{edition-{edition}}}", ALLOWED_MOVIE_FILE_PLACEHOLDERS)
            is None
        )
        # edition is deliberately NOT valid on the folder format
        assert validate_naming_format("{title} {edition}", ALLOWED_MOVIE_PLACEHOLDERS) is not None


class TestYearAlreadyInTitle:
    """#937: a movie imported from an organized folder ("Name (2023)") carries the
    year in its title; the "{title} ({year})" format must not add it again, or each
    re-import grows the folder by one "(2023)"."""

    def test_folder_does_not_repeat_the_year(self):
        assert (
            format_movie_folder("{title} ({year})", "Mystery Man of the A Bomb (2023)", 2023)
            == "Mystery Man of the A Bomb (2023)"
        )

    def test_an_accumulated_run_collapses_to_one(self):
        title = "Mystery Man of the A Bomb (2023) (2023) (2023)"
        assert format_movie_folder("{title} ({year})", title, 2023) == (
            "Mystery Man of the A Bomb (2023)"
        )

    def test_filename_does_not_repeat_the_year(self):
        assert format_movie_filename("{title} ({year})", "Hairspray [2007]", 2007) == (
            "Hairspray (2007)"
        )

    def test_a_different_year_is_kept(self):
        assert format_movie_folder("{title} ({year})", "Hairspray (1988)", 2007) == (
            "Hairspray (1988) (2007)"
        )

    def test_a_trailing_number_that_is_not_bracketed_is_kept(self):
        assert format_movie_folder("{title} ({year})", "Blade Runner 2049", 2049) == (
            "Blade Runner 2049 (2049)"
        )

    def test_a_format_without_year_leaves_the_title_alone(self):
        assert format_movie_folder("{title}", "Hairspray (2007)", 2007) == "Hairspray (2007)"
