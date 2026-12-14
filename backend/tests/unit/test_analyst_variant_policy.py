"""SPEC-058 §8a variant policy: an ORDERED language preference ranks the copies.

The ranking is the title's own original language (TMDB) followed by the
household's ``preferred_audio_languages`` in the order written, normalized and
deduplicated. Each copy scores 1/0 per entry and copies compare
lexicographically. Per variant group among feature candidates:

* every copy scores the same: nothing at stake, the decision is the one the
  disc would get without the variant (annotation only);
* one copy (or one language set) scores strictly best: it is picked, no review;
* copies tied at the top with different languages: review, the reason names them.

With neither an original language nor a preference, every group holds the disc
for review, as before the ranking existed. ``language_variant_of`` is annotated
either way.

Fixtures are the real discs' shapes as recorded in SPEC-058 (audio languages as
the scan stores them, normalized to ISO 639-1), so no disc is needed.
"""

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.analyst import (
    TitleInfo,
    language_preference_order,
    mark_language_variants,
    rank_language_variant,
    select_movie_main_feature,
    variant_score,
)
from app.core.disc_structure import DiscStructure, PlaylistInfo, find_language_variants
from app.core.languages import parse_language_list
from app.core.match_language import tmdb_language
from tests.unit.conftest import _unit_session_factory
from tests.unit.test_analyst_language_variants import (
    LOST_NOTE,
    MULTI_REASON,
    VARIANT_REASON,
    _seed_movie_job,
)

BITRATE = 4_000_000  # bytes/s, equal everywhere so the bitrate filter keeps all

# --- BARRY LYNDON (job 47): the film twice, international and English-only ---

BARRY_RUNTIME_MIN = 185
BARRY_INTERNATIONAL = ["en", "en", "fr", "de", "it", "es", "es", "pt"]
BARRY_ENGLISH_ONLY = ["en", "en"]
BARRY_VARIANT_REASON = (
    "This disc carries the same content in more than one language "
    "(en, fr, de, it, es, pt). Pick the copy to keep; nothing is discarded automatically."
)


def _title(index, seconds, playlist, clips, languages):
    return TitleInfo(
        index=index,
        duration_seconds=seconds,
        size_bytes=seconds * BITRATE,
        chapter_count=20,
        source_filename=f"{playlist}.mpls",
        segment_map=clips,
        audio_languages=list(languages),
    )


def _barry_lyndon():
    """t00/t01 play the same single clip; t02 has no audio tags; t03 is all English."""
    return [
        _title(0, 11103, "00100", "1", BARRY_INTERNATIONAL),
        _title(1, 11103, "00101", "1", BARRY_ENGLISH_ONLY),
        _title(2, 340, "00055", "55", []),
        _title(3, 129, "00201", "201", ["en"] * 7),
    ]


def _barry_structure():
    return DiscStructure(
        source="bdmv",
        playlists=[
            PlaylistInfo("00100", 11103, ("00001",)),
            PlaylistInfo("00101", 11103, ("00001",)),
            PlaylistInfo("00055", 340, ("00055",)),
            PlaylistInfo("00201", 129, ("00201",)),
        ],
    )


def _decide(titles, preferred, *, original=None, structure=None, prefer_runtime_cut=False):
    return select_movie_main_feature(
        titles,
        BARRY_RUNTIME_MIN,
        prefer_runtime_cut=prefer_runtime_cut,
        structure=_barry_structure() if structure is None else structure,
        preferred_audio_languages=parse_language_list(preferred),
        original_language=original,
    )


def _pair_structure(*playlists):
    return DiscStructure(
        source="bdmv",
        playlists=[PlaylistInfo(pid, seconds, clips) for pid, seconds, clips in playlists],
    )


# --- the ranking itself ------------------------------------------------------


@pytest.mark.parametrize(
    ("original", "preferred", "order"),
    [
        ("en", "spa,eng,deu", ("en", "es", "de")),
        ("ja", "spa,eng,deu", ("ja", "es", "en", "de")),
        (None, "spa,eng,deu", ("es", "en", "de")),
        ("de", "", ("de",)),
        (None, "", ()),
        ("en", " ENG , ger,deu", ("en", "de")),
    ],
)
def test_preference_order_puts_the_original_first_and_dedupes(original, preferred, order):
    assert language_preference_order(original, parse_language_list(preferred)) == order


