"""The discard-reason allowlist is one set across the API, the store and the classifier.

SPEC-056.
"""

from typing import get_args

import pytest
from pydantic import ValidationError

from app.api.routes import DiscardReason, ReviewRequest
from app.core.trash_classifier import TRASH_CLASSES
from app.services.finalization_coordinator import TRASH_DISCARD_REASONS


def test_api_literal_matches_classifier_allowlist():
    assert set(get_args(DiscardReason)) == set(TRASH_CLASSES) == set(TRASH_DISCARD_REASONS)


def test_trailer_reason_is_accepted_on_a_discard():
    req = ReviewRequest(title_id=1, episode_code="skip", discard_reason="trailer")
    assert req.discard_reason == "trailer"


def test_trailer_reason_rejected_off_a_discard():
    with pytest.raises(ValidationError):
        ReviewRequest(title_id=1, episode_code="S01E01", discard_reason="trailer")


@pytest.mark.parametrize("reason", ["game_footage", "play_all"])
def test_spec057_reasons_are_accepted_on_a_discard(reason):
    req = ReviewRequest(title_id=1, episode_code="skip", discard_reason=reason)
    assert req.discard_reason == reason
