"""Publish a finished encode into the Jellyfin library (SPEC-055)."""

from app.services import encode_hook
from app.services import library_publisher as lp


def _setup(tmp_path, monkeypatch):
    staging_lib = tmp_path / "engram_ripped"
    jelly = tmp_path / "movies"
    src = staging_lib / "Film (2010)" / "Film (2010).mkv"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"raw" * 100)
    monkeypatch.setenv(lp.ENV_MOVIES, str(jelly))
    monkeypatch.delenv(lp.ENV_TV, raising=False)
    # Each test starts with no "published by this run" folders.
    getattr(lp, "_fresh_movie_folders", set()).clear()
    return staging_lib, jelly, src


def test_disabled_without_env(monkeypatch):
    monkeypatch.delenv(lp.ENV_MOVIES, raising=False)
    monkeypatch.delenv(lp.ENV_TV, raising=False)
    assert lp.is_enabled() is False


def test_unencoded_file_is_never_published(tmp_path, monkeypatch):
    staging_lib, jelly, src = _setup(tmp_path, monkeypatch)
    assert lp.publish_after_encode(str(src), str(staging_lib), None) is None
    assert not jelly.exists()


def test_encode_is_published_at_the_same_relative_path(tmp_path, monkeypatch):
    staging_lib, jelly, src = _setup(tmp_path, monkeypatch)
    enc = tmp_path / "encode-out" / "film-abc" / "Film (2010).mkv"
    enc.parent.mkdir(parents=True)
    enc.write_bytes(b"av1" * 10)
    encode_hook._write_marker(src, enc, "av1")
    dest = lp.publish_after_encode(str(src), str(staging_lib), None)
    assert dest == jelly / "Film (2010)" / "Film (2010).mkv"
    assert dest.read_bytes() == enc.read_bytes()
    assert src.exists()  # staging copy kept for audit/rollback


def test_passthrough_publishes_the_source(tmp_path, monkeypatch):
    staging_lib, jelly, src = _setup(tmp_path, monkeypatch)
    encode_hook._write_marker(src, None, "passthrough")
    dest = lp.publish_after_encode(str(src), str(staging_lib), None)
    assert dest.read_bytes() == src.read_bytes()


def test_never_overwrites(tmp_path, monkeypatch):
    staging_lib, jelly, src = _setup(tmp_path, monkeypatch)
    encode_hook._write_marker(src, None, "passthrough")
    existing = jelly / "Film (2010)" / "Film (2010).mkv"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old")
    assert lp.publish_after_encode(str(src), str(staging_lib), None) is None
    assert existing.read_bytes() == b"old"


def test_file_outside_the_staging_library_is_ignored(tmp_path, monkeypatch):
    staging_lib, jelly, _ = _setup(tmp_path, monkeypatch)
    stray = tmp_path / "elsewhere.mkv"
    stray.write_bytes(b"x")
    encode_hook._write_marker(stray, None, "passthrough")
    assert lp.publish_after_encode(str(stray), str(staging_lib), None) is None


def _encode(tmp_path, src, name):
    enc = tmp_path / "encode-out" / name / src.name
    enc.parent.mkdir(parents=True)
    enc.write_bytes(b"av1" * 10)
    encode_hook._write_marker(src, enc, "av1")
    return enc


def test_movie_already_in_library_by_tmdbid_is_not_republished(tmp_path, monkeypatch):
    staging_lib, jelly, src = _setup(tmp_path, monkeypatch)
    _encode(tmp_path, src, "film")
    existing_dir = jelly / "Film (2010) [tmdbid-42]"
    existing_dir.mkdir(parents=True)
    dummy = existing_dir / "Film (2010) [tmdbid-42].mkv"
    dummy.write_bytes(b"old")
    identity = {"content_type": "movie", "detected_title": "Film", "tmdb_id": 42, "tmdb_year": 2010}
    assert lp.publish_after_encode(str(src), str(staging_lib), None, identity) is None
    assert dummy.read_bytes() == b"old"
    assert not (jelly / "Film (2010)").exists()