def test_the_original_language_outranks_every_later_entry_together():
    order = ("ja", "es", "en", "de")

    assert variant_score(["ja"], order) == (1, 0, 0, 0)
    assert variant_score(["en", "es"], order) == (0, 1, 1, 0)
    assert variant_score(["ja"], order) > variant_score(["en", "es", "de"], order)
    # 639-2 forms and untagged streams score through normalize_language.
    assert variant_score(["jpn", None, "spa"], order) == (1, 1, 0, 0)


@pytest.mark.parametrize(("raw", "code"), [("en", "en"), ("JA", "ja"), ("cn", "zh"), ("xx", None)])
def test_tmdb_original_language_codes_normalize(raw, code):
    assert tmdb_language(raw) == code
    assert tmdb_language(None) is None


# --- BARRY LYNDON: English original, preference spa,eng,deu -------------------


@pytest.mark.parametrize("prefer_runtime_cut", [False, True])
def test_barry_lyndon_picks_the_international_copy_without_review(prefer_runtime_cut):
    """(en,es,de): en,en,fr,de,it,es,es,pt -> (1,1,1) beats en,en -> (1,0,0)."""
    titles = _barry_lyndon()

    decision = _decide(titles, "spa,eng,deu", original="en", prefer_runtime_cut=prefer_runtime_cut)

    assert decision.needs_review is False
    assert decision.review_reason is None
    assert decision.feature_index == 0
    assert decision.candidate_indices == [0]
    # The English-only copy is no longer a candidate: it is tagged like any other
    # non-feature title. It was already ripped (the decision is post-rip).
    assert decision.extra_indices == [1, 2, 3]
    mark_language_variants(titles)
    assert [t.language_variant_of for t in titles] == [None, 0, None, None]


@pytest.mark.parametrize("preferred", ["deu", "de", " DEU ,", "ger"])
def test_preference_alone_still_ranks(preferred):
    """No original language known: the household's list ranks on its own."""
    decision = _decide(_barry_lyndon(), preferred)

    assert decision.needs_review is False
    assert decision.feature_index == 0


@pytest.mark.parametrize("prefer_runtime_cut", [False, True])
def test_no_preference_and_no_original_holds_as_before(prefer_runtime_cut):
    """Neither side of the ranking known: today's behaviour, every group holds."""
    titles = _barry_lyndon()

    decision = _decide(titles, "", prefer_runtime_cut=prefer_runtime_cut)
    default = select_movie_main_feature(
        titles,
        BARRY_RUNTIME_MIN,
        prefer_runtime_cut=prefer_runtime_cut,
        structure=_barry_structure(),
    )

    assert decision.needs_review is True
    assert decision.feature_index is None
    assert decision.candidate_indices == [0, 1]
    assert decision.extra_indices == [2, 3]
    assert decision.review_reason == BARRY_VARIANT_REASON
    assert asdict(decision) == asdict(default)


@pytest.mark.parametrize("prefer_runtime_cut", [False, True])
@pytest.mark.parametrize(("original", "preferred"), [("en", ""), (None, "eng"), (None, "en,eng")])
def test_every_copy_scores_the_same_decides_as_if_no_variant(
    original, preferred, prefer_runtime_cut
):
    """Both copies carry English and nothing else is ranked: nothing at stake.

    Deciding as if the copies were not language variants. Two copies of one
    content share a runtime, which the selector treats as playlist obfuscation,
    so that decision is still the generic multi-candidate review (auto_curate
    included), never a silent pick.
    """
    titles = _barry_lyndon()

    decision = _decide(titles, preferred, original=original, prefer_runtime_cut=prefer_runtime_cut)
    without_map = select_movie_main_feature(
        titles, BARRY_RUNTIME_MIN, prefer_runtime_cut=prefer_runtime_cut
    )

    assert decision.review_reason == MULTI_REASON
    assert decision.candidate_indices == [0, 1]
    assert asdict(decision) == asdict(without_map)


