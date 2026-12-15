"""Variant labels: when do two titles on one episode collide (#966)."""

import pytest

from app.core.variants import labels_collide, variant_key


@pytest.mark.unit
class TestVariantKey:
    def test_none_and_blank_are_the_plain_version(self):
        assert variant_key(None) == variant_key("") == variant_key("   ") == ""

    def test_key_is_the_filename_form_case_folded(self):
        # Two labels that would name the same file are one slot.
        assert variant_key("Special  Edition") == variant_key("special edition")
        assert variant_key("{4:3}") == variant_key("43")

    def test_distinct_labels_have_distinct_keys(self):
        assert variant_key("pt1") != variant_key("pt2")


@pytest.mark.unit
class TestLabelsCollide:
    def test_one_claimant_never_collides(self):
        assert labels_collide([None]) is False

    def test_two_plain_copies_collide(self):
        assert labels_collide([None, ""]) is True

    def test_plain_plus_variant_does_not_collide(self):
        assert labels_collide([None, "Special Edition"]) is False

    def test_two_variants_with_the_same_label_collide(self):
        assert labels_collide(["Commentary", "commentary "]) is True

    def test_halves_do_not_collide(self):
        assert labels_collide(["pt1", "pt2"]) is False


def _tv_job():
    from types import SimpleNamespace

    from app.models.disc_job import ContentType

    return SimpleNamespace(
        content_type=ContentType.TV, episode_namespace="tmdb", episode_crosswalk_json=None
    )


def _movie_job():
    from types import SimpleNamespace

    from app.models.disc_job import ContentType

    return SimpleNamespace(
        content_type=ContentType.MOVIE, episode_namespace=None, episode_crosswalk_json=None
    )


def _t(**kw):
    from types import SimpleNamespace

    base = dict(
        is_extra=False,
        matched_episode=None,
        state=None,
        edition=None,
        match_details=None,
        is_selected=False,
        title_index=0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.unit
class TestKeptMovieVersionMarker:
    def test_reads_the_marker(self):
        from app.core.variants import is_kept_movie_version

        assert is_kept_movie_version('{"kept_version": true}') is True
        assert is_kept_movie_version('{"reason": "x"}') is False
        assert is_kept_movie_version(None) is False
        assert is_kept_movie_version("not json") is False


@pytest.mark.unit
class TestDiscLayoutContribution:
    """The disc network has no label field: a second copy is not sent as the item."""

    def test_plain_episode_still_contributes(self):
        from app.services.disc_contribution_queue import _derive_assignment

        assert _derive_assignment(_tv_job(), _t(matched_episode="S01E01")) == ("episode", 1, 1)

    def test_tv_variant_is_discarded(self):
        from app.services.disc_contribution_queue import _derive_assignment

        title = _t(matched_episode="S01E01", edition="pt1")
        assert _derive_assignment(_tv_job(), title)[0] == "discarded"

    def test_kept_movie_version_is_discarded(self):
        from app.models.disc_job import TitleState
        from app.services.disc_contribution_queue import _derive_assignment

        version = _t(state=TitleState.COMPLETED, match_details='{"kept_version": true}')
        feature = _t(state=TitleState.COMPLETED, is_selected=True, edition="Extended")
        assert _derive_assignment(_movie_job(), version)[0] == "discarded"
        assert _derive_assignment(_movie_job(), feature)[0] == "main_movie"


@pytest.mark.unit
class TestDiscDbExportType:
    def test_tv_variant_exports_as_an_episode(self):
        from app.core.discdb_exporter import _derive_title_type
        from app.models.disc_job import ContentType

        title = _t(matched_episode="S01E01", edition="Special Edition")
        assert _derive_title_type(title, ContentType.TV, None) == "Episode"

    def test_kept_movie_version_exports_as_a_main_movie(self):
        from app.core.discdb_exporter import _derive_title_type
        from app.models.disc_job import ContentType

        version = _t(match_details='{"kept_version": true}', edition="4x3")
        assert _derive_title_type(version, ContentType.MOVIE, None) == "MainMovie"
        assert _derive_title_type(_t(), ContentType.MOVIE, None) is None
