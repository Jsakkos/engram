"""Variant labels for several versions of one episode (#966).

A TV title's ``edition`` is its variant label: the organizer files it as
``<episode stem> - <label>``, so two titles on one episode are two library slots
exactly when their labels differ. These helpers answer that question with the
same normalization the organizer applies to the filename (case aside: Windows
and macOS library paths are case-insensitive, so labels differing only in case
are one slot).
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from app.core.organizer import sanitize_variant_label


def variant_key(label: str | None) -> str:
    """The slot a label names: its filename form, case-folded. "" is the plain copy."""
    return sanitize_variant_label(label).casefold()


def labels_collide(labels: Iterable[str | None]) -> bool:
    """True when two of the labels would name the same file for one episode."""
    seen: set[str] = set()
    for label in labels:
        key = variant_key(label)
        if key in seen:
            return True
        seen.add(key)
    return False


# match_details key set on a movie title filed beside the feature as another
# version of it (``FinalizationCoordinator.keep_movie_version``). Readers that
# must tell such a title from the feature itself go through
# ``is_kept_movie_version``.
KEPT_VERSION_KEY = "kept_version"


def is_kept_movie_version(match_details: str | None) -> bool:
    """True for a movie title the reviewer filed as an extra version (#966)."""
    if not match_details:
        return False
    try:
        details = json.loads(match_details)
    except (TypeError, ValueError):
        return False
    return isinstance(details, dict) and details.get(KEPT_VERSION_KEY) is True