def test_no_copy_carries_any_ranked_language_is_even():
    titles = _barry_lyndon()

    decision = _decide(titles, "jpn,kor")

    assert decision.review_reason == MULTI_REASON
    assert asdict(decision) == asdict(select_movie_main_feature(titles, BARRY_RUNTIME_MIN))


def test_a_picked_copy_does_not_hide_the_lost_playlist_note_on_a_later_review():
    """A variant resolved by ranking, a second distinct cut still asks."""
    titles = _barry_lyndon() + [_title(4, 12000, "00102", "1,7", ["en"])]
    structure = _barry_structure()
    structure.playlists += [
        PlaylistInfo("00102", 12000, ("00001", "00007")),
        PlaylistInfo("00200", 2580, ("00300",)),
    ]

    decision = _decide(titles, "spa,eng,deu", original="en", structure=structure)

    # The English-only copy lost to the international one; the extended cut
    # (no variant) stays a candidate beside the winner.
    assert decision.needs_review is True
    assert decision.candidate_indices == [0, 4]
    assert decision.extra_indices == [1, 2, 3]
    assert decision.review_reason == f"{MULTI_REASON} {LOST_NOTE}"


def test_a_picked_copy_lets_auto_curate_choose_between_distinct_cuts():
    titles = _barry_lyndon() + [_title(4, 12000, "00102", "1,7", ["en"])]
    structure = _barry_structure()
    structure.playlists.append(PlaylistInfo("00102", 12000, ("00001", "00007")))

    decision = _decide(
        titles, "spa,eng,deu", original="en", structure=structure, prefer_runtime_cut=True
    )

    assert decision.needs_review is False
    assert decision.feature_index == 0  # 185 min, nearer the runtime than 200 min
    assert decision.extra_indices == [1, 2, 3, 4]


# --- THE ANIMATRIX: Japanese original, preference spa,eng,deu -----------------

# Reconstructed from the brief's worked example, not read off the disc (SPEC-058
# records only the editions' track counts): the ten-track copy ends "ja,es,pt" and
# ranks (1,1,1,0) on (ja,es,en,de); the six-track copy ends "ja,ja" and ranks
# (1,1,0,0), i.e. Japanese and Spanish but no English.
ANIMATRIX_TEN_TRACK = ["en", "en", "fr", "it", "pl", "cs", "hu", "ja", "es", "pt"]
ANIMATRIX_SIX_TRACK = ["es", "fr", "it", "pt", "ja", "ja"]
ANIMATRIX_PAIRS = [(1, 12), (13, 22), (14, 23), (15, 24), (16, 25)]
ANIMATRIX_PAIRS += [(17, 26), (18, 27), (19, 28), (20, 29), (21, 30)]


def _animatrix():
    titles = []
    for n, (first, second) in enumerate(ANIMATRIX_PAIRS):
        seconds = 540 + 37 * n  # each short its own length, ~9 to ~15 min
        clip = str(400 + n)
        titles.append(_title(first, seconds, f"{first:05d}", clip, ANIMATRIX_TEN_TRACK))
        titles.append(_title(second, seconds, f"{second:05d}", clip, ANIMATRIX_SIX_TRACK))
    return sorted(titles, key=lambda t: t.index)


def test_animatrix_shorts_rank_the_ten_track_copy_first_and_stay_annotated():
    titles = _animatrix()
    order = language_preference_order("ja", parse_language_list("spa,eng,deu"))

    variants = mark_language_variants(titles)
    rankings = [rank_language_variant(v, order) for v in variants]

    assert [v.title_indices for v in variants] == ANIMATRIX_PAIRS
    assert {r.scores for r in rankings} == {((1, 1, 1, 0), (1, 1, 0, 0))}
    assert [r.winners for r in rankings] == [(first,) for first, _ in ANIMATRIX_PAIRS]
    assert not any(r.tied or r.even for r in rankings)
    of = {t.index: t.language_variant_of for t in titles}
    assert all(of[second] == first and of[first] is None for first, second in ANIMATRIX_PAIRS)