def test_movie_already_in_library_by_title_and_year_is_not_republished(tmp_path, monkeypatch):
    staging_lib, jelly, src = _setup(tmp_path, monkeypatch)
    _encode(tmp_path, src, "film")
    existing_dir = jelly / "Film (2010)"
    existing_dir.mkdir(parents=True)
    dummy = existing_dir / "film-old-name.mkv"
    dummy.write_bytes(b"old")
    for tmdb_id in (None, 1234):
        identity = {
            "content_type": "movie",
            "detected_title": "Film",
            "tmdb_id": tmdb_id,
            "tmdb_year": 2010,
        }
        assert lp.publish_after_encode(str(src), str(staging_lib), None, identity) is None
    assert dummy.read_bytes() == b"old"
    assert not (existing_dir / "Film (2010).mkv").exists()


def test_new_movie_with_distinct_identity_is_published(tmp_path, monkeypatch):
    staging_lib, jelly, src = _setup(tmp_path, monkeypatch)
    enc = _encode(tmp_path, src, "film")
    (jelly / "Film (2011) [tmdbid-5]").mkdir(parents=True)  # unrelated title in the library
    identity = {
        "content_type": "movie",
        "detected_title": "Other Film",
        "tmdb_id": 99,
        "tmdb_year": 2020,
    }
    dest = lp.publish_after_encode(str(src), str(staging_lib), None, identity)
    assert dest == jelly / "Film (2010)" / "Film (2010).mkv"
    assert dest.read_bytes() == enc.read_bytes()


def test_new_episode_of_existing_show_is_published(tmp_path, monkeypatch):
    staging_lib, jelly, _ = _setup(tmp_path, monkeypatch)
    tv_root = jelly / "show"
    monkeypatch.setenv(lp.ENV_TV, str(tv_root))
    staging_tv = tmp_path / "engram_tv"
    show = "Show (2010) [tmdbid-7]"
    existing = tv_root / show / "Season 01" / "Show - S01E01.mkv"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"ep1")
    src = staging_tv / show / "Season 01" / "Show - S01E02.mkv"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"raw" * 100)
    enc = _encode(tmp_path, src, "ep2")
    identity = {"content_type": "tv", "detected_title": "Show", "tmdb_id": 7, "tmdb_year": 2010}
    dest = lp.publish_after_encode(str(src), str(staging_lib), str(staging_tv), identity)
    assert dest == tv_root / show / "Season 01" / "Show - S01E02.mkv"
    assert dest.read_bytes() == enc.read_bytes()
    assert existing.read_bytes() == b"ep1"


def test_new_movie_feature_then_extras_are_published(tmp_path, monkeypatch):
    """Extras of a movie published by THIS run must follow the feature."""
    staging_lib, jelly, src = _setup(tmp_path, monkeypatch)
    _encode(tmp_path, src, "feature")
    identity = {
        "content_type": "movie",
        "detected_title": "Film",
        "tmdb_id": 42,
        "tmdb_year": 2010,
        "is_extra": False,
    }
    feature = lp.publish_after_encode(str(src), str(staging_lib), None, identity)
    assert feature is not None
    assert feature == jelly / "Film (2010)" / "Film (2010).mkv"

    extra_src = staging_lib / "Film (2010)" / "Extras" / "Featurette.mkv"
    extra_src.parent.mkdir(parents=True)
    extra_src.write_bytes(b"raw" * 50)
    enc_extra = _encode(tmp_path, extra_src, "extra")
    extra = lp.publish_after_encode(
        str(extra_src), str(staging_lib), None, {**identity, "is_extra": True}
    )
    assert extra is not None
    assert extra == jelly / "Film (2010)" / "Extras" / "Featurette.mkv"
    assert extra.read_bytes() == enc_extra.read_bytes()


def test_existing_movie_extras_are_not_republished(tmp_path, monkeypatch):
    """Extras for a movie already in the library must not be re-filed."""
    staging_lib, jelly, _ = _setup(tmp_path, monkeypatch)
    existing = jelly / "Film (2010) [tmdbid-42]" / "Film (2010) [tmdbid-42].mkv"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old")
    extra_src = staging_lib / "Film (2010) [tmdbid-42]" / "Extras" / "Featurette.mkv"
    extra_src.parent.mkdir(parents=True)
    extra_src.write_bytes(b"raw" * 50)
    _encode(tmp_path, extra_src, "extra")
    identity = {
        "content_type": "movie",
        "detected_title": "Film",
        "tmdb_id": 42,
        "tmdb_year": 2010,
        "is_extra": True,
    }
    assert lp.publish_after_encode(str(extra_src), str(staging_lib), None, identity) is None
    assert not (jelly / "Film (2010) [tmdbid-42]" / "Extras").exists()
