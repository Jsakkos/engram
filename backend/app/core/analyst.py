"""Analyst - Disc Identification and Classification Engine.

Analyzes disc structure to determine content type (TV/Movie) using heuristics,
optionally enhanced by TMDB lookup signals.
"""

import itertools
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.core.disc_structure import (
    DiscStructure,
    LanguageVariant,
    PlaylistInfo,
    coverage_gaps,
    find_language_variants,
)
from app.core.languages import normalize_language
from app.models.disc_job import ContentType

logger = logging.getLogger(__name__)

# Generic Windows/disc placeholder volume labels that carry no meaningful title information.
# Normalized form: uppercased with non-alphanumerics removed. (_parse_volume_label
# strips only underscores/spaces; _is_generic_disc_name strips all punctuation so it
# also matches DINFO names like "Blu-ray disc".)
_GENERIC_VOLUME_LABELS: frozenset[str] = frozenset(
    {
        "LOGICALVOLUMEID",
        "VIDEOTS",
        "BDMV",
        "DISC",
        "DVD",
        "DVDVIDEO",
        "DVDVOLUME",
        "DVDDISC",
        "BDROM",
        "BLURAYDISC",
        "BLURAY",
        "BD",
        "NOLABEL",
        "UNTITLED",
        "VOLUME",
        "NEWVOLUME",
    }
)

# Studio name prefixes commonly found on disc volume labels.
# Stripped before title parsing to avoid TMDB matching the studio name instead.
_STUDIO_PREFIXES: tuple[str, ...] = (
    "MARVEL_STUDIOS_",
    "WARNER_BROS_",
    "WARNER_BROTHERS_",
    "UNIVERSAL_",
    "PARAMOUNT_",
    "DISNEY_",
    "20TH_CENTURY_",
    "TWENTIETH_CENTURY_",
    "COLUMBIA_",
    "LIONSGATE_",
    "MGM_",
    "DREAMWORKS_",
    "NEW_LINE_",
    "TOUCHSTONE_",
    "MIRAMAX_",
)


def _title_tokens(s: str) -> set[str]:
    """Tokenize a title into lowercased words, dropping punctuation and 1-char tokens."""
    return {w.lower() for w in re.sub(r"[^\w\s]", "", s).split() if len(w) > 1}


def _collapsed(s: str) -> str:
    """Lowercase a title with all non-alphanumeric characters removed.

    Lets us recognize that a separator-less volume label and a spaced title are
    the same name: "Breakingbad" and "Breaking Bad" both collapse to "breakingbad".
    """
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _is_generic_disc_name(name: str) -> bool:
    """True if a DINFO disc name is a generic placeholder (e.g. 'Blu-ray disc')."""
    return re.sub(r"[^A-Z0-9]", "", name.upper()) in _GENERIC_VOLUME_LABELS


def _names_are_similar(a: str, b: str, threshold: float = 0.5) -> bool:
    """Return True if two title strings refer to the same title.

    Three acceptance paths:
      1. Word-token Jaccard >= threshold (handles punctuation / word-order noise).
      2. Whitespace/punctuation-insensitive equality (handles a separator-less
         volume label vs. a spaced title, e.g. "Breakingbad" == "Breaking Bad").
      3. Initialism/abbreviation match (e.g. "DS9" for "Deep Space Nine"); see _abbreviation_matches.

    Path 2 is conservative: it only matches names that are identical once spacing
    and punctuation are removed, so it never makes unrelated titles match
    ("breakingbad" != "friends").
    """
    a_tok, b_tok = _title_tokens(a), _title_tokens(b)
    if not a_tok or not b_tok:
        return True  # Can't compare — allow override
    if len(a_tok & b_tok) / len(a_tok | b_tok) >= threshold:
        return True
    a_collapsed, b_collapsed = _collapsed(a), _collapsed(b)
    if a_collapsed and a_collapsed == b_collapsed:
        return True
    # Abbreviation / initialism path (e.g. "DS9" <-> "Deep Space Nine").
    return _abbreviation_matches(a, b) or _abbreviation_matches(b, a)


_NUMBER_WORDS: dict[str, str] = {  # 1-10; sufficient for fan-style abbreviations
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
}
_ACRONYM_STOPWORDS: frozenset[str] = frozenset({"of", "and", "a", "an"})


# Trailing annotation tokens users append to a finished rip's label
# (e.g. "DS9S3D2 ok"). Stripped trailing-only in _parse_volume_label so the
# show name still corroborates against TMDB; an unlisted token is caught by the
# rip-first reidentify gate instead, so this list only needs the common ones.
# Deliberately excludes dictionary words that are plausibly a real trailing
# title token (e.g. "Final", "Copy") — those rely on the identity_unconfirmed
# gate rather than risk mangling a legitimate name like "The Final".
_LABEL_JUNK_TOKENS: frozenset[str] = frozenset({"OK", "DONE", "RIP", "RIPPED", "BACKUP", "BAK"})


def _abbreviation_matches(label: str, full_name: str) -> bool:
    """True if ``label`` is an initialism/abbreviation of ``full_name``.

    Handles fan-style abbreviations like "DS9" for "Deep Space Nine" (the
    number-word "Nine" maps to the digit "9"), including dropping a franchise
    prefix before a colon ("Star Trek: Deep Space Nine" -> also tries
    "Deep Space Nine").

    Conservative guards prevent false positives: ``label`` must be
    abbreviation-shaped (2-5 alphanumerics, and either contains a digit or has
    no vowels), and the acronym must derive from >= 2 significant words.
    """
    cand = _collapsed(label)
    if not (
        1 < len(cand) <= 5
        and (any(c.isdigit() for c in cand) or not any(v in cand for v in "aeiou"))
    ):
        return False
    if not any(c.isalpha() for c in cand):
        return False  # pure-digit labels are not initialisms

    variants = [full_name]
    if ":" in full_name:
        variants.append(full_name.split(":", 1)[1])

    for variant in variants:
        words = [
            w
            for w in re.sub(r"[^\w\s]", " ", variant).lower().split()
            if w and w not in _ACRONYM_STOPWORDS
        ]
        if len(words) < 2:
            continue
        letter_acronym = "".join(w[0] for w in words)
        digit_acronym = "".join(_NUMBER_WORDS.get(w, w[0]) for w in words)
        if cand in (letter_acronym, digit_acronym):
            return True
    return False


def _uncorroborated_review_reason(detected_name: str | None, tmdb_signal) -> str:
    """Build a review reason for a TMDB identity that lacks on-disc corroboration."""
    tid = f" (TMDB #{tmdb_signal.tmdb_id})" if tmdb_signal.tmdb_id else ""
    return (
        f"Couldn't confirm disc '{detected_name or 'the disc'}' is "
        f"'{tmdb_signal.tmdb_name}'{tid}. Confirm or correct the title."
    )


def _matches_expected_runtime(duration_seconds: int, expected_runtimes_min: list[int]) -> bool:
    """True if a title duration matches a legitimate expected episode runtime.

    Matches a single expected runtime, or the sum of two consecutive expected
    runtimes (a two-parter carried as one title), within ±max(5 min, 15%).
    Zero / missing runtimes are ignored; an empty effective list returns False
    so callers fall back to the duration-sum heuristic.
    Expected runtimes are assumed to be in TMDB episode order, so the two-parter
    check only sums adjacent runtimes.
    """
    runtimes = [r for r in expected_runtimes_min if r and r > 0]
    if not runtimes:
        return False
    actual_min = duration_seconds / 60.0

    def _close(expected: float) -> bool:
        return abs(actual_min - expected) <= max(5.0, 0.15 * expected)

    if any(_close(r) for r in runtimes):
        return True
    for i in range(len(runtimes) - 1):
        if _close(runtimes[i] + runtimes[i + 1]):
            return True
    return False


# Play-All by runtime sum (#634). On the reported DVDs the Play-All matched its
# episodes to the second and within 0.01% of bytes. MakeMKV truncates each
# H:MM:SS, so an exact sum of N parts can be off by at most N + 1 seconds; the
# DS9 S1D1 pilot is 4 s off the sum of the two episodes beside it, a real
# coincidence this tolerance has to reject.
_SUM_SIZE_TOLERANCE = 0.02
# Episode-length titles tried as parts (2^12 subsets); larger discs skip the check
_MAX_SUM_PARTS = 12


