"""Duration rules shared by the pre-rip short-title filter and the post-rip extras check.

Both decide "is this track plausibly an episode of this season?" from its length.
They live together so the two gates cannot drift: a track the pre-rip filter keeps
must be judged by the same windows when it reaches matching.
"""

from dataclasses import dataclass

# Duration pre-filter tolerances (minutes). DVD/Blu-ray episode tracks run LONGER
# than TMDB's nominal runtime: the physical track includes the "previously on"
# recap, full end credits, and "next time" preview that the broadcast-slot runtime
# figure omits. So the accept window is asymmetric — tight below an episode runtime,
# lenient above it — mirroring analyst.py's movie tolerances. A symmetric window
# centered on TMDB's underestimate wrongly rejected the season's longest real
# episodes (Gilmore Girls S01E09 "Rory's Dance": disc 49.8min vs TMDB 44min) and
# dumped them to Extras un-transcribed (bug report job 41).
EPISODE_DURATION_UNDER_TOLERANCE_MIN = 5
EPISODE_DURATION_OVER_TOLERANCE_MIN = 10


def duration_matches_episode_runtime(title_minutes: float, runtimes: list[int]) -> bool:
    """True if a track's duration is plausibly an episode for this season.

    Asymmetric window: a track may fall up to ``UNDER`` minutes short of an episode
    runtime or run up to ``OVER`` minutes past it (DVD recap + credits padding).
    Nonpositive runtimes (0 = unknown in TMDB/TVDB responses) are ignored so they
    cannot admit short clips through a zero-minute window.
    """
    return any(
        (rt - EPISODE_DURATION_UNDER_TOLERANCE_MIN)
        <= title_minutes
        <= (rt + EPISODE_DURATION_OVER_TOLERANCE_MIN)
        for rt in runtimes
        if rt and rt > 0
    )


# Cartoon and anthology discs put several short segments in one physical track:
# TMDB catalogues each ~11-minute segment as its own episode, so a 23-minute track
# matches no SINGLE runtime and was filed as an extra un-transcribed (issue #622).
# The cap is set by evidence density, not taste: the positional vote runs that
# actually decide the count need ~2 votes per run plus a seam, and the default scan
# is 10 points, so 3 is the most a default scan can resolve. It also sits far below
# the 80-minute Play All floor (analyst_movie_min_duration), and Play All titles are
# deselected pre-rip anyway (identification_coordinator), so they never arrive here.
MAX_CONJOINED_EPISODES = 3


def conjoined_episode_count(title_minutes: float, runtimes: list[int]) -> int | None:
    """Smallest ``n`` in 2..MAX for which the track looks like n conjoined episodes.

    Tests the duration against the sum of each run of ``n`` CONSECUTIVE runtimes,
    since a conjoined track holds adjacent segments, reusing the same asymmetric
    padding window as the single-episode gate (the recap/credits padding applies
    once to the whole track, not once per segment).

    This is an ADMISSION hint, not a verdict: windows for adjacent ``n`` can overlap,
    and the authoritative count comes from the positional vote runs in
    ``app.matcher.multi_episode``. Returns None when the track is not plausibly a
    small concatenation, i.e. it is a genuine extra.

    Callers must test ``duration_matches_episode_runtime`` first; a track that is a
    plain single episode is never reported here.
    """
    if not runtimes:
        return None
    for n in range(2, MAX_CONJOINED_EPISODES + 1):
        if n > len(runtimes):
            break
        for i in range(len(runtimes) - n + 1):
            window = runtimes[i : i + n]
            if not all(rt and rt > 0 for rt in window):
                continue
            total = sum(window)
            if (
                (total - EPISODE_DURATION_UNDER_TOLERANCE_MIN)
                <= title_minutes
                <= (total + EPISODE_DURATION_OVER_TOLERANCE_MIN)
            ):
                return n
    return None


# TMDB runtimes are broadcast-slot lengths, and some shows' disc tracks run far
# shorter than the slot: MXC lists every episode at 30 minutes while its DVD episode
# tracks run ~20 (issue #770), so the runtime window filed an unmatched episode as an
# extra beside six identical tracks that had matched. A track on THIS disc already
# matched to an episode is direct evidence of what an episode track looks like here.
# The window is tight because the evidence is exact, not nominal: featurettes and
# recaps sit minutes away from episode length, not seconds.
SIBLING_EPISODE_TOLERANCE_MIN = 2


def matches_sibling_episode_duration(title_minutes: float, sibling_minutes: list[float]) -> bool:
    """True if a track is as long as a track on the same disc that matched an episode."""
    return any(abs(title_minutes - m) <= SIBLING_EPISODE_TOLERANCE_MIN for m in sibling_minutes)


