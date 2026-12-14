"""Post-rip trailer sweep for movie discs (SPEC-056).

A trailer is only recognisable from its content, so it is ripped first. The
sweep moves its rip into ``<rip dir>/_discarded/``: the organizer's folder
scan (``list_video_files``) is not recursive, so the rip is never swept into
``Extras/``, and nothing is deleted (staging cleanup removes it with the job
dir under the existing policy).
"""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.core.trash_classifier import TRAILER, TRAILER_MAX_SECONDS
from app.models.disc_job import DiscTitle, TitleState
from app.services.finalization_coordinator import DISCARD_REASON_KEY, _merge_match_details

logger = logging.getLogger(__name__)

DISCARDED_SUBDIR = "_discarded"

Verdict = Callable[[Path], Awaitable[str | None]]


async def sweep_post_rip_trailers(titles: list[DiscTitle], *, verdict: Verdict) -> list[DiscTitle]:
    """Discard every short ripped title the verdict calls a trailer. Fail-open."""
    if len(titles) < 2:
        return []
    longest = max(titles, key=lambda t: t.duration_seconds or 0)
    discarded: list[DiscTitle] = []
    for t in titles:
        if t is longest or t.state in (TitleState.FAILED, TitleState.SKIPPED):
            continue
        if not t.output_filename or (t.duration_seconds or 0) > TRAILER_MAX_SECONDS:
            continue
        src = Path(t.output_filename)
        if not src.is_file():
            continue
        try:
            kind = await verdict(src)
        except Exception:  # noqa: BLE001 - a verdict must never break filing
            logger.warning("Trailer sweep: verdict failed for %s", src.name, exc_info=True)
            continue
        if kind != TRAILER:
            continue
        try:
            dest_dir = src.parent / DISCARDED_SUBDIR
            dest_dir.mkdir(exist_ok=True)
            dest = dest_dir / src.name
            os.replace(src, dest)
        except OSError:
            logger.warning("Trailer sweep: could not move %s aside", src.name, exc_info=True)
            continue
        t.output_filename = str(dest)
        t.state = TitleState.FAILED
        t.matched_episode = "skip"
        t.is_extra = False
        t.is_selected = False
        t.match_details = _merge_match_details(
            t.match_details, {DISCARD_REASON_KEY: TRAILER, "reason": "Auto-discarded: trailer"}
        )
        discarded.append(t)
        logger.info("Trailer sweep: discarded %s as a trailer", src.name)
    return discarded


def make_llm_trailer_verdict(config, job_title: str) -> Verdict:
    """Whisper-transcribe the track, then ask the configured LLM."""
    from app.core.ai_client import resolve_ai_base_url
    from app.core.trash_verdict_llm import classify_short_title_via_llm
    from app.matcher.episode_identification import EpisodeMatcher

    cache_dir = (
        Path(config.subtitles_cache_path).expanduser()
        if getattr(config, "subtitles_cache_path", None)
        else Path.home() / ".engram" / "cache"
    )

    async def _verdict(path: Path) -> str | None:
        matcher = EpisodeMatcher(cache_dir=cache_dir, show_name=job_title, min_confidence=0.0)
        transcript = await asyncio.to_thread(matcher.transcribe_full, path)
        if not transcript:
            return None
        return await classify_short_title_via_llm(
            transcript=transcript,
            job_title=job_title,
            provider=config.ai_provider,
            api_key=config.ai_api_key,
            model=getattr(config, "ai_model", "") or None,
            base_url=resolve_ai_base_url(
                config.ai_provider,
                getattr(config, "ai_local_base_url", "") or "",
                getattr(config, "ai_custom_base_url", "") or "",
            ),
        )

    return _verdict