def _parse_segment_map(segment_map: str) -> frozenset[int]:
    """Parse a MakeMKV segment map ("1,2,3" or "1-3,4") into a set of numbers.

    Returns an empty set when the map is missing or malformed.
    """
    numbers: set[int] = set()
    for part in segment_map.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                lo, hi = part.split("-", 1)
                numbers.update(range(int(lo), int(hi) + 1))
            else:
                numbers.add(int(part))
        except ValueError:
            return frozenset()
    return frozenset(numbers)


def _content_key(t: "TitleInfo") -> tuple:
    """Identify a title's content so the same episode listed twice counts once.

    Blu-ray titles key on their clip set (an .mpls and the bare .m2ts it plays
    share one); otherwise identical runtime and exact byte size; otherwise the
    title stands alone.
    """
    if t.source_filename.lower().endswith((".mpls", ".m2ts")):
        clips = _parse_segment_map(t.segment_map)
        if clips:
            return ("clips", clips)
    if t.size_bytes:
        return ("size", t.duration_seconds, t.size_bytes)
    return ("title", t.index)


@dataclass(frozen=True)
class DuplicateTitle:
    """A title holding the same video as another one, which is ripped instead."""

    index: int
    kept_index: int
    reason: str


def find_duplicate_titles(
    titles: "list[TitleInfo]",
    *,
    exclude: set[int] | None = None,
    prefer: set[int] | None = None,
) -> list[DuplicateTitle]:
    """Titles that repeat another title's video, so the disc rips it once (#975).

    Same content means :func:`_content_key`: the same clip set (an .mpls and the
    bare .m2ts it plays), else the same runtime and exact byte size. A cut with
    clips of its own (a commentary version) is a different key and stays.

    One copy of each group is kept: a ``prefer``red index (TheDiscDB names it),
    then the most chapters (the playlist, which carries the episode's chapter
    marks), then a playlist over a bare clip, then the lowest index.
    """
    exclude = exclude or set()
    prefer = prefer or set()
    groups: dict[tuple, list[TitleInfo]] = {}
    for t in titles:
        if t.index in exclude:
            continue
        key = _content_key(t)
        if key[0] != "title":
            groups.setdefault(key, []).append(t)

    duplicates: list[DuplicateTitle] = []
    for key, group in groups.items():
        if len(group) < 2:
            continue
        kept = max(
            group,
            key=lambda t: (
                t.index in prefer,
                t.chapter_count,
                t.source_filename.lower().endswith(".mpls"),
                -t.index,
            ),
        )
        evidence = "the same clips" if key[0] == "clips" else "the same length and size"
        for t in sorted(group, key=lambda t: t.index):
            if t is kept:
                continue
            duplicates.append(
                DuplicateTitle(
                    index=t.index,
                    kept_index=kept.index,
                    reason=(
                        f"Duplicate of title {kept.index} ({evidence}); "
                        f"title {kept.index} is ripped instead"
                    ),
                )
            )
    return sorted(duplicates, key=lambda d: d.index)


@dataclass
class TitleInfo:
    """Information about a single title on a disc."""

    index: int
    duration_seconds: int
    size_bytes: int
    chapter_count: int
    name: str = ""
    video_resolution: str = ""
    source_filename: str = ""  # e.g., "00001.m2ts" (MakeMKV TINFO attr 16)
    segment_count: int = 0  # MakeMKV TINFO attr 25
    segment_map: str = ""  # e.g., "1,2,3" (MakeMKV TINFO attr 26)
    disc_title: str = ""  # e.g., "Show - Season 3_t00.mkv" (MakeMKV TINFO attr 27)
    # Normalized language per audio / subtitle stream, in stream order (SINFO attr 3).
    # None marks an untagged stream. Describes the DISC: MakeMKV's language
    # preferences may leave streams out of the rip (issue #241).
    audio_languages: list[str | None] = field(default_factory=list)
    subtitle_languages: list[str | None] = field(default_factory=list)
    # The disc playlist (BDMV/PLAYLIST/NNNNN.mpls stem) this title IS, read from
    # the disc's own structure (SPEC-058); "" when unknown. Evidence only.
    playlist_id: str = ""
    # Title index of the first title carrying this same content in another
    # audio language (SPEC-058); None when this title is not such a copy.
    language_variant_of: int | None = None


@dataclass
class DiscAnalysisResult:
    """Result of analyzing a disc's content."""

    content_type: ContentType
    titles: list[TitleInfo] = field(default_factory=list)
    detected_name: str | None = None
    detected_season: int | None = None
    confidence: float = 0.0
    needs_review: bool = False
    review_reason: str | None = None
    tmdb_id: int | None = None
    tmdb_name: str | None = None
    classification_source: str = "heuristic"
    play_all_title_indices: list[int] = field(default_factory=list)
    is_ambiguous_movie: bool = False
    # TV identity found on TMDB but not corroborated by the on-disc label — a
    # best-guess identity the user confirms later. Routes the job to the
    # rip-first reidentify gate (walk-away) instead of a pre-rip park. Set only
    # at the two _uncorroborated_review_reason sites below.
    identity_unconfirmed: bool = False


# Main-feature selection tuning. A movie disc only needs review when 2+ titles
# genuinely qualify as the feature (alternate versions / obfuscation); long bonus
# tracks must not be mistaken for the feature.
MOVIE_MIN_FEATURE_DURATION = 80 * 60  # floor (seconds) for a title to be feature-eligible
MOVIE_RUNTIME_TOLERANCE_MIN = 10  # minutes a title may fall short of the TMDB runtime
MOVIE_EXTENDED_ALLOWANCE_MIN = 45  # minutes a title may exceed runtime (extended/director's cut)
MOVIE_FALLBACK_PROXIMITY = 0.75  # no-runtime: candidate if >= 75% of the longest eligible title
MOVIE_CANDIDATE_BITRATE_FLOOR = 0.4  # drop candidates below 40% of the top candidate's bitrate
MOVIE_DISTINCT_CUT_SECONDS = 60  # cuts closer than this are obfuscation, never auto-picked


@dataclass
class MainFeatureDecision:
    """Outcome of choosing the main feature among a movie disc's titles."""

    feature_index: int | None
    extra_indices: list[int] = field(default_factory=list)
    candidate_indices: list[int] = field(default_factory=list)
    needs_review: bool = False
    review_reason: str | None = None
    # No title is long enough to be this movie: most likely a bonus disc that
    # identified as the film (#813). Nothing is tagged as an extra, so the
    # reviewer can still select a feature or file the whole disc as extras.
    no_feature: bool = False


def _bitrate(title: TitleInfo) -> float:
    """Bytes per second — a proxy for video quality used to tell features from docs."""
    if not title.duration_seconds:
        return 0.0
    return (title.size_bytes or 0) / title.duration_seconds


def select_movie_main_feature(
    titles: list[TitleInfo],
    runtime_minutes: int | None,
    *,
    min_feature_duration: int = MOVIE_MIN_FEATURE_DURATION,
    prefer_runtime_cut: bool = False,
    structure: DiscStructure | None = None,
    scanned_titles: Sequence[TitleInfo] | None = None,
    preferred_audio_languages: Sequence[str] = (),
    original_language: str | None = None,
) -> MainFeatureDecision:
    """Pick the main feature among a movie disc's titles.

    Uses the movie's TMDB runtime when available to identify the feature, falling
    back to duration proximity. A low-bitrate filter rejects long documentaries
    that happen to sit near the runtime. Review is only required when 2+ titles
    remain plausible features (theatrical vs. extended cut, or copy-protection
    playlist duplication); everything else is tagged as an extra.

    ``prefer_runtime_cut`` (``auto_curate``, SPEC-056): among DISTINCT cuts,
    pick the one nearest the TMDB runtime instead of asking. Obfuscation
    playlists (cuts within ``MOVIE_DISTINCT_CUT_SECONDS``), a tie, or no
    runtime still go to review.

    ``structure`` is the disc's own playlist map (SPEC-058), ``None`` when it
    was not read; ``None`` gives exactly the decision this function made before
    the map existed. With a map, two consequences, both evidence only:

    * candidates that are one content in different audio languages are ranked
      by :func:`rank_language_variant` against the title's ``original_language``
      (TMDB) followed by ``preferred_audio_languages`` (the household's codes in
      preference order, already parsed by ``parse_language_list``). A strictly
      best copy wins without review; copies tied at the top with different
      languages go to review (before any feature is returned,
      ``prefer_runtime_cut`` included); copies that all rank the same decide as
      if they were not variants. With neither an original language nor a
      preference, every group goes to review, the decision before the ranking;
    * a review reason gains a note naming content playlists no scanned title
      accounts for (a possibly lost title). ``scanned_titles`` are every title
      the scan listed, ripped or not (defaults to ``titles``), so a bonus track
      skipped before the rip is not mistaken for a lost one.
    """
    decision = _select_movie_main_feature(
        titles,
        runtime_minutes,
        min_feature_duration=min_feature_duration,
        prefer_runtime_cut=prefer_runtime_cut,
        check_language_variants=structure is not None,
        preferred_audio_languages=tuple(preferred_audio_languages),
        original_language=original_language,
    )
    if structure is not None and decision.needs_review and decision.review_reason:
        gaps = coverage_gaps(structure, titles if scanned_titles is None else scanned_titles)
        if gaps:
            decision.review_reason = f"{decision.review_reason} {_lost_playlist_warning(gaps)}"
    return decision


