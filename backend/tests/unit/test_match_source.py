"""Unit tests for match_source tracking in MatchingCoordinator.

Verifies that try_discdb_assignment sets match_source='discdb' and
_match_single_file_inner sets match_source='engram'.
"""

import importlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models import DiscJob, DiscTitle
from app.models.disc_job import ContentType, JobState, TitleState
from tests.unit.conftest import _unit_session_factory


async def _seed_job_and_title(
    **title_overrides,
) -> tuple[DiscJob, DiscTitle]:
    """Create a job and a single title for matching tests."""
    async with _unit_session_factory() as session:
        job = DiscJob(
            drive_id="D:",
            volume_label="TEST_DISC_S1D1",
            content_type=ContentType.TV,
            state=JobState.MATCHING,
            detected_title="Test Show",
            detected_season=1,
            staging_path="/tmp/staging/test",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)

        title_defaults = dict(
            job_id=job.id,
            title_index=0,
            duration_seconds=2400,
            file_size_bytes=1024 * 1024 * 1024,
            state=TitleState.MATCHING,
        )
        title_defaults.update(title_overrides)
        title = DiscTitle(**title_defaults)
        session.add(title)
        await session.commit()
        await session.refresh(title)

        return job, title


def _make_coordinator(monkeypatch, discdb_mappings=None):
    """Create a MatchingCoordinator with ws_manager and async_session patched."""
    mc_mod = importlib.import_module("app.services.matching_coordinator")

    # Patch async_session in matching_coordinator module
    monkeypatch.setattr(mc_mod, "async_session", _unit_session_factory)

    # Patch ws_manager.broadcast_title_update to async no-op
    mock_ws = MagicMock()
    mock_ws.broadcast_title_update = AsyncMock()
    monkeypatch.setattr(mc_mod, "ws_manager", mock_ws)

    # Create coordinator with mock dependencies
    mock_broadcaster = MagicMock()
    mock_broadcaster.broadcast_title_matched = AsyncMock()
    mock_broadcaster.broadcast_title_state_changed = AsyncMock()
    mock_broadcaster.broadcast_job_state_changed = AsyncMock()
    mock_state_machine = MagicMock()

    coordinator = mc_mod.MatchingCoordinator(
        event_broadcaster=mock_broadcaster,
        state_machine=mock_state_machine,
    )

    # _check_job_completion is set externally by JobManager
    coordinator._check_job_completion = AsyncMock()

    if discdb_mappings is not None:
        coordinator._discdb_mappings = discdb_mappings

    return coordinator