@pytest.mark.parametrize("prefer_runtime_cut", [False, True])
def test_animatrix_feature_length_pair_picks_the_ten_track_copy(prefer_runtime_cut):
    """The same audio shape on feature-length copies goes through the selector."""
    titles = [
        _title(0, 7200, "00010", "1,2", ANIMATRIX_SIX_TRACK),
        _title(1, 7200, "00011", "1,2", ANIMATRIX_TEN_TRACK),
    ]
    structure = _pair_structure(
        ("00010", 7200, ("00001", "00002")), ("00011", 7200, ("00001", "00002"))
    )

    decision = select_movie_main_feature(
        titles,
        120,
        structure=structure,
        prefer_runtime_cut=prefer_runtime_cut,
        preferred_audio_languages=parse_language_list("spa,eng,deu"),
        original_language="ja",
    )

    assert decision.needs_review is False
    assert decision.feature_index == 1
    assert decision.extra_indices == [0]


# --- a Japanese original: the original outranks Spanish ------------------------


def _ja_only_vs_en_es():
    titles = [
        _title(0, 7200, "00010", "1,2", ["en", "es"]),
        _title(1, 7200, "00011", "1,2", ["ja"]),
    ]
    structure = _pair_structure(
        ("00010", 7200, ("00001", "00002")), ("00011", 7200, ("00001", "00002"))
    )
    return titles, structure


def test_japanese_original_only_copy_beats_english_and_spanish():
    """(ja,es,en,de): ja -> (1,0,0,0) beats en,es -> (0,1,1,0). The principal's rule."""
    titles, structure = _ja_only_vs_en_es()

    decision = select_movie_main_feature(
        titles,
        120,
        structure=structure,
        preferred_audio_languages=parse_language_list("spa,eng,deu"),
        original_language="ja",
    )

    assert decision.needs_review is False
    assert decision.feature_index == 1


def test_without_the_original_the_household_list_picks_the_other_copy():
    """The same disc with no TMDB language: Spanish (first preference) wins."""
    titles, structure = _ja_only_vs_en_es()

    decision = select_movie_main_feature(
        titles,
        120,
        structure=structure,
        preferred_audio_languages=parse_language_list("spa,eng,deu"),
    )

    assert decision.feature_index == 0


# --- ties ----------------------------------------------------------------------


def test_two_copies_that_differ_only_outside_the_ranking_are_held():
    """Both ja,en,es, one adds fr: identical scores, different sets -> review.

    With two copies an identical score means every copy scores the same, so
    nothing ranked is at stake and the decision is the one the disc gets
    without the variant: two copies of one runtime, the generic review.
    """
    titles = [
        _title(0, 7200, "00010", "1,2", ["ja", "en", "es"]),
        _title(1, 7200, "00011", "1,2", ["ja", "en", "es", "fr"]),
    ]
    structure = _pair_structure(
        ("00010", 7200, ("00001", "00002")), ("00011", 7200, ("00001", "00002"))
    )

    for prefer_runtime_cut in (False, True):
        decision = select_movie_main_feature(
            titles,
            120,
            structure=structure,
            prefer_runtime_cut=prefer_runtime_cut,
            preferred_audio_languages=parse_language_list("spa,eng,deu"),
            original_language="ja",
        )
        assert decision.needs_review is True
        assert decision.feature_index is None
        assert decision.candidate_indices == [0, 1]
        assert decision.review_reason == MULTI_REASON


@pytest.mark.parametrize("prefer_runtime_cut", [False, True])
def test_a_tie_at_the_top_is_held_and_named(prefer_runtime_cut):
    """Two copies share the best score with different languages; a third loses."""
    titles = [
        _title(0, 7200, "00010", "1,2", ["ja", "es", "en", "fr"]),
        _title(1, 7200, "00011", "1,2", ["ja", "es", "en", "it", "it"]),
        _title(2, 7200, "00012", "1,2", ["ja"]),
        _title(3, 600, "00050", "50", ["en"]),
    ]
    structure = _pair_structure(
        ("00010", 7200, ("00001", "00002")),
        ("00011", 7200, ("00001", "00002")),
        ("00012", 7200, ("00001", "00002")),
        ("00050", 600, ("00050",)),
    )

    decision = select_movie_main_feature(
        titles,
        120,
        structure=structure,
        prefer_runtime_cut=prefer_runtime_cut,
        preferred_audio_languages=parse_language_list("spa,eng,deu"),
        original_language="ja",
    )

    assert decision.needs_review is True
    assert decision.feature_index is None
    # Nothing is dropped on a review: every candidate stays one.
    assert decision.candidate_indices == [0, 1, 2]
    assert decision.extra_indices == [3]
    assert decision.review_reason == (
        "This disc carries the same content in more than one language, and your language "
        "ranking (ja, es, en, de) cannot choose between title 0 (ja, es, en, fr) and "
        "title 1 (ja, es, en, it). Pick the copy to keep; nothing is discarded automatically."
    )


