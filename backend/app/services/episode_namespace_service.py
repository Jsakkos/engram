"""Decide, switch and dismiss a job's episode namespace (spec 2026-10-08).

``decide_job_namespace`` runs once per subtitle download (the one point every
TV job passes after its show and season are known, and the point matching
already waits on). A job without a season decides in its all-seasons download,
over the seasons that download fetches (#876). It never raises: any TVDB
problem leaves the job on TMDB.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from loguru import logger
from sqlalchemy import update

from app.core import episode_namespace as ns
from app.database import async_session
from app.matcher import tmdb_client, tvdb_client
from app.models.disc_job import ContentType, DiscJob, DiscTitle, JobState
from app.models.show_ordering import ShowOrderingPreference


class TvdbUnavailableError(RuntimeError):
    """No usable TheTVDB comparison, so the job stays on TMDB numbering.

    ``str(error)`` is the reason, in whole sentences shown to the user as is
    (#1005). ``temporary`` separates an outage, worth retrying, from a key, show
    link or season that will not change by waiting. ``tvdb_id`` is the show's
    TheTVDB id when the lookup got that far.
    """

    def __init__(
        self, message: str, *, temporary: bool = False, tvdb_id: int | None = None
    ) -> None:
        super().__init__(message)
        self.temporary = temporary
        self.tvdb_id = tvdb_id


class NotInReviewError(ValueError):
    """The job left review while the switch was fetching rosters; nothing changed."""


async def _rosters(
    tmdb_id: int, season: int, config, tvdb_id: int | None
) -> tuple[int, list[dict], list[dict]]:
    """Both catalogues' rosters for ``season``; ``TvdbUnavailableError`` says what is missing."""
    key = tvdb_client.resolve_api_key(config)
    if not key:
        raise TvdbUnavailableError("No TheTVDB API key is set. Add one in Settings.")
    if tvdb_id is None:
        try:
            tvdb_id = await asyncio.to_thread(
                tmdb_client.load_tvdb_id, str(tmdb_id), config.tmdb_api_key
            )
        except tmdb_client.TvdbIdLookupError:
            raise TvdbUnavailableError(
                "TMDB could not be reached to look up the show on TheTVDB. "
                "Check the TMDB token in Settings, or try again later.",
                temporary=True,
            ) from None
    if not tvdb_id:
        raise TvdbUnavailableError(
            "TMDB has no TheTVDB link for this show, so Engram cannot find it on TheTVDB."
        )
    tmdb_eps, tvdb_eps = await asyncio.gather(
        asyncio.to_thread(
            tmdb_client.fetch_season_episodes, str(tmdb_id), season, config.tmdb_api_key
        ),
        asyncio.to_thread(tvdb_client.load_season_roster, tvdb_id, season, api_key=key),
        return_exceptions=True,
    )
    if isinstance(tvdb_eps, tvdb_client.TvdbLookupError):
        raise TvdbUnavailableError(
            str(tvdb_eps), temporary=tvdb_eps.reason == "unavailable", tvdb_id=tvdb_id
        ) from tvdb_eps
    for result in (tmdb_eps, tvdb_eps):
        if isinstance(result, BaseException):
            raise result
    if not tmdb_eps:
        # The TMDB client reports a failed request and an empty season alike.
        raise TvdbUnavailableError(
            f"TMDB returned no episodes for season {season}, which Engram needs to compare "
            "the two numberings.",
            temporary=True,
            tvdb_id=tvdb_id,
        )
    return tvdb_id, tmdb_eps, tvdb_eps


def _crosswalk_json(season: int, tmdb_eps: list[dict], tvdb_eps: list[dict]) -> str:
    return json.dumps(ns.build_crosswalk(season, tmdb_eps, tvdb_eps))


async def _season_rosters(
    tmdb_id: int, seasons: list[int], config, tvdb_id: int | None
) -> tuple[int, dict[int, tuple[list[dict], list[dict]]]]:
    """Both catalogues' rosters for EVERY season in ``seasons``, or TvdbUnavailableError.

    All or nothing: a season either catalogue cannot supply makes the whole
    comparison unusable, because a TheTVDB job's crosswalk must cover every
    season it downloads references for. The first season is fetched alone so
    an outage costs one round trip; the rest are fetched together.
    """
    first, *rest = seasons
    tvdb_id, tmdb_eps, tvdb_eps = await _rosters(tmdb_id, first, config, tvdb_id)
    found = {first: (tmdb_eps, tvdb_eps)}
    results = await asyncio.gather(*(_rosters(tmdb_id, s, config, tvdb_id) for s in rest))
    for season, (_, tmdb_eps, tvdb_eps) in zip(rest, results, strict=True):
        found[season] = (tmdb_eps, tvdb_eps)
    return tvdb_id, found


def _first_divergence(rosters: dict[int, tuple[list[dict], list[dict]]]) -> ns.Divergence | None:
    for season in sorted(rosters):
        div = ns.detect_divergence(season, *rosters[season])
        if div is not None:
            return div
    return None


def _multi_season_crosswalk_json(rosters: dict[int, tuple[list[dict], list[dict]]]) -> str:
    # Codes carry their season, so the per-season crosswalks never collide.
    merged: dict[str, str] = {}
    for season in sorted(rosters):
        merged.update(ns.build_crosswalk(season, *rosters[season]))
    return json.dumps(merged)


async def decide_job_namespace(job_id: int, seasons: list[int] | None = None) -> str:
    """Set and return the job's namespace; record divergence when on TMDB.

    A job with a known season compares that season. A job without one (#876)
    compares ``seasons``, the seasons its all-seasons download fetches; without
    them it has nothing to compare and keeps its namespace. Every season must
    come back from both catalogues, or nothing changes (see ``_season_rosters``).
    """
    from app.services.config_service import get_config

    try:
        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if job is None:
                return ns.NAMESPACE_TMDB
            current = job.episode_namespace or ns.NAMESPACE_TMDB
            if job.content_type != ContentType.TV or not job.tmdb_id:
                return current
            season = job.detected_season
            compared = [season] if season is not None else sorted(set(seasons or []))
            if not compared:
                return current
            tmdb_id = job.tmdb_id
            pref = await session.get(ShowOrderingPreference, tmdb_id)
            known_tvdb_id = pref.tvdb_id if pref else None
            if (
                pref is not None
                and pref.ordering != ns.NAMESPACE_TVDB
                and pref.tvdb_suggestion_dismissed
            ):
                # The show does not use TheTVDB and the user declined the
                # suggestion, so nothing a TheTVDB round-trip finds would be
                # shown: skip it. The incoherence repair below needs no network.
                if job.episode_namespace == ns.NAMESPACE_TVDB:
                    job.episode_namespace = ns.NAMESPACE_TMDB
                    job.episode_crosswalk_json = None
                    await session.commit()
                return job.episode_namespace or ns.NAMESPACE_TMDB

        # No session is open across the TMDB/TheTVDB round-trips.
        config = await get_config()
        rosters, fallback_note = None, None
        try:
            tvdb_id, rosters = await _season_rosters(tmdb_id, compared, config, known_tvdb_id)
        except TvdbUnavailableError as e:
            tvdb_id = e.tvdb_id
            fallback_note = f"{e} This disc uses TMDB numbering instead."

        async with async_session() as session:
            job = await session.get(DiscJob, job_id)
            if (
                job is None
                or job.content_type != ContentType.TV
                or job.tmdb_id != tmdb_id
                or job.detected_season != season
            ):
                # Identity changed while we were fetching: do nothing.
                return (job.episode_namespace if job else None) or ns.NAMESPACE_TMDB
            pref = await session.get(ShowOrderingPreference, tmdb_id)
            if pref is not None and tvdb_id and pref.tvdb_id != tvdb_id:
                pref.tvdb_id = tvdb_id

            if pref is not None and pref.ordering == ns.NAMESPACE_TVDB:
                if rosters:
                    job.episode_namespace = ns.NAMESPACE_TVDB
                    job.episode_crosswalk_json = _multi_season_crosswalk_json(rosters)
                    job.episode_namespace_note = None
                else:
                    # Intended: the user explicitly chose TVDB, so say why it isn't used.
                    job.episode_namespace = ns.NAMESPACE_TMDB
                    job.episode_crosswalk_json = None
                    job.episode_namespace_note = fallback_note
            else:
                if job.episode_namespace == ns.NAMESPACE_TVDB:
                    # Incoherent: the job says tvdb but the show no longer prefers it.
                    job.episode_namespace = ns.NAMESPACE_TMDB
                    job.episode_crosswalk_json = None
                if rosters:
                    div = _first_divergence(rosters)
                    job.tvdb_divergence_json = div.to_json() if div else None
            await session.commit()
            return job.episode_namespace or ns.NAMESPACE_TMDB
    except Exception as e:  # noqa: BLE001 - the namespace decision must never fail a job
        logger.warning(f"Episode-namespace decision failed for job {job_id}: {e}", exc_info=True)
        return ns.NAMESPACE_TMDB


def _validate_tv_job(job: DiscJob | None) -> DiscJob:
    if job is None or job.content_type != ContentType.TV or not job.tmdb_id:
        raise ValueError("not an identified TV job")
    return job


async def all_season_numbers(tmdb_id: int) -> list[int]:
    """1..N, the seasons a seasonless job's all-seasons download fetches.

    Same source as ``IdentificationCoordinator._resolve_all_season_numbers``
    (TMDB's season count for the job's own id), so the crosswalk covers exactly
    the seasons references are downloaded for. Empty when TMDB cannot say.
    """
    try:
        count = await asyncio.to_thread(tmdb_client.get_number_of_seasons, str(tmdb_id))
    except Exception as e:  # noqa: BLE001 - the caller refuses the switch instead
        logger.warning(f"Could not resolve the season count for TMDB {tmdb_id}: {e}")
        return []
    return list(range(1, count + 1)) if count and count > 0 else []


async def switch_job_namespace(
    job_id: int, namespace: str, seasons: list[int] | None = None
) -> DiscJob:
    """Move a job (and its show's preference) to ``namespace``.

    A job with a known season compares that season. A job without one (#886)
    compares every season its all-seasons download fetches, all or nothing
    (see ``_season_rosters``), so the crosswalk covers each of them. The route
    passes ``seasons`` (from ``all_season_numbers``) so the re-download fetches
    exactly the seasons the crosswalk was built over; without it they are
    looked up here.

    Raises ``TvdbUnavailableError``, naming the cause, when switching to TVDB
    without a usable comparison, ``ValueError`` for an unknown namespace or a job
    that is not an identified TV job. Re-downloading and re-matching are the caller's job (the
    route).
    """
    from app.services.config_service import get_config

    if namespace not in ns.NAMESPACES:
        raise ValueError(f"namespace must be one of {sorted(ns.NAMESPACES)}")
    async with async_session() as session:
        job = _validate_tv_job(await session.get(DiscJob, job_id))
        tmdb_id, season = job.tmdb_id, job.detected_season
        pref = await session.get(ShowOrderingPreference, tmdb_id)
        known_tvdb_id = pref.tvdb_id if pref else None

    tvdb_id = crosswalk_json = None
    if namespace == ns.NAMESPACE_TVDB:
        # No session is open here, and nothing is written if TheTVDB is down.
        config = await get_config()
        if season is not None:
            tvdb_id, tmdb_eps, tvdb_eps = await _rosters(tmdb_id, season, config, known_tvdb_id)
            crosswalk_json = _crosswalk_json(season, tmdb_eps, tvdb_eps)
        else:
            seasons = seasons or await all_season_numbers(tmdb_id)
            if not seasons:
                raise TvdbUnavailableError(
                    "The show's seasons could not be listed from TMDB.", temporary=True
                )
            tvdb_id, rosters = await _season_rosters(tmdb_id, seasons, config, known_tvdb_id)
            crosswalk_json = _multi_season_crosswalk_json(rosters)

    async with async_session() as session:
        job = _validate_tv_job(await session.get(DiscJob, job_id))
        if job.tmdb_id != tmdb_id or job.detected_season != season:
            raise ValueError("the job's identity changed; try again")
        # Re-checked here, at the write, not only in the route: the review can
        # be finished while the TheTVDB round trips run, and changing the
        # numbering under finalization is exactly what the review-only rule
        # exists to prevent.
        if job.state != JobState.REVIEW_NEEDED:
            raise NotInReviewError("the disc left review; numbering was not changed")
        pref = await session.get(ShowOrderingPreference, tmdb_id)
        if pref is None:
            pref = ShowOrderingPreference(tmdb_id=tmdb_id, ordering="")
            session.add(pref)

        if namespace == ns.NAMESPACE_TVDB:
            pref.tvdb_id = tvdb_id
            pref.ordering = ns.NAMESPACE_TVDB
            pref.episode_group_id = None
            job.episode_namespace = ns.NAMESPACE_TVDB
            job.episode_crosswalk_json = crosswalk_json
            job.tvdb_divergence_json = None  # the suggestion is accepted
        else:
            if pref.ordering == ns.NAMESPACE_TVDB:
                pref.ordering = ""
            # An explicit revert declines TheTVDB: without this the re-download
            # re-detects the divergence and the suggestion reappears at once.
            pref.tvdb_suggestion_dismissed = True
            job.episode_namespace = ns.NAMESPACE_TMDB
            job.episode_crosswalk_json = None
        job.episode_namespace_note = None
        pref.updated_at = datetime.now(UTC)
        job.updated_at = datetime.now(UTC)
        # A title's discdb_match_details holds a code in the OLD numbering. The
        # in-memory DiscDB mappings stay TMDB-raw and are re-translated on the
        # re-match, so drop the stale per-title copies with the switch.
        await session.execute(
            update(DiscTitle).where(DiscTitle.job_id == job_id).values(discdb_match_details=None)
        )
        await session.commit()
        await session.refresh(job)
        return job


async def dismiss_tvdb_suggestion(tmdb_id: int) -> None:
    """Remember that the user declined TheTVDB numbering for this show.

    A new preference row is created with ordering "" so it keeps following the
    global default ordering rather than pinning the show to aired.
    """
    async with async_session() as session:
        pref = await session.get(ShowOrderingPreference, tmdb_id)
        if pref is None:
            pref = ShowOrderingPreference(tmdb_id=tmdb_id, ordering="")
            session.add(pref)
        pref.tvdb_suggestion_dismissed = True
        pref.updated_at = datetime.now(UTC)
        await session.commit()