@pytest.mark.asyncio
async def test_discdb_assignment_sets_match_source_and_details(monkeypatch):
    """try_discdb_assignment should set match_source='discdb' and populate discdb_match_details."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    job, title = await _seed_job_and_title()

    mapping = DiscDbTitleMapping(
        index=0,
        title_type="Episode",
        episode_title="Pilot",
        season=1,
        episode=1,
        duration_seconds=2400,
        size_bytes=1024 * 1024 * 1024,
    )
    coordinator = _make_coordinator(
        monkeypatch,
        discdb_mappings={job.id: [mapping]},
    )

    async with _unit_session_factory() as session:
        # Re-load title in this session
        title = await session.get(DiscTitle, title.id)
        result = await coordinator.try_discdb_assignment(job.id, title, session)

    assert result is True

    # Reload from DB to verify persistence
    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        assert title.match_source == "discdb"
        assert title.discdb_match_details is not None
        assert title.matched_episode == "S01E01"
        assert title.state == TitleState.MATCHED


@pytest.mark.asyncio
async def test_engram_matching_sets_match_source(monkeypatch):
    """_match_single_file_inner should set match_source='engram' after audio matching."""
    mc_mod = importlib.import_module("app.services.matching_coordinator")

    job, title = await _seed_job_and_title()

    # Mock episode_curator.match_single_file
    mock_result = MagicMock()
    mock_result.episode_code = "S01E03"
    mock_result.confidence = 0.85
    mock_result.needs_review = False
    mock_result.match_details = {"method": "subtitle", "score": 0.85}

    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)

    coordinator = _make_coordinator(monkeypatch, discdb_mappings={})

    # Use a fake file path (curator is mocked so it won't be read)
    fake_path = Path("/tmp/staging/test/title_t00.mkv")

    await coordinator._match_single_file_inner(job.id, title.id, fake_path)

    # Reload from DB
    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        assert title.match_source == "engram"
        assert title.matched_episode == "S01E03"
        assert title.match_confidence == 0.85


@pytest.mark.asyncio
async def test_needs_review_match_routes_to_review_not_matched(monkeypatch):
    """A low-confidence (needs_review) result must go to REVIEW even when the
    matcher emits a best-guess episode code — otherwise a borderline guess (e.g.
    a bonus track that slipped past the duration pre-filter) is silently organized
    as the wrong episode instead of being flagged. The auto review-escalation then
    deep re-matches it; if still unresolved, the user decides."""
    mc_mod = importlib.import_module("app.services.matching_coordinator")

    job, title = await _seed_job_and_title()

    mock_result = MagicMock()
    mock_result.episode_code = "S01E07"  # best guess, but...
    mock_result.confidence = 0.41
    mock_result.needs_review = True  # ...not confident
    mock_result.match_details = {"method": "subtitle", "score": 0.41}

    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)

    coordinator = _make_coordinator(monkeypatch, discdb_mappings={})

    await coordinator._match_single_file_inner(
        job.id, title.id, Path("/tmp/staging/test/title_t00.mkv")
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        assert title.state == TitleState.REVIEW
        # No ENGRAM badge: the matcher never made a confident auto-match.
        assert title.match_source is None


@pytest.mark.asyncio
async def test_match_respects_force_advance_race(monkeypatch):
    """If a title is force-advanced (forced_review=True in match_details) while
    its match task is in flight, the task's result must NOT overwrite the title.
    Without this guard, force-advance / per-track skip can race with matching:
    the task finishes a moment later, clobbers match_details (wiping the
    forced_review flag), and the auto review-escalation immediately re-dispatches
    the title — visible as 'Skip / Force does nothing.'"""
    mc_mod = importlib.import_module("app.services.matching_coordinator")

    # Seed a title already in REVIEW with the forced_review marker (i.e. another
    # path force-advanced it while the matching task was running).
    job, title = await _seed_job_and_title(
        state=TitleState.REVIEW,
        match_details=json.dumps({"forced_review": True, "reason": "stale timeout"}),
    )

    mock_result = MagicMock()
    mock_result.episode_code = "S01E03"
    mock_result.confidence = 0.85
    mock_result.needs_review = False
    mock_result.match_details = {"score": 0.85, "vote_count": 7}

    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)

    coordinator = _make_coordinator(monkeypatch, discdb_mappings={})

    await coordinator._match_single_file_inner(
        job.id, title.id, Path("/tmp/staging/test/title_t00.mkv")
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        # Forced state must survive: REVIEW, no episode, forced_review marker intact.
        assert title.state == TitleState.REVIEW
        assert title.matched_episode is None
        details = json.loads(title.match_details)
        assert details.get("forced_review") is True


@pytest.mark.asyncio
async def test_confident_asr_contradicting_discdb_mapping_is_held_for_review(monkeypatch):
    """A confident ASR match that names a different episode than the disc's
    hash-matched TheDiscDB mapping is not filed: one of them is wrong (Arcane S1
    disc 3: a full-file fallback said S01E01 at 0.81, TheDiscDB said S01E09). The
    title is held with both candidates; neither is applied."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    mc_mod = importlib.import_module("app.services.matching_coordinator")
    job, title = await _seed_job_and_title()

    mock_result = MagicMock()
    mock_result.episode_code = "S01E03"  # ASR says E03
    mock_result.confidence = 0.85
    mock_result.needs_review = False
    mock_result.match_details = {"score": 0.85}
    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)

    mapping = DiscDbTitleMapping(
        index=0,
        title_type="Episode",
        episode_title="Pilot",
        season=1,
        episode=1,
        duration_seconds=2400,
        size_bytes=1024**3,
    )  # DiscDB says E01
    coordinator = _make_coordinator(monkeypatch, discdb_mappings={job.id: [mapping]})

    await coordinator._match_single_file_inner(
        job.id, title.id, Path("/tmp/staging/test/title_t00.mkv")
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        assert title.state == TitleState.REVIEW
        assert title.matched_episode == "S01E03"  # ASR's guess pre-fills the review
        assert title.match_source is None  # neither source applied
        details = json.loads(title.match_details)
        assert details["error"] == mc_mod.DISCDB_DISAGREEMENT_ERROR_CODE
        assert details["score"] == 0.85  # the matcher's own details are kept
        assert "S01E03" in details["message"] and "S01E01 (Pilot)" in details["message"]
        assert details["discdb_disagreement"] == {
            "asr_episode": "S01E03",
            "asr_confidence": 0.85,
            "discdb_episode": "S01E01",
            "discdb_episode_title": "Pilot",
            "discdb_title_type": "Episode",
            "discdb_source": "discdb",
        }
        # The mapping is kept in its plain form, so the review's source toggle
        # (rematch_single_title with "discdb") can apply it.
        assert json.loads(title.discdb_match_details)["matched_episode"] == "S01E01"
        # A denser pass may come back agreeing with the mapping: re-matchable.
        assert mc_mod._is_rematchable_review(title)


@pytest.mark.asyncio
async def test_very_low_asr_falls_back_to_discdb_autoorganize(monkeypatch):
    """When ASR confidence is very low (< 0.5) and a DiscDB mapping exists, the
    DiscDB episode is assigned and auto-organized instead of going to review."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    mc_mod = importlib.import_module("app.services.matching_coordinator")
    job, title = await _seed_job_and_title()

    mock_result = MagicMock()
    mock_result.episode_code = "S01E07"  # weak ASR guess
    mock_result.confidence = 0.41
    mock_result.needs_review = True
    mock_result.match_details = {"score": 0.41}
    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)

    mapping = DiscDbTitleMapping(
        index=0,
        title_type="Episode",
        episode_title="Pilot",
        season=1,
        episode=1,
        duration_seconds=2400,
        size_bytes=1024**3,
    )
    coordinator = _make_coordinator(monkeypatch, discdb_mappings={job.id: [mapping]})

    await coordinator._match_single_file_inner(
        job.id, title.id, Path("/tmp/staging/test/title_t00.mkv")
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        assert title.state == TitleState.MATCHED  # auto-organized, not review
        assert title.matched_episode == "S01E01"  # DiscDB mapping
        assert title.match_source == "discdb"


@pytest.mark.asyncio
async def test_mid_confidence_asr_goes_to_review_not_discdb(monkeypatch):
    """Mid-confidence ASR (0.5 <= conf < 0.7) routes to review as the ASR guess;
    DiscDB is NOT used because ASR is preferred above the 0.5 floor."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    mc_mod = importlib.import_module("app.services.matching_coordinator")
    job, title = await _seed_job_and_title()

    mock_result = MagicMock()
    mock_result.episode_code = "S01E07"
    mock_result.confidence = 0.60
    mock_result.needs_review = True
    mock_result.match_details = {"score": 0.60}
    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)

    mapping = DiscDbTitleMapping(
        index=0,
        title_type="Episode",
        episode_title="Pilot",
        season=1,
        episode=1,
        duration_seconds=2400,
        size_bytes=1024**3,
    )
    coordinator = _make_coordinator(monkeypatch, discdb_mappings={job.id: [mapping]})

    await coordinator._match_single_file_inner(
        job.id, title.id, Path("/tmp/staging/test/title_t00.mkv")
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        assert title.state == TitleState.REVIEW  # ASR guess held for review
        assert title.match_source is None  # DiscDB not applied


@pytest.mark.asyncio
async def test_discdb_match_details_stored_separately(monkeypatch):
    """discdb_match_details should be a copy of match_details at assignment time."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    job, title = await _seed_job_and_title()

    mapping = DiscDbTitleMapping(
        index=0,
        title_type="Episode",
        episode_title="Currahee",
        season=1,
        episode=1,
        duration_seconds=2400,
        size_bytes=1024 * 1024 * 1024,
    )
    coordinator = _make_coordinator(
        monkeypatch,
        discdb_mappings={job.id: [mapping]},
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        await coordinator.try_discdb_assignment(job.id, title, session)

    # Reload and verify both fields match
    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        assert title.discdb_match_details is not None
        assert title.match_details is not None
        # discdb_match_details should equal match_details at assignment time
        assert title.discdb_match_details == title.match_details
        # Both should contain "discdb" source indicator
        assert "discdb" in title.discdb_match_details


@pytest.mark.asyncio
async def test_very_low_asr_no_discdb_mapping_goes_to_review(monkeypatch):
    """4th band: ASR < 0.5 with NO DiscDB mapping routes to REVIEW. The fallback's
    try_discdb_assignment returns False (no mapping), so the title falls through to
    the normal low-confidence review path, keeping the ASR best-guess as a suggestion."""
    mc_mod = importlib.import_module("app.services.matching_coordinator")
    job, title = await _seed_job_and_title()

    mock_result = MagicMock()
    mock_result.episode_code = "S01E07"
    mock_result.confidence = 0.35
    mock_result.needs_review = True
    mock_result.match_details = {"score": 0.35}
    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)

    coordinator = _make_coordinator(monkeypatch, discdb_mappings={})  # no mappings

    await coordinator._match_single_file_inner(
        job.id, title.id, Path("/tmp/staging/test/title_t00.mkv")
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        assert title.state == TitleState.REVIEW
        assert title.matched_episode == "S01E07"  # ASR guess kept as suggestion
        assert title.match_source is None  # DiscDB never applied


async def _match_against_mapping(
    monkeypatch,
    mapping,
    *,
    episode_code: str,
    confidence: float,
    needs_review: bool = False,
    namespace: str | None = None,
    crosswalk: str | None = None,
    conjoined_hint: int | None = None,
    advisory: bool = False,
) -> DiscTitle:
    """Run one ASR result through _match_single_file_inner beside one mapping.

    ``mapping`` is None for a job without one (no hash match). ``namespace`` and
    ``crosswalk`` make the job TheTVDB-numbered.
    """
    mc_mod = importlib.import_module("app.services.matching_coordinator")
    job, title = await _seed_job_and_title()
    if namespace:
        async with _unit_session_factory() as session:
            stored = await session.get(DiscJob, job.id)
            stored.episode_namespace = namespace
            stored.episode_crosswalk_json = crosswalk
            await session.commit()

    mock_result = MagicMock()
    mock_result.episode_code = episode_code
    mock_result.confidence = confidence
    mock_result.needs_review = needs_review
    mock_result.match_details = {"score": confidence}
    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)

    mappings = {job.id: [mapping]} if mapping is not None else {}
    coordinator = _make_coordinator(monkeypatch, discdb_mappings=mappings)
    await coordinator._match_single_file_inner(
        job.id,
        title.id,
        Path("/tmp/staging/test/title_t00.mkv"),
        conjoined_hint=conjoined_hint,
        advisory=advisory,
    )
    async with _unit_session_factory() as session:
        return await session.get(DiscTitle, title.id)


def _episode_mapping(
    episode: int, episodes: list[int] | None = None, index: int = 0, season: int = 1
):
    from app.core.discdb_classifier import DiscDbTitleMapping

    return DiscDbTitleMapping(
        index=index,
        title_type="Episode",
        episode_title="Mapped",
        season=season,
        episode=episode,
        episodes=episodes or [episode],
        duration_seconds=2400,
        size_bytes=1024**3,
    )


@pytest.mark.asyncio
async def test_confident_asr_agreeing_with_discdb_mapping_is_matched(monkeypatch):
    """Agreement changes nothing: the ASR match is filed as before."""
    title = await _match_against_mapping(
        monkeypatch, _episode_mapping(3), episode_code="S01E03", confidence=0.85
    )
    assert title.state == TitleState.MATCHED
    assert title.matched_episode == "S01E03"
    assert title.match_source == "engram"
    assert "error" not in json.loads(title.match_details)


@pytest.mark.asyncio
@pytest.mark.parametrize("mapping", [None, _episode_mapping(1, index=5)])
async def test_confident_asr_without_a_mapping_for_the_title_is_matched(monkeypatch, mapping):
    """No hash match, or no mapping for this title: ASR decides as before."""
    title = await _match_against_mapping(
        monkeypatch, mapping, episode_code="S01E03", confidence=0.85
    )
    assert title.state == TitleState.MATCHED
    assert title.matched_episode == "S01E03"
    assert title.match_source == "engram"


@pytest.mark.asyncio
async def test_below_floor_asr_still_takes_the_discdb_mapping(monkeypatch):
    """Below DISCDB_FALLBACK_ASR_FLOOR the mapping is applied, as before."""
    title = await _match_against_mapping(
        monkeypatch,
        _episode_mapping(9),
        episode_code="S01E01",
        confidence=0.3,
        needs_review=True,
    )
    assert title.state == TitleState.MATCHED
    assert title.matched_episode == "S01E09"
    assert title.match_source == "discdb"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("confidence", "needs_review", "state", "episode"),
    [
        pytest.param(0.3, True, TitleState.MATCHED, "S00E02", id="fallback-takes-it"),
        pytest.param(0.85, False, TitleState.REVIEW, "S01E01", id="confident-match-is-held"),
    ],
)
async def test_a_season_zero_mapping_counts(monkeypatch, confidence, needs_review, state, episode):
    """Season 0 is a season: a special's mapping is used like any other."""
    title = await _match_against_mapping(
        monkeypatch,
        _episode_mapping(2, season=0),
        episode_code="S01E01",
        confidence=confidence,
        needs_review=needs_review,
    )
    assert title.state == state
    assert title.matched_episode == episode


@pytest.mark.asyncio
async def test_combined_mapping_does_not_agree_with_one_of_its_episodes(monkeypatch):
    """A mapping claiming E01-E02 against a match on E01 alone would drop E02 from
    the library: held, not filed."""
    mc_mod = importlib.import_module("app.services.matching_coordinator")
    title = await _match_against_mapping(
        monkeypatch, _episode_mapping(1, [1, 2]), episode_code="S01E01", confidence=0.85
    )
    assert title.state == TitleState.REVIEW
    details = json.loads(title.match_details)
    assert details["error"] == mc_mod.DISCDB_DISAGREEMENT_ERROR_CODE
    assert details["discdb_disagreement"]["discdb_episode"] == "S01E01-E02"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title_type", "listed"), [("Extra", "an extra"), ("", "a title with no episode")]
)
async def test_confident_asr_on_a_non_episode_mapping_is_held(monkeypatch, title_type, listed):
    """TheDiscDB lists the title as an extra, or leaves it untyped: a confident
    episode match for it is held rather than filed as that episode."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    mc_mod = importlib.import_module("app.services.matching_coordinator")
    mapping = DiscDbTitleMapping(index=0, title_type=title_type, duration_seconds=1168)
    title = await _match_against_mapping(
        monkeypatch, mapping, episode_code="S02E09", confidence=0.85
    )
    assert title.state == TitleState.REVIEW
    assert title.matched_episode == "S02E09"
    details = json.loads(title.match_details)
    assert details["error"] == mc_mod.DISCDB_DISAGREEMENT_ERROR_CODE
    assert listed in details["message"] and "S02E09" in details["message"]
    assert details["discdb_disagreement"] == {
        "asr_episode": "S02E09",
        "asr_confidence": 0.85,
        "discdb_episode": None,
        "discdb_title_type": title_type,
        "discdb_source": "discdb",
    }
    # No episode to restore, so the review's source toggle stays hidden.
    assert title.discdb_match_details is None


@pytest.mark.asyncio
async def test_held_mid_confidence_match_records_the_contradicting_mapping(monkeypatch):
    """A match already held for review (0.62, above the floor) gains the mapping's
    contradiction, so the review page shows it (Arcane S2 disc 2, title 6)."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    mc_mod = importlib.import_module("app.services.matching_coordinator")
    mapping = DiscDbTitleMapping(index=0, title_type="", duration_seconds=1168)
    title = await _match_against_mapping(
        monkeypatch, mapping, episode_code="S02E09", confidence=0.62, needs_review=True
    )
    assert title.state == TitleState.REVIEW
    assert title.match_source is None
    details = json.loads(title.match_details)
    assert details["error"] == mc_mod.DISCDB_DISAGREEMENT_ERROR_CODE
    assert details["discdb_disagreement"]["discdb_title_type"] == ""