def test_top_copies_with_one_language_set_are_not_a_tie():
    """Two identical best copies beat a third; between themselves it is not a language choice."""
    variant = find_language_variants(
        [
            _title(0, 7200, "00010", "1,2", ["en", "de"]),
            _title(1, 7200, "00011", "1,2", ["de", "en"]),
            _title(2, 7200, "00012", "1,2", ["en"]),
        ]
    )[0]

    ranking = rank_language_variant(variant, ("en", "de"))

    assert (ranking.winners, ranking.losers) == ((0, 1), (2,))
    assert not ranking.tied and not ranking.even


def test_only_tied_groups_are_named_in_the_reason():
    """Two variant groups among candidates; the ranking settles one and not the other."""
    titles = [
        _title(0, 7200, "00010", "1,2", ["en", "de"]),
        _title(1, 7200, "00011", "1,2", ["en"]),
        _title(2, 8400, "00012", "1,3,2", ["ja", "de"]),
        _title(3, 8400, "00013", "1,3,2", ["ko", "de"]),
        _title(4, 8400, "00014", "1,3,2", ["en"]),
    ]
    structure = _pair_structure(
        ("00010", 7200, ("00001", "00002")),
        ("00011", 7200, ("00001", "00002")),
        ("00012", 8400, ("00001", "00003", "00002")),
        ("00013", 8400, ("00001", "00003", "00002")),
        ("00014", 8400, ("00001", "00003", "00002")),
    )

    decision = select_movie_main_feature(
        titles, 120, structure=structure, preferred_audio_languages=("deu",)
    )

    assert decision.candidate_indices == [0, 1, 2, 3, 4]
    assert decision.review_reason.endswith(
        "your language ranking (de) cannot choose between title 2 (ja, de) and "
        "title 3 (ko, de). Pick the copy to keep; nothing is discarded automatically."
    )


# --- discs without variant groups --------------------------------------------


@pytest.mark.parametrize(("original", "preferred"), [(None, ""), ("en", "deu"), ("ja", "")])
def test_disc_without_variant_groups_is_unchanged(original, preferred):
    """EYES_WIDE_SHUT / THE MATRIX RESURRECTIONS shape: no group, nothing changes."""
    titles = [
        _title(0, 9540, "00800", "1", ["en", "de", "fr"]),
        _title(1, 900, "00050", "50", ["en"]),
    ]
    structure = _pair_structure(("00800", 9540, ("00001",)), ("00050", 900, ("00050",)))

    assert find_language_variants(titles) == []
    decision = select_movie_main_feature(
        titles,
        159,
        structure=structure,
        preferred_audio_languages=parse_language_list(preferred),
        original_language=original,
    )
    assert asdict(decision) == asdict(select_movie_main_feature(titles, 159))
    assert decision.feature_index == 0


def test_original_language_is_ignored_without_the_disc_structure():
    """No playlist map, no variant evidence: the ranking never runs."""
    titles = _barry_lyndon()

    decision = select_movie_main_feature(
        titles,
        BARRY_RUNTIME_MIN,
        preferred_audio_languages=("deu",),
        original_language="en",
    )

    assert asdict(decision) == asdict(select_movie_main_feature(titles, BARRY_RUNTIME_MIN))


# --- JobManager wiring -------------------------------------------------------