# --- Pre-rip short-title filter ------------------------------------------------
#
# Skipping a real episode before the rip is expensive (the disc is ejected after
# the rip, so recovering it means finding and re-inserting the disc), while
# ripping an extra is cheap (some rip time; the post-rip extras check still files
# or discards it). So the filter skips only when EVERY available signal agrees a
# track is short, and does nothing when it has no reliable reference.

# Fewer tracks than this and there is no "rest of the disc" to compare against.
SHORT_FILTER_MIN_TITLES = 3

# Tracks whose durations sit within this distance of a group's running mean join
# the group. Matches the analyst's TV cluster variance (analyst_tv_duration_variance).
DISC_GROUP_TOLERANCE_SECONDS = 120

# With TMDB corroborating, the disc's own episode group only has to confirm the
# track is well under an episode, so a group of two and half its length suffice.
DISC_RATIO_WITH_TMDB = 0.5
DISC_MIN_GROUP_WITH_TMDB = 2

# Disc evidence alone has nothing to cross-check it, so it must be stronger: a
# bigger group (three tracks, the analyst's TV cluster size) and a shorter track.
DISC_RATIO_ALONE = 0.4
DISC_MIN_GROUP_ALONE = 3


@dataclass(frozen=True)
class ShortTitle:
    """A track the pre-rip filter would skip, with a human-readable reason."""

    index: int
    reason: str


def _fmt_min(seconds: float) -> str:
    return f"{round(seconds / 60)}m"