@pytest.mark.asyncio
async def test_a_title_type_outside_episode_and_movie_holds_a_confident_match(monkeypatch):
    """A type the list doesn't name (a deleted scene, say) is not an episode either."""
    from app.core.discdb_classifier import DiscDbTitleMapping

    mc_mod = importlib.import_module("app.services.matching_coordinator")
    mapping = DiscDbTitleMapping(index=0, title_type="DeletedScene", duration_seconds=300)
    title = await _match_against_mapping(
        monkeypatch, mapping, episode_code="S01E03", confidence=0.85
    )
    assert title.state == TitleState.REVIEW
    details = json.loads(title.match_details)
    assert details["error"] == mc_mod.DISCDB_DISAGREEMENT_ERROR_CODE
    assert "a DeletedScene title" in details["message"]


@pytest.mark.asyncio
async def test_a_runtime_hint_the_multi_episode_review_declines_is_still_compared(monkeypatch):
    """A conjoined-runtime hint alone does not skip the comparison: when the
    multi-episode review then doesn't hold the title (its numbering check
    declines, say), a contradicted match must not be filed."""
    mc_mod = importlib.import_module("app.services.matching_coordinator")
    monkeypatch.setattr(mc_mod, "_apply_multi_episode_review", lambda _title, _hint: False)
    title = await _match_against_mapping(
        monkeypatch, _episode_mapping(1), episode_code="S01E03", confidence=0.85, conjoined_hint=2
    )
    assert title.state == TitleState.REVIEW
    details = json.loads(title.match_details)
    assert details["error"] == mc_mod.DISCDB_DISAGREEMENT_ERROR_CODE


