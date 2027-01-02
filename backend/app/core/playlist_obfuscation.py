"""Movie discs that list the film many times with its clips shuffled (#1009).

One playlist is the film; the rest hold the same clips in another order, so they share
its length, size and chapter count and only the clip ORDER tells them apart. The TV
duplicate rule (``analyst.find_duplicate_titles``) compares clip sets and must not be
used here: it would keep one arbitrary scrambled copy.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

# The comment MakeMKV puts on the playlist the disc's own program plays (TINFO attr 49).
# It needs a Java runtime, and it can be wrong.
MAIN_FEATURE_COMMENT = "FPL_MainFeature"

# Markers in ``DiscTitle.match_details``. The review page reads ``playlist_hold``
# (``isPlaylistHold`` in ReviewQueue/utils.ts).
PICK_MARKER = "makemkv_main_feature"  # MakeMKV's comment, recorded at scan time
DECOYS_MARKER = "playlist_decoys"  # ripped on that comment: how many others it beat
HOLD_MARKER = "playlist_hold"  # nothing was ripped: a person picks one of these

# A film re-cut into another order (a chronological version, say) gives two orders.
SCRAMBLED_MIN_ORDERS = 4
# Above this, feature-length titles are never all ripped, whatever they are. A box-set
# disc of several films stays below it.
MAX_FEATURES_TO_RIP = 10


@dataclass(frozen=True)
class PlaylistTitle:
    index: int
    duration_seconds: int
    segment_map: str = ""
    makemkv_pick: bool = False


@dataclass(frozen=True)
class PlaylistDecision:
    """Titles to leave out of the rip, or why the disc must wait for a person."""

    skip: dict[int, str] = field(default_factory=dict)
    picked_by: str | None = None  # "makemkv" | "discdb" when ``skip`` is set
    hold_reason: str | None = None


def clip_order(segment_map: str | None) -> tuple[int, ...]:
    """The clips of a MakeMKV segment map ("1,2,3" or "1-3,4") in playing order."""
    clips: list[int] = []
    for part in (segment_map or "").split(","):
        lo, dash, hi = part.strip().partition("-")
        try:
            clips.extend(range(int(lo), int(hi) + 1) if dash else [int(lo)])
        except ValueError:
            return ()
    return tuple(clips)


def find_scrambled_copies(titles: Iterable[PlaylistTitle], *, min_duration: int) -> set[int]:
    """Feature-length titles that play the same clips in at least four orders."""
    groups: dict[tuple[int, ...], dict[int, tuple[int, ...]]] = {}
    for t in titles:
        order = clip_order(t.segment_map)
        if t.duration_seconds >= min_duration and len(order) > 1:
            groups.setdefault(tuple(sorted(order)), {})[t.index] = order
    return {
        index
        for group in groups.values()
        if len(set(group.values())) >= SCRAMBLED_MIN_ORDERS
        for index in group
    }


def decide_playlists(
    titles: list[PlaylistTitle],
    *,
    min_duration: int,
    main_movie: set[int] | None = None,
    java_missing: bool = False,
    rejected_orders: set[tuple[int, ...]] | None = None,
) -> PlaylistDecision | None:
    """What to do about a movie disc's playlists before ripping; None means rip as usual.

    ``main_movie`` is TheDiscDB's feature. ``rejected_orders`` are MakeMKV picks a person
    already discarded on an earlier rip of this disc.
    """
    features = {t.index for t in titles if t.duration_seconds >= min_duration}
    scrambled = find_scrambled_copies(titles, min_duration=min_duration)
    if not scrambled and len(features) <= MAX_FEATURES_TO_RIP:
        return None

    known = (main_movie or set()) & features
    if known:
        reason = "Not TheDiscDB's main feature for this disc"
        return PlaylistDecision(dict.fromkeys(sorted(features - known), reason), "discdb")

    picks = [t for t in titles if t.makemkv_pick and t.index in features]
    if len(picks) == 1 and clip_order(picks[0].segment_map) not in (rejected_orders or set()):
        reason = f"Copy-protection decoy: MakeMKV picked title {picks[0].index} as the film"
        return PlaylistDecision(
            dict.fromkeys(sorted(features - {picks[0].index}), reason), "makemkv"
        )

    if scrambled:
        what = (
            f"This disc lists the movie {len(scrambled)} times with its scenes in different "
            f"orders (copy protection). Only one is right, so nothing was ripped."
        )
    else:
        what = (
            f"This disc has {len(features)} feature-length titles, too many to rip them all, "
            f"so nothing was ripped."
        )
    if picks:
        how = "MakeMKV's pick was discarded before. Pick another playlist below."
    elif java_missing:
        how = (
            "MakeMKV needs Java to find the right one, and none is installed. Install Java "
            "and re-insert the disc, or pick a playlist below."
        )
    else:
        how = "MakeMKV did not say which one is right. Pick a playlist below."
    return PlaylistDecision(hold_reason=f"{what} {how}")


def makemkv_pick_reason(decoys: int) -> str:
    """Why a film ripped on MakeMKV's word still waits for a look before it is filed."""
    return (
        f"MakeMKV picked this playlist over {decoys} other(s), most likely copies with their "
        "scenes out of order, and it can be wrong. Skip through the film, then select it. "
        "If scenes are out of order, discard it and re-insert the disc to pick another."
    )