def _lost_playlist_warning(gaps: Sequence[PlaylistInfo]) -> str:
    """The review-reason note for content playlists no title accounts for."""
    listed = ", ".join(f"{p.playlist_id} ({p.duration_seconds // 60} min)" for p in gaps)
    return (
        f"The disc has playlist(s) {listed} with no ripped track — "
        "check for a lost title before filing."
    )


def language_preference_order(
    original_language: str | None, preferred: Sequence[str]
) -> tuple[str, ...]:
    """The ranking a language variant is judged by: the original language, then the household's.

    Codes are normalized (``deu`` and ``ger`` both become ``de``) and deduplicated
    keeping the first position, so an English film with ``spa,eng,deu`` ranks
    ``(en, es, de)``. Empty when neither is known.
    """
    order: list[str] = []
    for code in (original_language, *preferred):
        normalized = normalize_language(code)
        if normalized and normalized not in order:
            order.append(normalized)
    return tuple(order)


def _member_languages(member: Sequence[str | None]) -> frozenset[str]:
    return frozenset(n for n in (normalize_language(lang) for lang in member) if n)


def variant_score(member: Sequence[str | None], order: Sequence[str]) -> tuple[int, ...]:
    """One copy's score: 1 per entry of ``order`` it carries, compared lexicographically.

    The first entry outweighs every later one together: a Japanese film's
    ``ja``-only copy (1,0,0,0) beats an ``en,es`` copy (0,1,1,0).
    """
    carried = _member_languages(member)
    return tuple(1 if code in carried else 0 for code in order)


@dataclass(frozen=True)
class VariantRanking:
    """A language variant group judged by a language order (SPEC-058 §8a).

    Exactly one of three outcomes:

    * ``even``: every copy scores the same; nothing in the order is at stake.
    * ``tied``: two or more copies share the top score but carry different
      languages; only the reviewer can choose.
    * otherwise ``winners`` (the top-scoring copies, all carrying the same
      languages) beat ``losers``.
    """

    variant: LanguageVariant
    scores: tuple[tuple[int, ...], ...]
    winners: tuple[int, ...]
    losers: tuple[int, ...]
    even: bool
    tied: bool


def rank_language_variant(variant: LanguageVariant, order: Sequence[str]) -> VariantRanking:
    """Rank a variant group's copies by ``order`` (see :func:`language_preference_order`)."""
    scores = tuple(variant_score(member, order) for member in variant.languages)
    best = max(scores)
    top = [i for i, score in enumerate(scores) if score == best]
    even = len(top) == len(scores)
    tied = not even and len({_member_languages(variant.languages[i]) for i in top}) > 1
    winners = tuple(variant.title_indices[i] for i in top)
    losers = () if even or tied else tuple(i for i in variant.title_indices if i not in winners)
    return VariantRanking(variant, scores, winners, losers, even, tied)


def _variant_languages(variants: Sequence[LanguageVariant]) -> list[str]:
    """Every audio language the groups carry, in first-seen order."""
    languages: list[str] = []
    for variant in variants:
        for member in variant.languages:
            for lang in member:
                if lang and lang not in languages:
                    languages.append(lang)
    return languages


def _member_label(languages: Sequence[str | None]) -> str:
    distinct: list[str] = []
    for lang in languages:
        if lang and lang not in distinct:
            distinct.append(lang)
    return ", ".join(distinct) or "untagged audio"


def _candidate_review(
    titles: list[TitleInfo], candidates: list[TitleInfo], reason: str
) -> MainFeatureDecision:
    """Every candidate stays a candidate and only non-candidates are extras."""
    candidate_indices = [t.index for t in candidates]
    return MainFeatureDecision(
        feature_index=None,
        extra_indices=[t.index for t in titles if t.index not in candidate_indices],
        candidate_indices=candidate_indices,
        needs_review=True,
        review_reason=reason,
    )


def _language_variant_review(
    titles: list[TitleInfo],
    candidates: list[TitleInfo],
    variants: list[LanguageVariant],
) -> MainFeatureDecision:
    """Review for feature candidates that differ only by audio language, with no ranking.

    The decision when neither the title's original language nor a household
    preference is known. Same shape as the multi-candidate review: nothing is
    dropped.
    """
    reason = (
        "This disc carries the same content in more than one language "
        f"({', '.join(_variant_languages(variants))}). Pick the copy to keep; "
        "nothing is discarded automatically."
    )
    return _candidate_review(titles, candidates, reason)


def _language_tie_review(
    titles: list[TitleInfo],
    candidates: list[TitleInfo],
    ties: list[VariantRanking],
    order: Sequence[str],
) -> MainFeatureDecision:
    """Review for copies the language ranking cannot separate; the reason names the tie."""
    clauses = []
    for ranking in ties:
        by_index = dict(zip(ranking.variant.title_indices, ranking.variant.languages, strict=True))
        clauses.append(
            " and ".join(f"title {i} ({_member_label(by_index[i])})" for i in ranking.winners)
        )
    reason = (
        "This disc carries the same content in more than one language, and your language "
        f"ranking ({', '.join(order)}) cannot choose between {'; between '.join(clauses)}. "
        "Pick the copy to keep; nothing is discarded automatically."
    )
    return _candidate_review(titles, candidates, reason)


def mark_language_variants(titles: Sequence[TitleInfo]) -> list[LanguageVariant]:
    """Set ``language_variant_of`` on every title that copies another's content.

    Each variant group's lowest title index is the reference (left ``None``);
    the other members point at it. Titles outside a group are reset to ``None``.
    Returns the groups. Annotation only: no title is selected or dropped.
    """
    variants = find_language_variants(titles)
    first_of: dict[int, int] = {}
    for variant in variants:
        for index in variant.title_indices[1:]:
            first_of[index] = variant.title_indices[0]
    for t in titles:
        t.language_variant_of = first_of.get(t.index)
    return variants