@pytest.mark.asyncio
async def test_a_manual_rematch_keeps_the_contradicting_mapping(monkeypatch):
    """A user's re-match that returns the contradicted episode again still names
    TheDiscDB's answer on the review page, so it can't be confirmed unawares."""
    mc_mod = importlib.import_module("app.services.matching_coordinator")
    title = await _match_against_mapping(
        monkeypatch, _episode_mapping(9), episode_code="S01E01", confidence=0.85, advisory=True
    )
    assert title.state == TitleState.REVIEW
    details = json.loads(title.match_details)
    assert details["forced_review"] is True
    assert details["error"] == mc_mod.DISCDB_DISAGREEMENT_ERROR_CODE
    assert details["discdb_disagreement"]["discdb_episode"] == "S01E09"


@pytest.mark.asyncio
async def test_a_conjoined_track_gets_no_single_episode_toggle(monkeypatch):
    """A track that may hold two episodes records the disagreement, but the review
    page's toggle must not offer to commit the mapping's single episode code."""
    title = await _match_against_mapping(
        monkeypatch, _episode_mapping(1), episode_code="S01E03", confidence=0.85, conjoined_hint=2
    )
    assert title.state == TitleState.REVIEW
    assert "discdb_disagreement" in json.loads(title.match_details)
    assert title.discdb_match_details is None


