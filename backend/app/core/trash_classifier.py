"""Pre-rip trash detection (SPEC-056).

A disc can carry titles that are neither the feature, an episode nor an extra:
anti-piracy warning loops, trailers (for this title or any other), video-game
footage and play-all compilations that repeat the disc's own featurettes
(SPEC-057). Max's standing rule: those are never filed, not even as extras.

Conservative by construction. A title is trash only when every available
signal agrees; anything else returns no verdict and the title follows the
normal feature/extras path, where review still catches it. Catalogue text is
DATA: it is matched against a fixed pattern, never interpreted.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

COPYRIGHT_LOOP = "copyright_loop"
TRAILER = "trailer"
GAME_FOOTAGE = "game_footage"
PLAY_ALL = "play_all"
# The allowlist of discard reasons. routes.DiscardReason must list exactly these
# (pinned by tests/unit/test_discard_reason_allowlist.py).
TRASH_CLASSES = frozenset({COPYRIGHT_LOOP, TRAILER, GAME_FOOTAGE, PLAY_ALL})

COPYRIGHT_LOOP_MAX_SECONDS = 15 * 60
TRAILER_MAX_SECONDS = 4 * 60
GAME_FOOTAGE_MAX_SECONDS = 30 * 60
PLAY_ALL_MAX_SECONDS = 60 * 60
# A play-all only repeats something when the disc also carries the individual
# featurettes: another title (not the feature) at least this long.
PLAY_ALL_FEATURETTE_MIN_SECONDS = 5 * 60

_TRAILER_NAME_RE = re.compile(
    r"\b(trailers?|teasers?|tv spots?|previews?|sneak peeks?)\b", re.IGNORECASE
)
_GAME_RE = re.compile(r"\b(gameplay|game play|video game|game footage|in-game)\b", re.IGNORECASE)
_PLAY_ALL_RE = re.compile(
    r"\b(play all|all featurettes|featurette compilation|complete extras)\b", re.IGNORECASE
)
# A catalogue that calls a title one of these is never overruled.
_KEEP_DISCDB_TYPES = frozenset({"mainmovie", "episode"})


@dataclass(frozen=True)
class TrashEvidence:
    """What the scan (and TheDiscDB, when bound) says about one title."""

    index: int
    duration_seconds: int
    audio_stream_count: int
    discdb_type: str = ""
    catalogue_name: str = ""


@dataclass(frozen=True)
class TrashVerdict:
    index: int
    kind: str
    reason: str


def classify_trash(titles: Iterable[TrashEvidence]) -> dict[int, TrashVerdict]:
    """``{title_index: verdict}`` for titles that are confidently trash."""
    items = list(titles)
    if len(items) < 2:
        return {}
    longest = max(items, key=lambda t: t.duration_seconds or 0).index
    # A scan that found no audio anywhere is blind, not a disc of silent loops.
    any_audio = any(t.audio_stream_count > 0 for t in items)
    verdicts: dict[int, TrashVerdict] = {}
    for t in items:
        if t.index == longest:
            continue
        dtype = (t.discdb_type or "").strip().lower()
        if dtype in _KEEP_DISCDB_TYPES:
            continue
        seconds = t.duration_seconds or 0
        if any_audio and t.audio_stream_count == 0 and 0 < seconds <= COPYRIGHT_LOOP_MAX_SECONDS:
            verdicts[t.index] = TrashVerdict(
                t.index,
                COPYRIGHT_LOOP,
                f"Auto-discarded: no audio stream ({seconds}s), an anti-piracy warning loop",
            )
            continue
        named_trailer = dtype == "extra" and bool(_TRAILER_NAME_RE.search(t.catalogue_name or ""))
        if 0 < seconds <= TRAILER_MAX_SECONDS and (dtype == "trailer" or named_trailer):
            verdicts[t.index] = TrashVerdict(
                t.index, TRAILER, f"Auto-discarded: catalogued as a trailer ({seconds}s)"
            )
            continue
        name = t.catalogue_name or ""
        if (
            0 < seconds <= GAME_FOOTAGE_MAX_SECONDS
            and dtype in ("extra", "trailer")
            and _GAME_RE.search(name)
        ):
            verdicts[t.index] = TrashVerdict(
                t.index,
                GAME_FOOTAGE,
                f"Auto-discarded: catalogued as video-game footage ({seconds}s)",
            )
            continue
        if (
            0 < seconds <= PLAY_ALL_MAX_SECONDS
            and dtype == "extra"
            and _PLAY_ALL_RE.search(name)
            and any(
                o.index not in (t.index, longest)
                and (o.duration_seconds or 0) > PLAY_ALL_FEATURETTE_MIN_SECONDS
                for o in items
            )
        ):
            verdicts[t.index] = TrashVerdict(
                t.index,
                PLAY_ALL,
                f"Auto-discarded: a play-all compilation of the disc's featurettes ({seconds}s)",
            )
    return verdicts