def _duration_groups(titles: list[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    """Group (index, seconds) pairs whose durations sit close together.

    Sorted greedy pass: a track joins the current group while it stays within the
    tolerance of the group's mean, mirroring the analyst's TV clustering.
    """
    groups: list[list[tuple[int, int]]] = []
    for item in sorted(titles, key=lambda t: t[1]):
        if groups:
            current = groups[-1]
            mean = sum(d for _, d in current) / len(current)
            if abs(item[1] - mean) <= DISC_GROUP_TOLERANCE_SECONDS:
                current.append(item)
                continue
        groups.append([item])
    return groups


def _median(values: list[int]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2


def _episode_reference_seconds(
    titles: list[tuple[int, int]], runtimes: list[int], min_group: int
) -> float | None:
    """Typical episode length on this disc, or None when the disc gives no answer.

    Not a plain median of every track: a late-season disc with two episodes and six
    featurettes has a featurette-length median. Instead, take groups of
    similar-length tracks and:

    * with TMDB runtimes, prefer the largest group whose length is a plausible
      episode (single or conjoined), so featurettes cannot outvote episodes;
    * otherwise the largest group overall, ties to the longer one. When TMDB
      disagrees with the disc (TMDB lists 22-min episodes but the disc splits them
      into 11-min segments) this is the group that keeps the segments safe.
    """
    groups = [g for g in _duration_groups(titles) if len(g) >= min_group]
    if not groups:
        return None

    def rank(group: list[tuple[int, int]]) -> tuple[int, float]:
        return (len(group), _median([d for _, d in group]))

    if runtimes:
        episodic = [
            g
            for g in groups
            if duration_matches_episode_runtime(_median([d for _, d in g]) / 60, runtimes)
            or conjoined_episode_count(_median([d for _, d in g]) / 60, runtimes)
        ]
        if episodic:
            return rank(max(episodic, key=rank))[1]
    return rank(max(groups, key=rank))[1]


def find_short_titles(
    titles: list[tuple[int, int]],
    runtimes: list[int] | None,
    exclude: set[int] | None = None,
) -> list[ShortTitle]:
    """Tracks on a TV disc too short to be an episode, safe to skip before ripping.

    ``titles`` are ``(title_index, duration_seconds)`` pairs; ``runtimes`` are the
    season's TMDB episode runtimes in minutes (None or empty when unknown, or when
    the identity is not trusted enough to use them); ``exclude`` holds indices
    already decided (Play All rows), which neither count as candidates nor shape
    the disc's episode length.

    Two signals, and a track is skipped only when every signal that is available
    agrees:

    * **TMDB:** shorter than the season's SHORTEST runtime minus the under-tolerance.
      Lower bound only: long tracks are double-length pilots or conjoined
      segments, never extras to skip. (No conjoined check is needed here: n >= 2
      runtimes sum to at least twice the shortest, so a track below the shortest
      can never be a concatenation.)
    * **Disc:** shorter than a fraction of the disc's typical episode length.

    With neither signal available nothing is skipped. If the rule would skip every
    candidate, nothing is skipped: "no track here is an episode" is far likelier a
    wrong reference than a disc of nothing but bonus features.
    """
    exclude = exclude or set()
    candidates = [(i, d) for i, d in titles if i not in exclude and d and d > 0]
    if len(candidates) < SHORT_FILTER_MIN_TITLES:
        return []

    clean_runtimes = [r for r in (runtimes or []) if r and r > 0]
    tmdb_floor_min = (
        min(clean_runtimes) - EPISODE_DURATION_UNDER_TOLERANCE_MIN if clean_runtimes else None
    )

    if clean_runtimes:
        ratio, min_group = DISC_RATIO_WITH_TMDB, DISC_MIN_GROUP_WITH_TMDB
    else:
        ratio, min_group = DISC_RATIO_ALONE, DISC_MIN_GROUP_ALONE
    reference = _episode_reference_seconds(candidates, clean_runtimes, min_group)

    if tmdb_floor_min is None and reference is None:
        return []

    short: list[ShortTitle] = []
    for index, seconds in candidates:
        parts: list[str] = []
        if tmdb_floor_min is not None:
            if seconds / 60 >= tmdb_floor_min:
                continue
            parts.append(f"under the {min(clean_runtimes)}m TMDB episode runtime")
        if reference is not None:
            if seconds >= ratio * reference:
                continue
            parts.append(
                f"under {round(ratio * 100)}% of this disc's ~{_fmt_min(reference)} episodes"
            )
        short.append(
            ShortTitle(index, f"Short track ({_fmt_min(seconds)}): " + " and ".join(parts))
        )

    if len(short) >= len(candidates):
        return []
    return short


# --- Post-rip disc episode group -----------------------------------------------
#
# The post-rip extras gate files a track that misses every TMDB runtime window,
# and matched siblings (above) can only rescue it once a track on the disc has
# matched. On a show whose TMDB runtime is simply wrong (MXC: every episode listed
# at 30 minutes, the DVD tracks run ~20, #801) every track reaches the gate before
# any match finishes, so the whole disc was filed as extras un-transcribed. The
# disc's own duration groups are the second opinion: when TMDB fits NO group of
# similar-length tracks, TMDB is the likelier error, and a track in the disc's
# episode group is admitted to matching. The matcher, not the runtime, then decides
# whether it is an episode; a featurette admitted this way fails to match and goes
# to review, never silently into Extras.

# A group whose length is under this fraction of the season's median TMDB runtime
# is not TMDB mis-measuring an episode (a disc of 5-minute shorts against
# 30-minute episodes). Same ratio as the disc-alone pre-rip floor.
DISC_GROUP_MIN_RUNTIME_RATIO = DISC_RATIO_ALONE


def matches_disc_episode_group(
    title_key: int, titles: list[tuple[int, int]], runtimes: list[int]
) -> bool:
    """True if a track sits in the disc's episode group and TMDB fits no group.

    ``titles`` are ``(key, duration_seconds)`` pairs for every track on the disc,
    keyed by any per-track id (the matcher passes ``DiscTitle.id``), and ``title_key``
    is the track's key; ``runtimes`` are the season's episode runtimes in minutes.

    Only groups of at least ``DISC_MIN_GROUP_ALONE`` tracks count (the analyst's TV
    cluster size). If any such group fits a TMDB runtime (single or conjoined), the
    disc corroborates TMDB and this returns False: an off-runtime group beside a
    TMDB-length one is a set of extras. Otherwise the episode group is the
    qualifying group nearest the season's median runtime, ties to the larger:
    TMDB may be wrong about how long an episode is, but it still points at the
    longer content, so a pile of featurettes cannot outvote the episodes.
    """
    clean_runtimes = [r for r in runtimes if r and r > 0]
    candidates = [(i, d) for i, d in titles if d and d > 0]
    if not clean_runtimes or title_key not in {i for i, _ in candidates}:
        return False

    groups = [g for g in _duration_groups(candidates) if len(g) >= DISC_MIN_GROUP_ALONE]

    def group_minutes(group: list[tuple[int, int]]) -> float:
        return _median([d for _, d in group]) / 60

    if any(
        duration_matches_episode_runtime(group_minutes(g), clean_runtimes)
        or conjoined_episode_count(group_minutes(g), clean_runtimes)
        for g in groups
    ):
        return False

    season_minutes = _median(clean_runtimes)
    plausible = [
        g for g in groups if group_minutes(g) >= DISC_GROUP_MIN_RUNTIME_RATIO * season_minutes
    ]
    if not plausible:
        return False
    episode_group = min(plausible, key=lambda g: (abs(group_minutes(g) - season_minutes), -len(g)))
    return any(i == title_key for i, _ in episode_group)