@pytest.mark.asyncio
async def test_tvdb_job_compares_in_its_own_numbering(monkeypatch):
    """TheDiscDB publishes TMDB numbers. A TheTVDB job compares through its
    crosswalk: TMDB S01E02 is TVDB S01E04, so a match on S01E04 agrees."""
    crosswalk = json.dumps({"S01E04": "S01E02", "S01E05": "S01E03"})
    agreeing = await _match_against_mapping(
        monkeypatch,
        _episode_mapping(2),
        episode_code="S01E04",
        confidence=0.85,
        namespace="tvdb",
        crosswalk=crosswalk,
    )
    assert agreeing.state == TitleState.MATCHED
    assert agreeing.matched_episode == "S01E04"

    contradicting = await _match_against_mapping(
        monkeypatch,
        _episode_mapping(2),
        episode_code="S01E05",
        confidence=0.85,
        namespace="tvdb",
        crosswalk=crosswalk,
    )
    assert contradicting.state == TitleState.REVIEW
    details = json.loads(contradicting.match_details)
    assert details["discdb_disagreement"]["discdb_episode"] == "S01E04"


@pytest.mark.asyncio
async def test_tvdb_job_without_a_translation_keeps_the_asr_match(monkeypatch):
    """A mapping with no 1:1 TheTVDB equivalent cannot be compared: unchanged."""
    title = await _match_against_mapping(
        monkeypatch,
        _episode_mapping(1),
        episode_code="S01E07",
        confidence=0.85,
        namespace="tvdb",
        crosswalk=None,
    )
    assert title.state == TitleState.MATCHED
    assert title.matched_episode == "S01E07"