def _select_movie_main_feature(
    titles: list[TitleInfo],
    runtime_minutes: int | None,
    *,
    min_feature_duration: int,
    prefer_runtime_cut: bool,
    check_language_variants: bool,
    preferred_audio_languages: tuple[str, ...] = (),
    original_language: str | None = None,
) -> MainFeatureDecision:
    """The feature choice itself; see :func:`select_movie_main_feature`."""
    if not titles:
        return MainFeatureDecision(feature_index=None)

    eligible = [t for t in titles if (t.duration_seconds or 0) >= min_feature_duration]

    # No title clears the feature floor: pick the longest and move on (no review),
    # unless the movie's runtime says even the longest is far too short to be it.
    # That is a bonus disc carrying the film's TMDB id: filing its longest
    # featurette as the movie collides with (or, worse, stands in for) the real
    # one (#813). A short film whose runtime fits is still its own feature.
    if not eligible:
        feature = max(titles, key=lambda t: t.duration_seconds or 0)
        longest = feature.duration_seconds or 0
        if runtime_minutes and longest < (runtime_minutes - MOVIE_RUNTIME_TOLERANCE_MIN) * 60:
            return MainFeatureDecision(
                feature_index=None,
                candidate_indices=[t.index for t in titles],
                needs_review=True,
                no_feature=True,
                review_reason=(
                    f"No title is long enough to be the movie (longest {longest // 60} min, "
                    f"the movie runs {runtime_minutes} min). This looks like a bonus disc: "
                    "file every title as an extra, or select the feature if it is here."
                ),
            )
        return _single_feature(titles, feature)

    if runtime_minutes and runtime_minutes > 0:
        low = (runtime_minutes - MOVIE_RUNTIME_TOLERANCE_MIN) * 60
        high = (runtime_minutes + MOVIE_EXTENDED_ALLOWANCE_MIN) * 60
        candidates = [t for t in eligible if low <= t.duration_seconds <= high]
        if not candidates:
            # Runtime wildly off (e.g. wrong TMDB id) — ignore it and use duration.
            candidates = _proximity_candidates(eligible)
    else:
        candidates = _proximity_candidates(eligible)

    candidates = _filter_by_bitrate(candidates)
    if not candidates:
        candidates = [max(eligible, key=lambda t: t.duration_seconds or 0)]

    if len(candidates) == 1:
        return _single_feature(titles, candidates[0])

    # SPEC-058 §8a: only with the disc's structure read, so a disc without it
    # keeps today's decision. Same-language twins form no variant (C6). Each
    # variant group is ranked by the original language then the household's:
    # a tie at the top holds the disc, a strictly best copy drops the others
    # from the candidates, an even group decides as if it were not there (its
    # titles stay annotated through mark_language_variants either way).
    if check_language_variants:
        variants = find_language_variants(candidates)
        order = language_preference_order(original_language, preferred_audio_languages)
        if variants and not order:
            return _language_variant_review(titles, candidates, variants)
        rankings = [rank_language_variant(v, order) for v in variants]
        ties = [r for r in rankings if r.tied]
        if ties:
            return _language_tie_review(titles, candidates, ties, order)
        losers = {index for r in rankings for index in r.losers}
        if losers:
            candidates = [t for t in candidates if t.index not in losers]
            if len(candidates) == 1:
                return _single_feature(titles, candidates[0])

    if prefer_runtime_cut and runtime_minutes and runtime_minutes > 0:
        picked = _closest_distinct_cut(candidates, runtime_minutes)
        if picked is not None:
            return _single_feature(titles, picked)

    candidate_indices = [t.index for t in candidates]
    extras = [t.index for t in titles if t.index not in candidate_indices]
    return MainFeatureDecision(
        feature_index=None,
        extra_indices=extras,
        candidate_indices=candidate_indices,
        needs_review=True,
        review_reason=(
            "Multiple feature-length titles found. "
            "Please select the correct version (theatrical, extended, etc.)."
        ),
    )


def find_movie_extras_before_rip(
    titles: list[tuple[int, int]],
    *,
    min_feature_duration: int = MOVIE_MIN_FEATURE_DURATION,
    main_movie_indices: set[int] | None = None,
) -> dict[int, str]:
    """Titles on a movie disc that cannot be the feature, safe to skip before ripping.

    ``titles`` are ``(title_index, duration_seconds)`` pairs; returns
    ``{title_index: reason}``. Deliberately narrower than
    :func:`select_movie_main_feature`, which sees the ripped files' real sizes:
    a title is skipped here only when no post-rip resolution could pick it.

    * **TheDiscDB:** when the disc's mappings tag a ``MainMovie`` that is on this
      disc, everything else goes (the same signal ``_resolve_multi_title_movie``
      trusts without review).
    * **Duration:** otherwise, only titles under the feature floor, and only when
      some title clears it. ``select_movie_main_feature`` never picks a
      sub-floor title while an eligible one exists, so alternate cuts and
      obfuscation playlists (all feature length) are always kept. A disc with
      nothing over the floor (a short film) is left whole for the post-rip pick.
    """
    present = {index for index, _ in titles}
    tagged = (main_movie_indices or set()) & present
    if tagged:
        return {
            index: "Not TheDiscDB's main feature for this disc"
            for index, _ in titles
            if index not in tagged
        }

    if not any((seconds or 0) >= min_feature_duration for _, seconds in titles):
        return {}
    floor_min = min_feature_duration // 60
    return {
        index: (
            f"Bonus track ({(seconds or 0) // 60}m): shorter than the {floor_min}m "
            f"minimum for a main feature"
        )
        for index, seconds in titles
        if (seconds or 0) < min_feature_duration
    }


def _single_feature(titles: list[TitleInfo], feature: TitleInfo) -> MainFeatureDecision:
    """Build a no-review decision with one feature and everything else as extras."""
    return MainFeatureDecision(
        feature_index=feature.index,
        extra_indices=[t.index for t in titles if t.index != feature.index],
        candidate_indices=[feature.index],
    )


def _proximity_candidates(eligible: list[TitleInfo]) -> list[TitleInfo]:
    """Feature candidates by duration proximity to the longest eligible title."""
    longest = max(eligible, key=lambda t: t.duration_seconds or 0)
    threshold = longest.duration_seconds * MOVIE_FALLBACK_PROXIMITY
    return [t for t in eligible if (t.duration_seconds or 0) >= threshold]


def _filter_by_bitrate(candidates: list[TitleInfo]) -> list[TitleInfo]:
    """Drop candidates whose bitrate is far below the best — likely low-quality docs."""
    if len(candidates) <= 1:
        return candidates
    top = max(_bitrate(t) for t in candidates)
    if top <= 0:
        return candidates
    return [t for t in candidates if _bitrate(t) >= top * MOVIE_CANDIDATE_BITRATE_FLOOR]


def _closest_distinct_cut(candidates: list[TitleInfo], runtime_minutes: int) -> TitleInfo | None:
    """The cut nearest the TMDB runtime, or None when the choice is not safe.

    None when two candidates are within MOVIE_DISTINCT_CUT_SECONDS of each other
    (playlist obfuscation) or two are equally near the runtime.
    """
    durations = sorted(t.duration_seconds or 0 for t in candidates)
    if any(b - a <= MOVIE_DISTINCT_CUT_SECONDS for a, b in itertools.pairwise(durations)):
        return None
    target = runtime_minutes * 60
    ranked = sorted(candidates, key=lambda t: abs((t.duration_seconds or 0) - target))
    if abs((ranked[0].duration_seconds or 0) - target) == abs(
        (ranked[1].duration_seconds or 0) - target
    ):
        return None
    return ranked[0]