async def _resolve_with(monkeypatch, job, titles, *, original=None, **config_fields):
    from app.services.job_manager import JobManager

    fields = {"auto_curate": True, "tmdb_api_key": None, "analyst_movie_min_duration": 80 * 60}
    config = SimpleNamespace(**(fields | config_fields))
    monkeypatch.setattr("app.services.config_service.get_config", AsyncMock(return_value=config))
    lookups = []

    def fake_language(movie_id, api_key):
        lookups.append((movie_id, api_key))
        return original

    monkeypatch.setattr("app.matcher.tmdb_client.fetch_movie_original_language", fake_language)
    monkeypatch.setattr("app.matcher.tmdb_client.fetch_movie_runtime", lambda *_: None)
    async with _unit_session_factory() as session:
        decision = await JobManager._resolve_movie_feature(None, job, titles, session)
    return decision, lookups


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({}, f"{VARIANT_REASON} {LOST_NOTE}"),
        ({"preferred_audio_languages": ""}, f"{VARIANT_REASON} {LOST_NOTE}"),
        ({"preferred_audio_languages": "fra"}, f"{MULTI_REASON} {LOST_NOTE}"),
        ({"preferred_audio_languages": object()}, f"{VARIANT_REASON} {LOST_NOTE}"),
    ],
)
async def test_resolver_reads_the_household_preference(monkeypatch, fields, reason):
    """The stored setting reaches the selector; a non-string value means no preference."""
    job, titles = await _seed_movie_job(with_rows=True)

    decision, lookups = await _resolve_with(monkeypatch, job, titles, **fields)

    assert decision.review_reason == reason
    assert decision.candidate_indices == [0, 1]
    assert lookups == []  # no TMDB id and no key: no lookup
    assert job.content_language is None


async def test_resolver_picks_by_preference_alone(monkeypatch):
    job, titles = await _seed_movie_job(with_rows=True)

    decision, _ = await _resolve_with(monkeypatch, job, titles, preferred_audio_languages="deu,eng")

    assert decision.needs_review is False
    assert decision.feature_index == 1  # the German copy


@pytest.mark.parametrize(
    ("original", "preferred", "feature", "stored"),
    [
        ("de", "", 1, "de"),  # a German film, no preference: the German copy
        ("en", "deu", 0, "en"),  # an English film for a German household: English first
        ("xx", "deu", 1, None),  # TMDB "no language": the preference alone decides
    ],
)
async def test_resolver_ranks_by_the_movies_original_language(
    monkeypatch, original, preferred, feature, stored
):
    """The TMDB original language is looked up, ranks first and is recorded on the job."""
    job, titles = await _seed_movie_job(with_rows=True)
    job.tmdb_id = 3175

    decision, lookups = await _resolve_with(
        monkeypatch,
        job,
        titles,
        original=original,
        tmdb_api_key="token",
        preferred_audio_languages=preferred,
    )

    assert lookups == [("3175", "token")]
    assert decision.needs_review is False
    assert decision.feature_index == feature
    assert job.content_language == stored


async def test_resolver_skips_the_language_lookup_without_a_structure(monkeypatch):
    """A job with no stored playlist map decides as before and never asks TMDB."""
    job, titles = await _seed_movie_job(with_rows=False)
    job.tmdb_id = 3175

    _, lookups = await _resolve_with(monkeypatch, job, titles, original="de", tmdb_api_key="token")

    assert lookups == []
    assert job.content_language is None


async def test_resolver_survives_a_failed_language_lookup(monkeypatch):
    job, titles = await _seed_movie_job(with_rows=True)
    job.tmdb_id = 3175

    def boom(*_):
        raise RuntimeError("TMDB down")

    from app.services.job_manager import JobManager

    config = SimpleNamespace(
        auto_curate=True,
        tmdb_api_key="token",
        analyst_movie_min_duration=80 * 60,
        preferred_audio_languages="",
    )
    monkeypatch.setattr("app.services.config_service.get_config", AsyncMock(return_value=config))
    monkeypatch.setattr("app.matcher.tmdb_client.fetch_movie_original_language", boom)
    monkeypatch.setattr("app.matcher.tmdb_client.fetch_movie_runtime", lambda *_: None)
    async with _unit_session_factory() as session:
        decision = await JobManager._resolve_movie_feature(None, job, titles, session)

    assert decision.review_reason == f"{VARIANT_REASON} {LOST_NOTE}"
    assert job.content_language is None