@pytest.mark.asyncio
async def test_multi_episode_track_keeps_its_own_review(monkeypatch):
    """A confirmed multi-episode verdict takes its own review, not this one."""
    mc_mod = importlib.import_module("app.services.matching_coordinator")
    job, title = await _seed_job_and_title()
    mock_result = MagicMock()
    mock_result.episode_code = "S01E03"
    mock_result.confidence = 0.85
    mock_result.needs_review = False
    mock_result.match_details = {
        "multi_episode": {"is_multi_episode": True, "codes": ["S01E03", "S01E04"]}
    }
    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)
    coordinator = _make_coordinator(monkeypatch, discdb_mappings={job.id: [_episode_mapping(1)]})

    await coordinator._match_single_file_inner(
        job.id, title.id, Path("/tmp/staging/test/title_t00.mkv")
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
        details = json.loads(title.match_details)
        assert title.state == TitleState.REVIEW
        assert details["error"] == mc_mod.MULTI_EPISODE_ERROR_CODE
        assert "discdb_disagreement" not in details


@pytest.mark.asyncio
@pytest.mark.parametrize(("asr_code", "held"), [("S01E03", True), ("S01E01", False)])
async def test_held_disagreement_is_never_fingerprinted_or_contributed(monkeypatch, asr_code, held):
    """A match held for a TheDiscDB disagreement may be wrong, so it must not be
    fingerprinted or published to the network. The agreeing case runs the same
    setup and does both, so the held case cannot pass by the setup skipping them."""
    from types import SimpleNamespace

    mc_mod = importlib.import_module("app.services.matching_coordinator")
    job, title = await _seed_job_and_title()
    async with _unit_session_factory() as session:
        stored = await session.get(DiscJob, job.id)
        stored.tmdb_id = 1234  # the enqueue needs an attributable show
        await session.commit()

    cfg = SimpleNamespace(
        timeout_matching_seconds=0,
        fpcalc_path="fpcalc",
        ffmpeg_path="ffmpeg",
        contribution_pseudonym="tester",
        enable_fingerprint_contributions=True,
    )
    monkeypatch.setattr("app.services.config_service.get_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr(mc_mod, "_plan_file_audio", lambda _path: None)
    monkeypatch.setattr(mc_mod, "_may_fingerprint", lambda _plan: True)
    fingerprint = MagicMock()
    fingerprint.to_blob.return_value = b"fingerprint"
    extractor = MagicMock()
    extractor.return_value.extract = AsyncMock(return_value=fingerprint)
    monkeypatch.setattr("app.matcher.chromaprint_extractor.ChromaprintExtractor", extractor)
    queue = MagicMock()
    queue.return_value.enqueue = AsyncMock()
    monkeypatch.setattr("app.services.contribution_queue.ContributionQueue", queue)

    mock_result = MagicMock()
    mock_result.episode_code = asr_code
    mock_result.confidence = 0.85
    mock_result.needs_review = False
    mock_result.match_details = {"score": 0.85}
    mock_curator = MagicMock()
    mock_curator.match_single_file = AsyncMock(return_value=mock_result)
    monkeypatch.setattr(mc_mod, "episode_curator", mock_curator)
    coordinator = _make_coordinator(monkeypatch, discdb_mappings={job.id: [_episode_mapping(1)]})

    await coordinator._match_single_file_inner(
        job.id, title.id, Path("/tmp/staging/test/title_t00.mkv")
    )

    async with _unit_session_factory() as session:
        title = await session.get(DiscTitle, title.id)
    if held:
        assert title.state == TitleState.REVIEW
        assert title.chromaprint_blob is None
        extractor.return_value.extract.assert_not_awaited()
        queue.return_value.enqueue.assert_not_awaited()
    else:
        assert title.state == TitleState.MATCHED
        assert title.chromaprint_blob == b"fingerprint"
        extractor.return_value.extract.assert_awaited_once()
        queue.return_value.enqueue.assert_awaited_once()