class DiscAnalyst:
    """Analyzes disc structure to classify content type."""

    def __init__(self, config=None):
        """Initialize analyst with optional configuration.

        Args:
            config: AppConfig instance. If None, loads from database.
        """
        self._config = config

    def _get_config(self):
        """Get config, loading from database if not provided."""
        if self._config is None:
            from app.services.config_service import get_config_sync

            self._config = get_config_sync()
        return self._config

    def set_config(self, config) -> None:
        """Set config from an async caller to avoid blocking get_config_sync()."""
        self._config = config

    def analyze(
        self,
        titles: list[TitleInfo],
        volume_label: str = "",
        tmdb_signal=None,
        disc_title: str | None = None,
        expected_episode_runtimes: list[int] | None = None,
    ) -> DiscAnalysisResult:
        """Analyze a list of titles to determine content type.

        Args:
            titles: List of title information from MakeMKV
            volume_label: The disc's volume label (e.g., "THE_OFFICE_S1")
            tmdb_signal: Optional TmdbSignal from TMDB lookup
            disc_title: Parsed MakeMKV DINFO disc title, when available. Used as the
                base display name (preferred over the volume-label parse) and as an
                additional signal that corroborates the authoritative TMDB name.
            expected_episode_runtimes: Optional list of expected episode runtimes in
                minutes (from TMDB). When provided, titles whose duration matches a
                legitimate episode runtime are excluded from Play-All detection.

        Returns:
            Analysis result with content type and confidence
        """
        logger.info(f"Analyzing disc: '{volume_label}' with {len(titles)} titles")
        if tmdb_signal:
            logger.info(f"TMDB signal: {tmdb_signal}")

        if not titles:
            return DiscAnalysisResult(
                content_type=ContentType.UNKNOWN,
                titles=[],
                needs_review=True,
                review_reason="No titles found on disc",
            )

        # Log title durations for debugging
        durations_str = ", ".join([f"{t.duration_seconds // 60}min" for t in titles[:10]])
        if len(titles) > 10:
            durations_str += f", ... ({len(titles) - 10} more)"
        logger.info(f"Title durations: {durations_str}")

        # Try to extract show name, season, and disc from volume label
        label_name, detected_season, detected_disc = self._parse_volume_label(volume_label)

        # Base display name: prefer the MakeMKV DINFO disc title (human-readable,
        # properly spaced) over the filesystem-constrained volume-label parse.
        detected_name = disc_title or label_name

        # If we found a season pattern (S01D02), it's very likely a TV show
        is_likely_tv = detected_season is not None
        if is_likely_tv:
            logger.info(f"Volume label indicates TV (season {detected_season})")

        # TMDB is the authoritative name source, but only adopt it when an on-disc
        # signal corroborates it: the volume-label name OR the DINFO disc title,
        # compared whitespace-insensitively so a separator-less label like
        # "Breakingbad" still corroborates "Breaking Bad". This keeps a wrong TMDB
        # match from silently overriding while letting a right one through.
        effective_name = detected_name
        if tmdb_signal and tmdb_signal.tmdb_name:
            tmdb_name = tmdb_signal.tmdb_name
            # A TMDB *movie* match cannot name a disc the label says is TV: movies
            # and shows live in different TMDB namespaces, so a fuzzy movie hit
            # (e.g. "Two Madmen" for the spaceless label "Madmen") is noise, not
            # corroboration. Keep the on-disc name rather than the foreign one.
            namespace_conflict = is_likely_tv and tmdb_signal.content_type == ContentType.MOVIE
            corroborated = not namespace_conflict and (
                detected_name is None
                or (label_name is not None and _names_are_similar(label_name, tmdb_name))
                or (disc_title is not None and _names_are_similar(disc_title, tmdb_name))
            )
            if corroborated:
                effective_name = tmdb_name
            else:
                logger.warning(
                    f"TMDB name '{tmdb_name}' corroborated by neither the volume-label "
                    f"name '{label_name}' nor the disc title '{disc_title}' — "
                    f"keeping '{detected_name}'"
                )

        # ALWAYS check for movie first (content overrides label)
        movie_result = self._detect_movie(titles)
        logger.info(f"Movie detection result: {movie_result}")

        # A feature-length title that matches an expected episode runtime on a
        # TV-labeled disc (e.g. a 90-min double-length pilot) is a TV episode, not
        # a movie feature — suppress the movie result so TV classification wins.
        # is_likely_tv is label-derived (a SxDy season pattern), NOT a TMDB-only signal.
        movie_min = self._get_config().analyst_movie_min_duration
        feature_titles = [t for t in titles if t.duration_seconds >= movie_min]
        if (
            movie_result
            and not movie_result.get("ambiguous")
            and is_likely_tv
            and expected_episode_runtimes
            and feature_titles
            and all(
                _matches_expected_runtime(t.duration_seconds, expected_episode_runtimes)
                for t in feature_titles
            )
        ):
            logger.info(
                "Feature-length title(s) match expected episode runtimes on a "
                "TV-labeled disc — treating as TV episodes, not a movie."
            )
            movie_result = None

        # Check for TV show (cluster of similar-duration titles)
        tv_result = self._detect_tv_show(titles)
        if tv_result:
            logger.info(
                f"TV show detected with {tv_result['confidence']:.1%} confidence "
                f"({tv_result['episode_count']} episodes)"
            )

        # Detect Play All titles (run once, used by all TV return paths)
        play_all = self._detect_play_all(titles, tv_result, expected_episode_runtimes)

        # CONFLICT RESOLUTION: If both are detected, decided which one to trust.
        if movie_result and not movie_result.get("ambiguous") and tv_result:
            # We have a valid movie AND a valid TV show.
            # This is almost always a TV disc with a "Play All" feature (the "Movie").
            logger.info(
                "Conflict: Movie & TV detected. Preferring TV (assuming 'Play All' feature)."
            )
            result = self._tv_result(
                titles, effective_name, detected_season, play_all, tv_result["confidence"]
            )
            return self._apply_tmdb_signal(result, tmdb_signal)

        # CONFLICT RESOLUTION 2: Movie detected + no TV cluster, but label says TV
        # AND we found a Play All candidate via fallback — the "movie" is the Play All.
        if movie_result and not movie_result.get("ambiguous") and is_likely_tv and play_all:
            logger.info(
                "Conflict: Movie detected but label indicates TV and Play All found. "
                "Preferring TV (movie is likely the 'Play All' concatenation)."
            )
            # Moderate-high confidence: label + Play All detection
            result = self._tv_result(titles, effective_name, detected_season, play_all, 0.75)
            return self._apply_tmdb_signal(result, tmdb_signal)

        # No conflict: Clear Movie
        if movie_result:
            if not movie_result.get("ambiguous"):
                logger.info(f"Movie detected with {movie_result['confidence']:.1%} confidence")
                result = DiscAnalysisResult(
                    content_type=ContentType.MOVIE,
                    titles=titles,
                    detected_name=effective_name,
                    confidence=movie_result["confidence"],
                )
                return self._apply_tmdb_signal(result, tmdb_signal)

            # If ambiguous movie (e.g. multiple long titles), we'll hold onto it
            # and see if TV detection makes more sense.
            logger.info(f"Ambiguous movie detected: {movie_result.get('reason')}")

        # No conflict: Clear TV
        if tv_result:
            result = self._tv_result(
                titles, effective_name, detected_season, play_all, tv_result["confidence"]
            )
            return self._apply_tmdb_signal(result, tmdb_signal)

        # If we have an ambiguous movie result and NO TV result, return the ambiguous movie result
        if movie_result and movie_result.get("ambiguous"):
            result = DiscAnalysisResult(
                content_type=ContentType.MOVIE,
                titles=titles,
                detected_name=effective_name,
                confidence=0.0,
                needs_review=True,
                review_reason=movie_result["reason"],
                is_ambiguous_movie=True,
            )
            result = self._apply_tmdb_signal(result, tmdb_signal)
            # A Play-All is often the second feature-length title that made the
            # disc look like an ambiguous movie; once TMDB says TV, skip it.
            if result.content_type == ContentType.TV:
                result.play_all_title_indices = play_all
            return result

        # If volume label indicates TV (has season pattern) but heuristics didn't detect it,
        # trust the volume label with moderate confidence
        if is_likely_tv:
            logger.info(
                f"Volume label indicates TV show (season {detected_season}), trusting label"
            )
            # Moderate confidence based on volume label
            result = self._tv_result(titles, effective_name, detected_season, play_all, 0.7)
            return self._apply_tmdb_signal(result, tmdb_signal)

        # No heuristic result — if TMDB has a signal, use it directly
        if tmdb_signal and tmdb_signal.content_type != ContentType.UNKNOWN:
            logger.info(
                f"Heuristics inconclusive, using TMDB signal: "
                f"{tmdb_signal.content_type.value} ({tmdb_signal.confidence:.0%})"
            )
            # For TMDB-only TV classification, use fallback Play All detection
            tmdb_play_all = play_all if tmdb_signal.content_type == ContentType.TV else []
            tmdb_only = DiscAnalysisResult(
                content_type=tmdb_signal.content_type,
                titles=titles,
                detected_name=effective_name,
                detected_season=detected_season,
                confidence=tmdb_signal.confidence,
                tmdb_id=tmdb_signal.tmdb_id,
                tmdb_name=tmdb_signal.tmdb_name,
                classification_source="tmdb",
                play_all_title_indices=tmdb_play_all,
            )
            # Review escalation (Fix 3): an uncorroborated TMDB identity — TV or
            # movie — escalates to review rather than auto-accepting.
            if (
                tmdb_signal.tmdb_name
                and effective_name
                and not _names_are_similar(effective_name, tmdb_signal.tmdb_name)
            ):
                tmdb_only.needs_review = True
                tmdb_only.review_reason = _uncorroborated_review_reason(effective_name, tmdb_signal)
                tmdb_only.identity_unconfirmed = True
            return tmdb_only

        # Ambiguous - needs human review
        reason = self._get_ambiguity_reason(titles)
        logger.info(f"Unable to classify disc: {reason}")
        return DiscAnalysisResult(
            content_type=ContentType.UNKNOWN,
            titles=titles,
            detected_name=effective_name,
            detected_season=detected_season,
            needs_review=True,
            review_reason=reason,
        )

    def _tv_result(
        self,
        titles: list[TitleInfo],
        effective_name: str | None,
        detected_season: int | None,
        play_all: list[int],
        confidence: float,
    ) -> DiscAnalysisResult:
        """Build a TV DiscAnalysisResult with the given confidence."""
        return DiscAnalysisResult(
            content_type=ContentType.TV,
            titles=titles,
            detected_name=effective_name,
            detected_season=detected_season,
            confidence=confidence,
            play_all_title_indices=play_all,
        )

    def _apply_tmdb_signal(self, result: DiscAnalysisResult, tmdb_signal) -> DiscAnalysisResult:
        """Apply TMDB signal to a heuristic result.

        If TMDB agrees with the heuristic, boost confidence.
        If TMDB disagrees, override with appropriate confidence.
        If no TMDB signal, return the heuristic result unchanged.
        """
        if tmdb_signal is None or tmdb_signal.content_type == ContentType.UNKNOWN:
            result.classification_source = "heuristic"
            return result

        # Same-name collision (item 1): two real same-name TMDB shows. Don't commit
        # an id — force review and let the user pick via the existing re-identify UI.
        if tmdb_signal.ambiguous_identity:
            result.tmdb_id = None
            result.tmdb_name = tmdb_signal.tmdb_name
            result.content_type = tmdb_signal.content_type
            result.classification_source = "tmdb"
            result.needs_review = True
            cands = tmdb_signal.candidates or []
            listed = "; ".join(f"{c['name']} ({c['year']}, #{c['tmdb_id']})" for c in cands)
            result.review_reason = (
                f'Multiple shows match "{tmdb_signal.tmdb_name}" on TMDB: {listed}. '
                f"Pick the correct one."
            )
            return result

        # Always propagate TMDB metadata
        result.tmdb_id = tmdb_signal.tmdb_id
        result.tmdb_name = tmdb_signal.tmdb_name

        heuristic_type = result.content_type
        tmdb_type = tmdb_signal.content_type

        if heuristic_type == tmdb_type:
            # Agreement — boost confidence
            result.confidence = min(0.95, result.confidence + 0.1)
            result.classification_source = "tmdb+heuristic"
            logger.info(
                f"TMDB confirms heuristic ({heuristic_type.value}), "
                f"boosted confidence to {result.confidence:.0%}"
            )
        elif heuristic_type == ContentType.UNKNOWN:
            # Heuristic has no answer, use TMDB
            result.content_type = tmdb_type
            result.confidence = tmdb_signal.confidence
            result.classification_source = "tmdb"
            result.needs_review = False
            result.review_reason = None
            logger.info(
                f"TMDB resolves unknown to {tmdb_type.value} ({tmdb_signal.confidence:.0%})"
            )
        else:
            # Disagreement — TMDB and heuristic conflict
            override_confidence = tmdb_signal.confidence * 0.8

            if result.confidence >= 0.75:
                # Strong heuristic evidence — do NOT let TMDB override content type.
                # Keep the heuristic classification and flag for user review.
                logger.info(
                    f"TMDB suggests {tmdb_type.value} but strong heuristic "
                    f"({heuristic_type.value} at {result.confidence:.0%}) — "
                    f"keeping heuristic, flagging for review"
                )
                result.classification_source = "heuristic"
                result.needs_review = True
                result.review_reason = (
                    f"TMDB suggests {tmdb_type.value} but heuristics strongly "
                    f"suggest {heuristic_type.value} ({result.confidence:.0%}). "
                    f"Please verify."
                )
            else:
                # Weak heuristic — TMDB override is reasonable
                logger.info(
                    f"TMDB overrides heuristic: {heuristic_type.value} -> "
                    f"{tmdb_type.value} (confidence {override_confidence:.0%})"
                )
                result.content_type = tmdb_type
                result.confidence = override_confidence
                result.classification_source = "tmdb"

                # If the override confidence is not strong, flag for review
                if override_confidence < 0.6:
                    result.needs_review = True
                    result.review_reason = (
                        f"TMDB suggests {tmdb_type.value} but heuristics suggest "
                        f"{heuristic_type.value}. Low confidence override "
                        f"({override_confidence:.0%})."
                    )
                else:
                    # Clear any previous needs_review from ambiguous movie detection
                    # when TMDB gives a confident override
                    if result.needs_review and not result.review_reason:
                        result.needs_review = False

        # Cross-namespace guard: a TMDB id/name is valid only within its own
        # (movie|tv) namespace. When the final content type ends up DIFFERENT from
        # the TMDB signal's — e.g. a strong TV heuristic kept TV while TMDB matched
        # a movie — the id would be dereferenced in the wrong namespace downstream
        # (subtitle/roster lookups via /tv/{id}) and resolve to an unrelated work.
        # Drop the id/name rather than propagate a wrong-namespace identity.
        if result.content_type != tmdb_signal.content_type:
            result.tmdb_id = None
            result.tmdb_name = None
            return result

        # Use TMDB name if similar enough to the heuristic name (same guard as analyze()).
        # Otherwise the identity is uncorroborated -> escalate to review (Fix 3). Applies
        # to both TV and movie discs: agreement between the heuristic and TMDB on
        # *content type* is not corroboration of *which* title TMDB picked (e.g. an AI
        # guess from an opaque label landing on an unrelated low-popularity movie).
        if tmdb_signal.tmdb_name:
            if result.detected_name is None or _names_are_similar(
                result.detected_name, tmdb_signal.tmdb_name
            ):
                result.detected_name = tmdb_signal.tmdb_name
            elif not result.needs_review:
                result.needs_review = True
                result.review_reason = _uncorroborated_review_reason(
                    result.detected_name, tmdb_signal
                )
                result.identity_unconfirmed = True

        return result

    def _detect_movie(self, titles: list[TitleInfo]) -> dict | None:
        """Detect if the disc contains a movie."""
        long_titles = [
            t for t in titles if t.duration_seconds >= self._get_config().analyst_movie_min_duration
        ]
        logger.info(
            f"Found {len(long_titles)} movie-length titles (> {self._get_config().analyst_movie_min_duration}s)"
        )

        if len(long_titles) == 1:
            # Single long title - high confidence movie
            main_title = long_titles[0]
            total_duration = sum(t.duration_seconds for t in titles)
            dominance = main_title.duration_seconds / total_duration if total_duration else 0

            # If there's only one movie-length title, classify as movie
            # even with low dominance (lots of bonus features)
            confidence = (
                0.9 if dominance >= self._get_config().analyst_movie_dominance_threshold else 0.75
            )
            return {"confidence": confidence, "main_title": main_title}

        if len(long_titles) > 3:
            # Too many feature-length titles - likely multi-movie disc or compilation
            # Don't rip automatically, force human review
            return {
                "confidence": 0.0,
                "ambiguous": True,
                "reason": f"Found {len(long_titles)} feature-length titles. This may be a multi-movie disc or compilation. Please review and select which title(s) to rip.",
            }

        if len(long_titles) >= 2:
            # 2-3 long titles found - could be theatrical vs extended cut
            # Force review to select correct version
            return {
                "confidence": 0.0,
                "ambiguous": True,
                "reason": "Multiple feature-length titles found. Please select correct version (theatrical, extended, etc.).",
            }

        return None

    def _detect_tv_show(self, titles: list[TitleInfo]) -> dict | None:
        """Detect if the disc contains TV episodes.

        TV is detected if 3+ titles share a duration within ±2 minutes
        AND are within typical TV episode duration range (18-70 minutes).
        """
        if len(titles) < self._get_config().analyst_tv_min_cluster_size:
            return None

        # Don't skip TV detection just because there's a movie-length title.
        # It could be a "Play All" title on a TV disc.

        # Filter to only TV-length titles
        tv_length_titles = [
            t
            for t in titles
            if self._get_config().analyst_tv_min_duration
            <= t.duration_seconds
            <= self._get_config().analyst_tv_max_duration
        ]

        if len(tv_length_titles) < self._get_config().analyst_tv_min_cluster_size:
            return None

        # Group titles by approximate duration (within variance)
        clusters: list[list[TitleInfo]] = []

        for title in tv_length_titles:
            placed = False
            for cluster in clusters:
                # Check if this title fits in the cluster
                cluster_avg = sum(t.duration_seconds for t in cluster) / len(cluster)
                if (
                    abs(title.duration_seconds - cluster_avg)
                    <= self._get_config().analyst_tv_duration_variance
                ):
                    cluster.append(title)
                    placed = True
                    break

            if not placed:
                clusters.append([title])

        # Find the largest cluster
        largest_cluster = max(clusters, key=len) if clusters else []

        if len(largest_cluster) >= self._get_config().analyst_tv_min_cluster_size:
            confidence = min(0.95, 0.5 + len(largest_cluster) * 0.1)
            return {
                "confidence": confidence,
                "episode_count": len(largest_cluster),
                "episode_indices": [t.index for t in largest_cluster],
            }

        return None

    def _detect_play_all(
        self,
        titles: list[TitleInfo],
        tv_result: dict | None,
        expected_runtimes: list[int] | None = None,
    ) -> list[int]:
        """Identify 'Play All' concatenation titles on TV discs.

        A Play All title has duration roughly equal to the sum of all episode-cluster
        titles. It must also be feature-length (>80 min).

        Args:
            titles: All titles on the disc
            tv_result: Result from _detect_tv_show (must contain 'episode_indices')
            expected_runtimes: Optional list of expected episode runtimes in minutes.
                Titles whose duration matches a legitimate episode runtime are skipped.

        Returns:
            List of title indices that are Play All concatenations
        """
        # Structural signals first: they compare the disc with itself, so they
        # hold where TMDB runtimes disagree with the disc and need no expected
        # runtimes. The runtime heuristics below are the fallback only: once the
        # disc's structure has answered, they are not consulted, because on job 70
        # they flagged a real double-length episode as the Play-All (#634).
        structural = sorted(
            set(self._detect_play_all_by_segments(titles))
            | set(self._detect_play_all_by_sum(titles, expected_runtimes))
        )
        if structural:
            return structural

        if not tv_result or "episode_indices" not in tv_result:
            # No episode cluster — try fallback using TV-range titles
            return self._detect_play_all_fallback(titles, expected_runtimes)

        episode_indices = set(tv_result["episode_indices"])
        episode_total = sum(t.duration_seconds for t in titles if t.index in episode_indices)

        if episode_total == 0:
            return []

        play_all = []
        min_duration = self._get_config().analyst_movie_min_duration

        for t in titles:
            if t.index in episode_indices:
                continue
            # Must be feature-length
            if t.duration_seconds < min_duration:
                continue
            # A title matching a real expected episode runtime (e.g. a 90-min
            # double-length pilot) is a legitimate episode, not a Play-All.
            if expected_runtimes and _matches_expected_runtime(
                t.duration_seconds, expected_runtimes
            ):
                continue
            # Check if duration is close to the episode total (within ±20%)
            ratio = t.duration_seconds / episode_total
            if 0.8 <= ratio <= 1.2:
                play_all.append(t.index)
                logger.info(
                    f"Detected 'Play All' title {t.index} "
                    f"({t.duration_seconds // 60}min ≈ {episode_total // 60}min episode total)"
                )

        return play_all

    def _detect_play_all_by_segments(self, titles: list[TitleInfo]) -> list[int]:
        """Blu-ray: a playlist whose clips include the clips of 2+ episode titles.

        MakeMKV's segment map (TINFO 26) on a Blu-ray lists m2ts clip numbers,
        which are global to the disc, and a Play-All playlist reuses the
        episodes' own clips. On a DVD the map lists cell numbers local to each
        title's program chain (different episodes both report "3,4,5,6"), so
        only titles sourced from an .mpls/.m2ts take part.

        Parts must be episode-length, which keeps extras reels that string short
        featurettes together out. The runtime must roughly equal the parts' sum,
        because episodes cut from one shared clip with in/out points all list
        that clip and nest under any title that adds a clip to it.
        """
        # A zero minimum would admit zero-length titles as parts
        min_part = max(1, self._get_config().analyst_tv_min_duration)
        clip_sets: dict[int, frozenset[int]] = {}
        for t in titles:
            if not t.source_filename.lower().endswith((".mpls", ".m2ts")):
                continue
            clips = _parse_segment_map(t.segment_map)
            if clips:
                clip_sets[t.index] = clips
        by_index = {t.index: t for t in titles}

        play_all = []
        for idx, clips in clip_sets.items():
            # One title per distinct clip set (an .mpls and its bare .m2ts are one part)
            parts: dict[frozenset[int], TitleInfo] = {}
            for other_idx, other_clips in clip_sets.items():
                other = by_index[other_idx]
                if other_idx != idx and other_clips < clips and other.duration_seconds >= min_part:
                    parts.setdefault(other_clips, other)
            # Keep only maximal parts so a nested part is not counted twice
            maximal = [t for s, t in parts.items() if not any(s < o for o in parts)]
            parts_total = sum(t.duration_seconds for t in maximal)
            if len(maximal) < 2 or parts_total <= 0:
                continue
            ratio = by_index[idx].duration_seconds / parts_total
            if 0.8 <= ratio <= 1.25:
                play_all.append(idx)
                logger.info(
                    f"Detected 'Play All' title {idx} by segment map: its clips include "
                    f"titles {sorted(t.index for t in maximal)} "
                    f"({by_index[idx].duration_seconds}s vs {parts_total}s)"
                )
        return sorted(play_all)

    def _detect_play_all_by_sum(
        self, titles: list[TitleInfo], expected_runtimes: list[int] | None = None
    ) -> list[int]:
        """A title whose runtime and size equal the sum of 2+ episode-length titles.

        Works on DVDs, where segment maps cannot be compared: the Play-All
        program chain plays the same cells as the episodes, so MakeMKV reports
        it to the second and to within a few sectors of their combined size.
        Parts must be episode-length because many short extras can be combined
        to hit almost any runtime. Size is checked when every title involved has
        one (staging imports and simulations may not).

        A two-part match is the one a real double-length episode can hit by
        chance (DS9's pilot next to two 45-min episodes), so it is dropped when
        the title also matches an expected TMDB runtime. Three or more parts
        summing to the second is not a coincidence, and TMDB is not consulted.
        """
        min_part = max(1, self._get_config().analyst_tv_min_duration)
        play_all = []
        for t in titles:
            pair_is_episode = bool(expected_runtimes) and _matches_expected_runtime(
                t.duration_seconds, expected_runtimes
            )
            # One title per piece of content: an .mpls and its bare .m2ts (or a
            # title listed twice) would otherwise sum as two episodes
            unique: dict[tuple, TitleInfo] = {}
            for p in titles:
                if p.index != t.index and min_part <= p.duration_seconds < t.duration_seconds:
                    unique.setdefault(_content_key(p), p)
            parts = list(unique.values())
            if len(parts) < 2:
                continue
            if len(parts) > _MAX_SUM_PARTS:
                logger.debug(
                    f"Skipping Play-All sum check for title {t.index}: {len(parts)} candidate parts"
                )
                continue
            match = None
            for r in range(3 if pair_is_episode else 2, len(parts) + 1):
                for combo in itertools.combinations(parts, r):
                    # Each truncated H:MM:SS drops under a second
                    if abs(sum(p.duration_seconds for p in combo) - t.duration_seconds) > r + 1:
                        continue
                    if t.size_bytes and all(p.size_bytes for p in combo):
                        combo_size = sum(p.size_bytes for p in combo)
                        if abs(combo_size - t.size_bytes) > _SUM_SIZE_TOLERANCE * t.size_bytes:
                            continue
                    else:
                        logger.debug(
                            f"Play-All sum check for title {t.index}: no sizes, "
                            f"matching on runtime alone"
                        )
                    match = combo
                    break
                if match:
                    break
            if match:
                play_all.append(t.index)
                logger.info(
                    f"Detected 'Play All' title {t.index} by runtime sum: "
                    f"{t.duration_seconds}s = titles {sorted(p.index for p in match)}"
                )
        return play_all

    def _detect_play_all_fallback(
        self, titles: list[TitleInfo], expected_runtimes: list[int] | None = None
    ) -> list[int]:
        """Detect Play All when no episode cluster is available.

        Used for label-fallback and TMDB-only TV classification paths.
        Computes total of all TV-range titles and checks for a matching long title.
        """
        config = self._get_config()
        tv_range_titles = [
            t
            for t in titles
            if config.analyst_tv_min_duration
            <= t.duration_seconds
            <= config.analyst_tv_max_duration
        ]

        if len(tv_range_titles) < 2:
            return []

        tv_total = sum(t.duration_seconds for t in tv_range_titles)
        tv_indices = {t.index for t in tv_range_titles}

        play_all = []
        for t in titles:
            if t.index in tv_indices:
                continue
            if t.duration_seconds < config.analyst_movie_min_duration:
                continue
            if expected_runtimes and _matches_expected_runtime(
                t.duration_seconds, expected_runtimes
            ):
                continue
            ratio = t.duration_seconds / tv_total
            if 0.8 <= ratio <= 1.2:
                play_all.append(t.index)
                logger.info(
                    f"Detected 'Play All' title {t.index} (fallback) "
                    f"({t.duration_seconds // 60}min ≈ {tv_total // 60}min TV total)"
                )

        return play_all

    @staticmethod
    def _parse_volume_label(label: str) -> tuple[str | None, int | None, int | None]:
        """Parse show name, season, and disc number from volume label.

        Examples:
            "THE_OFFICE_S1D2" -> ("The Office", 1, 2)
            "THE_OFFICE_S01D02" -> ("The Office", 1, 2)
            "FIREFLY_DISC1" -> ("Firefly", None, 1)
            "BREAKING_BAD_SEASON_2" -> ("Breaking Bad", 2, None)
        """
        if not label:
            return None, None, None

        # Reject generic Windows/disc placeholder labels (e.g. LOGICAL_VOLUME_ID, VIDEO_TS)
        normalized_check = re.sub(r"[_\s]", "", label).upper()
        if normalized_check in _GENERIC_VOLUME_LABELS:
            logger.info(
                f"Volume label '{label}' is a generic placeholder — treating as unlabeled disc"
            )
            return None, None, None

        # Strip studio name prefixes (e.g. MARVEL_STUDIOS_WANDAVISION -> WANDAVISION)
        upper_label = label.upper()
        for prefix in _STUDIO_PREFIXES:
            if upper_label.startswith(prefix) and len(upper_label) > len(prefix):
                label = label[len(prefix) :]
                logger.info(f"Stripped studio prefix '{prefix.rstrip('_')}' from volume label")
                break

        # Clean up the label
        original = label.upper().replace("_", " ")
        label = original

        # Try to extract season AND disc from combined pattern (S01D02, S1D1, etc.)
        season_disc_match = re.search(r"S(\d+)\s*D(\d+)", label)
        if season_disc_match:
            season = int(season_disc_match.group(1))
            disc = int(season_disc_match.group(2))
            label = re.sub(r"S\d+\s*D\d+", "", label)
            logger.info(f"Parsed volume label '{original}': season={season}, disc={disc}")
        else:
            # Try to extract season number alone
            season = None
            disc = None

            season_patterns = [
                r"S(\d+)",
                r"SEASON\s*(\d+)",
                r"SERIES\s*(\d+)",
            ]

            for pattern in season_patterns:
                match = re.search(pattern, label)
                if match:
                    season = int(match.group(1))
                    label = re.sub(pattern, "", label)
                    break

            # Try to extract disc number. A media-type disc marker ("BD01", "DVD2")
            # goes first: the bare D(\d+) below would otherwise take its "D01" and
            # leave the "B" / "DV" stranded in the name ("AP_MAN_OF_MYSTERY_BD01"
            # searched TMDB as "Ap Man Of Mystery B", #937).
            disc_patterns = [
                r"\b(?:BD|DVD|BLURAY)\s*(\d+)\b",
                r"D(\d+)",
                r"DISC\s*(\d+)",
                r"DISK\s*(\d+)",
            ]

            for pattern in disc_patterns:
                match = re.search(pattern, label)
                if match:
                    disc = int(match.group(1))
                    label = re.sub(pattern, "", label)
                    break

        # Check for "NameNumber" pattern (e.g. SOUTHPARK6 -> Season 6)
        # Only if we haven't found a season yet
        if season is None:
            # Look for number at the end of the string
            name_num_match = re.search(r"^([a-zA-Z\s]+)(\d+)$", label.strip())
            if name_num_match:
                # It's ambiguous (could be IronMan2), but often it's Season X for TV.
                # verification comes from duration analysis later.
                possible_season = int(name_num_match.group(2))
                # Heuristic: Seasons are usually 1-30. If it's 2000+, it's a year.
                if 0 < possible_season < 100:
                    season = possible_season
                    label = name_num_match.group(1)  # Remove the number from name
                    logger.info(f"Parsed implicit season from label '{original}': season={season}")

        # Remove common disc indicators that aren't disc numbers
        label = re.sub(r"\b(DVD|BLURAY|BD)\s*\d*\b", "", label)
        label = label.strip()

        # Drop trailing rip-annotation tokens (e.g. "DS9 OK" -> "DS9"). Trailing
        # only, and never empties the name (the > 1 guard): an unstripped junk
        # token still rips-first via the reidentify gate.
        tokens = label.split()
        while len(tokens) > 1 and tokens[-1] in _LABEL_JUNK_TOKENS:
            tokens.pop()
        label = " ".join(tokens)

        # Convert to title case
        name = label.title() if label else None

        return name, season, disc

    # Pattern for catalog-number-style labels like BBCDVD1550, MGMHV1234, FHED3456
    _CATALOG_PATTERN = re.compile(r"^[A-Z]{2,6}\d{3,}$")

    @staticmethod
    def _looks_like_catalog_number(label: str) -> bool:
        """Detect catalog-number labels (e.g. BBCDVD1550, FHED3456).

        These are publisher catalog codes, not human-readable titles.
        The parsed 'name' from such labels is garbage and should not be
        used as detected_title.
        """
        normalized = re.sub(r"[_\s]", "", label).upper()
        return bool(DiscAnalyst._CATALOG_PATTERN.match(normalized))

    @staticmethod
    def _parse_disc_name(disc_name: str) -> tuple[str | None, int | None]:
        """Parse MakeMKV's DINFO disc name into (show_title, season).

        MakeMKV provides disc names like:
          "Star Trek: Strange New Worlds - Season 3 (Disc 1)"
          "The Office - Season 2"
          "Supernatural Season 11 Disc 2"   # space- or dash-separated disc, no parens
          "Inception"
          "Breaking Bad: Season 2: Disc 1"   # colon-separated title/season/disc

        The trailing disc indicator is accepted with or without parentheses, a
        dash, or a colon ("(Disc 1)", "Disc 1", "- Disc 1", ": Disc 1"). Generic
        placeholder names (e.g. "Blu-ray disc") return (None, None).

        Returns (show_title, season), either may be None if not found.
        """
        if not disc_name:
            return None, None

        name = disc_name.strip()
        season: int | None = None

        # Strip a trailing disc indicator with OR without parentheses/dash/colon:
        # "(Disc 1)", "Disc 1", "- Disc 1", ": Disc 1", "Disk 1", "Disc1".
        name = re.sub(
            r"\s*[-–:]?\s*\(?\s*Dis[ck]\s*\d+\s*\)?\s*$", "", name, flags=re.IGNORECASE
        ).strip()

        # Extract a trailing "- Season N" / ": Season N" / "Season N" suffix. The
        # dash/colon variant is tried first so the separator is consumed cleanly
        # (e.g. "Breaking Bad: Season 2" -> "Breaking Bad"). Colons *inside* a title
        # are untouched because these patterns are anchored to the end of the string.
        m = re.search(r"\s*[-–:]\s*Season\s+(\d+)\s*$", name, re.IGNORECASE)
        if m:
            season = int(m.group(1))
            name = name[: m.start()].strip()
        else:
            m = re.search(r"\s+Season\s+(\d+)\s*$", name, re.IGNORECASE)
            if m:
                season = int(m.group(1))
                name = name[: m.start()].strip()

        # Trim any leftover trailing separator punctuation (e.g. a dangling colon).
        name = name.rstrip(" :-–").strip()

        # Reject empty, too-short, or generic placeholder results.
        if not name or len(name) < 2 or _is_generic_disc_name(name):
            return None, None

        return name, season

    def _get_ambiguity_reason(self, titles: list[TitleInfo]) -> str:
        """Generate a human-readable reason for ambiguity."""
        long_titles = [
            t for t in titles if t.duration_seconds >= self._get_config().analyst_movie_min_duration
        ]

        if len(long_titles) >= 2:
            return f"Multiple long titles found ({len(long_titles)} titles > 80 min). Could be multi-movie disc or special features."

        if len(titles) < self._get_config().analyst_tv_min_cluster_size:
            return f"Only {len(titles)} title(s) found. Not enough to determine TV/Movie."

        durations = [t.duration_seconds // 60 for t in titles]
        return f"Inconsistent title durations ({min(durations)}-{max(durations)} min). Unable to classify."
