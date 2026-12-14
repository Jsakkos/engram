"""REST API routes for Engram."""

import asyncio
import io
import json
import logging
import os
import platform
import re
import string
import sys
import zipfile
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

# The endpoint gates live in app/api/guards.py so another router can depend on one
# without importing this module (which imports validation.py back inside function
# bodies, forming an import cycle). Imported here rather than re-exported by alias:
# all three names are used directly below, and tests key dependency_overrides on
# these exact objects via app.api.routes.
# Re-exported: tests and callers import these from routes. They live in
# config_models so config_transfer can use them without an import cycle.
from app.api.config_models import ConfigUpdate, validate_config_update  # noqa: F401
from app.api.guards import (
    check_trusted_host,
    require_custom_header,
    require_debug,
    require_localhost,
    require_localhost_or_lan,
    require_trusted_host,
)
from app.config import settings
from app.core.discdb_exporter import get_makemkv_log_dir
from app.core.episode_codes import parse_episode_code
from app.core.errors import AIProviderError
from app.core.media_formats import (
    IMPORTABLE_VIDEO_EXTENSIONS,
    glob_media,
    is_hidden_file,
    is_importable_video,
    list_video_files,
    media_type_for,
    rglob_media,
)
from app.core.restarter import (
    RESTART_REQUIRED_FIELDS,
    changed_restart_fields,
    restart_now,
    restart_support,
)
from app.core.security import (
    is_allowed_image_url,
    is_within_configured_roots,
    sanitize_log_value,
    sanitize_playlist_field,
)
from app.core.updater import UpdateError, UpdateStatus, update_checker
from app.database import get_session
from app.matcher import tvdb_client
from app.matcher.coverage_tracker import get_cache_status
from app.matcher.episode_identification import reference_coverage
from app.matcher.manual_subtitle_import import (
    MAX_FILES_PER_BATCH,
    CommitInputFile,
    PreviewInputFile,
    classify_files,
    commit_files,
)
from app.matcher.tmdb_client import get_number_of_seasons
from app.models import TERMINAL_JOB_STATES, DiscJob, JobState
from app.models.disc_job import ContentType, DiscPlaylist, DiscTitle, start_rip_refusal
from app.services.identity_prompts import BLOCKING_KINDS
from app.services.import_guard import ImportBlock

logger = logging.getLogger(__name__)

_SIM_DEFAULT_DRIVE = "/dev/sr0" if sys.platform != "win32" else "E:"

router = APIRouter(prefix="/api", tags=["jobs"])

_HOME_PATH = str(Path.home())


def _redact_home(p: object) -> str:
    """Replace the user's home directory in a path string with '~'."""
    return str(p).replace(_HOME_PATH, "~")


async def get_job_or_404(job_id: int, session: AsyncSession = Depends(get_session)) -> DiscJob:
    """FastAPI dependency that loads a job by ID or raises 404."""
    job = await session.get(DiscJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


# Request/Response Models
class JobResponse(BaseModel):
    """Response model for a disc job."""

    id: int
    drive_id: str
    volume_label: str
    content_type: str
    state: str
    current_speed: str
    eta_seconds: int
    progress_percent: float
    current_title: int
    total_titles: int
    error_message: str | None
    detected_title: str | None = None
    detected_season: int | None = None
    subtitle_status: str | None = None
    subtitles_downloaded: int | None = None
    subtitles_total: int | None = None
    subtitles_failed: int | None = None
    review_reason: str | None = None
    # JSON list of same-name TMDB twins (e.g. Frasier 1993 + 2023) recorded at
    # identify time; lets the UI offer "did you mean ...?" on a wrong-show review.
    candidates_json: str | None = None
    # Transient auto-resolution note set during conflict / review escalation
    # (e.g. "Resolving episode conflicts — pass 2 of 3"). Cleared on resolution.
    conflict_status: str | None = None
    # Why classification ran without TMDB (key absent/rejected); None when TMDB
    # participated. Rendered verbatim by the DiscCard degraded-mode alert (#243).
    tmdb_degraded_reason: str | None = None
    # Resolved TMDB identity. tmdb_id is null while identity is unconfirmed (e.g. a
    # same-name collision the analyst withholds an id for) — the dashboard reads that
    # to suppress the dead-end episode-review button, and the re-identify modal shows
    # tmdb_name/tmdb_year/tmdb_id so the user can confirm which show is selected.
    tmdb_id: int | None = None
    tmdb_name: str | None = None
    tmdb_year: int | None = None
    destination_mode: str = "library"
    created_at: datetime | str | None = None
    # Identity CTA for rip-first jobs (walk-away Phase B). Raw JSON string:
    # {"kind": "name"|"season"|"reidentify", "reason": "<human text>"}.
    # Null when no prompt is pending; set by identify_disc's B2 gates and
    # cleared by the answer endpoints / B4 rip-end convergence.
    identity_prompt_json: str | None = None
    # backup_before_rip: "pending" while the whole-disc copy is in flight,
    # then "completed" / "failed" / "skipped". Null when backup isn't in use
    # for this job (the common case today).
    backup_status: str | None = None
    # Why the backup was skipped or failed, in prose the card can show as is.
    # The dashboard needs both: backup_status decides whether to warn at all,
    # this says what to warn about.
    backup_status_reason: str | None = None
    # What MakeMKV is pointed at. The one field that separates a disc-image
    # import from an MKV import (both carry drive_id "import"), and the one
    # that says whether a rip read the disc or the copy.
    source_spec: str | None = None
    # Which disc of a set this job came from (#977). Several review jobs from
    # one series look identical once a title is detected, so the review page
    # shows these beside the season picker. staging_path is the rip's staging
    # folder for a disc and the picked folder (or image) for an import.
    disc_number: int | None = None
    discdb_disc_slug: str | None = None
    staging_path: str | None = None
    # Watchdog-derived stall signal (#718), computed per request from the job
    # manager's activity clock. The WebSocket carries the same two keys via
    # JobManager._broadcast_stall_changes, so REST and WS agree.
    stalled_for_seconds: int | None = None
    looks_stuck: bool = False

    model_config = {"from_attributes": True}


def _job_response(job: DiscJob) -> JobResponse:
    """Serialize a job with its live stall signal attached."""
    from app.services.job_manager import job_manager

    resp = JobResponse.model_validate(job)
    stalled, stuck = job_manager.stall_state(job.id, job.state)
    resp.stalled_for_seconds = stalled
    resp.looks_stuck = stuck
    return resp


class TitleResponse(BaseModel):
    """Response model for a disc title with match results."""

    id: int
    job_id: int
    title_index: int
    duration_seconds: int
    file_size_bytes: int
    chapter_count: int
    is_selected: bool
    output_filename: str | None
    matched_episode: str | None
    match_confidence: float
    match_details: str | None = None
    state: str = "pending"
    video_resolution: str | None = None
    edition: str | None = None
    conflict_resolution: str | None = None
    existing_file_path: str | None = None
    organized_from: str | None = None
    organized_to: str | None = None
    is_extra: bool = False
    match_source: str | None = None
    discdb_match_details: str | None = None
    discdb_flagged: bool = False
    discdb_flag_reason: str | None = None
    # SPEC-058, read-only join of the job's disc_playlists rows (C7): the
    # playlist this title IS, its menu label (Phase 2; None = not read), and the
    # title index whose content this title carries in another audio language.
    # All None when the disc's structure was not read.
    playlist_id: str | None = None
    menu_label: str | None = None
    language_variant_of: int | None = None

    model_config = {"from_attributes": True}


class DiscPlaylistResponse(BaseModel):
    """One playlist from the disc's own structure (SPEC-058). Evidence only."""

    playlist_id: str
    duration_seconds: int
    clip_ids: list[str]
    redundant_of: str | None = None
    menu_label: str | None = None
    menu_label_source: str | None = None
    mapped_title_index: int | None = None


class HistoryJobResponse(BaseModel):
    """Response model for a job in history view."""

    id: int
    volume_label: str
    content_type: str
    state: str
    detected_title: str | None = None
    detected_season: int | None = None
    error_message: str | None = None
    classification_source: str = "heuristic"
    classification_confidence: float = 0.0
    total_titles: int = 0
    content_hash: str | None = None
    discdb_slug: str | None = None
    disc_number: int = 1
    tmdb_id: int | None = None
    created_at: str | None = None
    completed_at: str | None = None
    cleared_at: str | None = None


class JobDetailResponse(BaseModel):
    """Full job detail for history drill-down."""

    id: int
    volume_label: str
    drive_id: str
    content_type: str
    state: str
    detected_title: str | None = None
    detected_season: int | None = None
    disc_number: int = 1
    error_message: str | None = None
    review_reason: str | None = None
    # JSON list of same-name TMDB twins (e.g. Frasier 1993 + 2023) recorded at
    # identify time; lets the UI offer "did you mean ...?" on a wrong-show review.
    candidates_json: str | None = None
    # Identity CTA for rip-first jobs (walk-away Phase B) — see JobResponse.
    identity_prompt_json: str | None = None
    # Transient auto-resolution note (e.g. "Resolving episode conflicts — pass 2 of 3"
    # / "Deep re-matching low-confidence titles — pass 1 of 3"). Set while the
    # finalization coordinator is auto-escalating; cleared on resolution.
    conflict_status: str | None = None
    # Why classification ran without TMDB (key absent/rejected); None when TMDB
    # participated normally (#243).
    tmdb_degraded_reason: str | None = None
    # TheTVDB episode namespace (spec 2026-10-08): which numbering the job
    # matched in, why it fell back (if it did), and any recorded divergence.
    episode_namespace: str = "tmdb"
    episode_namespace_note: str | None = None
    tvdb_divergence_json: str | None = None
    # Classification
    classification_source: str = "heuristic"
    classification_confidence: float = 0.0
    tmdb_id: int | None = None
    tmdb_name: str | None = None
    tmdb_year: int | None = None
    is_ambiguous_movie: bool = False
    # TheDiscDB
    content_hash: str | None = None
    discdb_slug: str | None = None
    discdb_disc_slug: str | None = None
    discdb_mappings: list[dict] | None = None
    # Timestamps
    created_at: str | None = None
    completed_at: str | None = None
    cleared_at: str | None = None
    # Subtitles
    subtitle_status: str | None = None
    subtitles_downloaded: int = 0
    subtitles_total: int = 0
    subtitles_failed: int = 0
    # Paths
    staging_path: str | None = None
    final_path: str | None = None
    # Tracks
    titles: list[TitleResponse] = []


class StatsResponse(BaseModel):
    """Response model for job analytics."""

    total_jobs: int = 0
    completed_jobs: int = 0
    failed_jobs: int = 0
    tv_count: int = 0
    movie_count: int = 0
    total_titles_ripped: int = 0
    avg_processing_seconds: float | None = None
    common_errors: list[dict] = []
    recent_jobs: list[HistoryJobResponse] = []
    # Per-day completed-job counts over the last 14 days, oldest first.
    # Used by the History page throughput sparkline.
    daily_throughput: list[int] = []


class ConfigResponse(BaseModel):
    """Response model for configuration."""

    makemkv_path: str
    makemkv_key: str
    makemkv_min_title_length: int
    staging_path: str
    library_movies_path: str
    library_tv_path: str
    tmdb_api_key: str
    # Whether a TMDB key is stored. The key itself is redacted ("***"/"") above,
    # so the dashboard health banner reads this boolean instead of sniffing the
    # masked value (#243).
    tmdb_configured: bool
    tvdb_api_key: str  # "***" if an override is stored
    # True when SOME TheTVDB key is usable (override or built-in), so the UI
    # can say "built in" without exposing whether one is baked in.
    tvdb_configured: bool
    max_concurrent_matches: int
    enable_gpu_acceleration: bool
    # Background pre-transcription (transcript cache prewarmer)
    enable_background_pretranscription: bool
    pretranscribe_full_file: bool
    ffmpeg_path: str
    conflict_resolution_default: str
    # Analyst thresholds
    analyst_movie_min_duration: int
    analyst_tv_duration_variance: int
    analyst_tv_min_cluster_size: int
    analyst_tv_min_duration: int
    analyst_tv_max_duration: int
    analyst_movie_dominance_threshold: float
    # Ripping coordination
    ripping_file_poll_interval: float
    ripping_stability_checks: int
    ripping_file_ready_timeout: float
    # Sentinel monitoring
    sentinel_poll_interval: float
    # Stale-job watchdog
    watchdog_enabled: bool
    watchdog_poll_seconds: int
    timeout_identifying_seconds: int
    timeout_ripping_seconds: int
    timeout_matching_seconds: int
    timeout_organizing_seconds: int
    timeout_backing_up_seconds: int
    # Disc backup
    backup_before_rip: bool
    backup_path: str
    # Drive behavior
    auto_eject_enabled: bool
    # Staging cleanup
    staging_cleanup_policy: str
    staging_cleanup_days: int
    # Extras & naming
    extras_policy: str
    always_review: bool
    # SPEC-058: read the disc's playlist structure at scan time (capture only).
    structure_capture_enabled: bool
    # SPEC-058 variant policy: household audio languages, comma-separated codes.
    preferred_audio_languages: str
    auto_curate: bool
    auto_curate_review_timeout_minutes: int
    naming_season_format: str
    naming_episode_format: str
    naming_movie_format: str
    naming_movie_file_format: str
    naming_tv_show_format: str
    # Episode ordering (#200) — global default output ordering
    episode_ordering_preference: str
    # AI identification
    ai_identification_enabled: bool
    ai_provider: str
    ai_api_key: str
    ai_model: str
    ai_local_base_url: str
    ai_custom_base_url: str
    ai_episode_matching_enabled: bool
    # Staging watcher
    staging_watch_enabled: bool
    # TheDiscDB
    discdb_enabled: bool
    # TheDiscDB Contributions
    discdb_contributions_enabled: bool
    discdb_contribution_tier: int
    discdb_export_path: str
    discdb_api_key_set: bool  # True if API key is configured (never expose the key)
    discdb_api_url: str
    # OpenSubtitles.com
    opensubtitles_api_key: str  # "***" if set
    opensubtitles_username: str
    opensubtitles_password: str  # "***" if set
    # Import watch folder
    import_watch_path: str | None = None
    import_destination_mode: str = "library"
    # Network access
    allow_lan_access: bool
    # Onboarding
    setup_complete: bool
    # Chromaprint fingerprinting (Phase 1)
    fpcalc_path: str
    enable_fingerprint_contributions: bool
    # Chromaprint Phase 2
    fingerprint_server_url: str | None = None
    fingerprint_disclosure_accepted: bool = False
    fingerprint_disclosure_accepted_at: datetime | None = None
    contribution_pseudonym: str | None = None
    # Notifications
    discord_webhook_url: str = ""
    discord_template_completed: str = ""
    discord_template_failed: str = ""
    discord_template_review: str = ""
    discord_template_ripped: str = ""
    discord_notify_completed: bool = True
    discord_notify_failed: bool = True
    discord_notify_review: bool = True
    discord_notify_ripped: bool = False
    discord_mention_review: str = ""
    dashboard_base_url: str = ""


# How a reviewer answers a "file already exists in library" conflict (#685).
# Omitted = the configured conflict_resolution_default for a movie, "ask" for a TV
# track (the default never applies to TV). A TV "skip" is recorded as a Discard.
ConflictResolution = Literal["overwrite", "rename", "skip"]


# Why a reviewer discarded a title (SPEC-054, SPEC-056). An allowlist, never free
# text: any other string is a 422 from the Literal, and the value is recorded in
# the title's match_details by FinalizationCoordinator._apply_decision_fields.
# Must equal trash_classifier.TRASH_CLASSES (test_discard_reason_allowlist.py).
DiscardReason = Literal["copyright_loop", "trailer", "game_footage", "play_all"]


class _DiscardReasonMixin(BaseModel):
    """A ``discard_reason`` is only meaningful on a Discard (``episode_code == "skip"``)."""

    discard_reason: DiscardReason | None = None

    @model_validator(mode="after")
    def _reason_only_on_discard(self):
        if self.discard_reason is not None and self.episode_code != "skip":
            raise ValueError('discard_reason is only valid with episode_code "skip"')
        return self


class ReviewRequest(_DiscardReasonMixin):
    """Request model for submitting a review decision."""

    title_id: int
    episode_code: str | None = None  # e.g., "S01E01"
    edition: str | None = None  # e.g., "Extended", "Theatrical"
    conflict_resolution: ConflictResolution | None = None


class ReviewDecision(_DiscardReasonMixin):
    """A single title's review decision within a batch (and ``/process``)."""

    title_id: int
    episode_code: str | None = None  # e.g., "S01E01", "extra", "skip"
    edition: str | None = None  # e.g., "Extended", "Theatrical"
    conflict_resolution: ConflictResolution | None = None


class ReviewBatchRequest(BaseModel):
    """Request model for submitting multiple review decisions at once."""

    decisions: list[ReviewDecision] = Field(..., min_length=1)


class ProcessRequest(BaseModel):
    """Body of the non-blocking ``POST /jobs/{id}/process`` (SPEC-052).

    Same decision shape as the batch; empty means "just process what is
    already matched", which the legacy ``/process-matched`` call did.
    """

    decisions: list[ReviewDecision] = Field(default_factory=list)


def _history_job_dict(j: DiscJob) -> dict:
    """Serialize a job into the HistoryJobResponse dict shape."""
    return {
        "id": j.id,
        "volume_label": j.volume_label,
        "content_type": j.content_type,
        "state": j.state,
        "detected_title": j.detected_title,
        "detected_season": j.detected_season,
        "error_message": j.error_message,
        "classification_source": j.classification_source,
        "classification_confidence": j.classification_confidence,
        "total_titles": j.total_titles,
        "content_hash": j.content_hash,
        "discdb_slug": j.discdb_slug,
        "disc_number": j.disc_number,
        "tmdb_id": j.tmdb_id,
        "created_at": j.created_at.isoformat() if j.created_at else None,
        "completed_at": j.completed_at.isoformat() if j.completed_at else None,
        "cleared_at": j.cleared_at.isoformat() if j.cleared_at else None,
    }


def _export_status(job: DiscJob) -> str:
    """Classify a job's TheDiscDB export status."""
    if job.submitted_at:
        return "submitted"
    if job.exported_at is None:
        return "pending"
    if job.exported_at.year == 1970:
        return "skipped"
    return "exported"


# A terminal job is finished and lives on in /api/jobs/history; everything else
# is either in flight or parked waiting on the user. TERMINAL_JOB_STATES is the
# canonical definition (app/models/disc_job.py), shared with the state machine
# and the import guard, so adding a state cannot leave these views disagreeing.
#
# How many *finished* jobs the dashboard keeps on screen before they fall off
# the bottom. Non-terminal jobs are exempt from this cap; see list_jobs.
RECENT_TERMINAL_JOB_LIMIT = 10


# Routes
@router.get("/encoding")
async def list_encoding() -> dict[str, list[dict]]:
    """Post-organize AV1/x265 encodes: ``{"active": [...], "failed": [...]}``.

    ``active`` seeds a client that connected mid-encode; ``encode_progress``
    WebSocket messages update it from there. Rows: file, destination_folder,
    percent, eta, speed, codec, codec_class, forced, started_at. ``failed`` is a
    ring buffer of the last 20 failed encodes, newest first: file, source,
    destination_folder, reason, codec_class, forced, failed_at (``source`` is what ``POST /api/encoding/retry`` takes).
    In-memory and process-local by design: a queued file is not listed, and
    nothing survives a restart (neither does the encode).
    """
    from app.services import encode_hook

    return encode_hook.encoding_status()


class EncodeRetryRequest(BaseModel):
    file: str = Field(..., min_length=1, description="Absolute path of the source .mkv")
    codec_class: str | None = Field(
        default=None,
        description=(
            "Force this codec class instead of the classifier's decision: passthrough, "
            "animation, live_action_grainy or live_action_clean. Persisted as the file's pin."
        ),
    )


class EncodeOverrideRequest(BaseModel):
    file: str = Field(..., min_length=1, description="Absolute path of the source .mkv")
    codec_class: str = Field(
        ...,
        min_length=1,
        description="passthrough, animation, live_action_grainy or live_action_clean",
    )


class EncodeDismissRequest(BaseModel):
    file: str | None = Field(
        default=None,
        description="Absolute source path to clear; omit to clear every failed row",
    )


async def _encode_roots() -> list:
    """Engram's encode domain for this config (see ``encode_hook.domain_roots``)."""
    from app.services import encode_hook
    from app.services.config_service import get_config

    config = await get_config()
    return encode_hook.default_retry_roots([config.library_tv_path, config.library_movies_path])


@router.get(
    "/encoding/library",
    dependencies=[Depends(require_localhost_or_lan)],
)
async def encoding_library() -> dict:
    """Every encode Engram has recorded, grouped by series / film folder.

    Read-only.  Walks the roots ``encode_hook.library_scan_roots`` reports for
    ``.mkv`` sources carrying an ``.engram-av1.json`` marker; the scan is cached
    for ``encode_library.LIBRARY_SCAN_TTL_SECONDS``.  The live registry is
    overlaid on every call, so an in-flight encode shows ``encoding`` and a
    buffered failure ``failed``.  ``encoded_at`` is the marker file's mtime (the
    marker itself carries no timestamp).  Paths are absolute server paths, as in
    ``GET /api/encoding``'s ``destination_folder``.

    The scan roots are *wider* than the encode domain on purpose: markers record
    what was encoded, and they end up in the library once the curator files the
    source there.  Scanning is read-only and never authorises an encode —
    ``POST /api/encoding/retry`` still goes through ``default_retry_roots``.
    """
    from app.services import encode_hook, encode_library
    from app.services.config_service import get_config

    config = await get_config()
    roots = encode_hook.library_scan_roots([config.library_tv_path, config.library_movies_path])
    status = encode_hook.encoding_status()
    return await asyncio.to_thread(
        encode_library.library_snapshot,
        roots,
        tv_root=config.library_tv_path or None,
        movies_root=config.library_movies_path or None,
        status=status,
    )


@router.post(
    "/encoding/dismiss",
    dependencies=[Depends(require_localhost_or_lan)],
)
async def dismiss_encoding(body: EncodeDismissRequest | None = None) -> dict:
    """Clear failed-encode rows from the panel without restarting the app.

    The failure buffer is in-memory and process-local, so a row whose source is
    outside Engram's domain (or a failure the operator has decided not to
    retry) otherwise lingers until the process restarts.  Returns the number of
    rows removed.
    """
    from app.services import encode_hook

    source = body.file if body is not None else None
    return {"dismissed": encode_hook.dismiss_failure(source)}


@router.post(
    "/encoding/retry",
    status_code=202,
    dependencies=[Depends(require_localhost_or_lan)],
)
async def retry_encoding(body: EncodeRetryRequest) -> dict:
    """Force a re-encode of an already-filed ``.mkv`` (e.g. one whose encode failed).

    202 once queued (the encode runs in the background and shows on the panel
    when it holds a slot); 404 when the path is not an existing ``.mkv`` under
    the library roots or the encode staging parent (this route is LAN-reachable,
    so it must not encode arbitrary files); 409 when the file is already
    encoding, the hook is disabled, or ``codec_class`` is given while the
    classifier is disabled; 422 when ``codec_class`` is not one of the four
    offered classes or cannot be forced on this source (AV1 or HDR), or the
    source is inside ``ENGRAM_ENCODE_STAGING``.
    """
    from app.services import encode_hook

    roots = await _encode_roots()
    loop = asyncio.get_running_loop()
    try:
        # Off the loop: a forced class probes the source with ffprobe.
        await asyncio.to_thread(
            encode_hook.retry_encode,
            body.file,
            loop=loop,
            roots=roots,
            codec_class=body.codec_class,
        )
    except encode_hook.RetryError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("Encode retry failed for %s: %s", sanitize_log_value(body.file), exc)
        raise HTTPException(status_code=500, detail="Could not queue the retry") from exc
    response: dict = {"queued": True, "file": body.file}
    if body.codec_class is not None:
        response["codec_class"] = body.codec_class
    return response


@router.get(
    "/encoding/override",
    dependencies=[Depends(require_localhost_or_lan)],
)
async def get_encoding_override(file: str = Query(..., min_length=1)) -> dict:
    """The codec-class pin and last applied class for one source ``.mkv``.

    ``{file, in_domain, done, applied_class, forced, override, classifier_enabled,
    classes}``. ``classes`` lists only the four classes that may be forced.
    Outside Engram's domain: ``in_domain: false`` and no marker is read.
    404 for a path in the domain that is not an existing ``.mkv``.
    """
    from app.services import encode_hook

    roots = await _encode_roots()
    try:
        return await asyncio.to_thread(encode_hook.override_status, file, roots=roots)
    except encode_hook.RetryError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.put(
    "/encoding/override",
    dependencies=[Depends(require_localhost_or_lan)],
)
async def put_encoding_override(body: EncodeOverrideRequest) -> dict:
    """Pin a codec class for a source. Records only; never starts an encode.

    404 outside Engram's domain or for a missing file; 422 for a class that is
    not one of the four offered (``hdr`` and ``interlaced`` included) or cannot
    be forced on this source, or a source inside ``ENGRAM_ENCODE_STAGING``.
    """
    from app.services import encode_hook

    roots = await _encode_roots()
    try:
        return await asyncio.to_thread(
            encode_hook.set_override, body.file, body.codec_class, roots=roots
        )
    except encode_hook.RetryError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("Encode pin failed for %s: %s", sanitize_log_value(body.file), exc)
        raise HTTPException(status_code=500, detail="Could not store the pin") from exc


@router.delete(
    "/encoding/override",
    dependencies=[Depends(require_localhost_or_lan)],
)
async def delete_encoding_override(file: str = Query(..., min_length=1)) -> dict:
    """Clear a source's codec-class pin; the classifier decides again. 404 outside the domain."""
    from app.services import encode_hook

    roots = await _encode_roots()
    try:
        cleared = await asyncio.to_thread(encode_hook.clear_override, file, roots=roots)
    except encode_hook.RetryError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("Encode pin clear failed for %s: %s", sanitize_log_value(file), exc)
        raise HTTPException(status_code=500, detail="Could not clear the pin") from exc
    return {"cleared": cleared}


@router.get("/jobs", response_model=list[JobResponse])
async def list_jobs(session: AsyncSession = Depends(get_session)) -> list[JobResponse]:
    """List active disc jobs (excludes cleared/archived jobs).

    The dashboard is a recency window, but the cap applies to *finished* jobs
    only. A non-terminal job - above all REVIEW_NEEDED, which waits on a human
    indefinitely - must never age out behind newer discs: history shows only
    terminal states, so a job pushed off this list would be visible nowhere at
    all. Non-terminal jobs are bounded in practice by the number of drives, so
    exempting them cannot make this list unbounded in normal use.
    """
    uncleared = DiscJob.cleared_at.is_(None)

    # Resolve the capped tail of finished jobs first, then fetch both groups in
    # one ordered query so the caller gets a single created_at-desc sequence.
    recent_terminal_ids = (
        (
            await session.execute(
                select(DiscJob.id)
                .where(uncleared, DiscJob.state.in_(list(TERMINAL_JOB_STATES)))
                .order_by(DiscJob.created_at.desc())
                .limit(RECENT_TERMINAL_JOB_LIMIT)
            )
        )
        .scalars()
        .all()
    )

    result = await session.execute(
        select(DiscJob)
        .where(
            uncleared,
            or_(
                DiscJob.state.not_in(list(TERMINAL_JOB_STATES)),
                DiscJob.id.in_(recent_terminal_ids),
            ),
        )
        .order_by(DiscJob.created_at.desc())
    )
    return [_job_response(j) for j in result.scalars().all()]


# Escape character for the History search LIKE patterns.
_LIKE_ESCAPE = "\\"


def _history_search_clause(q: str):
    """Case-insensitive substring match across the text a user would search by.

    Covers the volume label, detected and TMDB titles, the failure text, and
    any title's matched episode code. ``%``, ``_`` and the escape character are
    escaped so a query like ``100%`` is literal, not a wildcard.
    """
    escaped = q.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
    escaped = escaped.replace("%", _LIKE_ESCAPE + "%").replace("_", _LIKE_ESCAPE + "_")
    pattern = f"%{escaped}%"
    episode_hit = (
        select(DiscTitle.id)
        .where(
            DiscTitle.job_id == DiscJob.id,
            DiscTitle.matched_episode.ilike(pattern, escape=_LIKE_ESCAPE),
        )
        .exists()
    )
    return or_(
        DiscJob.volume_label.ilike(pattern, escape=_LIKE_ESCAPE),
        DiscJob.detected_title.ilike(pattern, escape=_LIKE_ESCAPE),
        DiscJob.tmdb_name.ilike(pattern, escape=_LIKE_ESCAPE),
        DiscJob.error_message.ilike(pattern, escape=_LIKE_ESCAPE),
        episode_hit,
    )


def _history_filters(
    state: JobState | None,
    include_all_states: bool,
    content_type: str | None,
    q: str | None = None,
) -> list:
    """WHERE clauses defining the History job set.

    The one definition shared by ``/jobs/history`` (the table) and
    ``/jobs/stats`` (the tiles), so the two can never count different jobs.
    Defaults to finished jobs (terminal states); an explicit ``state`` is
    honoured for any state and ``include_all_states`` drops the state filter,
    which is what keeps History the backstop for a long-parked review job.
    """
    clauses: list = []
    if state is not None:
        clauses.append(DiscJob.state == state)
    elif not include_all_states:
        clauses.append(DiscJob.state.in_(list(TERMINAL_JOB_STATES)))
    if content_type:
        clauses.append(DiscJob.content_type == content_type)
    if q and q.strip():
        clauses.append(_history_search_clause(q.strip()))
    return clauses


@router.get("/jobs/history", response_model=list[HistoryJobResponse])
async def get_job_history(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    content_type: str | None = None,
    state: JobState | None = None,
    include_all_states: bool = False,
    q: str | None = Query(None, max_length=200),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """Get job history with pagination and filtering.

    ``q`` is a case-insensitive text search (label, titles, episode codes,
    error text) applied before paging, so it spans every page.

    Defaults to finished jobs (completed/failed), which is what "history" means
    to a user. An explicit ``state`` is honoured for *any* state, and
    ``include_all_states=true`` drops the filter entirely - together these make
    history a guaranteed backstop: every job ever created is reachable from
    here, including a REVIEW_NEEDED job that has been parked for weeks.
    """
    query = select(DiscJob).where(*_history_filters(state, include_all_states, content_type, q))

    query = (
        query.order_by(DiscJob.completed_at.desc().nulls_last(), DiscJob.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    result = await session.execute(query)
    jobs = result.scalars().all()

    return [_history_job_dict(j) for j in jobs]


@router.get("/jobs/stats", response_model=StatsResponse)
async def get_job_stats(
    content_type: str | None = None,
    state: JobState | None = None,
    include_all_states: bool = False,
    q: str | None = Query(None, max_length=200),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Get job analytics for the same job set ``/jobs/history`` would list.

    Takes the History filters so the summary tiles describe exactly the rows
    the table shows (see ``_history_filters``), not every job ever created.
    """
    filters = _history_filters(state, include_all_states, content_type, q)
    all_jobs = await session.execute(select(DiscJob).where(*filters))
    jobs = list(all_jobs.scalars().all())

    completed = [j for j in jobs if j.state == JobState.COMPLETED]
    failed = [j for j in jobs if j.state == JobState.FAILED]
    tv_jobs = [j for j in jobs if j.content_type == ContentType.TV]
    movie_jobs = [j for j in jobs if j.content_type == ContentType.MOVIE]

    # Total titles ripped
    title_count_result = await session.execute(
        select(func.count(DiscTitle.id)).where(
            DiscTitle.job_id.in_(select(DiscJob.id).where(*filters))
        )
    )
    total_titles = title_count_result.scalar() or 0

    # Avg processing time (for completed jobs with both timestamps)
    processing_times = []
    for j in completed:
        if j.completed_at and j.created_at:
            delta = (j.completed_at - j.created_at).total_seconds()
            if delta > 0:
                processing_times.append(delta)

    avg_processing = sum(processing_times) / len(processing_times) if processing_times else None

    # Common errors
    error_counts: dict[str, int] = {}
    for j in failed:
        msg = j.error_message or "Unknown error"
        key = msg[:100]
        error_counts[key] = error_counts.get(key, 0) + 1

    common_errors = sorted(
        [{"message": k, "count": v} for k, v in error_counts.items()],
        key=lambda x: x["count"],
        reverse=True,
    )[:5]

    # Recent 10 jobs
    recent_result = await session.execute(
        select(DiscJob).where(*filters).order_by(DiscJob.created_at.desc()).limit(10)
    )
    recent = recent_result.scalars().all()

    # 14-day throughput: count of completions per day in server-local time, oldest first.
    # Engram is self-hosted, so server local time matches the user's calendar day —
    # bucketing by UTC would mis-attribute evening completions in negative-UTC timezones
    # to the next day.
    now_local = datetime.now().astimezone()
    today = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    daily_throughput: list[int] = [0] * 14
    for j in completed:
        if not j.completed_at:
            continue
        completed_at = j.completed_at
        if completed_at.tzinfo is None:
            completed_at = completed_at.replace(tzinfo=UTC)
        local_completed = completed_at.astimezone()
        day_start = local_completed.replace(hour=0, minute=0, second=0, microsecond=0)
        days_ago = (today - day_start).days
        if 0 <= days_ago < 14:
            # Index 0 is 13 days ago, index 13 is today.
            daily_throughput[13 - days_ago] += 1

    return {
        "total_jobs": len(jobs),
        "completed_jobs": len(completed),
        "failed_jobs": len(failed),
        "tv_count": len(tv_jobs),
        "movie_count": len(movie_jobs),
        "total_titles_ripped": total_titles,
        "avg_processing_seconds": avg_processing,
        "common_errors": common_errors,
        "recent_jobs": [_history_job_dict(j) for j in recent],
        "daily_throughput": daily_throughput,
    }


@router.get("/jobs/{job_id}", response_model=JobResponse)
async def get_job(job: DiscJob = Depends(get_job_or_404)) -> JobResponse:
    """Get a specific job by ID."""
    return _job_response(job)


@router.get("/jobs/{job_id}/titles", response_model=list[TitleResponse])
async def get_job_titles(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> list[DiscTitle] | list[TitleResponse]:
    """Get all titles with match results for a job.

    When the disc's playlist map was captured (SPEC-058), each title also
    carries its playlist, menu label and language-variant link, joined
    read-only from ``disc_playlists``; without a map those stay null.
    """
    from app.services.disc_structure_service import load_playlist_rows

    result = await session.execute(
        select(DiscTitle).where(DiscTitle.job_id == job.id).order_by(DiscTitle.title_index)
    )
    titles = list(result.scalars().all())
    rows = await load_playlist_rows(session, job.id)
    if not rows:
        return titles
    return _titles_with_structure(titles, rows)


def _titles_with_structure(
    titles: list[DiscTitle], rows: list[DiscPlaylist]
) -> list[TitleResponse]:
    """``TitleResponse`` per title with the SPEC-058 fields joined from ``rows``."""
    from app.core.analyst import mark_language_variants
    from app.services.disc_structure_service import playlist_by_title, title_infos

    pinned = playlist_by_title(rows)
    infos = title_infos(titles, rows)
    mark_language_variants(infos)
    variant_of = {info.index: info.language_variant_of for info in infos}
    responses = []
    for t in titles:
        row = pinned.get(t.title_index)
        responses.append(
            TitleResponse.model_validate(t).model_copy(
                update={
                    "playlist_id": row.playlist_id if row is not None else None,
                    "menu_label": row.menu_label if row is not None else None,
                    "language_variant_of": variant_of.get(t.title_index),
                }
            )
        )
    return responses


@router.get("/jobs/{job_id}/structure", response_model=list[DiscPlaylistResponse])
async def get_job_structure(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> list[DiscPlaylistResponse]:
    """The disc's own playlist map for a job (SPEC-058), in playlist-id order.

    Empty when the structure was never read (capture disabled, not a Blu-ray,
    no backup or mountable disc): that means "unknown", not "no playlists".
    """
    from app.services.disc_structure_service import load_playlist_rows, row_clip_ids

    return [
        DiscPlaylistResponse(
            playlist_id=row.playlist_id,
            duration_seconds=row.duration_seconds or 0,
            clip_ids=row_clip_ids(row),
            redundant_of=row.redundant_of,
            menu_label=row.menu_label,
            menu_label_source=row.menu_label_source,
            mapped_title_index=row.mapped_title_index,
        )
        for row in await load_playlist_rows(session, job.id)
    ]


class RosterEpisode(BaseModel):
    """One episode slot in the season roster with cross-disc coverage."""

    episode_code: str
    episode_number: int
    name: str
    # TMDB runtime in minutes (None when TMDB doesn't carry one). Lets review
    # spot a track holding several episodes: segment-format shows list ~7min
    # episodes while the DVD track is a ~22min three-segment block.
    runtime: int | None = None
    status: Literal["assigned", "duplicate", "missing", "off"]
    assigned_title_ids: list[int]
    # Subtitle-reference availability (the source of truth for auto-matching).
    # ``missing`` means no precomputed vector and no downloaded SRT exist for the
    # episode, so the matcher had nothing to identify it against — the silent gap
    # the review UI must flag. None when the coverage scan was unavailable.
    reference_source: Literal["precomputed", "downloaded", "missing"] | None = None
    has_reference: bool = True


class OrderingOption(BaseModel):
    """One selectable output ordering for a show (#200)."""

    ordering: str  # "aired" | "dvd" (v1 scope)
    label: str  # human label (TMDB group name, e.g. "DVD Order")
    tmdb_type: int  # TMDB episode-group type enum
    diverges: bool  # does this ordering renumber any matched episode on the disc
    projection: dict[str, str] = {}  # canonical "SxxExx" -> projected "SxxExx"


class SeasonRosterResponse(BaseModel):
    """Season episode list (code + name) plus per-episode coverage.

    ``status`` reflects the persisted state: ``assigned`` (one title),
    ``duplicate`` (two+ titles share the episode), ``missing`` (no title but
    inside the disc's covered range — a gap to fill) and ``off`` (outside the
    range, i.e. on another disc). The frontend recomputes status live as the
    user edits unsaved selections.

    The ``ordering_*`` fields (#200) drive the episode-ordering selector: it is
    only surfaced when ``ordering_diverges`` is true (a real renumbering exists
    for this disc), keeping the common single-ordering case silent.
    """

    available: bool
    season_number: int | None = None
    show_id: int | None = None
    episodes: list[RosterEpisode] = []
    reason: str | None = None
    # Season picker (#370): total seasons for the show, populated only while the
    # job's season is unknown (no extra TMDB call on the normal detected path).
    season_count: int | None = None
    # Episode ordering (#200)
    ordering_available: bool = False
    ordering_diverges: bool = False
    current_ordering: str = "aired"
    ordering_options: list[OrderingOption] = []
    # TheTVDB episode namespace (spec 2026-10-08). episode_source is the
    # numbering the roster (and the job's matching) uses, "tmdb" or "tvdb", and
    # drives the attribution link; tvdb_suggestion (the stored divergence:
    # {"season", "tmdb", "tvdb"} episode counts) drives the "numbered
    # differently" notice; namespace_note explains a fallback to TMDB.
    episode_source: str = "tmdb"
    tvdb_suggestion: dict | None = None
    namespace_note: str | None = None


@router.get("/jobs/{job_id}/season-roster", response_model=SeasonRosterResponse)
async def get_season_roster(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
    season: int | None = Query(
        default=None, ge=0, description="Override season (unknown-season picker, #370)"
    ),
) -> SeasonRosterResponse:
    """Season episode list with per-episode coverage for the review UI.

    ``?season=N`` overrides the job's detected season so the review page can
    browse rosters for discs whose label carried no season (#370).
    """
    if job.content_type != ContentType.TV:
        return SeasonRosterResponse(available=False, reason="Not a TV disc")

    effective_season = season if season is not None else job.detected_season

    # Season-picker support (#370): while the job's season is unknown, report
    # how many seasons exist so the prompt/picker can render options. The
    # lookup is best-effort decoration — a TMDB failure must not break review.
    season_count: int | None = None
    if job.tmdb_id and job.detected_season is None:
        try:
            season_count = await asyncio.to_thread(get_number_of_seasons, str(job.tmdb_id))
        except Exception as e:  # noqa: BLE001 — picker is best-effort decoration
            logger.debug(
                "Season-count lookup failed for show %s: %s",
                sanitize_log_value(job.tmdb_id),
                sanitize_log_value(str(e)),
            )
            season_count = None

    if not job.tmdb_id or effective_season is None:
        return SeasonRosterResponse(
            available=False,
            season_number=effective_season,
            show_id=job.tmdb_id,
            season_count=season_count,
            reason="Show or season not identified yet",
        )

    season_num = effective_season
    # Imported here (not at module level) so tests can patch season_episodes.
    from app.core.episode_namespace import NAMESPACE_TVDB, namespace_context, season_episodes
    from app.core.match_language import match_language_context
    from app.services.config_service import get_config

    config = await get_config()
    namespace = job.episode_namespace or "tmdb"
    # The roster comes from the job's numbering: TheTVDB for a TVDB job, TMDB
    # otherwise. The fetch is a synchronous HTTP call; run it off the event loop
    # so a slow lookup doesn't stall other requests / WS pushes. to_thread copies
    # the context, so the bound namespace reaches the worker thread.
    with namespace_context(namespace):
        episodes_raw = await asyncio.to_thread(
            season_episodes, str(job.tmdb_id), season_num, config.tmdb_api_key
        )
    if not episodes_raw:
        # A TVDB job never falls back to TMDB numbering, so name the real source.
        source_name = "TheTVDB" if namespace == NAMESPACE_TVDB else "TMDB"
        return SeasonRosterResponse(
            available=False,
            season_number=season_num,
            show_id=job.tmdb_id,
            season_count=season_count,
            reason=f"Could not load season episodes from {source_name}",
            episode_source=namespace,
            namespace_note=job.episode_namespace_note,
        )

    # Map this season's matched episodes → the title ids claiming them.
    result = await session.execute(
        select(DiscTitle).where(DiscTitle.job_id == job.id).order_by(DiscTitle.title_index)
    )
    assigned: dict[int, list[int]] = {}
    for title in result.scalars().all():
        parsed = parse_episode_code(title.matched_episode)
        if not parsed or parsed[0] != season_num:
            continue
        # A combined track ("S01E01-E03") occupies EVERY episode it claims,
        # so the roster shows all three slots filled by that one title rather
        # than two phantom gaps beside it.
        for episode_number in parsed[1]:
            assigned.setdefault(episode_number, []).append(title.id)

    present = sorted(assigned)
    lo, hi = (present[0], present[-1]) if present else (0, -1)

    # Per-episode subtitle-reference availability: which episodes the matcher
    # actually had a reference for (precomputed vector or downloaded SRT) vs the
    # silent gap (none). Best-effort decoration off the event loop — a cache-scan
    # failure must never break review, so we default every slot to "has a
    # reference" rather than crying wolf.
    cache_dir = Path(config.subtitles_cache_path).expanduser()
    episode_numbers = [ep["episode_number"] for ep in episodes_raw]
    try:
        # Bound so the scan reads the job's own reference folder.
        with namespace_context(namespace), match_language_context(job.match_language):
            coverage = await asyncio.to_thread(
                reference_coverage,
                cache_dir,
                job.tmdb_id,
                job.detected_title or "",
                season_num,
                episode_numbers,
            )
    except Exception as e:  # noqa: BLE001 — coverage is decoration, not load-bearing
        logger.debug(
            "Reference-coverage scan failed for show %s S%s: %s",
            sanitize_log_value(job.tmdb_id),
            sanitize_log_value(f"{season_num:02d}"),
            sanitize_log_value(str(e)),
        )
        coverage = {}

    episodes = [
        RosterEpisode(
            episode_code=(code := f"S{season_num:02d}E{ep['episode_number']:02d}"),
            episode_number=ep["episode_number"],
            name=ep.get("name") or "",
            runtime=ep.get("runtime"),
            status=(
                "duplicate"
                if len(assigned.get(ep["episode_number"], [])) > 1
                else "assigned"
                if len(assigned.get(ep["episode_number"], [])) == 1
                else "missing"
                if lo <= ep["episode_number"] <= hi
                else "off"
            ),
            assigned_title_ids=assigned.get(ep["episode_number"], []),
            reference_source=coverage.get(code),
            has_reference=coverage.get(code, "precomputed") != "missing",
        )
        for ep in episodes_raw
    ]

    # Episode-ordering options (#200): which orderings exist for this show and
    # whether any renumbers an episode actually matched on this disc. Cached at
    # the TMDB layer; off-thread so a cold fetch doesn't stall the event loop.
    from app.core import episode_ordering
    from app.services.episode_ordering_service import resolve_show_ordering

    current_ordering, _ = await resolve_show_ordering(job.tmdb_id, session)
    roster_pairs = [(season_num, ep["episode_number"]) for ep in episodes_raw]
    matched_pairs = [(season_num, ep_num) for ep_num in present]
    ordering_data = await asyncio.to_thread(
        episode_ordering.build_ordering_options,
        str(job.tmdb_id),
        season_num,
        roster_pairs,
        matched_pairs,
        config.tmdb_api_key,
        current_ordering,
    )

    # TheTVDB is offered beside the TMDB orderings once Engram knows TVDB
    # numbers this season differently, while the job already uses it, or while
    # the show prefers it (a job that fell back to TMDB during a TheTVDB outage
    # keeps the option, so the selector never shows a current value that has no
    # matching option).
    if namespace == NAMESPACE_TVDB or job.tvdb_divergence_json or current_ordering == "tvdb":
        if not any(o.get("ordering") == "tvdb" for o in ordering_data["options"]):
            ordering_data["options"].append(
                {
                    "ordering": "tvdb",
                    "label": "TheTVDB",
                    "tmdb_type": 0,
                    "diverges": True,
                    "projection": {},
                }
            )
        ordering_data["available"] = True
        ordering_data["diverges"] = True
        if namespace == NAMESPACE_TVDB:
            ordering_data["current"] = "tvdb"
            # The TMDB options' projections were computed from TMDB episode
            # groups over TheTVDB roster pairs, which is meaningless. Keep the
            # options (so the user can switch back) but without a projection.
            for option in ordering_data["options"]:
                if option.get("ordering") != "tvdb":
                    option["projection"] = {}
                    option["diverges"] = False
    elif job.state == JobState.REVIEW_NEEDED and tvdb_client.resolve_api_key(config):
        # With a key configured, a disc in review can always be moved to
        # TheTVDB numbering. The divergence check above is one-shot and silent:
        # it runs only when a subtitle download starts, and finds nothing when
        # TheTVDB or the show link was unavailable at that moment, which left
        # the user no way to reach the switch (#862). Offered without claiming
        # divergence; the switch itself reports a TheTVDB failure.
        ordering_data["options"].append(
            {
                "ordering": "tvdb",
                "label": "TheTVDB",
                "tmdb_type": 0,
                "diverges": False,
                "projection": {},
            }
        )
        ordering_data["available"] = True

    from app.models.show_ordering import ShowOrderingPreference

    pref = await session.get(ShowOrderingPreference, job.tmdb_id)
    tvdb_suggestion = None
    if (
        namespace != NAMESPACE_TVDB
        and job.tvdb_divergence_json
        and not (pref and pref.tvdb_suggestion_dismissed)
    ):
        try:
            tvdb_suggestion = json.loads(job.tvdb_divergence_json)
        except (json.JSONDecodeError, TypeError):
            tvdb_suggestion = None

    return SeasonRosterResponse(
        available=True,
        season_number=season_num,
        show_id=job.tmdb_id,
        season_count=season_count,
        episodes=episodes,
        ordering_available=ordering_data["available"],
        ordering_diverges=ordering_data["diverges"],
        current_ordering=ordering_data["current"],
        ordering_options=[OrderingOption(**o) for o in ordering_data["options"]],
        episode_source=namespace,
        tvdb_suggestion=tvdb_suggestion,
        namespace_note=job.episode_namespace_note,
    )


class ManualSubtitleFileIn(BaseModel):
    """One file in a manual-subtitle preview request, as read client-side."""

    filename: str
    content: str


class ManualSubtitlePreviewRequest(BaseModel):
    files: list[ManualSubtitleFileIn]


class ManualSubtitlePreviewResult(BaseModel):
    filename: str
    season: int | None = None
    episode: int | None = None
    status: Literal["ready", "already_covered", "unparseable", "invalid_content", "duplicate"]
    warning: str | None = None


class ManualSubtitlePreviewResponse(BaseModel):
    results: list[ManualSubtitlePreviewResult]


class ManualSubtitleCommitFileIn(BaseModel):
    filename: str
    season: int
    episode: int
    content: str


class ManualSubtitleCommitRequest(BaseModel):
    files: list[ManualSubtitleCommitFileIn]


class ManualSubtitleCommitOutcome(BaseModel):
    filename: str
    season: int
    episode: int
    status: Literal["imported", "skipped", "error"]
    reason: str | None = None


class ManualSubtitleCommitResponse(BaseModel):
    outcomes: list[ManualSubtitleCommitOutcome]


def _require_identified_tv_job(job: DiscJob) -> None:
    if job.content_type != ContentType.TV or not job.tmdb_id or not job.detected_title:
        raise HTTPException(
            status_code=400, detail="Job must be an identified TV show to import manual subtitles"
        )
    if job.state != JobState.REVIEW_NEEDED:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot import manual subtitles in state: {job.state.value}",
        )


@router.post("/jobs/{job_id}/subtitles/preview", response_model=ManualSubtitlePreviewResponse)
async def preview_manual_subtitles(
    request: ManualSubtitlePreviewRequest,
    job: DiscJob = Depends(get_job_or_404),
) -> ManualSubtitlePreviewResponse:
    """Classify a batch of user-supplied .srt files before import.

    Read-only — does not write anything. See ``classify_files`` for the
    per-file status logic (ready / already_covered / unparseable /
    invalid_content / duplicate).
    """
    _require_identified_tv_job(job)
    if len(request.files) > MAX_FILES_PER_BATCH:
        raise HTTPException(status_code=400, detail=f"Too many files (max {MAX_FILES_PER_BATCH})")

    from app.services.config_service import get_config

    config = await get_config()
    cache_dir = Path(config.subtitles_cache_path).expanduser()

    from app.core.episode_namespace import namespace_context
    from app.core.match_language import match_language_context

    # Classified against the job's numbering, so a TVDB job's upload is checked
    # against (and later filed into) its TVDB-numbered reference folder.
    with namespace_context(job.episode_namespace), match_language_context(job.match_language):
        results = await asyncio.to_thread(
            classify_files,
            cache_dir,
            job.tmdb_id,
            job.detected_title,
            [PreviewInputFile(filename=f.filename, content=f.content) for f in request.files],
        )
    return ManualSubtitlePreviewResponse(
        results=[
            ManualSubtitlePreviewResult(
                filename=r.filename,
                season=r.season,
                episode=r.episode,
                status=r.status,
                warning=r.warning,
            )
            for r in results
        ]
    )


@router.post("/jobs/{job_id}/subtitles/commit", response_model=ManualSubtitleCommitResponse)
async def commit_manual_subtitles(
    request: ManualSubtitleCommitRequest,
    job: DiscJob = Depends(get_job_or_404),
) -> ManualSubtitleCommitResponse:
    """Write the user-confirmed subset of previewed files into the subtitle
    cache. Re-validates independently of the preview step (see ``commit_files``).
    """
    _require_identified_tv_job(job)
    if len(request.files) > MAX_FILES_PER_BATCH:
        raise HTTPException(status_code=400, detail=f"Too many files (max {MAX_FILES_PER_BATCH})")

    from app.services.config_service import get_config

    config = await get_config()
    cache_dir = Path(config.subtitles_cache_path).expanduser()

    from app.core.episode_namespace import namespace_context
    from app.core.match_language import match_language_context

    # Filed in the job's numbering (see preview_manual_subtitles).
    with namespace_context(job.episode_namespace), match_language_context(job.match_language):
        outcomes = await asyncio.to_thread(
            commit_files,
            cache_dir,
            job.tmdb_id,
            job.detected_title,
            [
                CommitInputFile(
                    filename=f.filename, season=f.season, episode=f.episode, content=f.content
                )
                for f in request.files
            ],
        )
    return ManualSubtitleCommitResponse(
        outcomes=[
            ManualSubtitleCommitOutcome(
                filename=o.filename,
                season=o.season,
                episode=o.episode,
                status=o.status,
                reason=o.reason,
            )
            for o in outcomes
        ]
    )


async def build_job_detail(job: DiscJob, session: AsyncSession) -> dict:
    """Assemble the full job-detail dict (job fields + ordered titles).

    Shared by the history drill-down endpoint and the diagnostics bundle so
    the two never drift. ``titles`` are ORM objects; callers that need a
    JSON-safe form validate the result through ``JobDetailResponse``.
    """
    titles_result = await session.execute(
        select(DiscTitle).where(DiscTitle.job_id == job.id).order_by(DiscTitle.title_index)
    )
    titles = list(titles_result.scalars().all())

    # Parse persisted DiscDB mappings if available
    discdb_mappings = None
    if job.discdb_mappings_json:
        try:
            discdb_mappings = json.loads(job.discdb_mappings_json)
        except (json.JSONDecodeError, TypeError):
            pass

    return {
        "id": job.id,
        "volume_label": job.volume_label,
        "drive_id": job.drive_id,
        "content_type": job.content_type,
        "state": job.state,
        "detected_title": job.detected_title,
        "detected_season": job.detected_season,
        "disc_number": job.disc_number,
        "error_message": job.error_message,
        "review_reason": job.review_reason,
        "candidates_json": job.candidates_json,
        "identity_prompt_json": job.identity_prompt_json,
        "conflict_status": job.conflict_status,
        "tmdb_degraded_reason": job.tmdb_degraded_reason,
        "episode_namespace": job.episode_namespace or "tmdb",
        "episode_namespace_note": job.episode_namespace_note,
        "tvdb_divergence_json": job.tvdb_divergence_json,
        "content_language": job.content_language,
        "match_language": job.match_language,
        "match_language_note": job.match_language_note,
        "classification_source": job.classification_source,
        "classification_confidence": job.classification_confidence,
        "tmdb_id": job.tmdb_id,
        "tmdb_name": job.tmdb_name,
        "tmdb_year": job.tmdb_year,
        "is_ambiguous_movie": job.is_ambiguous_movie,
        "content_hash": job.content_hash,
        "discdb_slug": job.discdb_slug,
        "discdb_disc_slug": job.discdb_disc_slug,
        "discdb_mappings": discdb_mappings,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        "cleared_at": job.cleared_at.isoformat() if job.cleared_at else None,
        "subtitle_status": job.subtitle_status,
        "subtitles_downloaded": job.subtitles_downloaded,
        "subtitles_total": job.subtitles_total,
        "subtitles_failed": job.subtitles_failed,
        "staging_path": job.staging_path,
        "final_path": job.final_path,
        # Disc backup. source_spec is included because it is the one field that
        # says whether this job's MKVs came off the disc or out of the copy,
        # which is the first thing to check when a rip looks wrong.
        "source_spec": job.source_spec,
        "backup_path": job.backup_path,
        "backup_status": job.backup_status,
        "backup_status_reason": job.backup_status_reason,
        "titles": titles,
    }


@router.get("/jobs/{job_id}/detail", response_model=JobDetailResponse)
async def get_job_detail(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Get full job detail with titles for history drill-down."""
    return await build_job_detail(job, session)


@router.post("/jobs/{job_id}/start")
async def start_job(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Start ripping a disc."""
    if job.state not in (JobState.IDLE, JobState.REVIEW_NEEDED):
        raise HTTPException(status_code=400, detail=f"Cannot start job in state: {job.state}")

    # REVIEW_NEEDED is also the state of a post-rip review, where the disc has
    # usually left the drive; a full rip from there re-rips it (#710).
    titles = (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job.id))).scalars()
    refusal = start_rip_refusal(job, titles)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)

    # Import here to avoid circular imports
    from app.services.job_manager import job_manager

    try:
        await job_manager.start_ripping(job.id)
    except ValueError as e:
        # start_ripping re-checks in its own session; a state change between the
        # two checks (a double click, say) is still a conflict, not a 500.
        raise HTTPException(status_code=409, detail=str(e)) from e
    return {"status": "started", "job_id": job.id}


async def _assess_recovery(job: DiscJob, session: AsyncSession):
    from app.services.failed_job_recovery import assess_staging_recovery

    titles = (await session.execute(select(DiscTitle).where(DiscTitle.job_id == job.id))).scalars()
    return await asyncio.to_thread(assess_staging_recovery, job, list(titles))


@router.get("/jobs/{job_id}/recovery")
async def get_job_recovery(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """What a failed job can still do: retry from staging, and why not (#713)."""
    recovery = await _assess_recovery(job, session)
    return {
        "job_id": job.id,
        "staging_path": recovery.staging_path,
        "staging_exists": recovery.staging_exists,
        "file_count": len(recovery.files),
        "can_retry": recovery.can_retry,
        "reason": recovery.reason,
    }


@router.post(
    "/jobs/{job_id}/retry-from-staging",
    dependencies=[Depends(require_localhost_or_lan)],
)
async def retry_job_from_staging(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Run a failed job's ripped files through the import pipeline as a new job.

    The failed job stays FAILED; the retry is a separate job pre-filled with its
    identity. It reads only files already in staging, never the disc.
    """
    from app.services.job_manager import job_manager

    recovery = await _assess_recovery(job, session)
    if not recovery.can_retry:
        raise HTTPException(status_code=409, detail=recovery.reason)

    content_type = job.content_type.value if job.content_type else "unknown"
    result = await job_manager.create_job_from_staging(
        staging_path=recovery.staging_path,
        volume_label=job.volume_label or "",
        content_type=content_type,
        detected_title=job.detected_title,
        detected_season=job.detected_season,
        # The failed job's TMDB identity, year included. The retry's only other
        # source is the disc label, which re-identifies "TRANSPORTER_16X9" from
        # scratch and filed the movie without its year (#957).
        tmdb_id=job.tmdb_id,
        tmdb_name=job.tmdb_name,
        tmdb_year=job.tmdb_year,
        # Says whether the title is the user's own correction, which the retry
        # must keep rather than rename from the carried tmdb_name (#970).
        classification_source=job.classification_source,
        destination_mode=job.destination_mode or "library",
        # A retried disc rip must not carry the drive letter (the retry never
        # touches the drive), and must not be "import" either: cleanup treats an
        # import's staging as the user's own source folder and never deletes it.
        drive_id="import" if job.drive_id == "import" else "staging",
        import_manifest=recovery.retry_manifest,
    )
    if result.job_id is None:
        ids = ", ".join(f"#{i}" for i in result.blocking_job_ids)
        detail = (
            f"Job {ids} is already processing this staging folder."
            if result.block is ImportBlock.IN_FLIGHT
            else f"Job {ids} already imported this staging folder."
        )
        raise HTTPException(status_code=409, detail=detail)
    logger.info(
        "Retried failed job %s from staging as job %s",
        sanitize_log_value(job.id),
        sanitize_log_value(result.job_id),
    )
    return {"job_id": result.job_id, "retried_from": job.id}


@router.post("/jobs/{job_id}/open-staging", dependencies=[Depends(require_localhost)])
async def open_job_staging(job: DiscJob = Depends(get_job_or_404)) -> dict:
    """Open a job's staging folder in the host's file manager.

    Host-only: a LAN peer would be opening a window on someone else's screen.
    The path is read from the job row, never from the request.
    """
    from app.services import failed_job_recovery

    staging = Path(job.staging_path) if job.staging_path else None
    if staging is None or not await asyncio.to_thread(staging.is_dir):
        raise HTTPException(status_code=404, detail="The staging folder no longer exists")
    try:
        await asyncio.to_thread(failed_job_recovery.open_in_file_manager, staging)
    except OSError as exc:
        logger.warning(
            "Could not open staging folder for job %s: %s",
            sanitize_log_value(job.id),
            sanitize_log_value(str(exc)),
        )
        raise HTTPException(status_code=500, detail="Could not open the folder") from exc
    return {"status": "opened", "job_id": job.id}


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job: DiscJob = Depends(get_job_or_404)) -> dict:
    """Cancel a running job."""
    from app.services.job_manager import job_manager

    await job_manager.cancel_job(job.id)
    return {"status": "cancelled", "job_id": job.id}


@router.post("/jobs/{job_id}/eject")
async def eject_job_disc(job: DiscJob = Depends(get_job_or_404)) -> dict:
    """Release the disc without cancelling the job.

    While RIPPING: stops MakeMKV, ejects, and lets the job continue. Tracks
    that finished ripping still match and organize; tracks that did not are
    parked in review as re-rippable. While IDENTIFYING: ejects and cancels,
    because nothing has been produced to salvage.

    ``ejected`` reports whether the tray actually opened. False means the rip
    was still stopped but the user must remove the disc by hand.
    """
    from app.services.job_manager import job_manager

    # Manual-import jobs carry drive_id == "import" and hold no physical drive,
    # so they would pass the state gate with no tray to open. Reject them here
    # rather than returning a confusing silent ejected=False.
    if job.drive_id == "import":
        raise HTTPException(
            status_code=409,
            detail="Cannot eject an imported job: there is no disc in a drive.",
        )

    try:
        result = await job_manager.eject_disc_for_job(job.id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return {**result, "job_id": job.id}


@router.post("/jobs/{job_id}/advance")
async def advance_job(job: DiscJob = Depends(get_job_or_404)) -> dict:
    """Force a stuck job forward to its next resting state.

    Reconciles tracks still ripping/matching (ripped-but-unmatched → review,
    no-file → failed), then organizes whatever matched and lands the job in
    completed or review_needed. The manual counterpart to the stale-job watchdog.
    """
    if job.state in (JobState.COMPLETED, JobState.FAILED):
        raise HTTPException(status_code=400, detail="Job has already finished")

    from app.services.job_manager import job_manager

    advanced = await job_manager.reconcile_and_advance(
        job.id, reason="manual advance", user_initiated=True
    )
    if not advanced:
        raise HTTPException(status_code=400, detail="Job could not be advanced")
    return {"status": "advanced", "job_id": job.id}


class SkipTitleRequest(BaseModel):
    """Request model for skipping a single stuck title."""

    target: Literal["review", "fail"] = "review"


@router.post("/jobs/{job_id}/titles/{title_id}/skip")
async def skip_title(
    title_id: int,
    req: SkipTitleRequest | None = None,
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Skip a single track stuck in ripping/matching, without forcing the whole job."""
    if job.state in (JobState.COMPLETED, JobState.FAILED):
        raise HTTPException(status_code=400, detail="Job has already finished")

    target = req.target if req else "review"

    from app.models.disc_job import TitleState
    from app.services.job_manager import job_manager

    target_state = TitleState.FAILED if target == "fail" else TitleState.REVIEW
    skipped = await job_manager.skip_title(job.id, title_id, target=target_state)
    if not skipped:
        raise HTTPException(
            status_code=400,
            detail="Title not found, not part of this job, or already resolved",
        )
    return {"status": "skipped", "job_id": job.id, "title_id": title_id, "target": target}


@router.post("/jobs/{job_id}/titles/{title_id}/rerip")
async def rerip_title(
    title_id: int,
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Manually re-rip a single rip-failed title using the disc in the drive."""
    if job.state in (JobState.COMPLETED, JobState.FAILED):
        raise HTTPException(status_code=400, detail="Job has already finished")

    from app.services.job_manager import job_manager

    try:
        await job_manager.rerip_title_manual(job.id, title_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"status": "reripping", "job_id": job.id, "title_id": title_id}


@router.post("/jobs/{job_id}/titles/{title_id}/skip-rip")
async def skip_rip_title(
    title_id: int,
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Skip a queued/not-yet-ripped title so MakeMKV does not rip it."""
    if job.state in (JobState.COMPLETED, JobState.FAILED):
        raise HTTPException(status_code=400, detail="Job has already finished")

    from app.services.job_manager import job_manager

    ok = await job_manager.skip_rip_title(job.id, title_id)
    if not ok:
        raise HTTPException(
            status_code=400,
            detail="Title not found, not part of this job, or not skippable "
            "(only queued/not-yet-ripped titles can be skipped)",
        )
    return {"status": "skipped", "job_id": job.id, "title_id": title_id}


@router.post("/jobs/{job_id}/titles/{title_id}/unskip-rip")
async def unskip_rip_title(
    title_id: int,
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Reverse a skip while the title's file has not been written yet."""
    if job.state in (JobState.COMPLETED, JobState.FAILED):
        raise HTTPException(status_code=400, detail="Job has already finished")

    from app.services.job_manager import job_manager

    ok = await job_manager.unskip_rip_title(job.id, title_id)
    if not ok:
        raise HTTPException(
            status_code=400,
            detail="Title not found or no longer un-skippable (already ripped)",
        )
    return {"status": "unskipped", "job_id": job.id, "title_id": title_id}


@router.post("/jobs/{job_id}/review")
async def submit_review(
    review: ReviewRequest,
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Submit a review decision for a title.

    The organize runs inside this request, so it blocks for the whole file move.
    Moving a Blu-ray from local staging onto a network library share is a
    cross-device copy that can take tens of minutes, and a reverse proxy in front
    of Engram may answer 504 Gateway Time-out before it ends. **A 504 from a
    proxying gateway here does not mean the save failed**: the move carries on
    server-side, ``move_media_file`` checks the destination's byte length against
    the source's before it deletes the staging file (a mismatch removes the
    partial copy and fails the title instead), and progress is broadcast as
    ``move_progress`` messages, ending with ``done: true`` once verified. Check
    the job's state, not this response. See docs/troubleshooting.md ("Saving a review
    shows 504 Gateway Time-out") and docs/architecture/websocket.md (``move_progress``).
    """
    if job.state != JobState.REVIEW_NEEDED:
        raise HTTPException(status_code=400, detail="Job is not awaiting review")

    from app.services.job_manager import job_manager

    try:
        await job_manager.apply_review(
            job.id,
            review.title_id,
            episode_code=review.episode_code,
            edition=review.edition,
            conflict_resolution=review.conflict_resolution,
            discard_reason=review.discard_reason,
        )
    except ValueError as e:
        # e.g. an unknown title_id — a client error, not a server fault.
        raise HTTPException(status_code=422, detail=str(e)) from e
    return {"status": "reviewed", "job_id": job.id}


@router.post("/jobs/{job_id}/review/file-as-extras")
async def file_movie_as_extras(job: DiscJob = Depends(get_job_or_404)) -> dict:
    """File every kept title of a movie job under the movie's Extras/ (#813).

    The review's answer for a disc with no feature on it, such as a bonus disc
    that identified as the film. Completes the job; the movie's own file is
    never touched.
    """
    if job.state != JobState.REVIEW_NEEDED:
        raise HTTPException(status_code=400, detail="Job is not awaiting review")

    from app.services.job_manager import job_manager

    try:
        count = await job_manager.file_movie_as_extras(job.id)
    except ValueError as e:
        # Not a movie, or nothing left to file. The coordinator re-checks the
        # state on a fresh row, so a job that moved on lands here too.
        raise HTTPException(status_code=409, detail=str(e)) from e
    return {"status": "filed", "job_id": job.id, "count": count}


@router.post("/jobs/{job_id}/review/batch")
async def submit_review_batch(
    review: ReviewBatchRequest,
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Submit several review decisions for a job in one atomic request.

    Backs the review-tab multiselect bulk actions (mark many titles as extra,
    discard, etc.). Decisions are applied together and the job is finalized once,
    avoiding the FILE_EXISTS collisions that repeated single-title saves can hit.
    """
    if job.state != JobState.REVIEW_NEEDED:
        raise HTTPException(status_code=400, detail="Job is not awaiting review")

    from app.services.job_manager import job_manager

    decisions = [d.model_dump() for d in review.decisions]
    try:
        await job_manager.apply_review_batch(job.id, decisions)
    except ValueError as e:
        # e.g. an unknown title_id in one of the decisions — a client error.
        raise HTTPException(status_code=422, detail=str(e)) from e
    return {"status": "reviewed", "job_id": job.id, "count": len(decisions)}


class _SeasonAnswer(BaseModel):
    """The season half of an identity answer (#874).

    ``season`` omitted or null leaves the job's season as it is (what clients
    that predate ``all_seasons`` send). ``all_seasons: true`` clears it so a TV
    job matches across every season; it cannot be combined with a season.
    """

    season: int | None = None
    all_seasons: bool = False

    @model_validator(mode="after")
    def _season_xor_all_seasons(self):
        if self.all_seasons and self.season is not None:
            raise ValueError("Pass either a season or all_seasons, not both")
        return self


class SetNameRequest(_SeasonAnswer):
    """Request model for setting a user-provided name on an unlabeled disc."""

    name: str
    content_type: str  # "tv" | "movie" | "unknown"


@router.post("/jobs/{job_id}/set-name")
async def set_job_name(
    req: SetNameRequest,
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Set a user-provided name for a disc with unreadable volume label and resume the pipeline.

    Accepted while RIPPING too (walk-away B5): the non-blocking identity CTA can
    be answered mid-rip — metadata updates and parked titles dispatch without
    interrupting the rip.
    """
    if job.state not in (JobState.REVIEW_NEEDED, JobState.RIPPING):
        raise HTTPException(status_code=400, detail="Job is not awaiting name input")

    from app.services.job_manager import job_manager

    try:
        await job_manager.set_name_and_resume(
            job.id, req.name, req.content_type, req.season, all_seasons=req.all_seasons
        )
    except ValueError as e:
        # TOCTOU: the state check above read a snapshot; the coordinator
        # re-validates on a fresh row and raises if the job moved on (e.g.
        # the rip finished and organized between the check and the call).
        raise HTTPException(status_code=409, detail=str(e)) from e
    return {"status": "ok", "job_id": job.id}


class ReIdentifyRequest(_SeasonAnswer):
    """Request model for re-identifying a disc with corrected metadata."""

    title: str
    content_type: str  # "tv" | "movie"
    tmdb_id: int | None = None


@router.post("/jobs/{job_id}/re-identify")
async def re_identify_job(
    req: ReIdentifyRequest,
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Re-identify a disc with user-corrected title, content type, and optional TMDB ID.

    Accepted while RIPPING too (walk-away B5): a mid-rip answer updates the
    metadata and dispatches parked titles without interrupting the rip.
    """
    # REVIEW_NEEDED / RIPPING only — NOT IDENTIFYING: re-identifying a job whose
    # identify_disc task is still in flight races a second rip against the same
    # drive (see IdentificationCoordinator.re_identify's guard for the full rationale, #520).
    if job.state not in (JobState.REVIEW_NEEDED, JobState.RIPPING):
        raise HTTPException(
            status_code=400,
            detail=f"Job must be in review_needed or ripping state, currently: {job.state.value}",
        )

    from app.services.job_manager import job_manager

    try:
        await job_manager.re_identify_job(
            job.id,
            req.title,
            req.content_type,
            req.season,
            req.tmdb_id,
            all_seasons=req.all_seasons,
        )
    except ValueError as e:
        # TOCTOU: the state check above read a snapshot; the coordinator
        # re-validates on a fresh row and raises if the job moved on.
        raise HTTPException(status_code=409, detail=str(e)) from e
    return {"status": "re-identifying", "job_id": job.id}


class ArmManualRequest(BaseModel):
    """Arm a drive so the next disc adopts this identity verbatim."""

    drive_id: str
    title: str
    content_type: Literal["tv", "movie"]
    season: int | None = None
    tmdb_id: int | None = None
    disc_number: int | None = None

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("title must not be blank")
        return v.strip()


class DisarmManualRequest(BaseModel):
    drive_id: str


@router.post("/manual/arm")
async def arm_manual_identity(
    req: ArmManualRequest,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Arm a drive with a user-asserted identity for the next disc inserted.

    Rejects with 409 when the drive already holds a non-terminal job: that disc
    is already being worked on, and the caller should edit that job's identity
    instead of arming for a disc that will not be inserted.
    """
    from app.services.manual_identity import ManualIdentity, arm_store

    result = await session.execute(
        select(DiscJob).where(
            DiscJob.drive_id == req.drive_id,
            DiscJob.state.notin_(list(TERMINAL_JOB_STATES)),
        )
    )
    if result.scalars().first() is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Drive {req.drive_id} already has an active job. "
                f"Edit that job's identity instead of arming the drive."
            ),
        )

    identity = ManualIdentity(
        title=req.title,
        content_type=req.content_type,
        season=req.season,
        tmdb_id=req.tmdb_id,
        disc_number=req.disc_number,
    )
    arm_store.arm(req.drive_id, identity)

    from app.api.websocket import manager as ws_manager

    await ws_manager.broadcast_drive_armed(req.drive_id, identity.to_dict())
    logger.info(
        f"Armed drive {sanitize_log_value(req.drive_id)} with manual identity "
        f"'{sanitize_log_value(req.title)}' ({sanitize_log_value(req.content_type)})"
    )
    return {"status": "armed", "drive_id": req.drive_id}


@router.post("/manual/disarm")
async def disarm_manual_identity(req: DisarmManualRequest) -> dict:
    """Clear a drive's armed identity. Idempotent."""
    from app.services.manual_identity import arm_store

    was_armed = arm_store.disarm(req.drive_id)
    if was_armed:
        from app.api.websocket import manager as ws_manager

        await ws_manager.broadcast_drive_armed(req.drive_id, None)
    return {
        "status": "disarmed" if was_armed else "not_armed",
        "drive_id": req.drive_id,
    }


@router.get("/manual/armed")
async def list_armed_drives() -> dict:
    """Snapshot every currently-armed drive.

    Lets the dashboard restore its ``ArmedDriveCard``s on page load and after a
    WebSocket reconnect (the ``drive_armed`` push only carries live deltas), the
    same way ``GET /api/parked-discs`` reseeds parked discs.
    """
    from app.services.manual_identity import arm_store

    return {
        "armed": {
            drive_id: identity.to_dict() for drive_id, identity in arm_store.all_armed().items()
        }
    }


@router.get("/tmdb/search")
async def tmdb_search(query: str = Query(..., min_length=1)) -> dict:
    """Search TMDB for TV shows and movies. Returns merged results."""
    from app.core.tmdb_classifier import _build_auth, _name_similarity
    from app.services.config_service import get_config

    config = await get_config()
    if not config.tmdb_api_key:
        raise HTTPException(status_code=400, detail="TMDB API key not configured")

    import requests

    headers, base_params = _build_auth(config.tmdb_api_key)
    results = []

    for endpoint, result_type in [
        ("https://api.themoviedb.org/3/search/tv", "tv"),
        ("https://api.themoviedb.org/3/search/movie", "movie"),
    ]:
        try:
            params = {**base_params, "query": query}
            resp = requests.get(endpoint, headers=headers, params=params, timeout=5)
            if resp.status_code == 200:
                for item in resp.json().get("results", [])[:5]:
                    name = item.get("name", item.get("title", ""))
                    year = item.get("first_air_date", item.get("release_date", ""))[:4]
                    results.append(
                        {
                            "tmdb_id": item["id"],
                            "name": name,
                            "type": result_type,
                            "year": year,
                            "poster_path": item.get("poster_path"),
                            "popularity": item.get("popularity", 0),
                        }
                    )
        except (requests.RequestException, ConnectionError, TimeoutError):
            pass

    # Sort by name similarity to query, then popularity
    results.sort(key=lambda r: (-_name_similarity(query, r["name"]), -r["popularity"]))

    return {"results": results[:10]}


@router.post("/jobs/{job_id}/retry-subtitles")
async def retry_subtitle_download(
    job: DiscJob = Depends(get_job_or_404),
) -> dict:
    """Retry subtitle download for a job that failed."""
    if job.subtitle_status not in ("failed", None):
        raise HTTPException(
            status_code=400,
            detail=f"Subtitle status is '{job.subtitle_status}', retry only allowed for failed downloads",
        )

    if not job.detected_title or job.detected_season is None:
        raise HTTPException(
            status_code=400,
            detail="Cannot retry subtitles: missing detected_title or detected_season",
        )

    # Trigger subtitle download
    from app.services.job_manager import job_manager

    asyncio.create_task(
        job_manager._download_subtitles(
            job.id, job.detected_title, job.detected_season, job.tmdb_id
        )
    )

    return {"status": "retry_started", "job_id": job.id}


@router.post("/jobs/{job_id}/process-matched")
async def process_matched_titles(job: DiscJob = Depends(get_job_or_404)) -> dict:
    """Process all matched titles for a job without waiting for unresolved ones.

    The review UI submits each pending selection via POST /review before calling
    this endpoint. Resolving the last unresolved title makes apply_review finalize
    the job inline, so by the time this runs the job may already be ORGANIZING or
    COMPLETED. Treat those as benign no-ops rather than an error, otherwise the UI
    surfaces a spurious "not awaiting review" failure and stays stuck on the
    review screen even though apply_review already handled the titles.

    The ``organized``/``conflicts``/``unresolved`` counts report work done by THIS
    call. They are 0 here because apply_review did the organizing (and emitted its
    own broadcasts); this is not the cumulative total for the job.
    """
    if job.state == JobState.COMPLETED:
        return {
            "status": "already_finalized",
            "job_id": job.id,
            "organized": 0,
            "conflicts": 0,
            "unresolved": 0,
        }
    if job.state == JobState.ORGANIZING:
        # Mid-flight: another path is actively moving files. Don't start a second
        # organize pass, and report progress honestly rather than claiming the job
        # is finished.
        return {
            "status": "organizing",
            "job_id": job.id,
            "organized": 0,
            "conflicts": 0,
            "unresolved": 0,
        }
    if job.state != JobState.REVIEW_NEEDED:
        raise HTTPException(status_code=400, detail="Job is not awaiting review")

    from app.services.job_manager import job_manager

    result = await job_manager.process_matched_titles(job.id)
    return {"status": "processed", "job_id": job.id, **result}


@router.post("/jobs/{job_id}/process", status_code=202)
async def start_process_operation(
    req: ProcessRequest,
    job: DiscJob = Depends(get_job_or_404),
):
    """Apply review decisions and organize matched titles WITHOUT blocking (SPEC-052).

    Answers 202 with ``{job_id, operation_id, status: "running"}`` before any
    decision is applied or any file is touched; the work runs in a background
    task (``app/services/review_operation.py``) through the same paths as
    ``/review/batch`` + ``/process-matched``. Follow it with
    ``GET /jobs/{id}/operation`` or the ``operation_progress`` WS message, and
    ``move_progress`` for the bytes. This exists because those blocking calls
    outlive a reverse proxy's timeout on a large cross-device move (504).

    One running operation per job: a duplicate answers 409 with the running
    ``operation_id``. A job already COMPLETED/ORGANIZING answers 202 with a
    terminal snapshot. A movie batch of more than one decision is refused (422),
    as ``apply_review_batch`` would (SPEC-050).
    """
    from app.services.review_operation import review_operations

    # No await from here to start(): the check and the registration are atomic
    # on the event loop, so two concurrent POSTs cannot both start an organize.
    active = review_operations.active_for(job.id)
    if active is not None:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "A process operation is already running for this job",
                "job_id": job.id,
                "operation_id": active.operation_id,
                "status": active.status,
                "stage": active.stage,
            },
        )

    if job.state in (JobState.COMPLETED, JobState.ORGANIZING):
        op = review_operations.record_terminal(
            job.id,
            job.state.value,
            "Job already completed"
            if job.state == JobState.COMPLETED
            else "Job is already organizing",
        )
        return {**op.snapshot(), "job_id": job.id}
    if job.state != JobState.REVIEW_NEEDED:
        raise HTTPException(status_code=400, detail="Job is not awaiting review")
    if job.content_type == ContentType.MOVIE and len(req.decisions) > 1:
        raise HTTPException(
            status_code=422,
            detail=(
                "Movie review is single-title: send one decision per request. "
                "To file extras without a feature, discard the feature title(s) and "
                "use POST /api/jobs/{id}/review/file-as-extras."
            ),
        )

    decisions = [d.model_dump() for d in req.decisions]
    op = review_operations.start(job.id, decisions)
    return {"job_id": job.id, "operation_id": op.operation_id, "status": "running"}


@router.get("/jobs/{job_id}/operation")
async def get_process_operation(job_id: int, operation_id: str | None = None) -> dict:
    """Latest Process operation for a job (or ``?operation_id=``).

    The registry is in memory, so after a backend restart this answers 200
    with ``status: "unknown"`` and the client falls back to the job's state.
    """
    from app.services.review_operation import review_operations, unknown_operation

    op = review_operations.get(job_id, operation_id)
    if op is None:
        return unknown_operation(job_id, operation_id)
    return op.snapshot()


@router.get("/config", response_model=ConfigResponse)
async def get_config() -> ConfigResponse:
    """Get current configuration from database.

    Sensitive fields (API keys) are redacted for security.
    """
    from app.services.config_service import get_config as get_db_config

    config = await get_db_config()
    return ConfigResponse(
        makemkv_path=config.makemkv_path,
        makemkv_key="***" if config.makemkv_key else "",  # Redacted
        makemkv_min_title_length=config.makemkv_min_title_length,
        staging_path=config.staging_path,
        library_movies_path=config.library_movies_path,
        library_tv_path=config.library_tv_path,
        tmdb_api_key="***" if config.tmdb_api_key else "",  # Redacted
        tmdb_configured=bool(config.tmdb_api_key),
        tvdb_api_key="***" if config.tvdb_api_key else "",  # Redacted
        tvdb_configured=bool(tvdb_client.resolve_api_key(config)),
        asr_remote_api_key="***" if config.asr_remote_api_key else "",  # Redacted
        max_concurrent_matches=config.max_concurrent_matches,
        enable_gpu_acceleration=config.enable_gpu_acceleration,
        # Background pre-transcription (transcript cache prewarmer)
        enable_background_pretranscription=config.enable_background_pretranscription,
        pretranscribe_full_file=config.pretranscribe_full_file,
        ffmpeg_path=config.ffmpeg_path,
        conflict_resolution_default=config.conflict_resolution_default,
        # Analyst thresholds
        analyst_movie_min_duration=config.analyst_movie_min_duration,
        analyst_tv_duration_variance=config.analyst_tv_duration_variance,
        analyst_tv_min_cluster_size=config.analyst_tv_min_cluster_size,
        analyst_tv_min_duration=config.analyst_tv_min_duration,
        analyst_tv_max_duration=config.analyst_tv_max_duration,
        analyst_movie_dominance_threshold=config.analyst_movie_dominance_threshold,
        # Ripping coordination
        ripping_file_poll_interval=config.ripping_file_poll_interval,
        ripping_stability_checks=config.ripping_stability_checks,
        ripping_file_ready_timeout=config.ripping_file_ready_timeout,
        # Sentinel monitoring
        sentinel_poll_interval=config.sentinel_poll_interval,
        # Stale-job watchdog
        watchdog_enabled=config.watchdog_enabled,
        watchdog_poll_seconds=config.watchdog_poll_seconds,
        timeout_identifying_seconds=config.timeout_identifying_seconds,
        timeout_ripping_seconds=config.timeout_ripping_seconds,
        timeout_matching_seconds=config.timeout_matching_seconds,
        timeout_organizing_seconds=config.timeout_organizing_seconds,
        timeout_backing_up_seconds=config.timeout_backing_up_seconds,
        # Disc backup
        backup_before_rip=config.backup_before_rip,
        backup_path=config.backup_path,
        # Drive behavior
        auto_eject_enabled=config.auto_eject_enabled,
        # Staging cleanup
        staging_cleanup_policy=config.staging_cleanup_policy,
        staging_cleanup_days=config.staging_cleanup_days,
        # Extras & naming
        extras_policy=config.extras_policy,
        always_review=config.always_review,
        structure_capture_enabled=config.structure_capture_enabled,
        preferred_audio_languages=config.preferred_audio_languages,
        auto_curate=config.auto_curate,
        auto_curate_review_timeout_minutes=config.auto_curate_review_timeout_minutes,
        naming_season_format=config.naming_season_format,
        naming_episode_format=config.naming_episode_format,
        naming_movie_format=config.naming_movie_format,
        naming_movie_file_format=config.naming_movie_file_format,
        naming_tv_show_format=config.naming_tv_show_format,
        # Episode ordering (#200)
        episode_ordering_preference=config.episode_ordering_preference,
        # AI identification
        ai_identification_enabled=config.ai_identification_enabled,
        ai_provider=config.ai_provider,
        ai_api_key="***" if config.ai_api_key else "",  # Redacted
        # Not a secret, and the wizard must round-trip it to show what is in use.
        ai_model=config.ai_model or "",
        # Not a secret; the wizard must round-trip it to show the endpoint in use.
        ai_local_base_url=config.ai_local_base_url or "",
        # Not a secret either; the custom provider's endpoint, kept separate from
        # the local one so switching between them does not carry an address over.
        ai_custom_base_url=config.ai_custom_base_url or "",
        ai_episode_matching_enabled=config.ai_episode_matching_enabled,
        # Staging watcher
        staging_watch_enabled=config.staging_watch_enabled,
        # TheDiscDB
        discdb_enabled=config.discdb_enabled,
        # TheDiscDB Contributions
        discdb_contributions_enabled=config.discdb_contributions_enabled,
        discdb_contribution_tier=config.discdb_contribution_tier,
        discdb_export_path=config.discdb_export_path,
        discdb_api_key_set=bool(config.discdb_api_key),
        discdb_api_url=config.discdb_api_url,
        # OpenSubtitles.com
        opensubtitles_api_key="***" if config.opensubtitles_api_key else "",  # Redacted
        opensubtitles_username=config.opensubtitles_username,
        opensubtitles_password="***" if config.opensubtitles_password else "",  # Redacted
        # Import watch folder
        import_watch_path=config.import_watch_path,
        import_destination_mode=config.import_destination_mode,
        # Network access
        allow_lan_access=config.allow_lan_access,
        # Onboarding
        setup_complete=config.setup_complete,
        # Chromaprint fingerprinting (Phase 1)
        fpcalc_path=config.fpcalc_path or "",
        enable_fingerprint_contributions=config.enable_fingerprint_contributions,
        # Chromaprint Phase 2
        fingerprint_server_url=config.fingerprint_server_url,
        fingerprint_disclosure_accepted=config.fingerprint_disclosure_accepted,
        fingerprint_disclosure_accepted_at=config.fingerprint_disclosure_accepted_at,
        contribution_pseudonym=config.contribution_pseudonym,
        # Notifications
        discord_webhook_url="***" if config.discord_webhook_url else "",
        # Coalesce None->"" defensively: a DB upgraded by an early 0.26.0 build may
        # already hold NULL here (see database._add_missing_columns), and
        # ConfigResponse requires str — a bare None would 500 GET /api/config.
        discord_template_completed=config.discord_template_completed or "",
        discord_template_failed=config.discord_template_failed or "",
        discord_template_review=config.discord_template_review or "",
        discord_template_ripped=config.discord_template_ripped or "",
        # `is not False` rather than `or True`: a NULL toggle reads as enabled,
        # matching the notifier, so an out-of-band schema change can't mute
        # notifications without the user ever asking for that.
        discord_notify_completed=config.discord_notify_completed is not False,
        discord_notify_failed=config.discord_notify_failed is not False,
        discord_notify_review=config.discord_notify_review is not False,
        # `is True`, not `is not False`: the other three read a NULL as enabled,
        # this one must read a NULL as disabled. See the field comment in
        # app_config.py.
        discord_notify_ripped=config.discord_notify_ripped is True,
        discord_mention_review=config.discord_mention_review or "",
        dashboard_base_url=config.dashboard_base_url or "",
    )


class NetworkInfoResponse(BaseModel):
    """Network reachability info for the dashboard's LAN access panel."""

    lan_access_enabled: bool  # persisted toggle (may differ from the live bind)
    active_lan_bound: bool  # True if the server actually bound a LAN address this session
    lan_ip: str | None  # host's primary LAN IP, if detectable
    port: int
    lan_url: str | None  # http://<lan_ip>:<port>, if an IP was detected


@router.get("/network/info", response_model=NetworkInfoResponse)
async def get_network_info(request: Request) -> NetworkInfoResponse:
    """Report whether the dashboard is reachable on the LAN and at what URL.

    ``active_lan_bound`` reflects the address uvicorn actually bound this
    session; when it disagrees with ``lan_access_enabled`` the UI shows a
    "restart to apply" notice.
    """
    from app.core.network import ALL_INTERFACES, get_lan_ip
    from app.services.config_service import get_config as get_db_config

    config = await get_db_config()
    bound_host = getattr(request.app.state, "bound_host", settings.host)
    port = getattr(request.app.state, "bound_port", settings.port)

    active_lan_bound = bound_host == ALL_INTERFACES
    lan_ip = await asyncio.to_thread(get_lan_ip)
    lan_url = f"http://{lan_ip}:{port}" if lan_ip else None

    return NetworkInfoResponse(
        lan_access_enabled=config.allow_lan_access,
        active_lan_bound=active_lan_bound,
        lan_ip=lan_ip,
        port=port,
        lan_url=lan_url,
    )


@router.delete("/config/tvdb-api-key")
async def remove_tvdb_api_key() -> dict:
    """Remove the saved TheTVDB key override and fall back to the built-in key.

    PUT /config cannot do this: a blank secret there means "keep the saved one"
    (#959). Returns whether a key is still configured (the built-in one).
    """
    from app.services.config_service import clear_tvdb_api_key

    config = await clear_tvdb_api_key()
    return {"tvdb_configured": bool(tvdb_client.resolve_api_key(config))}


@router.put("/config")
async def update_config(config: ConfigUpdate) -> dict:
    """Update configuration and persist to database."""
    from app.services.config_service import update_config as update_db_config

    # Build kwargs from non-None fields
    # Allow None through for fields that can be cleared to null
    # NOTE: fingerprint_disclosure_accepted_at is intentionally absent — it is
    # not a ConfigUpdate field, so it never arrives via model_dump(). It's
    # managed server-side in the disclosure block below and cleared through
    # config_service.update_config's own _nullable_fields.
    _nullable_fields = {"import_watch_path", "fingerprint_server_url"}
    update_data = {
        k: v for k, v in config.model_dump().items() if v is not None or k in _nullable_fields
    }

    update_data = await validate_config_update(update_data)

    # Which startup-only settings this save actually changes (#722), read before
    # the write so "changed" means changed, not merely present in the payload.
    from app.services.config_service import get_config

    restart_required = changed_restart_fields(await get_config(), update_data)

    # Keep the disclosure-acceptance timestamp consistent with the flag,
    # server-side: stamp it on accept, clear it on explicit revoke.
    if "fingerprint_disclosure_accepted" in update_data:
        if update_data["fingerprint_disclosure_accepted"] is True:
            update_data["fingerprint_disclosure_accepted_at"] = datetime.now(UTC)
        else:
            update_data["fingerprint_disclosure_accepted_at"] = None

    if update_data:
        await update_db_config(**update_data)

    # Completing first-run setup releases any disc parked by the setup gate
    # (inserted while setup_complete was false): replay its insert event so
    # ripping starts without an eject/reinsert. The wizard sends
    # setup_complete=true on every save, but resume is a no-op unless
    # something is actually parked.
    if update_data.get("setup_complete"):
        from app.services.job_manager import job_manager

        await job_manager.resume_parked_discs()

    return {
        "status": "updated",
        "persisted": True,
        "restart_required": restart_required,
        "restart_required_labels": [RESTART_REQUIRED_FIELDS[f] for f in restart_required],
    }


async def _read_settings_body(request: Request) -> object:
    """The JSON body of a settings-import request, size-capped (#731)."""
    from app.services.config_transfer import MAX_IMPORT_BYTES

    # Parsed only when declared JSON, as FastAPI does for its own body params: a
    # cross-site form or text/plain POST needs no CORS preflight, so accepting
    # one would let any web page the user visits rewrite their settings.
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="Send the settings file as application/json.")
    body = await request.body()
    if len(body) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="The settings file is too large.")
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=400, detail="The settings file is not valid JSON."
        ) from None


def _require_trusted_host(request: Request) -> None:
    """403 unless the Host header names this machine in a way DNS rebinding can't.

    A rebinding page reaches the loopback API under the attacker's own host name,
    and same-origin rules then let it read the response. That is harmless for a
    redacted response and not for an export carrying plaintext keys, so that one
    response accepts only loopback names and IP literals (what LAN users type).
    No configured host name is trusted: ``dashboard_base_url`` is writable by the
    same rebinding page through ``PUT /api/config``, so it cannot vouch.
    """
    check_trusted_host(
        request,
        "Exporting keys and passwords is only allowed when the dashboard is opened "
        "by IP address or as localhost. Open it that way, or export without keys.",
    )


@router.get("/config/export", dependencies=[Depends(require_localhost_or_lan)])
async def export_settings(request: Request, include_secrets: bool = False) -> JSONResponse:
    """Download the configuration as a settings file (#731).

    Keys and passwords are left out unless ``include_secrets`` is set. The flag
    is the only thing in the URL; secret values travel in the body alone.
    """
    from app.services.config_transfer import build_export

    if include_secrets:
        _require_trusted_host(request)
    data = await build_export(include_secrets)
    suffix = "-with-keys" if include_secrets else ""
    filename = f"engram-settings-{datetime.now(UTC):%Y-%m-%d}{suffix}.json"
    return JSONResponse(
        data,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/config/import/preview", dependencies=[Depends(require_localhost_or_lan)])
async def preview_settings_import(request: Request) -> dict:
    """Show what importing a settings file would change, field by field. Writes nothing."""
    from app.services.config_transfer import SettingsFileError, preview_import

    data = await _read_settings_body(request)
    try:
        return await preview_import(data)
    except SettingsFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/config/import/apply", dependencies=[Depends(require_localhost_or_lan)])
async def apply_settings_import(request: Request) -> dict:
    """Apply the chosen keys of a settings file: ``{"file": {...}, "keys": [...]}``.

    Stateless: the client re-sends the file it previewed, and every selected key
    is validated again. Any bad key refuses the whole request and writes nothing.
    """
    from app.services.config_transfer import ImportRejected, SettingsFileError, apply_import

    body = await _read_settings_body(request)
    keys = body.get("keys") if isinstance(body, dict) else None
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise HTTPException(status_code=400, detail="keys must be a list of setting names.")
    try:
        applied = await apply_import(body.get("file"), keys)
    except SettingsFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except ImportRejected as exc:
        raise HTTPException(status_code=422, detail={"errors": exc.errors}) from None
    return {"applied": applied}


@router.get("/parked-discs")
async def get_parked_discs() -> dict:
    """Discs detected while first-run setup was incomplete (pipeline parked).

    Seeds the dashboard banner on page load; live changes ride the
    ``parked_discs`` WebSocket broadcast.
    """
    from app.services.job_manager import job_manager

    return {"discs": job_manager.parked_discs}


@router.get("/jobs/{job_id}/poster")
async def get_job_poster(job: DiscJob = Depends(get_job_or_404)) -> dict:
    """Get the TMDB poster URL for a job."""
    from app.core.tmdb_poster import resolve_poster_url

    return {"poster_url": await resolve_poster_url(job)}


@router.get("/drives")
async def list_drives() -> list[dict]:
    """List available optical drives."""
    from app.core.sentinel import get_optical_drives

    drives = get_optical_drives()
    return [{"drive_id": d, "status": "ready"} for d in drives]


@router.delete("/jobs/completed")
async def clear_completed_jobs(session: AsyncSession = Depends(get_session)) -> dict:
    """Soft-delete all completed and failed jobs (moves to history)."""
    now = datetime.now(UTC)
    result = await session.execute(
        select(DiscJob).where(
            DiscJob.state.in_([JobState.COMPLETED, JobState.FAILED]),
            DiscJob.cleared_at.is_(None),
        )
    )
    jobs = list(result.scalars().all())

    if not jobs:
        return {"status": "cleared", "cleared_count": 0}

    for job in jobs:
        job.cleared_at = now

    await session.commit()
    return {"status": "cleared", "cleared_count": len(jobs)}


@router.delete("/jobs/{job_id}")
async def delete_job(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Soft-delete a single completed or failed job (moves to history)."""
    if job.state not in (JobState.COMPLETED, JobState.FAILED):
        raise HTTPException(
            status_code=400,
            detail=f"Can only clear completed or failed jobs (current state: {job.state})",
        )

    job.cleared_at = datetime.now(UTC)
    await session.commit()

    return {"status": "cleared", "job_id": job.id}


@router.get("/fingerprint/contributions", dependencies=[Depends(require_localhost)])
async def list_fingerprint_contributions(
    session: AsyncSession = Depends(get_session),
    limit: int = Query(200, ge=1, le=1000),
    include_log: bool = Query(False),
) -> dict:
    """Return locally-queued fingerprint contributions (Phase 1 audit log).

    Excludes the chromaprint blob body — only summarizes byte size — so the response
    stays manageable. Phase 2 adds filtering by upload status.

    When ``include_log=true``, the response also carries an ``audit_log`` key: the
    tail (last 200 entries) of the append-only JSONL upload log the uploader writes
    on each successful contribution — what makes "exactly what left my machine"
    auditable from the dashboard.

    Localhost-only: the response includes recent ripping activity (TMDB IDs,
    season/episode, timestamps), which is the user's viewing history. The
    `require_localhost` guard rejects LAN peers even when `allow_lan_access`
    has opened the bind address.
    """
    from sqlalchemy import func

    from app.models.fingerprint import FingerprintContribution

    # Select metadata columns plus the blob *length* (not the blob itself) so we
    # don't pull tens of megabytes of fingerprint data through SQLite just to
    # report a size summary.
    fc = FingerprintContribution
    result = await session.execute(
        select(
            fc.id,
            fc.queued_at,
            fc.title_id,
            fc.tmdb_id,
            fc.season,
            fc.episode,
            fc.match_confidence,
            fc.match_source,
            fc.uploaded_at,
            fc.upload_attempts,
            fc.upload_status,
            fc.upload_error_msg,
            func.length(fc.chromaprint_blob).label("blob_size_bytes"),
        )
        .order_by(fc.queued_at.desc())
        .limit(limit)
    )
    rows = result.all()
    items = [
        {
            "id": r.id,
            "queued_at": r.queued_at.isoformat() if r.queued_at else None,
            "title_id": r.title_id,
            "tmdb_id": r.tmdb_id,
            "season": r.season,
            "episode": r.episode,
            "match_confidence": r.match_confidence,
            "match_source": r.match_source,
            "uploaded_at": r.uploaded_at.isoformat() if r.uploaded_at else None,
            "upload_attempts": r.upload_attempts,
            "upload_status": r.upload_status,
            "upload_error_msg": r.upload_error_msg,
            "blob_size_bytes": r.blob_size_bytes or 0,
        }
        for r in rows
    ]
    payload: dict = {"count": len(items), "items": items}

    if include_log:
        # Tail the append-only JSONL upload log written by ContributionUploader.
        # Missing file or a malformed line must never 500 this read-only endpoint.
        from app.services.contribution_uploader import CONTRIBUTION_LOG_PATH

        audit: list[dict] = []
        try:
            if CONTRIBUTION_LOG_PATH.exists():
                lines = CONTRIBUTION_LOG_PATH.read_text(encoding="utf-8").splitlines()
                for line in lines[-200:]:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        audit.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            logger.warning("Failed to read contribution audit log", exc_info=True)
        payload["audit_log"] = audit

    return payload


@router.delete("/fingerprint/contributions/{contrib_id}", dependencies=[Depends(require_localhost)])
async def forget_fingerprint_contribution(
    contrib_id: int,
    force: bool = False,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Delete a locally-queued fingerprint contribution (forget).

    Returns 400 if the contribution was already uploaded — the data already
    exists on the server and cannot be recalled from here (use /fingerprint/forget
    to recall server-side data). Returns 409 if the row has been attempted and is
    still retrying, unless `force=true` is passed.

    `force=true` is the escape hatch for the resilience behavior: transient upload
    failures keep a row pending (`upload_status=None`, `upload_attempts>0`) and
    retry across drains indefinitely, so without force a row stuck against a dead
    server could never be deleted individually. force overrides ONLY that retry
    guard — it never bypasses the already-uploaded (400) guard.
    """
    from app.models.fingerprint import FingerprintContribution

    contrib = await session.get(FingerprintContribution, contrib_id)
    if contrib is None:
        raise HTTPException(status_code=404, detail="Contribution not found")
    if contrib.upload_status == "success":
        # Never bypassed, even with force — the data is already on the server.
        raise HTTPException(
            status_code=400,
            detail="Cannot delete an already-uploaded contribution; the data is already on the server.",
        )
    if not force and contrib.upload_status is None and contrib.upload_attempts > 0:
        # upload_attempts > 0 means the background uploader has already tried this
        # row at least once and may be holding it in an active HTTP call; deleting
        # now could be a silent no-op UPDATE on a ghost row. Transient failures keep
        # the row pending (status=None) and retry across drains rather than reaching
        # a terminal "failed", so this guard holds until the row eventually uploads.
        raise HTTPException(
            status_code=409,
            detail=(
                "Contribution upload already attempted; it will keep retrying on "
                "later drains until it succeeds. To retract it now, retry with "
                "force=true, or opt out / use the forget action."
            ),
        )
    await session.delete(contrib)
    await session.commit()
    return {"status": "deleted", "contrib_id": contrib_id, "forced": force}


@router.post(
    "/fingerprint/contributions/rotate-pseudonym", dependencies=[Depends(require_localhost)]
)
async def rotate_contribution_pseudonym(
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Generate a fresh pseudonym and re-tag all pending contributions.

    Already-uploaded rows retain their old pseudonym (server already has them
    under that identity). Pending rows get the new pseudonym so future uploads
    are unlinkable to past ones.
    """
    from app.models.fingerprint import FingerprintContribution
    from app.services.config_service import update_config as update_db_config
    from app.services.contribution_pseudonym import generate_pseudonym

    new_pseudonym = generate_pseudonym()

    # update_db_config auto-creates the app_config row when absent, so the
    # pseudonym is always persisted even on a fresh database.
    await update_db_config(contribution_pseudonym=new_pseudonym)

    pending = (
        (
            await session.execute(
                select(FingerprintContribution).where(
                    FingerprintContribution.upload_status.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    for row in pending:
        row.pseudonym = new_pseudonym

    await session.commit()
    return {"pseudonym": new_pseudonym, "pending_retagged": len(pending)}


@router.post("/fingerprint/forget", dependencies=[Depends(require_localhost)])
async def forget_fingerprint_on_server(
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Server-side 'forget me': delete this install's raw contributions on the
    fingerprint network, wipe the local un-uploaded queue, and rotate to a fresh
    pseudonym + reset disclosure consent so future contributions are unlinkable
    to the old identity.

    Already-promoted canonical fingerprints cannot be recalled (the server
    reports canonical_unaffected) — only this pseudonym's raw rows are deleted.
    """
    import httpx
    from sqlalchemy import delete as sa_delete

    from app.models.fingerprint import FingerprintContribution
    from app.services.config_service import get_config
    from app.services.config_service import update_config as update_db_config
    from app.services.contribution_pseudonym import generate_pseudonym

    cfg = await get_config()
    old_pseudonym = cfg.contribution_pseudonym or ""
    if not old_pseudonym:
        raise HTTPException(status_code=400, detail="No pseudonym to forget")

    # NULL/blank stored URL resolves to the default network base origin, so a
    # forget always reaches the same server the uploader contributes to.
    from app.models.app_config import DEFAULT_FINGERPRINT_SERVER_URL

    server_url = cfg.fingerprint_server_url or DEFAULT_FINGERPRINT_SERVER_URL
    server_rows_deleted = 0
    if server_url:
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.post(
                    f"{server_url.rstrip('/')}/v1/forget",
                    json={"pseudonym": old_pseudonym},
                )
                r.raise_for_status()
                server_rows_deleted = int(r.json().get("rows_deleted", 0))
        except httpx.HTTPError as e:
            raise HTTPException(
                status_code=503, detail=f"Could not reach fingerprint server: {e}"
            ) from e

    # Rotate identity + revoke consent FIRST, then wipe the local queue. If the
    # local delete failed after a config update, the worst case is leftover
    # un-uploaded rows under the old pseudonym — harmless, since consent is now
    # revoked so nothing uploads. The reverse order would risk the old pseudonym
    # surviving with consent intact and re-contributing the identity we just
    # asked the server to forget.
    new_pseudonym = generate_pseudonym()
    await update_db_config(
        contribution_pseudonym=new_pseudonym,
        fingerprint_disclosure_accepted=False,
        fingerprint_disclosure_accepted_at=None,
    )

    result = await session.execute(
        sa_delete(FingerprintContribution).where(FingerprintContribution.uploaded_at.is_(None))
    )
    local_rows_deleted = result.rowcount or 0
    await session.commit()

    return {
        "old_pseudonym": old_pseudonym,
        "new_pseudonym": new_pseudonym,
        "local_rows_deleted": local_rows_deleted,
        "server_rows_deleted": server_rows_deleted,
    }


# --- Bootstrap Library Endpoints ---
# NOTE: The accept endpoint processes items synchronously. Very large libraries
# should be chunked by the caller (e.g. 50–100 items per request). A future
# enhancement could background the extraction work for very large batches.


class BootstrapScanRequest(BaseModel):
    """Request body for /fingerprint/bootstrap/scan."""

    path: str


class BootstrapEpisodeItem(BaseModel):
    """A single parseable episode found during a library scan."""

    file: str
    season: int
    episode: int


class BootstrapShowResult(BaseModel):
    """Per-show grouping returned by /fingerprint/bootstrap/scan."""

    folder_name: str
    tmdb_id: int | None
    tmdb_name: str | None
    tmdb_year: int | None
    resolved: bool
    episode_count: int
    episodes: list[BootstrapEpisodeItem]


class BootstrapUnparseableItem(BaseModel):
    """A media file whose name could not be parsed as Show - SnnEnn."""

    file: str


class BootstrapScanSummary(BaseModel):
    total_files: int
    parsed: int
    shows: int
    unparseable: int


class BootstrapScanResponse(BaseModel):
    shows: list[BootstrapShowResult]
    unparseable: list[BootstrapUnparseableItem]
    summary: BootstrapScanSummary


class BootstrapAcceptItem(BaseModel):
    """One file + resolved metadata the user confirmed for fingerprinting."""

    file: str
    tmdb_id: int
    season: int
    episode: int
    # Human-readable show name (from the scan's tmdb_name/folder_name) for local
    # display/diagnostics. Optional — uploads key off tmdb_id+season+episode.
    show_title: str | None = None


class BootstrapAcceptRequest(BaseModel):
    """Request body for /fingerprint/bootstrap/accept."""

    items: list[BootstrapAcceptItem]


class BootstrapAcceptResponse(BaseModel):
    """Response body for /fingerprint/bootstrap/accept.

    ``queued`` counts episodes confirmed in the local contribution queue —
    including items already queued by a prior call (idempotent re-runs).
    """

    queued: int
    failed: int


@router.post(
    "/fingerprint/bootstrap/scan",
    dependencies=[Depends(require_localhost)],
    response_model=BootstrapScanResponse,
)
async def bootstrap_scan(req: BootstrapScanRequest) -> BootstrapScanResponse:
    """Walk an existing TV library and group files by show for TMDB resolution.

    The caller supplies the root directory of a TV library whose files are
    already correctly labeled with the canonical ``Show - SnnEnn.ext`` naming
    convention.  The endpoint:

    1. Validates that the path exists and is a directory (400 otherwise).
    2. Globs all ``.mkv``/``.mp4``/``.m2ts`` files under the path (excluding
       ``Extras`` directories).
    3. Uses ``walk_library`` + ``parse_episode_filename`` to distinguish
       parseable episodes from unparseable files.
    4. Groups parseable episodes by show name and tries ``fetch_show_id`` for
       each unique show (TMDB lookups are cached within the request).
    5. Returns a per-show breakdown so the UI can confirm auto-resolved shows
       and offer a manual TMDB picker for the rest.

    Localhost-only: the response includes the user's local library paths.
    """
    from app.matcher.tmdb_client import fetch_show_details, fetch_show_id
    from app.scripts.bootstrap_library import parse_episode_filename, walk_library

    # Canonicalize the user-supplied root so the symlink-containment check
    # below has a stable base. The endpoint is localhost-only and the path is
    # the user's own library, but rglob/exists follow symlinks, so confine
    # every hit to the resolved tree.
    root = Path(req.path).resolve()
    if not root.exists() or not root.is_dir():
        raise HTTPException(
            status_code=400, detail=f"Path does not exist or is not a directory: {req.path}"
        )

    # --- Collect all media files, skipping Extras ---
    all_media: set[Path] = set()
    for ext in IMPORTABLE_VIDEO_EXTENSIONS:
        for p in rglob_media(root, f"*{ext}"):
            # rglob follows symlinks; skip any hit whose real path escapes the
            # scanned tree so a crafted symlink can't surface outside files.
            try:
                if not p.resolve().is_relative_to(root):
                    continue
            except (OSError, ValueError):
                continue
            if "Extras" not in p.parts:
                all_media.add(p)

    # --- Separate parseable from unparseable ---
    # walk_library yields (path, (show, season, ep)) for parseable MKV files;
    # any media file not returned by walk_library is unparseable.
    parseable_paths: set[Path] = set()
    # show_name -> list of (path, season, episode)
    show_episodes: dict[str, list[tuple[Path, int, int]]] = {}

    for file_path, (show, season, episode) in walk_library(root):
        parseable_paths.add(file_path)
        show_episodes.setdefault(show, []).append((file_path, season, episode))

    # Non-MKV parseable files: check mp4/m2ts against parse_episode_filename
    for p in all_media:
        if p in parseable_paths:
            continue
        if p.suffix.lower() in (".mp4", ".m2ts"):
            label = parse_episode_filename(p.name)
            if label is not None:
                show, season, episode = label
                parseable_paths.add(p)
                show_episodes.setdefault(show, []).append((p, season, episode))

    unparseable_files = [p for p in all_media if p not in parseable_paths]

    # --- TMDB resolution with per-request cache ---
    tmdb_id_cache: dict[str, str | None] = {}

    async def _resolve_show(show_name: str) -> str | None:
        if show_name not in tmdb_id_cache:
            # fetch_show_id hits TMDB; a network timeout / 429 must not bubble
            # up as an unhandled 500 — treat it as a miss (symmetric with
            # _get_details below and the CLI's _default_search).
            try:
                raw = await asyncio.to_thread(fetch_show_id, show_name)
            except Exception:
                logger.warning(f"TMDB show lookup failed for {show_name!r}", exc_info=True)
                raw = None
            tmdb_id_cache[show_name] = raw
        return tmdb_id_cache[show_name]

    # Fetch details (name + year) for resolved shows; cache by id string.
    tmdb_details_cache: dict[str, dict | None] = {}

    async def _get_details(tmdb_id_str: str) -> dict | None:
        if tmdb_id_str not in tmdb_details_cache:
            try:
                details = await asyncio.to_thread(fetch_show_details, int(tmdb_id_str))
            except Exception:
                logger.warning(f"TMDB details fetch failed for id {tmdb_id_str}", exc_info=True)
                details = None
            tmdb_details_cache[tmdb_id_str] = details
        return tmdb_details_cache[tmdb_id_str]

    # --- Build per-show results ---
    shows: list[BootstrapShowResult] = []
    for show_name, episodes in sorted(show_episodes.items()):
        raw_id = await _resolve_show(show_name)

        tmdb_id: int | None = None
        tmdb_name: str | None = None
        tmdb_year: int | None = None
        resolved = False

        if raw_id is not None:
            try:
                tmdb_id = int(raw_id)
                resolved = True
            except (TypeError, ValueError):
                # Non-numeric id from TMDB (shouldn't happen); leave unresolved.
                pass

        if tmdb_id is not None:
            details = await _get_details(str(tmdb_id))
            if details:
                tmdb_name = details.get("name") or details.get("original_name")
                first_air = details.get("first_air_date") or ""
                if first_air and len(first_air) >= 4:
                    try:
                        tmdb_year = int(first_air[:4])
                    except ValueError:
                        # Malformed first_air_date prefix; year stays None.
                        pass

        episode_items = [
            BootstrapEpisodeItem(file=str(p), season=s, episode=e)
            for p, s, e in sorted(episodes, key=lambda x: (x[1], x[2]))
        ]

        shows.append(
            BootstrapShowResult(
                folder_name=show_name,
                tmdb_id=tmdb_id,
                tmdb_name=tmdb_name,
                tmdb_year=tmdb_year,
                resolved=resolved,
                episode_count=len(episode_items),
                episodes=episode_items,
            )
        )

    parsed_count = sum(len(eps) for eps in show_episodes.values())
    total_files = parsed_count + len(unparseable_files)

    return BootstrapScanResponse(
        shows=shows,
        unparseable=[BootstrapUnparseableItem(file=str(p)) for p in sorted(unparseable_files)],
        summary=BootstrapScanSummary(
            total_files=total_files,
            parsed=parsed_count,
            shows=len(shows),
            unparseable=len(unparseable_files),
        ),
    )


@router.post(
    "/fingerprint/bootstrap/accept",
    dependencies=[Depends(require_localhost)],
    response_model=BootstrapAcceptResponse,
)
async def bootstrap_accept(
    req: BootstrapAcceptRequest,
    session: AsyncSession = Depends(get_session),
) -> BootstrapAcceptResponse:
    """Fingerprint a confirmed set of library files and enqueue contributions.

    The UI calls this after the user reviews the scan results and confirms
    (or manually corrects) each show's TMDB mapping.  For each item the
    endpoint:

    1. Extracts a chromaprint fingerprint via fpcalc (from ``cfg.fpcalc_path``
       or ``detect_fpcalc()``).
    2. Enqueues a ``FingerprintContribution`` row tagged ``match_source="bootstrap"``
       and ``match_confidence=1.0`` (filename was ground truth).
    3. Per-file extraction failures are counted and do NOT abort the batch.

    Returns ``{"queued": N, "failed": M}``.

    Localhost-only: processes local library files on behalf of the user.
    """
    from app.api.validation import detect_ffmpeg, detect_fpcalc
    from app.matcher.chromaprint_extractor import ChromaprintExtractor
    from app.models.fingerprint import FingerprintContribution
    from app.services.config_service import get_config
    from app.services.contribution_queue import ContributionQueue

    cfg = await get_config()

    # Resolve fpcalc path: prefer explicit config, fall back to auto-detection.
    fpcalc_path = cfg.fpcalc_path
    if not fpcalc_path:
        detected = await asyncio.to_thread(detect_fpcalc)
        fpcalc_path = detected.path if detected.found else None

    if not fpcalc_path:
        raise HTTPException(
            status_code=400,
            detail=(
                "fpcalc is not available. Install it (libchromaprint-tools / chromaprint) "
                "and set its path in Engram settings, or ensure it is on PATH."
            ),
        )

    # Resolve ffmpeg too — it backs the pre-decode fallback for codecs fpcalc's
    # bundled FFmpeg can't decode (DTS/TrueHD/FLAC/E-AC-3). Optional: if absent,
    # the fallback is simply disabled and such files are reported as failures.
    ffmpeg_path = cfg.ffmpeg_path
    if not ffmpeg_path:
        detected_ffmpeg = await asyncio.to_thread(detect_ffmpeg)
        ffmpeg_path = detected_ffmpeg.path if detected_ffmpeg.found else None

    extractor = ChromaprintExtractor(fpcalc_path=fpcalc_path, ffmpeg_path=ffmpeg_path)
    queue = ContributionQueue()
    pseudonym = cfg.contribution_pseudonym or ""

    # Idempotency guard: bootstrap is re-runnable and the UI submits in batches,
    # so a double-click — or a batch retried after it actually succeeded
    # server-side — must not insert the same episode twice (the uploader would
    # then push duplicate rows to the network). Skip any (tmdb_id, season,
    # episode) already present as a bootstrap row, plus duplicates within this
    # request. Keyed off episode identity since the filename was ground truth.
    request_tmdb_ids = {item.tmdb_id for item in req.items}
    existing_keys: set[tuple[int, int | None, int | None]] = set()
    if request_tmdb_ids:
        existing_rows = await session.execute(
            select(
                FingerprintContribution.tmdb_id,
                FingerprintContribution.season,
                FingerprintContribution.episode,
            ).where(
                FingerprintContribution.match_source == "bootstrap",
                FingerprintContribution.tmdb_id.in_(request_tmdb_ids),
            )
        )
        existing_keys = {(r[0], r[1], r[2]) for r in existing_rows.all()}

    queued = 0
    failed = 0
    seen: set[tuple[int, int | None, int | None]] = set()

    for item in req.items:
        key = (item.tmdb_id, item.season, item.episode)
        if key in existing_keys or key in seen:
            # Already queued by a prior call or earlier in this batch — count it
            # as queued (the episode is in the queue) but don't duplicate it.
            queued += 1
            continue
        try:
            result = await extractor.extract(item.file)
            await queue.enqueue(
                session=session,
                title_id=None,
                chromaprint_blob=result.to_blob(),
                tmdb_id=item.tmdb_id,
                season=item.season,
                episode=item.episode,
                match_confidence=1.0,
                match_source="bootstrap",
                disc_content_hash=None,
                pseudonym=pseudonym,
                show_title=item.show_title,
                contributions_enabled=cfg.enable_fingerprint_contributions,
            )
            seen.add(key)
            queued += 1
        except Exception as exc:
            logger.warning(
                f"bootstrap_accept: fingerprint extraction failed for {item.file!r}: {exc}",
                exc_info=True,
            )
            failed += 1

    await session.commit()
    return BootstrapAcceptResponse(queued=queued, failed=failed)


# --- Simulation Endpoints (debug mode only) ---


# Blocking kinds park titles; "season" is the one non-blocking shortcut CTA.
_VALID_IDENTITY_PENDING = BLOCKING_KINDS | {"season"}


class SimulateDiscRequest(BaseModel):
    """Request model for simulating a disc insertion."""

    drive_id: str = _SIM_DEFAULT_DRIVE
    volume_label: str = "SIMULATED_DISC"
    content_type: str = "tv"
    detected_title: str | None = None
    detected_season: int | None = 1
    titles: list[dict] | None = None
    simulate_ripping: bool = True
    rip_speed_multiplier: int = 10
    force_review_needed: bool = False
    review_reason: str | None = None
    simulate_backup: bool = False
    """Park the job in BACKING_UP with a synthetic backup instead of RIPPING.

    Broadcasts a few ``backup_progress`` messages, then STOPS in BACKING_UP
    (no auto-advance, and ``simulate_ripping`` is ignored) so a test can
    observe the phase before manually advancing the job to RIPPING via
    ``POST /api/simulate/advance-job/{job_id}``. DEBUG-only; no real copy is
    made and nothing is written to disk.
    """
    identity_pending: str | None = None
    """Inject a walk-away identity prompt on the RIPPING job (DEBUG only).

    Allowed values: ``"name"`` | ``"season"`` | ``"reidentify"``.  Sets
    ``identity_prompt_json`` with the real reason literal the frontend keys on
    so E2E tests exercise the actual modal routing without a physical disc.
    Blocking kinds (``name`` / ``reidentify``) park titles in QUEUED;
    ``season`` lets titles dispatch normally.  When ``simulate_ripping=True``
    and a blocking prompt is pending, the completed rip converges to
    REVIEW_NEEDED (same as the real B4 path).
    """
    tmdb_id: int | None = None
    """Resolved TMDB identity to stamp on the simulated job (DEBUG only).

    A test seam so a simulated review job can have a resolved identity whether
    or not a TMDB key is configured. ``None`` (the default) leaves ``tmdb_id``
    unset, exactly as before.
    """


@router.post("/simulate/insert-disc", dependencies=[Depends(require_debug)])
async def simulate_insert_disc(req: SimulateDiscRequest) -> dict:
    """Simulate a disc insertion. Only available in debug mode."""
    from app.services.job_manager import job_manager

    if req.identity_pending is not None and req.identity_pending not in _VALID_IDENTITY_PENDING:
        raise HTTPException(
            status_code=400,
            detail=(
                f"identity_pending must be one of {sorted(_VALID_IDENTITY_PENDING)!r}, "
                f"got {req.identity_pending!r}"
            ),
        )

    params = req.model_dump()
    if not params.get("force_review_needed") and params.get("detected_title") is None:
        params["detected_title"] = req.volume_label.replace("_", " ").title()
    if params.get("titles") is None:
        del params["titles"]

    job_id = await job_manager.simulate_disc_insert(params)
    return {"status": "simulated", "job_id": job_id}


@router.post("/simulate/remove-disc", dependencies=[Depends(require_debug)])
async def simulate_remove_disc(drive_id: str = _SIM_DEFAULT_DRIVE) -> dict:
    """Simulate a disc removal. Only available in debug mode."""
    from app.api.websocket import manager as ws_manager
    from app.services.job_manager import job_manager

    await ws_manager.broadcast_drive_event(drive_id, "removed")
    await job_manager._cancel_jobs_for_drive(drive_id)
    return {"status": "removed", "drive_id": drive_id}


@router.post("/simulate/trigger-real-scan", dependencies=[Depends(require_debug)])
async def trigger_real_scan(drive_id: str = _SIM_DEFAULT_DRIVE) -> dict:
    """Trigger a real disc scan and rip pipeline. Only available in debug mode.

    This fires the same event as a physical disc insertion, using the real
    MakeMKV extractor to scan and rip the disc currently in the drive.
    """
    from app.core.sentinel import get_volume_label, is_disc_present
    from app.services.job_manager import job_manager

    if not is_disc_present(drive_id):
        raise HTTPException(status_code=400, detail=f"No disc found in drive {drive_id}")

    label = get_volume_label(drive_id)
    await job_manager._on_drive_event(drive_id, "inserted", label)
    return {"status": "triggered", "drive_id": drive_id, "volume_label": label}


@router.post("/simulate/advance-job/{job_id}", dependencies=[Depends(require_debug)])
async def simulate_advance_job(job_id: int) -> dict:
    """Manually advance a job to the next state. Only available in debug mode."""
    from app.services.job_manager import job_manager

    try:
        new_state = await job_manager.advance_job(job_id)
        return {"status": "advanced", "job_id": job_id, "new_state": new_state}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.post("/simulate/step-job/{job_id}", dependencies=[Depends(require_debug)])
async def simulate_step_job(job_id: int) -> dict:
    """Advance a job via the state machine, firing terminal callbacks (Discord, etc). DEBUG only."""
    from app.services.job_manager import job_manager

    try:
        new_state = await job_manager.advance_job_via_state_machine(job_id)
        return {"status": "advanced", "job_id": job_id, "new_state": new_state}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.post("/simulate/fail-job/{job_id}", dependencies=[Depends(require_debug)])
async def simulate_fail_job(job_id: int, reason: str = "simulated failure") -> dict:
    """Transition a job to FAILED via the state machine, firing terminal callbacks. DEBUG only."""
    from app.services.job_manager import job_manager

    try:
        await job_manager.fail_job_via_state_machine(job_id, reason)
        return {"status": "failed", "job_id": job_id, "new_state": "failed"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.delete("/simulate/reset-all-jobs", dependencies=[Depends(require_debug)])
async def reset_all_jobs(session: AsyncSession = Depends(get_session)) -> dict:
    """Delete ALL jobs, titles and disc playlists regardless of state. Debug mode only."""
    from sqlalchemy import delete

    from app.services.job_manager import job_manager

    # Stop in-flight tasks BEFORE the rows go away. A live simulated rip holds
    # ORM objects for these rows; deleting underneath it makes its next commit
    # emit an UPDATE that matches zero rows (StaleDataError) and, until then,
    # broadcast job/title updates for a job that no longer exists, which bleeds
    # into whichever E2E test runs next.
    cancelled = await job_manager.drain_active_tasks()

    # disc_playlists too (SPEC-058 C14): foreign keys are not enforced and
    # SQLite reuses ids, so leftover rows would attach to a later job.
    await session.execute(delete(DiscPlaylist))
    await session.execute(delete(DiscTitle))
    result = await session.execute(delete(DiscJob))
    await session.commit()
    return {"status": "reset", "deleted_count": result.rowcount, "cancelled_tasks": cancelled}


@router.post("/simulate/seed-incomplete-rip", dependencies=[Depends(require_debug)])
async def simulate_seed_incomplete_rip(
    volume_label: str = "DAMAGED_DISC_S1D1",
) -> dict:
    """Seed a REVIEW_NEEDED job with one incomplete_rip title. Debug mode only."""
    from app.services.job_manager import job_manager

    return await job_manager._simulation.seed_incomplete_rip(volume_label)


@router.post("/simulate/insert-disc-from-staging", dependencies=[Depends(require_debug)])
async def simulate_insert_disc_from_staging(
    staging_path: str,
    volume_label: str = "REAL_DATA_DISC",
    content_type: str = "tv",
    detected_title: str | None = None,
    detected_season: int = 1,
    rip_speed_multiplier: int = 1,
) -> dict:
    """
    Simulate disc insertion using real MKV files from a staging directory.
    Simulates ripping per track with progress updates.
    Only available in debug mode.
    """
    import asyncio
    from pathlib import Path

    from app.services.job_manager import job_manager

    staging_dir = Path(staging_path)
    if not staging_dir.exists():
        raise HTTPException(status_code=404, detail=f"Staging directory not found: {staging_path}")

    # Find all MKV files
    mkv_files = sorted(glob_media(staging_dir, "*.mkv"))
    if not mkv_files:
        raise HTTPException(status_code=404, detail=f"No MKV files found in {staging_path}")

    # Get metadata for each file using async ffprobe
    titles = []
    for idx, mkv_file in enumerate(mkv_files):
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(mkv_file),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
            duration = float(stdout.decode().strip()) if stdout.decode().strip() else 1800
        except (TimeoutError, OSError, ValueError) as e:
            logger.debug(f"Could not determine MKV duration via ffprobe: {e}")
            duration = 1800  # Default 30 minutes

        file_size = mkv_file.stat().st_size

        titles.append(
            {
                "title_index": idx,
                "duration_seconds": int(duration),
                "file_size_bytes": file_size,
                "chapter_count": 5,
                "output_filename": mkv_file.name,
            }
        )

    # Create the simulation
    params = {
        "drive_id": _SIM_DEFAULT_DRIVE,
        "volume_label": volume_label,
        "content_type": content_type,
        "detected_title": detected_title or volume_label.replace("_", " ").title(),
        "detected_season": detected_season,
        "titles": titles,
        "simulate_ripping": True,
        "rip_speed_multiplier": rip_speed_multiplier,
        "staging_path": str(staging_dir),
    }

    job_id = await job_manager.simulate_disc_insert_realistic(params)
    return {"status": "simulated", "job_id": job_id, "titles_count": len(titles)}


# --- Debug test-support endpoints (require DEBUG + localhost) ---


@router.post(
    "/debug/uploader/drain",
    dependencies=[Depends(require_localhost), Depends(require_debug)],
)
async def debug_drain_uploader(request: Request) -> dict:
    """Force a full uploader drain (DEBUG only).

    The uploader normally drains on a long poll interval; tests call this to
    drain the pending queue immediately. Returns {"ok": true}.
    """
    uploader = getattr(request.app.state, "contribution_uploader", None)
    if uploader is None:
        raise HTTPException(status_code=503, detail="uploader not running")
    await uploader._drain()
    return {"ok": True}


@router.post(
    "/debug/fingerprint/seed",
    dependencies=[Depends(require_localhost), Depends(require_debug)],
)
async def debug_seed_fingerprint(session: AsyncSession = Depends(get_session)) -> dict:
    """Seed one fake pending FingerprintContribution (DEBUG only).

    Tags it with the current pseudonym so the upload/forget flow treats it as a
    real local contribution. Lets E2E tests deterministically trigger the JIT
    disclosure modal without depending on the rip+match+chromaprint pipeline.
    """
    from app.matcher.chromaprint_extractor import ChromaprintResult
    from app.models.fingerprint import FingerprintContribution
    from app.services.config_service import get_config

    cfg = await get_config()
    blob = ChromaprintResult(
        hashes=[1, 2, 3, 4, 5], duration_seconds=42.0, fpcalc_version="debug-seed"
    ).to_blob()
    row = FingerprintContribution(
        chromaprint_blob=blob,
        tmdb_id=1399,
        season=1,
        episode=1,
        match_confidence=0.95,
        match_source="engram_asr",
        pseudonym=cfg.contribution_pseudonym or "00000000-0000-4000-8000-000000000000",
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return {"ok": True, "contribution_id": row.id}


class ImportPathRequest(BaseModel):
    path: str


class ImportStartRequest(BaseModel):
    path: str
    destination_mode: str = "library"
    # Unit keys the user explicitly confirmed re-importing. Scoped rather than a
    # blanket `force: bool` so a unit that became blocked between the two calls
    # cannot be forced by a confirmation the user gave about a different unit.
    force_keys: list[str] = []


class BlockedImportUnit(BaseModel):
    """One (show, season) unit that import/start refused to start.

    `unit_key` is opaque: the client echoes it back in `force_keys` and must not
    parse it. `display_path` is for rendering only, never for identity.
    """

    unit_key: str
    show_name: str | None
    season: int | None
    display_path: str
    reason: ImportBlock
    job_ids: list[int]


class ImportStartResponse(BaseModel):
    job_ids: list[int]
    blocked: list[BlockedImportUnit]


def _probe(check, p: Path) -> bool:
    """Run a filesystem predicate, treating an OSError as "no".

    ``Path.exists``/``is_dir`` only swallow a few errnos. A stale or
    unreadable Windows drive raises others (WinError 87, "The parameter is
    incorrect"), which would turn a bad user-picked path into a 500.
    """
    try:
        return check(p)
    except OSError:
        return False


@router.get("/import/browse", dependencies=[Depends(require_localhost_or_lan)])
async def import_browse(path: str = "") -> dict:
    """Read-only directory listing for the manual-import picker.

    Guarded by require_localhost_or_lan: reachable from the host machine always,
    and from LAN peers only when the user has enabled allow_lan_access (so
    headless/Docker deployments accessed from another device can import). Returns
    directory names with a shallow direct-child
    video count, plus selectable video files (``app.core.media_formats``). The
    wire names ``mkv_count`` and ``type: "mkv"`` predate non-MKV import and are
    kept for compatibility; they cover every importable container. Never returns
    file contents. Empty
    path returns the drive roots (Windows) or / and home (POSIX).

    A directory holding BDMV/VIDEO_TS and a .iso file are reported as their own
    types: they are scanned and extracted through the normal pipeline rather
    than filed like ready-made videos.
    """
    from app.core import import_scanner

    if not path:
        if os.name == "nt":
            # Probing 26 drive letters can each block for seconds on a stale
            # network/UNC mapping, so run it off the event loop thread.
            roots = await asyncio.to_thread(
                lambda: [f"{d}:\\" for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]
            )
        else:
            roots = ["/", str(Path.home())]
        return {"cwd": None, "parent": None, "roots": roots, "entries": []}

    try:
        p = Path(path).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(status_code=400, detail="Invalid path") from exc
    if not _probe(Path.exists, p) or not _probe(Path.is_dir, p):
        raise HTTPException(status_code=400, detail=f"Not a directory: {path}")

    entries: list[dict] = []
    try:
        for entry in os.scandir(p):
            try:
                if entry.is_dir(follow_symlinks=False):
                    # Checked before the MKV count: a disc backup is not a
                    # folder of media, and counting its (zero) MKVs would render
                    # it as an empty, unimportable directory.
                    if import_scanner.is_disc_image_dir(Path(entry.path)):
                        entries.append(
                            {"name": entry.name, "path": entry.path, "type": "disc_image"}
                        )
                        continue
                    count = 0
                    try:
                        for f in os.scandir(entry.path):
                            if f.is_file(follow_symlinks=False) and is_importable_video(f.name):
                                count += 1
                    except OSError:
                        count = 0
                    entries.append(
                        {"name": entry.name, "path": entry.path, "type": "dir", "mkv_count": count}
                    )
                elif entry.is_file(follow_symlinks=False) and is_importable_video(entry.name):
                    entries.append({"name": entry.name, "path": entry.path, "type": "mkv"})
                elif (
                    entry.is_file(follow_symlinks=False)
                    and entry.name.lower().endswith(".iso")
                    and not is_hidden_file(entry.name)
                ):
                    entries.append({"name": entry.name, "path": entry.path, "type": "iso"})
            except OSError:
                continue
    except OSError as exc:
        raise HTTPException(status_code=400, detail="Cannot read directory") from exc

    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
    parent = str(p.parent) if p.parent != p else None
    logger.info("Import browse: %s (%d entries)", sanitize_log_value(str(p)), len(entries))
    return {"cwd": str(p), "parent": parent, "roots": [], "entries": entries}


@router.post("/import/preview", dependencies=[Depends(require_localhost_or_lan)])
async def import_preview(req: ImportPathRequest) -> dict:
    """Scan a path and return the import units, loose files, and totals.

    Filesystem-only (no network); safe to call on each folder selection.
    """
    from app.core import import_scanner

    # resolve() collapses .. and symlinks before the path reaches the scanner
    # (mirrors import_browse), so a caller can't pick a traversal/symlink root.
    p = Path(req.path).expanduser().resolve()
    if not _probe(Path.exists, p):
        raise HTTPException(status_code=400, detail=f"Path does not exist: {req.path}")

    scan = await asyncio.to_thread(import_scanner.scan, p)
    units = [
        {
            "show_name": u.show_name,
            "season": u.season,
            "file_count": len(u.files),
            "total_bytes": u.total_bytes,
        }
        for u in scan.units
    ]
    return {
        "root": str(scan.root),
        "units": units,
        "loose_files": [str(f) for f in scan.loose_files],
        "disc_images": [
            {"name": d.name, "path": str(d.path), "kind": d.kind, "total_bytes": d.total_bytes}
            for d in scan.disc_images
        ],
        # Each disc image becomes its own job, exactly as each MKV unit does.
        "total_jobs": len(scan.units) + len(scan.disc_images),
        "total_files": scan.total_files,
        "total_bytes": scan.total_bytes,
        "truncated": scan.truncated,
    }


@router.post(
    "/import/start",
    dependencies=[Depends(require_localhost_or_lan)],
    response_model=ImportStartResponse,
)
async def import_start(req: ImportStartRequest) -> ImportStartResponse:
    """Create one import job per (show, season) unit from a chosen path.

    Each job gets an explicit file manifest, so nested Disc/ files import
    correctly. Remembers the path and destination as the next defaults.
    """
    from app.core import import_scanner
    from app.services import config_service
    from app.services.import_guard import unit_key_for
    from app.services.job_manager import job_manager

    if req.destination_mode not in ("library", "in_place"):
        raise HTTPException(status_code=400, detail="Invalid destination_mode")

    # resolve() collapses .. and symlinks before the path reaches the scanner
    # (mirrors import_browse), so a caller can't pick a traversal/symlink root.
    p = Path(req.path).expanduser().resolve()
    if not _probe(Path.exists, p):
        raise HTTPException(status_code=400, detail=f"Path does not exist: {req.path}")

    scan = await asyncio.to_thread(import_scanner.scan, p)
    if not scan.units and not scan.disc_images:
        raise HTTPException(
            status_code=400, detail="No video files or disc backups found to import"
        )

    root_str = str(scan.root)
    force_keys = set(req.force_keys)
    seen_keys: set[str] = set()
    job_ids: list[int] = []
    blocked: list[BlockedImportUnit] = []

    # Disc backups and ISOs are not ready-made media: each one is scanned and
    # extracted through the normal MakeMKV pipeline, so it carries a source_spec
    # and no file manifest. Ownership is guarded exactly as an MKV unit is, on
    # the image's own path.
    for image in scan.disc_images:
        image_path = str(image.path)
        key = unit_key_for(image_path)
        seen_keys.add(key)
        result = await job_manager.create_job_from_staging(
            staging_path=image_path,
            content_type="unknown",
            detected_title=image.name,
            destination_mode=req.destination_mode,
            drive_id="import",
            source_spec=(f"iso:{image.path}" if image.kind == "iso" else f"file:{image.path}"),
            force=key in force_keys,
        )
        if result.job_id is not None:
            job_ids.append(result.job_id)
        else:
            blocked.append(
                BlockedImportUnit(
                    unit_key=key,
                    show_name=image.name,
                    season=None,
                    display_path=image_path,
                    reason=result.block,
                    job_ids=list(result.blocking_job_ids),
                )
            )

    for unit in scan.units:
        files = [str(f) for f in unit.files]
        # The dedup path (and therefore unit_key) is the single file's parent, or
        # the files' common ancestor for multi-file units. This now backs a
        # cross-request wire contract (force_keys round-tripping), so a unit that
        # gains or drops files between the preview and the start call shifts to a
        # different path and therefore a different key.
        staging = str(Path(files[0]).parent) if len(files) == 1 else os.path.commonpath(files)
        # The key must be derived from the dedup path, never scan.root and never
        # the pre-resolve() req.path, or force_keys will not round-trip.
        key = unit_key_for(staging)
        seen_keys.add(key)
        manifest = {
            "root": root_str,
            "files": files,
            "picked_is_show": scan.picked_is_show,
            "picked_is_season": scan.picked_is_season,
        }
        result = await job_manager.create_job_from_staging(
            staging_path=staging,
            content_type="tv" if unit.season is not None else "unknown",
            detected_title=unit.show_name,
            detected_season=unit.season,
            destination_mode=req.destination_mode,
            drive_id="import",
            import_manifest=manifest,
            force=key in force_keys,
        )
        if result.job_id is not None:
            job_ids.append(result.job_id)
        else:
            blocked.append(
                BlockedImportUnit(
                    unit_key=key,
                    show_name=unit.show_name,
                    season=unit.season,
                    display_path=staging,
                    reason=result.block,
                    job_ids=list(result.blocking_job_ids),
                )
            )

    # Persist the path/destination as next-time defaults even when everything was
    # blocked, so the modal still reopens where the user last browsed.
    await config_service.update_config(
        import_watch_path=req.path, import_destination_mode=req.destination_mode
    )
    # A confirmed key that never matched a unit this scan produced (e.g. the unit
    # disappeared from disk between the confirmation call and this one) is a
    # silent no-op otherwise: it lands in neither job_ids nor blocked. Log-only,
    # by design — there is no UI surface that would consume a response field for
    # it, see PR review on #571.
    unused_force_keys = force_keys - seen_keys
    logger.info(
        "Import start: %s -> %d job(s) created, %d blocked%s",
        sanitize_log_value(req.path),
        len(job_ids),
        len(blocked),
        f", {len(unused_force_keys)} force_keys unused" if unused_force_keys else "",
    )
    # No 409: a conflict is a normal outcome carrying its own remedy (force_keys),
    # and a non-2xx alongside partial success would invite a blind client retry
    # that double-starts the units that succeeded.
    return ImportStartResponse(job_ids=job_ids, blocked=blocked)


class StagingImportRequest(BaseModel):
    """Request model for importing pre-ripped MKV files from a staging directory."""

    staging_path: str
    volume_label: str = ""
    content_type: str = "unknown"
    detected_title: str | None = None
    detected_season: int | None = None


@router.post("/staging/import")
async def import_from_staging(request: StagingImportRequest) -> dict:
    """Import pre-ripped video files from a staging directory.

    Creates a real job that skips the ripping phase and proceeds
    directly to identification, matching, and organization.
    Available in all modes (no DEBUG required).

    A blocked import (``{"status": "blocked", "reason": "already_imported", ...}``)
    cannot be forced through this endpoint; there is no ``force`` parameter here.
    Per-unit ``force_keys`` overrides are only available on
    ``POST /api/import/start``.
    """
    from app.services.job_manager import job_manager

    staging_dir = Path(request.staging_path)
    if not staging_dir.exists():
        raise HTTPException(
            status_code=404, detail=f"Staging directory not found: {request.staging_path}"
        )

    video_files = list_video_files(staging_dir)
    if not video_files:
        raise HTTPException(
            status_code=404, detail=f"No video files found in {request.staging_path}"
        )

    result = await job_manager.create_job_from_staging(
        staging_path=str(staging_dir),
        volume_label=request.volume_label,
        content_type=request.content_type,
        detected_title=request.detected_title,
        detected_season=request.detected_season,
    )

    if result.job_id is None:
        # Never report "created" with a sentinel id: the caller has to be able to
        # tell a real job from a refused one.
        return {
            "status": "blocked",
            "job_id": None,
            "reason": result.block.value,
            "blocking_job_ids": list(result.blocking_job_ids),
            "titles_count": len(video_files),
        }

    return {"status": "created", "job_id": result.job_id, "titles_count": len(video_files)}


@router.get("/staging/orphaned")
async def get_orphaned_staging(session: AsyncSession = Depends(get_session)) -> dict:
    """Find staging directories that don't belong to active jobs."""
    from pathlib import Path

    from app.services.config_service import get_config

    config = await get_config()
    staging_root = Path(config.staging_path)

    if not staging_root.exists():
        return {"directories": [], "total_size": 0}

    # Get all job_* subdirectories
    job_dirs = [d for d in staging_root.iterdir() if d.is_dir() and d.name.startswith("job_")]

    # Get active staging paths from database
    result = await session.execute(select(DiscJob.staging_path))
    active_staging = {Path(p) for p in result.scalars() if p}

    orphaned = []
    total_size = 0

    for d in job_dirs:
        if d not in active_staging:
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            orphaned.append({"path": str(d), "size_bytes": size, "name": d.name})
            total_size += size

    return {"directories": orphaned, "total_size": total_size}


@router.delete("/staging/orphaned")
async def cleanup_orphaned_staging(session: AsyncSession = Depends(get_session)) -> dict:
    """Delete all orphaned staging directories."""
    import shutil

    orphaned_info = await get_orphaned_staging(session)

    deleted_count = 0
    for item in orphaned_info["directories"]:
        try:
            shutil.rmtree(item["path"])
            deleted_count += 1
            logger.info(f"Deleted orphaned staging: {item['path']}")
        except Exception as e:
            logger.error(f"Failed to delete {item['path']}: {e}")

    return {"deleted_count": deleted_count, "reclaimed_bytes": orphaned_info["total_size"]}


@router.get("/staging/size")
async def get_staging_size() -> dict:
    """Get total staging directory size and per-job breakdown."""
    from pathlib import Path

    from app.services.config_service import get_config

    config = await get_config()
    staging_root = Path(config.staging_path)

    if not staging_root.exists():
        return {"total_size": 0, "jobs": [], "policy": config.staging_cleanup_policy}

    jobs = []
    total_size = 0

    for d in staging_root.iterdir():
        if not d.is_dir():
            continue
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        jobs.append({"path": str(d), "name": d.name, "size_bytes": size})
        total_size += size

    return {
        "total_size": total_size,
        "jobs": jobs,
        "policy": config.staging_cleanup_policy,
        "cleanup_days": config.staging_cleanup_days,
    }


@router.delete("/staging/job/{job_id}")
async def cleanup_job_staging(job_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    """Delete staging files for a specific job."""
    import shutil

    job = await session.get(DiscJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Safety: only allow cleanup for terminal jobs
    if job.state not in (JobState.COMPLETED, JobState.FAILED):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot clean staging for active job (state: {job.state.value})",
        )

    if not job.staging_path:
        return {"deleted": False, "reason": "No staging path set"}

    from pathlib import Path

    staging_path = Path(job.staging_path)
    if not staging_path.exists():
        return {"deleted": False, "reason": "Staging directory already removed"}

    size = sum(f.stat().st_size for f in staging_path.rglob("*") if f.is_file())

    try:
        shutil.rmtree(staging_path)
        logger.info(f"Manually cleaned staging for job {job_id}: {staging_path}")
        return {"deleted": True, "reclaimed_bytes": size}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete staging: {e}") from e


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

_SENSITIVE_RE = re.compile(
    r"(eyJ[A-Za-z0-9_-]{20,})"  # JWT tokens
    r"|(?<=key=)[^\s,;'\"]{8,}"  # key=VALUE
    r"|(?<=token=)[^\s,;'\"]{8,}",  # token=VALUE
    re.IGNORECASE,
)


def _sanitize_line(line: str) -> str:
    """Redact sensitive data from a single log line."""
    line = line.replace(_HOME_PATH, "~")
    return _SENSITIVE_RE.sub("***REDACTED***", line)


async def _collect_environment() -> dict:
    """Gather app/OS/tool versions and a redacted config snapshot.

    Shared by the diagnostics report and the diagnostics bundle. Tool
    detection spawns subprocesses (up to a 10 s timeout each), so the two
    probes run concurrently off the event loop.
    """
    from app import __version__
    from app.api.validation import detect_ffmpeg, detect_makemkv
    from app.config import is_frozen
    from app.services.config_service import get_config

    config = await get_config()
    mk, ff = await asyncio.gather(
        asyncio.to_thread(detect_makemkv),
        asyncio.to_thread(detect_ffmpeg),
    )
    return {
        "app_version": __version__,
        "python_version": sys.version.split()[0],
        "os": f"{platform.system()} {platform.release()}",
        "runtime": {
            "is_frozen": is_frozen(),
            "sys_frozen": bool(getattr(sys, "frozen", False)),
            "meipass": hasattr(sys, "_MEIPASS"),
        },
        "makemkv_version": mk.version if mk.found else (mk.error or "not found"),
        "ffmpeg_version": ff.version if ff.found else (ff.error or "not found"),
        "config": {
            "staging_path": _redact_home(config.staging_path),
            "library_movies_path": _redact_home(config.library_movies_path),
            "library_tv_path": _redact_home(config.library_tv_path),
            "max_concurrent_matches": config.max_concurrent_matches,
            "conflict_resolution_default": config.conflict_resolution_default,
            "extras_policy": config.extras_policy,
            "always_review": config.always_review,
            "structure_capture_enabled": config.structure_capture_enabled,
            "preferred_audio_languages": config.preferred_audio_languages,
            "discdb_enabled": config.discdb_enabled,
            "makemkv_min_title_length": config.makemkv_min_title_length,
        },
    }


def _build_markdown_summary(
    env: dict,
    job_summary: dict | None,
    recent_errors: list[str],
    recent_errors_is_fallback: bool = False,
) -> str:
    """Render the factual core of a bug report (env + job context + errors).

    Used verbatim by the GitHub issue body and as the opening of the
    downloadable bundle's ``report.md`` so the two never diverge.
    """
    parts = [
        "## Bug Report",
        "",
        f"**Engram version**: {env['app_version']}",
        f"**OS**: {env['os']}",
        f"**Python**: {env['python_version']}",
        f"**Build**: {'frozen' if env.get('runtime', {}).get('is_frozen') else 'dev'} "
        f"(sys.frozen={env.get('runtime', {}).get('sys_frozen')}, "
        f"_MEIPASS={env.get('runtime', {}).get('meipass')})",
        f"**MakeMKV**: {env['makemkv_version']}",
        f"**FFmpeg**: {env['ffmpeg_version']}",
        "",
    ]
    if job_summary:
        parts += [
            "### Job Context",
            f"- **ID**: {job_summary['id']}",
            f"- **Label**: {job_summary['volume_label']}",
            f"- **Type**: {job_summary['content_type']}",
            f"- **State**: {job_summary['state']}",
        ]
        if job_summary["error"]:
            parts.append(f"- **Error**: {job_summary['error']}")
        parts.append("")
    if recent_errors:
        parts += ["### Recent Errors"]
        if recent_errors_is_fallback:
            fallback_note = (
                "_Note: this job has no tagged log lines (predates job-tagged "
                "logging or none were emitted) — showing the most recent global "
                "error tail below, which is not specific to this job._"
            )
            parts += [fallback_note, ""]
        parts += ["```"]
        parts += recent_errors[-10:]
        parts += ["```", ""]
    return "\n".join(parts)


def _read_recent_error_lines(limit: int = 20, log_path: Path | None = None) -> list[str]:
    """Return the last ``limit`` sanitized ERROR/CRITICAL lines from the log.

    The global fallback when a job has no job-tagged lines (e.g. it ran
    before job-tagged logging existed).
    """
    log_path = log_path or (Path.home() / ".engram" / "engram.log")
    if not log_path.exists():
        return []
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
        error_lines = [ln for ln in raw.splitlines() if "ERROR" in ln or "CRITICAL" in ln]
        return [_sanitize_line(line) for line in error_lines[-limit:]]
    except Exception:
        logger.warning(f"Failed to read log file for bug report: {log_path}", exc_info=True)
        return ["(could not read log file)"]


def _sanitize_obj(obj: object) -> object:
    """Recursively redact every string in a nested dict/list structure.

    Reuses ``_sanitize_line`` (home path + secret patterns) so paths, volume
    labels, detected titles, and the ``match_details``/``discdb_match_details``
    JSON blobs are all scrubbed before leaving the machine.
    """
    if isinstance(obj, str):
        return _sanitize_line(obj)
    if isinstance(obj, dict):
        return {k: _sanitize_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_obj(v) for v in obj]
    return obj


def _read_job_tagged_logs(
    job_id: int, limit: int = 2000, log_path: Path | None = None
) -> tuple[list[str], bool]:
    """Return ``(lines, is_fallback)`` for a job's log lines.

    Filters the global log to lines carrying this job's ``| job=<id> |`` tag.
    Jobs that ran before job-tagged logging existed have no tagged lines — in
    that case fall back to the recent global ERROR/CRITICAL tail and flag it.
    """
    log_path = log_path or (Path.home() / ".engram" / "engram.log")
    # No file / unreadable → mark as fallback (not job-specific) so the bundle
    # never labels empty/placeholder content as "log lines for this job".
    if not log_path.exists():
        return ([], True)
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        logger.warning(f"Failed to read log file for bundle: {log_path}", exc_info=True)
        return (["(could not read log file)"], True)
    token = f"| job={job_id} |"
    matched = [ln for ln in raw.splitlines() if token in ln]
    if matched:
        return ([_sanitize_line(ln) for ln in matched[-limit:]], False)
    return (_read_recent_error_lines(log_path=log_path), True)


def _read_job_error_lines(
    job_id: int, limit: int = 20, log_path: Path | None = None
) -> tuple[list[str], bool]:
    """Return ``(lines, is_fallback)`` — this job's ERROR/CRITICAL log lines.

    Scopes to the job via ``_read_job_tagged_logs`` so a bug report for one
    job never surfaces another job's errors (#506: job 47's report showed
    job 39's errors because the old code read the unscoped global tail
    regardless of ``job_id``). When the job has no tagged lines at all
    (predates job-tagged logging), the fallback is already the global
    ERROR/CRITICAL tail — ``is_fallback`` lets callers flag it as such.
    """
    lines, is_fallback = _read_job_tagged_logs(job_id, log_path=log_path)
    if not is_fallback:
        lines = [ln for ln in lines if "ERROR" in ln or "CRITICAL" in ln]
    return (lines[-limit:], is_fallback)


def _cap_text(text: str, max_chars: int = 200_000) -> str:
    """Keep the tail of an oversized log so the bundle stays small."""
    if len(text) <= max_chars:
        return text
    return f"... (truncated; showing last {max_chars} chars)\n" + text[-max_chars:]


def _build_track_table(detail: dict) -> str:
    titles = detail.get("titles") or []
    if not titles:
        return "### Tracks\n\n_No tracks recorded._"
    rows = [
        "### Tracks",
        "",
        "| # | Duration (s) | Chapters | Resolution | State | Episode | Conf | Source |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for t in titles:
        rows.append(
            f"| {t.get('title_index')} | {t.get('duration_seconds')} "
            f"| {t.get('chapter_count')} | {t.get('video_resolution') or '-'} "
            f"| {t.get('state')} | {t.get('matched_episode') or '-'} "
            f"| {t.get('match_confidence')} | {t.get('match_source') or '-'} |"
        )
    return "\n".join(rows)


def _build_cache_table(cache_status: dict) -> str:
    rows = [
        "### Subtitle Cache / Coverage",
        "",
        f"- **TMDB show metadata cached**: {cache_status['tmdb_show_cached']}",
        f"- **TMDB season metadata cached**: {cache_status['tmdb_season_cached']}",
        "",
    ]
    coverage = cache_status.get("coverage") or []
    if not coverage:
        rows.append("_No subtitle-coverage records for this show._")
        return "\n".join(rows)
    rows += ["| Season | Covered | Total | Ratio |", "|---|---|---|---|"]
    for row in coverage:
        ratio = row.get("coverage_ratio")
        ratio_str = f"{ratio:.2f}" if isinstance(ratio, (int, float)) else str(ratio)
        rows.append(
            f"| {row.get('season')} | {row.get('covered_episodes')} "
            f"| {row.get('total_episodes')} | {ratio_str} |"
        )
    return "\n".join(rows)


def _build_bundle_markdown(
    env: dict,
    job_summary: dict,
    detail: dict,
    cache_status: dict,
    log_is_fallback: bool,
) -> str:
    parts = [
        _build_markdown_summary(env, job_summary, []),
        "### Configuration",
        *[f"- **{k}**: {v}" for k, v in env["config"].items()],
        "",
        _build_track_table(detail),
        "",
        _build_cache_table(cache_status),
        "",
        "### Attached Files",
        "- `job-detail.json` — full job + per-track detail",
        (
            "- `job-logs.txt` — recent global errors (this job predates job-tagged logging)"
            if log_is_fallback
            else "- `job-logs.txt` — log lines for this job"
        ),
        "- `scan.log` / `rip.log` — raw MakeMKV output (when present)",
    ]
    return "\n".join(parts)


@router.get("/diagnostics/logs")
async def get_recent_logs(
    lines: int = Query(default=50, ge=1, le=200),
) -> dict:
    """Return the last N lines from the engram log file, sanitized."""
    log_path = Path.home() / ".engram" / "engram.log"
    if not log_path.exists():
        return {"lines": [], "log_path": _redact_home(log_path)}

    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
        tail = raw.splitlines()[-lines:]
        sanitized = [_sanitize_line(line) for line in tail]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read log: {e}") from e

    return {
        "lines": sanitized,
        "log_path": _redact_home(log_path),
    }


@router.get("/diagnostics/report")
async def generate_bug_report(
    job_id: int | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Generate a sanitized bug report with optional job context."""
    env = await _collect_environment()

    # --- Job summary (optional) ---
    job_summary = None
    if job_id is not None:
        job = await session.get(DiscJob, job_id)
        if job:
            job_summary = {
                "id": job.id,
                # Sanitized: these flow into the GitHub issue title/body.
                "volume_label": _sanitize_line(job.volume_label or ""),
                "content_type": job.content_type.value if job.content_type else "unknown",
                "state": job.state.value if job.state else "unknown",
                "error": _sanitize_line(job.error_message) if job.error_message else None,
                "created_at": str(job.created_at) if job.created_at else None,
                "completed_at": str(job.completed_at) if job.completed_at else None,
            }

    # Scope "recent errors" to the requested job so a bug report never leaks
    # an unrelated job's errors (#506). Only fall back to the unscoped global
    # tail when the report was opened without job context at all.
    if job_id is not None:
        recent_errors, recent_errors_is_fallback = _read_job_error_lines(job_id)
    else:
        recent_errors = _read_recent_error_lines()
        recent_errors_is_fallback = False

    report = {
        "app_version": env["app_version"],
        "python_version": env["python_version"],
        "os": env["os"],
        "makemkv_version": env["makemkv_version"],
        "ffmpeg_version": env["ffmpeg_version"],
        "job": job_summary,
        "recent_errors": recent_errors,
        "recent_errors_is_fallback": recent_errors_is_fallback,
        "config": env["config"],
    }

    # --- GitHub issue body (kept small; full detail lives in the bundle) ---
    body_parts = [
        _build_markdown_summary(env, job_summary, recent_errors, recent_errors_is_fallback),
        "### Steps to Reproduce",
        "1. ",
        "",
        "### Expected Behavior",
        "",
        "",
        "### Actual Behavior",
        "",
    ]
    issue_body = "\n".join(body_parts)
    title = "[Bug] " + (
        f"Job {job_id} failed in {job_summary['state']}" if job_summary else "Describe the issue"
    )
    github_url = (
        f"https://github.com/Jsakkos/engram/issues/new"
        f"?title={quote(title)}&body={quote(issue_body)}"
    )

    report["github_url"] = github_url
    report["markdown"] = issue_body

    # Bundle-preview hints so the modal can describe the downloadable bundle
    # without fetching it. Only meaningful for an existing job.
    if job_summary is not None:
        cache_status = await asyncio.to_thread(get_cache_status, job.tmdb_id, job.detected_season)
        report["bundle_available"] = True
        report["has_scan_log"] = (get_makemkv_log_dir(job_id) / "scan.log").exists()
        report["coverage_seasons"] = len(cache_status["coverage"])
        report["tmdb_cached"] = cache_status["tmdb_show_cached"]
    else:
        report["bundle_available"] = False

    return report


@router.get("/diagnostics/report/{job_id}/bundle")
async def download_bug_report_bundle(
    job_id: int,
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """Download a sanitized diagnostic bundle (.zip) for a single job.

    Bundles the full job + per-track detail, the job's tagged log lines, the
    subtitle cache/coverage status for the series, and the raw MakeMKV scan
    logs — everything run through the same sanitization as the inline report.
    """
    job = await session.get(DiscJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    detail = await build_job_detail(job, session)
    detail_json = JobDetailResponse.model_validate(detail).model_dump(mode="json")
    safe_detail = _sanitize_obj(detail_json)

    env = await _collect_environment()
    cache_status = await asyncio.to_thread(get_cache_status, job.tmdb_id, job.detected_season)
    log_lines, log_is_fallback = await asyncio.to_thread(_read_job_tagged_logs, job_id)

    job_summary = {
        "id": job.id,
        "volume_label": _sanitize_line(job.volume_label or ""),
        "content_type": job.content_type.value if job.content_type else "unknown",
        "state": job.state.value if job.state else "unknown",
        "error": _sanitize_line(job.error_message) if job.error_message else None,
    }
    report_md = _build_bundle_markdown(env, job_summary, safe_detail, cache_status, log_is_fallback)

    def _build_zip() -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("report.md", report_md)
            zf.writestr("job-detail.json", json.dumps(safe_detail, indent=2))
            zf.writestr("job-logs.txt", "\n".join(log_lines) if log_lines else "(no logs)")
            log_dir = get_makemkv_log_dir(job_id)
            for name in ("scan.log", "rip.log"):
                p = log_dir / name
                if not p.exists():
                    continue
                try:
                    raw = p.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                sanitized = "\n".join(_sanitize_line(ln) for ln in raw.splitlines())
                zf.writestr(name, _cap_text(sanitized))
        return buf.getvalue()

    data = await asyncio.to_thread(_build_zip)
    filename = f"engram-bug-report-job-{job_id}.zip"
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── TheDiscDB Contribution Endpoints ─────────────────────────────────────


class ContributionJobResponse(BaseModel):
    """Response model for a job in the contributions list."""

    id: int
    volume_label: str
    content_type: str
    detected_title: str | None
    detected_season: int | None
    content_hash: str | None
    completed_at: datetime | None
    export_status: str  # "pending", "exported", "skipped", "submitted"
    submitted_at: datetime | None = None
    contribute_url: str | None = None
    release_group_id: str | None = None
    upc_code: str | None = None
    asin: str | None = None
    release_date: str | None = None


class ContributionStatsResponse(BaseModel):
    """Stats for the contribution nav badge."""

    pending: int
    exported: int
    skipped: int
    submitted: int


class EnhanceRequest(BaseModel):
    """Request model for tier-3 contribution enhancement."""

    upc_code: str | None = None
    asin: str | None = None
    release_date: str | None = None
    extra_descriptions: dict[int, str] | None = None  # title_id -> description


class FlagDiscDBRequest(BaseModel):
    """Request model for flagging incorrect DiscDB data on a title."""

    title_id: int
    reason: str
    details: str | None = None


class RematchRequest(BaseModel):
    """Request model for re-matching titles."""

    source_preference: Literal["discdb", "engram"] | None = None
    deep: bool = False


class ReassignRequest(BaseModel):
    """Request model for manual episode reassignment."""

    episode_code: str
    edition: str | None = None
    source: str = "user"


class ReleaseGroupRequest(BaseModel):
    """Request model for creating a release group."""

    job_ids: list[int]


class ReleaseGroupAssignRequest(BaseModel):
    """Request model for assigning a job to a release group."""

    release_group_id: str | None = None


@router.get(
    "/contributions",
    response_model=list[ContributionJobResponse],
    dependencies=[Depends(require_localhost)],
)
async def list_contributions(session: AsyncSession = Depends(get_session)):
    """List completed jobs with their export status."""
    result = await session.execute(
        select(DiscJob)
        .where(DiscJob.state == JobState.COMPLETED)
        .order_by(DiscJob.completed_at.desc())
    )
    jobs = result.scalars().all()

    responses = []
    for job in jobs:
        status = _export_status(job)

        # Use stored contribute URL, or construct from submission ID as fallback
        contribute_url = job.discdb_contribute_url
        if not contribute_url and job.discdb_submission_id:
            contribute_url = f"https://thediscdb.com/contribute/engram/{job.discdb_submission_id}"

        responses.append(
            ContributionJobResponse(
                id=job.id,
                volume_label=job.volume_label,
                content_type=job.content_type,
                detected_title=job.detected_title,
                detected_season=job.detected_season,
                content_hash=job.content_hash,
                completed_at=job.completed_at,
                export_status=status,
                submitted_at=job.submitted_at,
                contribute_url=contribute_url,
                release_group_id=job.release_group_id,
                upc_code=job.upc_code,
                asin=job.asin,
                release_date=job.release_date,
            )
        )
    return responses


@router.get(
    "/contributions/stats",
    response_model=ContributionStatsResponse,
    dependencies=[Depends(require_localhost)],
)
async def contribution_stats(session: AsyncSession = Depends(get_session)):
    """Get contribution counts for nav badge."""
    result = await session.execute(select(DiscJob).where(DiscJob.state == JobState.COMPLETED))
    jobs = result.scalars().all()

    counts = Counter(_export_status(job) for job in jobs)

    return ContributionStatsResponse(
        pending=counts["pending"],
        exported=counts["exported"],
        skipped=counts["skipped"],
        submitted=counts["submitted"],
    )


def _require_discdb_contributions() -> None:
    """Reject contribution endpoints unless the contribution feature is enabled.

    Lookup may be on while contribution stays gated; without this guard the
    submit/export endpoints would remain reachable directly.
    """
    from app.core.features import DISCDB_CONTRIBUTIONS_ENABLED

    if not DISCDB_CONTRIBUTIONS_ENABLED:
        raise HTTPException(status_code=404, detail="TheDiscDB contributions are disabled")


def _require_contributions_opt_in(config) -> None:
    """Reject external submission unless the user has explicitly opted in.

    The master feature flag (`_require_discdb_contributions`) exposes the
    pipeline; this per-user consent (Settings -> TheDiscDB Contributions,
    `discdb_contributions_enabled`, default False) is the gate that actually
    permits sending disc metadata off-machine to thediscdb.com. Enforced at
    the API layer so a direct localhost request can't bypass the UI's opt-in
    check — the frontend hiding the Submit button is not a security boundary.
    """
    if not config.discdb_contributions_enabled:
        raise HTTPException(
            status_code=403,
            detail="Enable TheDiscDB contributions in Settings before submitting",
        )


@router.post("/contributions/{job_id}/export", dependencies=[Depends(require_localhost)])
async def export_contribution(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Manually trigger export for a specific job."""
    _require_discdb_contributions()
    from app.core.discdb_exporter import generate_export, mark_exported
    from app.core.discdb_submitter import ensure_release_group_id
    from app.services.config_service import get_config as get_db_config

    if job.state != JobState.COMPLETED:
        raise HTTPException(status_code=400, detail="Job is not completed")

    if not job.release_group_id:
        ensure_release_group_id(job)
        session.add(job)
        await session.commit()
        await session.refresh(job)

    config = await get_db_config()
    titles_result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job.id))
    titles = list(titles_result.scalars().all())

    from app import __version__

    export_dir = generate_export(job, titles, config, app_version=__version__)
    if not export_dir:
        raise HTTPException(status_code=400, detail="Cannot export — no content hash")

    await mark_exported(job.id, session)
    return {"status": "exported", "export_path": str(export_dir)}


@router.post("/contributions/{job_id}/skip", dependencies=[Depends(require_localhost)])
async def skip_contribution(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Mark a job as skipped for contribution."""
    _require_discdb_contributions()
    from app.core.discdb_exporter import mark_skipped

    await mark_skipped(job.id, session)
    return {"status": "skipped"}


class UPCLookupRequest(BaseModel):
    """Request model for UPC product lookup."""

    upc_code: str

    @field_validator("upc_code")
    @classmethod
    def validate_upc(cls, v: str) -> str:
        v = v.strip()
        if not v.isdigit() or not (8 <= len(v) <= 14):
            raise ValueError("UPC must be 8-14 digits")
        return v


class FetchCoverRequest(BaseModel):
    """Request model for fetching cover art."""

    image_url: str


@router.post("/contributions/{job_id}/upc-lookup", dependencies=[Depends(require_localhost)])
async def upc_lookup(
    request: UPCLookupRequest,
    job: DiscJob = Depends(get_job_or_404),
):
    """Look up product info by UPC barcode."""
    _require_discdb_contributions()
    from app.core.upc_lookup import compute_match_confidence, lookup_upc

    result = await lookup_upc(request.upc_code)
    if not result.success:
        return {"success": False, "error": result.error}

    confidence = compute_match_confidence(result.product_title, job.detected_title)

    return {
        "success": True,
        "product_title": result.product_title,
        "brand": result.brand,
        "asins": result.asins,
        "images": result.images,
        "description": result.description,
        "match_confidence": confidence,
    }


@router.post("/contributions/{job_id}/fetch-cover", dependencies=[Depends(require_localhost)])
async def fetch_cover(
    job_id: int,
    request: FetchCoverRequest,
    session: AsyncSession = Depends(get_session),
):
    """Download a cover image and save it to the export directory."""
    _require_discdb_contributions()
    # Lazy import (matches get_db_config below). Keep it inline: the fetch-cover
    # test patches app.core.discdb_exporter.get_export_directory — the binding
    # this resolves at call time — so hoisting it to module scope would bypass
    # the patch and silently break that test.
    from app.core.discdb_exporter import get_export_directory
    from app.services.config_service import get_config as get_db_config

    # SSRF guard runs BEFORE the DB lookup so a disallowed URL fails fast
    # with 400 — and so test_fetch_cover_security can prove the guard fires
    # before any other handler logic. Do NOT replace this with
    # Depends(get_job_or_404), which would 404 first on a missing job and
    # mask the security check.
    if not is_allowed_image_url(request.image_url):
        raise HTTPException(status_code=400, detail="Image URL host is not in the allowlist")

    job = await session.get(DiscJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if not job.content_hash:
        raise HTTPException(status_code=400, detail="No content hash")

    # Use the canonical export-dir helper (falls back to ~/.engram/discdb-exports/)
    # rather than 400-ing on an unset discdb_export_path — matches every other
    # call site, and an empty path is the default.
    config = await get_db_config()
    export_dir = get_export_directory(config) / job.content_hash
    export_dir.mkdir(parents=True, exist_ok=True)

    max_size = 10 * 1024 * 1024  # 10 MB
    try:
        # follow_redirects stays off: the SSRF guard validates only the
        # initial URL, so a redirect could otherwise reach an internal host.
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            resp = await client.get(request.image_url)
            # Check redirects before raise_for_status(): the latter fires only
            # for 4xx/5xx, and with follow_redirects disabled a 3xx would
            # otherwise save the redirect's HTML body as the cover.
            if resp.is_redirect:
                raise HTTPException(status_code=502, detail="Image server returned a redirect")
            resp.raise_for_status()

            # Parse Content-Length defensively — a malformed header must not
            # raise (int() rejects Unicode digits that str.isdigit() accepts).
            # The actual-size check below still catches oversized bodies.
            content_length = resp.headers.get("content-length")
            try:
                declared_size = int(content_length) if content_length else None
            except ValueError:
                declared_size = None
            if declared_size is not None and declared_size > max_size:
                raise HTTPException(status_code=400, detail="Image too large (max 10 MB)")
            if len(resp.content) > max_size:
                raise HTTPException(status_code=400, detail="Image too large (max 10 MB)")

            # Determine extension from content type or URL
            content_type = resp.headers.get("content-type", "")
            if "png" in content_type:
                ext = ".png"
            else:
                ext = ".jpg"

            filename = f"cover{ext}"
            filepath = export_dir / filename
            filepath.write_bytes(resp.content)

        return {"status": "saved", "filename": filename}
    except httpx.HTTPError as e:
        # No user-derived value in the log args: the exception message embeds
        # the URL and even job_id is a tainted path parameter (log-injection).
        # exc_info=True still records the full exception and traceback.
        logger.warning("fetch_cover download failed (%s)", type(e).__name__, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Failed to download image: {e}") from e


@router.post("/contributions/{job_id}/enhance", dependencies=[Depends(require_localhost)])
async def enhance_contribution(
    request: EnhanceRequest,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Add tier-3 data (UPC) and re-export."""
    _require_discdb_contributions()
    from app.core.discdb_exporter import generate_export, mark_exported
    from app.services.config_service import get_config as get_db_config

    if job.state != JobState.COMPLETED:
        raise HTTPException(status_code=400, detail="Job is not completed")

    # Update job-level fields
    updated = False
    if request.upc_code is not None:
        job.upc_code = request.upc_code
        updated = True
    if request.asin is not None:
        job.asin = request.asin
        updated = True
    if request.release_date is not None:
        job.release_date = request.release_date
        updated = True
    if updated:
        session.add(job)
        await session.commit()
        await session.refresh(job)

    titles_result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job.id))
    titles = list(titles_result.scalars().all())

    # Update per-title extra descriptions
    if request.extra_descriptions:
        for title in titles:
            if title.id in request.extra_descriptions:
                title.extra_description = request.extra_descriptions[title.id]
                session.add(title)
        await session.commit()

    config = await get_db_config()
    # In-memory override only — forces tier 3 for this single export call
    # without persisting the change to the database
    config.discdb_contribution_tier = 3

    from app import __version__

    export_dir = generate_export(job, titles, config, app_version=__version__)
    if not export_dir:
        raise HTTPException(status_code=400, detail="Cannot export — no content hash")

    await mark_exported(job.id, session)
    return {"status": "enhanced", "export_path": str(export_dir)}


@router.post("/jobs/{job_id}/flag-discdb", dependencies=[Depends(require_localhost)])
async def flag_discdb(
    request: FlagDiscDBRequest,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Flag a DiscDB title match as incorrect."""
    title = await session.get(DiscTitle, request.title_id)
    if not title or title.job_id != job.id:
        raise HTTPException(status_code=404, detail="Title not found")

    title.discdb_flagged = True
    title.discdb_flag_reason = request.reason
    session.add(title)
    await session.commit()

    return {"status": "flagged", "title_id": title.id}


@router.post("/jobs/{job_id}/titles/{title_id}/rematch")
async def rematch_title(
    title_id: int,
    request: RematchRequest,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Re-match a single title with optional source preference."""
    title = await session.get(DiscTitle, title_id)
    if not title or title.job_id != job.id:
        raise HTTPException(status_code=404, detail="Title not found")

    from app.services.job_manager import job_manager

    try:
        await job_manager.rematch_single_title(
            job.id, title_id, request.source_preference, deep=request.deep
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None

    return {"status": "rematching", "title_id": title_id}


async def _resolve_title_media_path(job: DiscJob, title_id: int, session: AsyncSession) -> Path:
    """Resolve the on-disk media file for a title, or raise the right HTTPException.

    Paths are read from the database and never accepted from the client. A title
    records two of them, ``output_filename`` (the staging copy written at rip
    time) and ``organized_to`` (where it landed in the library), and **neither is
    authoritative on its own**, because they go stale in opposite directions:

    * Organizing ``shutil.move``s the file to ``organized_to`` and leaves
      ``output_filename`` pointing at a staging path that no longer exists.
      Nothing clears it (``organizer.py`` moves; the finalization and
      job-manager call sites only add ``organized_to`` alongside it).
    * Re-ripping clears ``output_filename`` and writes a fresh one, but does
      **not** clear a previously set ``organized_to``
      (``job_manager.py`` around the re-rip reset).

    So a fixed preference order is wrong in one direction or the other. Existence
    on disk is the only reliable tiebreak; ``organized_to`` wins when both are
    present, being the final location.

    Distinguishes three failure modes deliberately, because they need different
    user-facing fixes: nothing recorded (not ripped yet), recorded but gone
    (cleaned up or moved externally), and out of bounds (bad data or
    misconfiguration, which is a 403 rather than a 404 so it is not mistaken
    for ordinary absence).

    Containment is checked on **every** candidate before any existence check, so
    the 403-versus-404 split can never be used as a file-existence oracle for a
    path outside the configured roots.
    """
    from app.services.config_service import get_config

    title = await session.get(DiscTitle, title_id)
    if not title or title.job_id != job.id:
        raise HTTPException(status_code=404, detail="Title not found")

    candidates = [p for p in (title.organized_to, title.output_filename) if p]
    if not candidates:
        raise HTTPException(
            status_code=404,
            detail="This track has not been ripped yet, so there is nothing to play",
        )

    config = await get_config()
    roots = [
        config.staging_path,
        config.library_tv_path,
        config.library_movies_path,
        # Imports live wherever the user picked, not under the configured
        # staging root: /api/import/start records that folder on the job and
        # identify_from_staging writes output_filename inside it. Without these
        # two, every imported job in review answers 403 for a file that is
        # exactly where it belongs.
        config.import_watch_path,
        job.staging_path,
    ]
    in_bounds = [p for p in candidates if is_within_configured_roots(p, roots)]
    if not in_bounds:
        for rejected in candidates:
            logger.warning(
                "Refusing to serve media outside the configured roots: %s",
                sanitize_log_value(rejected),
            )
        raise HTTPException(
            status_code=403,
            detail="This file is outside the configured staging and library folders",
        )

    for candidate in in_bounds:
        path = Path(candidate).resolve(strict=False)
        if path.is_file():
            return path
    raise HTTPException(status_code=404, detail="The file for this track is no longer on disk")


@router.get(
    "/jobs/{job_id}/titles/{title_id}/media",
    dependencies=[Depends(require_localhost_or_lan)],
)
async def stream_title_media(
    title_id: int,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> FileResponse:
    """Stream a ripped track for playback in an external player.

    Serves the raw file untouched (a rip is MKV; a manual import may be MP4 or
    a transport stream). Browsers cannot decode disc-native codecs (MPEG-2/HEVC
    video, DTS/TrueHD/AC3 audio), so this is consumed by VLC/MPV
    and friends via the companion playlist endpoint, not by a <video> element.
    Starlette's FileResponse implements Range/206/416, so seeking works without
    any handling here.
    """
    path = await _resolve_title_media_path(job, title_id, session)
    return FileResponse(path, media_type=media_type_for(path), filename=path.name)


@router.get(
    "/jobs/{job_id}/titles/{title_id}/playlist.m3u",
    dependencies=[Depends(require_localhost_or_lan)],
)
async def title_playlist(
    request: Request,
    title_id: int,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Return a one-entry .m3u pointing at this track's media URL.

    The browser downloads this and the OS hands it to whatever owns .m3u,
    which is how the track reaches a native player.

    The media URL is built from the *request* URL, so it carries the host the
    dashboard was actually reached on. Deriving it from settings.host instead
    would emit ``localhost`` for every remote user: correct on the backend
    machine, broken everywhere else, and invisible in local testing.

    Dev-mode note: Vite's dev proxy sets ``changeOrigin: true``
    (``frontend/vite.config.ts``), which rewrites the ``Host`` header seen
    here to ``localhost:<backend port>``. So in dev this playlist's media URL
    points at the backend origin while the frontend's own copied stream URL
    uses the Vite origin — both work, but they visibly disagree, which is a
    ``changeOrigin`` artifact of the dev proxy, not a bug. Production serves
    the dashboard and the API from one origin, so this does not occur there.
    """
    # Resolve first so a missing or out-of-bounds file fails here, rather than
    # handing the user a playlist that errors inside their player.
    await _resolve_title_media_path(job, title_id, session)

    title = await session.get(DiscTitle, title_id)
    media_url = str(request.url_for("stream_title_media", job_id=job.id, title_id=title_id))
    label = sanitize_playlist_field(
        f"{job.detected_title or job.volume_label} - Title {title.title_index}"
    )
    body = f"#EXTM3U\n#EXTINF:-1,{label}\n{media_url}\n"
    filename = f"engram-job-{job.id}-title-{title.title_index}.m3u"

    return Response(
        content=body,
        media_type="audio/x-mpegurl",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/jobs/{job_id}/rematch")
async def rematch_job(
    request: RematchRequest,
    job: DiscJob = Depends(get_job_or_404),
):
    """Re-match all titles for a job."""
    if job.state != JobState.REVIEW_NEEDED:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot re-match in state: {job.state.value}",
        )
    # rerun_matching is TV episode matching; on a movie it would assign episode
    # codes to feature tracks.
    if job.content_type != ContentType.TV:
        raise HTTPException(
            status_code=409,
            detail="Re-match applies only to TV discs",
        )

    from app.services.job_manager import job_manager

    await job_manager.rerun_matching(job.id, request.source_preference)

    return {"status": "rematching", "job_id": job.id}


class RematchConflictRequest(BaseModel):
    """Request model for re-matching all titles claiming one episode."""

    episode_code: str


@router.post("/jobs/{job_id}/rematch-conflict")
async def rematch_conflict(
    request: RematchConflictRequest,
    job: DiscJob = Depends(get_job_or_404),
):
    """Deep re-match every title currently claiming ``episode_code``.

    Re-runs the audio matcher with stricter parameters (denser sampling + a
    higher vote requirement) for each contested title so a same-episode
    collision can resolve either way.
    """
    from app.services.job_manager import job_manager

    result = await job_manager.rematch_conflict(job.id, request.episode_code)
    if not result["dispatched"] and not result["skipped"]:
        raise HTTPException(
            status_code=404,
            detail=f"No titles are currently matched to {request.episode_code}",
        )

    return {
        "status": "rematching",
        "episode_code": request.episode_code,
        "title_ids": result["dispatched"],
        "skipped": result["skipped"],
    }


@router.post("/jobs/{job_id}/titles/{title_id}/reassign")
async def reassign_episode(
    title_id: int,
    request: ReassignRequest,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Manually reassign an episode for a title."""
    if job.state in (JobState.ORGANIZING, JobState.FAILED, JobState.COMPLETED):
        raise HTTPException(status_code=400, detail=f"Cannot reassign in state: {job.state}")

    title = await session.get(DiscTitle, title_id)
    if not title or title.job_id != job.id:
        raise HTTPException(status_code=404, detail="Title not found")

    from app.services.job_manager import job_manager

    try:
        await job_manager.reassign_episode(
            job.id, title_id, request.episode_code, request.edition, source=request.source
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None

    return {"status": "reassigned", "title_id": title_id}


class AmendTarget(BaseModel):
    """Where a completed-job track is being reassigned."""

    kind: Literal["episode", "extra", "discard"]
    episode_code: str | None = None


class AmendRequest(BaseModel):
    target: AmendTarget


@router.post("/jobs/{job_id}/titles/{title_id}/amend")
async def amend_title(
    title_id: int,
    request: AmendRequest,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Reassign a track on a COMPLETED job (episode / extra / discard).

    Moves the organized library file, updates the title, and reconciles the
    fingerprint network. Only valid for completed jobs — jobs still in review use
    the existing review/reassign flow.
    """
    if job.state != JobState.COMPLETED:
        raise HTTPException(
            status_code=409,
            detail=f"Amend is only available for completed jobs (state: {job.state.value})",
        )

    title = await session.get(DiscTitle, title_id)
    if not title or title.job_id != job.id:
        raise HTTPException(status_code=404, detail="Title not found")

    if request.target.kind == "episode" and not request.target.episode_code:
        raise HTTPException(
            status_code=400, detail="episode_code required for episode reassignment"
        )

    from app.services.contribution_correction import NewTarget
    from app.services.job_manager import job_manager

    try:
        await job_manager.amend_title_assignment(
            job.id,
            title_id,
            NewTarget(kind=request.target.kind, episode_code=request.target.episode_code),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None

    return {"status": "amended", "title_id": title_id, "kind": request.target.kind}


class ShowOrderingRequest(BaseModel):
    """Set a show's output ordering preference (#200)."""

    ordering: str  # one of episode_ordering.ALLOWED_ORDERINGS


@router.get("/shows/{tmdb_id}/ordering")
async def get_show_ordering(
    tmdb_id: int,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Return a show's effective output ordering and whether it's an explicit override."""
    from app.models.show_ordering import ShowOrderingPreference
    from app.services.episode_ordering_service import resolve_show_ordering

    pref = await session.get(ShowOrderingPreference, tmdb_id)
    effective, group_id = await resolve_show_ordering(tmdb_id, session)
    return {
        "tmdb_id": tmdb_id,
        "ordering": effective,
        "episode_group_id": group_id,
        "source": "show" if (pref and pref.ordering) else "default",
        "tvdb_suggestion_dismissed": bool(pref and pref.tvdb_suggestion_dismissed),
    }


@router.put("/shows/{tmdb_id}/ordering")
async def set_show_ordering(
    tmdb_id: int,
    request: ShowOrderingRequest,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set (upsert) a show's output ordering preference.

    Divergence is a property of the show, so ordering is stored per show (by
    tmdb_id) and applied to future organizes — not threaded through individual
    review decisions. Resolves and caches the episode-group id eagerly.
    """
    from datetime import UTC, datetime

    from app.core import episode_ordering
    from app.models.show_ordering import ShowOrderingPreference
    from app.services.config_service import get_config

    # "tvdb" is deliberately rejected here: switching to TheTVDB goes through the
    # dedicated job endpoint (it must re-match the job), not a bare preference write.
    if request.ordering not in episode_ordering.ALLOWED_ORDERINGS:
        raise HTTPException(
            status_code=422,
            detail=f"ordering must be one of {sorted(episode_ordering.ALLOWED_ORDERINGS)}",
        )

    group_id = None
    if request.ordering != episode_ordering.ORDERING_AIRED:
        config = await get_config()
        group_id = await asyncio.to_thread(
            episode_ordering.resolve_episode_group_id,
            str(tmdb_id),
            request.ordering,
            config.tmdb_api_key,
        )

    pref = await session.get(ShowOrderingPreference, tmdb_id)
    if pref is None:
        pref = ShowOrderingPreference(tmdb_id=tmdb_id)
        session.add(pref)
    pref.ordering = request.ordering
    pref.episode_group_id = group_id
    pref.updated_at = datetime.now(UTC)
    await session.commit()

    return {"tmdb_id": tmdb_id, "ordering": request.ordering, "episode_group_id": group_id}


class EpisodeNamespaceRequest(BaseModel):
    """Switch a job between TMDB and TheTVDB numbering (spec 2026-10-08)."""

    namespace: Literal["tmdb", "tvdb"]


# Job ids with a numbering switch currently running (see set_job_episode_namespace).
_namespace_switches_in_flight: set[int] = set()


@router.post("/jobs/{job_id}/episode-namespace")
async def set_job_episode_namespace(
    request: EpisodeNamespaceRequest,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Switch numbering, re-download references in it, and re-match. No re-rip.

    Only allowed in review: the re-match resets every title to QUEUED, which
    would strand a finished job's history rows, race in-flight TMDB matches
    while MATCHING, and race finalization while ORGANIZING.

    The show's preference moves with the job, so later discs start in the
    chosen numbering. Already-organized files are never renamed.

    Asking for the numbering the job already uses is a retry (#936): after a
    failed cycle the user re-picks the selected ordering, and it re-downloads
    and re-matches without rewriting the numbering, its crosswalk or the
    show's preference.
    """
    from app.services import episode_namespace_service as svc
    from app.services.job_manager import job_manager

    if job.state != JobState.REVIEW_NEEDED:
        raise HTTPException(
            status_code=409,
            detail="Episode numbering can only be changed while the disc is in review.",
        )
    is_retry = (job.episode_namespace or "tmdb") == request.namespace

    # The job is read through the request session (get_session, via
    # get_job_or_404), never a module-level async_session: unit tests redirect
    # only the former to the test database. The switch changes neither the
    # show, the season nor the TMDB id, so the values read here stay current.
    # Snapshot them and release the connection before the TheTVDB round trips.
    job_id = job.id
    show_name, season, tmdb_id = job.detected_title, job.detected_season, job.tmdb_id
    await session.close()

    # A double-click or a second tab must not start two switches (and two
    # concurrent re-matches) for one job. Single-process server, so an
    # in-memory set is the whole story; the service re-checks the state too.
    if job_id in _namespace_switches_in_flight:
        raise HTTPException(
            status_code=409,
            detail="Episode numbering is already being changed for this disc.",
        )
    _namespace_switches_in_flight.add(job_id)
    try:
        # No season (#886): list the seasons ONCE, before anything is written,
        # and use that list for both the crosswalk and the re-download, so the
        # two cannot disagree and a failed lookup leaves the job untouched.
        seasons: list[int] | None = None
        if season is None:
            seasons = await svc.all_season_numbers(tmdb_id)
            if not seasons:
                raise HTTPException(
                    status_code=503,
                    detail="The show's seasons could not be listed; numbering was not changed.",
                )
        try:
            # A retry keeps the numbering it has; only a real move rewrites it.
            if not is_retry:
                if seasons is None:
                    await svc.switch_job_namespace(job_id, request.namespace)
                else:
                    await svc.switch_job_namespace(job_id, request.namespace, seasons=seasons)
        except svc.TvdbUnavailableError:
            raise HTTPException(
                status_code=503,
                detail="TheTVDB is unavailable right now; numbering was not changed.",
            ) from None
        except svc.NotInReviewError:
            raise HTTPException(
                status_code=409,
                detail="Episode numbering can only be changed while the disc is in review.",
            ) from None
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None

        job_manager.forget_episode_runtimes(job_id)
        if seasons is None:
            await job_manager._matching.restart_subtitle_download(
                job_id, show_name, season, tmdb_id
            )
        else:
            # Re-download every season the crosswalk covers, as the job's own
            # all-seasons download did.
            await job_manager._matching.cancel_subtitle_download(job_id)
            job_manager._matching.start_subtitle_download_all_seasons(
                job_id, show_name, seasons, tmdb_id=tmdb_id
            )
        await job_manager.rerun_matching(job_id)
    finally:
        _namespace_switches_in_flight.discard(job_id)
    return {"job_id": job_id, "episode_namespace": request.namespace}


@router.post("/shows/{tmdb_id}/tvdb-suggestion/dismiss")
async def dismiss_tvdb_suggestion(tmdb_id: int) -> dict:
    """Stop suggesting TheTVDB numbering for this show."""
    from app.services import episode_namespace_service as svc

    await svc.dismiss_tvdb_suggestion(tmdb_id)
    return {"tmdb_id": tmdb_id, "tvdb_suggestion_dismissed": True}


@dataclass(frozen=True)
class LLMMatchOutcome:
    """Result of an LLM-match attempt. ``reason is None`` means success.

    CAUTION: this ``detail`` is NOT ``AIProviderError.detail``. Here it is the
    classified cause code (``"no_credits"``, ``"bad_key"``, ...), which is safe
    to send to the client. There it is the provider's raw response body, which
    must never leave the backend. Populate this field from ``e.code``, never
    from ``e.detail``.
    """

    suggestion: dict | None
    reason: str | None
    detail: str = ""  # classified cause code, client-safe. See the caution above.
    message: str = ""  # composed human sentence, rendered verbatim in the Inspector

    @classmethod
    def ok(cls, suggestion: dict) -> "LLMMatchOutcome":
        return cls(suggestion=suggestion, reason=None)

    @classmethod
    def failed(cls, reason: str, *, detail: str = "", message: str = "") -> "LLMMatchOutcome":
        return cls(suggestion=None, reason=reason, detail=detail, message=message)


# Operational failures the caller may retry (HTTP 503). Every other reason is a
# deterministic config/data outcome returned as 200 with a differentiated reason.
_LLM_MATCH_RETRYABLE_REASONS = frozenset(
    {"matcher_unavailable", "transcription_failed", "llm_error"}
)


async def _run_llm_match_for_title(*, title: "DiscTitle", job: "DiscJob") -> LLMMatchOutcome:
    """Invoke the LLM episode matcher for a single title.

    Returns an :class:`LLMMatchOutcome` whose ``reason`` distinguishes each
    failure mode (``ai_disabled``, ``not_configured``, ``no_show``, ``no_season``,
    ``matcher_unavailable``, ``show_not_found``, ``transcription_failed``,
    ``llm_error``, ``no_match``) or is ``None`` on success.
    """
    from app.core.ai_client import ai_is_configured
    from app.services.config_service import get_config

    config = await get_config()
    if not config:
        # Defensive: get_config() creates defaults rather than returning None, but
        # if it ever can't, "not_configured" is truer than "feature turned off".
        return LLMMatchOutcome.failed("not_configured")
    if not getattr(config, "ai_episode_matching_enabled", False):
        return LLMMatchOutcome.failed("ai_disabled")
    if not ai_is_configured(config.ai_provider, config.ai_api_key):
        return LLMMatchOutcome.failed("not_configured")
    if not job.detected_title:
        return LLMMatchOutcome.failed("no_show")
    if not job.detected_season:
        return LLMMatchOutcome.failed("no_season")

    from app.core.curator import curator as episode_curator
    from app.matcher.llm_episode_matcher import MIN_TRANSCRIPT_CHARS, match_episode_via_llm
    from app.matcher.tmdb_client import fetch_show_id
    from app.services.ripping_helpers import find_staging_file

    # Make sure the matcher is initialized for the show (so transcribe_full works).
    # 503/retryable fits the "still initializing" case; a permanent init failure
    # (missing model weights / corrupt index) keeps returning this on retry.
    episode_curator._ensure_initialized(job.detected_title, tmdb_id=job.tmdb_id)
    if not episode_curator._matcher:
        return LLMMatchOutcome.failed("matcher_unavailable")

    # Re-resolving a confirmed title by name can select a different same-name
    # series (for example the two Frasier shows), producing the wrong roster.
    tmdb_show_id = job.tmdb_id or await asyncio.to_thread(fetch_show_id, job.detected_title)
    if not tmdb_show_id:
        return LLMMatchOutcome.failed("show_not_found")

    # Resolve the ripped file the way the matching pipeline does — handles moved/
    # renamed staging files and re-matching an already-organized title. A missing
    # file is folded into transcription_failed (no transcript can be produced).
    file_path = find_staging_file(job, title)
    if not file_path:
        return LLMMatchOutcome.failed("transcription_failed")

    from app.core.episode_namespace import namespace_context
    from app.core.match_language import current_match_language, match_language_context

    # The candidate episode list comes from season_episodes, so binding the job's
    # namespace offers (and answers in) TVDB numbering for a TVDB job.
    with namespace_context(job.episode_namespace), match_language_context(job.match_language):
        from app.matcher.audio_streams import plan_audio, probe_audio_streams
        from app.matcher.embedded_subtitles import (
            extract_on_disc_dialogue,
            ffprobe_path_for,
        )

        # A track with foreign or no audio produces a long, garbage transcript
        # under the English ASR plan, and a non-empty transcript would keep the
        # file's own subtitles out of reach. Check the plan first, as the
        # matching pipeline does, and go straight to the subtitles it refuses.
        def _english_plan():
            return plan_audio(probe_audio_streams(file_path), "en")

        plan = await asyncio.to_thread(_english_plan)
        foreign_audio = plan.verdict in ("foreign", "no_audio")

        transcript = ""
        transcript_source = "asr"
        if not foreign_audio:
            transcript = await asyncio.to_thread(
                episode_curator._matcher.transcribe_full, file_path
            )
        if foreign_audio or not transcript or len(transcript) < MIN_TRANSCRIPT_CHARS:
            # ASR stays the first choice; a track it cannot transcribe (foreign or
            # missing audio) may still carry its dialogue in a subtitle stream.
            # The text is used as the query only, never stored as a reference.
            # Engram locates ffmpeg but never ffprobe: pass the configured binary
            # (detected when unset) and take ffprobe from its directory, or the
            # extraction silently finds nothing on a non-PATH install.
            ffmpeg_path = getattr(config, "ffmpeg_path", None) or None
            if not ffmpeg_path:
                from app.api.validation import detect_ffmpeg

                detected = await asyncio.to_thread(detect_ffmpeg)
                ffmpeg_path = detected.path if detected.found else None

            dialogue = await asyncio.to_thread(
                extract_on_disc_dialogue,
                file_path,
                ffmpeg_path=ffmpeg_path or "ffmpeg",
                ffprobe_path=ffprobe_path_for(ffmpeg_path),
                min_chars=MIN_TRANSCRIPT_CHARS,
                language_hint=current_match_language(),
            )
            if dialogue is not None:
                transcript = dialogue.text
                transcript_source = f"on-disc subtitle stream {dialogue.stream_index}"
        logger.info(
            "LLM match: title %s transcript source: %s",
            sanitize_log_value(title.id),
            sanitize_log_value(transcript_source),
        )
        if not transcript:
            return LLMMatchOutcome.failed("transcription_failed")

        try:
            suggestion = await match_episode_via_llm(
                transcript=transcript,
                show_name=job.detected_title,
                season=job.detected_season,
                tmdb_show_id=str(tmdb_show_id),
                ai_provider=config.ai_provider,
                ai_api_key=config.ai_api_key,
                ai_model=getattr(config, "ai_model", "") or None,
                ai_local_base_url=getattr(config, "ai_local_base_url", "") or "",
                ai_custom_base_url=getattr(config, "ai_custom_base_url", "") or "",
                tmdb_api_key=config.tmdb_api_key,
                raise_on_error=True,
            )
        except AIProviderError as e:
            logger.warning(
                "LLM match: provider error for title %s -> llm_error (%s)",
                sanitize_log_value(title.id),
                e.code,
                exc_info=True,
            )
            return LLMMatchOutcome.failed("llm_error", detail=e.code, message=str(e))

    if not suggestion:
        return LLMMatchOutcome.failed("no_match")
    return LLMMatchOutcome.ok(
        {
            "episode": suggestion.episode,
            "confidence": suggestion.confidence,
            "reasoning": suggestion.reasoning,
            "runner_up": (
                {
                    "episode": suggestion.runner_up.episode,
                    "confidence": suggestion.runner_up.confidence,
                }
                if suggestion.runner_up is not None
                else None
            ),
            "model": suggestion.model,
        }
    )


# Share pending work within this server process. Finished attempts are removed
# so a later request can retry a failure or run with newly selected AI settings.
# Multiple server workers would need a shared guard to deduplicate across processes.
_llm_match_tasks: dict[tuple[int, int], asyncio.Task[dict | JSONResponse]] = {}

_LLM_JOB_CONTEXT_FIELDS = (
    "detected_title",
    "detected_season",
    "tmdb_id",
    "content_type",
    "episode_namespace",
    "match_language",
    "staging_path",
)
_LLM_TITLE_CONTEXT_FIELDS = (
    "title_index",
    "output_index",
    "source_filename",
    "output_filename",
    "organized_to",
    "state",
    "matched_episode",
)


async def _match_and_persist_llm_suggestion(
    job_id: int, title_id: int, *, force: bool, season: int | None = None
) -> dict | JSONResponse:
    """Own the DB sessions so inference can outlive a disconnected HTTP caller.

    ``season`` is the one picked on the review page for a job whose season was
    never detected (#935). It is saved on the job before matching, so the match,
    the accepted code and every later step agree on it; a known season is never
    overridden. It is saved even when this request then returns a cached
    suggestion or fails: the user chose it explicitly, and it is what the
    roster, manual assignment and the next attempt need regardless.

    Overlapping requests share one attempt (see ``llm_match_title``), so a
    second request's ``season`` is ignored; it would be anyway, because the
    first one has already made the season known.
    """
    from app.api.websocket import manager as ws_manager
    from app.database import async_session

    async with async_session() as session:
        job = await session.get(DiscJob, job_id)
        title = await session.get(DiscTitle, title_id)
        if not job or not title or title.job_id != job_id:
            raise HTTPException(status_code=404, detail="Title not found")
        if season is not None and job.detected_season is None:
            # Written by a conditional UPDATE and read back from the row, never
            # copied onto ``job`` in Python: the job object feeds TMDB URLs, and
            # the row is the value every later step reads anyway. The WHERE
            # makes "only while unknown, only a TV disc in review" atomic.
            saved = await session.execute(
                update(DiscJob)
                .where(
                    DiscJob.id == job_id,
                    DiscJob.detected_season.is_(None),
                    DiscJob.content_type == ContentType.TV,
                    DiscJob.state == JobState.REVIEW_NEEDED,
                )
                .values(detected_season=season, updated_at=datetime.now(UTC))
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            await session.refresh(job)
            await session.refresh(title)
            if saved.rowcount == 1:
                # Other open tabs and the dashboard card pick up the season too.
                await ws_manager.broadcast_job_update(
                    job_id, job.state.value, detected_season=job.detected_season
                )
        existing = json.loads(title.match_details or "{}")
        cached = existing.get("llm_suggestion")
        if cached and not force:
            return {"suggestion": cached, "reason": "cached"}
        job_context = {field: getattr(job, field) for field in _LLM_JOB_CONTEXT_FIELDS}
        title_context = {field: getattr(title, field) for field in _LLM_TITLE_CONTEXT_FIELDS}

    # Local inference can take minutes; release the read session before waiting
    # rather than holding a database connection for the entire model call.
    # job/title are detached models with loaded scalar columns; inference must
    # not access lazy-loaded relationships after this session has closed.
    try:
        outcome = await _run_llm_match_for_title(title=title, job=job)
    except Exception:
        logger.exception("LLM match endpoint failed for title %s", sanitize_log_value(title_id))
        return JSONResponse(
            status_code=500, content={"suggestion": None, "reason": "internal_error"}
        )

    if outcome.reason in _LLM_MATCH_RETRYABLE_REASONS:
        return JSONResponse(
            status_code=503,
            content={
                "suggestion": None,
                "reason": outcome.reason,
                "detail": outcome.detail,
                "message": outcome.message,
            },
        )

    if outcome.suggestion is None:
        return {"suggestion": None, "reason": outcome.reason}

    # Re-read after inference so updates made while the model was running survive.
    # If metadata changes at the write boundary, retry its merge once in a fresh
    # session without repeating inference. Both writes keep the original context
    # guards, so a changed identity, file or manual decision cannot accept a stale result.
    for _ in range(2):
        async with async_session() as session:
            title = await session.get(DiscTitle, title_id)
            if not title or title.job_id != job_id:
                raise HTTPException(status_code=404, detail="Title not found")
            previous_details = title.match_details
            existing = json.loads(previous_details or "{}")
            existing["llm_suggestion"] = outcome.suggestion
            # Check context and metadata in the write itself. A separate check could
            # race a re-identification, re-rip or manual decision before the commit.
            result = await session.execute(
                update(DiscTitle)
                .where(
                    DiscTitle.id == title_id,
                    DiscTitle.job_id.in_(
                        select(DiscJob.id).where(
                            DiscJob.id == job_id,
                            *(
                                getattr(DiscJob, field) == value
                                for field, value in job_context.items()
                            ),
                        )
                    ),
                    *(getattr(DiscTitle, field) == value for field, value in title_context.items()),
                    DiscTitle.match_details == previous_details,
                )
                .values(match_details=json.dumps(existing))
                .execution_options(synchronize_session=False)
            )
            if result.rowcount == 1:
                await session.commit()
                return {"suggestion": outcome.suggestion, "reason": None}

    return {"suggestion": None, "reason": "context_changed"}


def _finish_llm_match_task(key: tuple[int, int], task: asyncio.Task) -> None:
    # Cleanup from an older attempt must not remove a newer task for this title.
    if _llm_match_tasks.get(key) is task:
        del _llm_match_tasks[key]
    # Retrieve failures even if every HTTP caller disconnected before completion.
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("LLM match request failed for title %s", key[1], exc_info=error)


@router.post("/jobs/{job_id}/titles/{title_id}/llm-match")
async def llm_match_title(
    title_id: int,
    force: bool = Query(False),
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
    season: Annotated[int | None, Query(ge=1, le=100)] = None,
):
    """Return the saved suggestion, or run matching with the current AI settings.

    ``force=true`` replaces a saved suggestion on success. Overlapping requests
    for the same title share one attempt, including forced retries and failures.
    ``season`` supplies the season for a job that has none (#935); see
    ``_match_and_persist_llm_suggestion``.
    """
    title = await session.get(DiscTitle, title_id)
    if not title or title.job_id != job.id:
        raise HTTPException(status_code=404, detail="Title not found")

    key = (job.id, title_id)
    while True:
        # Keep lookup and registration free of awaits: another request on this
        # event loop must see the registered task before it can start duplicate work.
        task = _llm_match_tasks.get(key)
        if task is None:
            task = asyncio.create_task(
                _match_and_persist_llm_suggestion(job.id, title_id, force=force, season=season),
                name=f"llm-match-{job.id}-{title_id}",
            )
            _llm_match_tasks[key] = task
            task.add_done_callback(lambda done: _finish_llm_match_task(key, done))
        # One caller navigating away must not cancel inference for the other callers.
        result = await asyncio.shield(task)
        if not (force and isinstance(result, dict) and result.get("reason") == "cached"):
            return result
        # A forced retry may have joined a normal request that only read the cache.
        # Start (or join) actual inference rather than returning that cached result.


@router.post("/contributions/{job_id}/submit", dependencies=[Depends(require_localhost)])
async def submit_contribution(
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Submit a job's disc data to TheDiscDB API."""
    _require_discdb_contributions()
    from app.core.discdb_submitter import ensure_release_group_id, submit_job
    from app.services.config_service import get_config as get_db_config

    if job.state != JobState.COMPLETED:
        raise HTTPException(status_code=400, detail="Job is not completed")
    if not job.exported_at or job.exported_at.year == 1970:
        raise HTTPException(status_code=400, detail="Job must be exported before submission")

    if not job.release_group_id:
        ensure_release_group_id(job)
        session.add(job)
        await session.commit()
        await session.refresh(job)

    config = await get_db_config()
    _require_contributions_opt_in(config)

    titles_result = await session.execute(select(DiscTitle).where(DiscTitle.job_id == job.id))
    titles = list(titles_result.scalars().all())

    from app import __version__

    result = await submit_job(job, titles, config, app_version=__version__)

    if result.success:
        job.submitted_at = datetime.now(UTC)
        job.discdb_submission_id = result.submission_id
        job.discdb_contribute_url = result.contribute_url
        session.add(job)
        await session.commit()

    return {
        "success": result.success,
        "submission_id": result.submission_id,
        "contribute_url": result.contribute_url,
        "error": result.error,
    }


@router.post("/contributions/release-group", dependencies=[Depends(require_localhost)])
async def create_release_group(
    request: ReleaseGroupRequest,
    session: AsyncSession = Depends(get_session),
):
    """Create a release group linking multiple disc jobs."""
    _require_discdb_contributions()
    import uuid

    unique_ids = list(dict.fromkeys(request.job_ids))  # deduplicate, preserve order
    if len(unique_ids) < 2:
        raise HTTPException(status_code=400, detail="A release group requires at least 2 jobs")
    request.job_ids = unique_ids

    # Verify all jobs exist
    jobs = []
    for job_id in request.job_ids:
        job = await session.get(DiscJob, job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
        jobs.append(job)

    release_group_id = str(uuid.uuid4())
    for job in jobs:
        job.release_group_id = release_group_id
        session.add(job)
    await session.commit()

    return {"release_group_id": release_group_id, "job_ids": request.job_ids}


@router.put("/contributions/{job_id}/release-group", dependencies=[Depends(require_localhost)])
async def assign_release_group(
    request: ReleaseGroupAssignRequest,
    job: DiscJob = Depends(get_job_or_404),
    session: AsyncSession = Depends(get_session),
):
    """Assign or remove a job from a release group."""
    _require_discdb_contributions()
    if request.release_group_id:
        # Verify the release group exists (at least one other job has it)
        result = await session.execute(
            select(DiscJob).where(
                DiscJob.release_group_id == request.release_group_id,
                DiscJob.id != job.id,
            )
        )
        if not result.scalars().first():
            raise HTTPException(status_code=404, detail="Release group not found")

    job.release_group_id = request.release_group_id
    session.add(job)
    await session.commit()

    return {"job_id": job.id, "release_group_id": request.release_group_id}


@router.post(
    "/contributions/release-group/{release_group_id}/submit",
    dependencies=[Depends(require_localhost)],
)
async def submit_release_group_endpoint(
    release_group_id: str,
    session: AsyncSession = Depends(get_session),
):
    """Batch-submit all completed jobs in a release group to TheDiscDB."""
    _require_discdb_contributions()
    from app.core.discdb_submitter import submit_release_group
    from app.services.config_service import get_config as get_db_config

    # Verify release group exists (lightweight count check)
    count_result = await session.execute(
        select(func.count())
        .select_from(DiscJob)
        .where(DiscJob.release_group_id == release_group_id)
    )
    if count_result.scalar() == 0:
        raise HTTPException(status_code=404, detail="Release group not found")

    config = await get_db_config()
    _require_contributions_opt_in(config)

    from app import __version__

    batch_result = await submit_release_group(
        release_group_id, session, config, app_version=__version__
    )

    return {
        "submitted": batch_result.submitted,
        "failed": batch_result.failed,
        "results": batch_result.results,
        "contribute_url": batch_result.contribute_url,
    }


# ---------------------------------------------------------------------------
# Update endpoints
# ---------------------------------------------------------------------------


class SkipVersionRequest(BaseModel):
    version: str


@router.get("/updates/status")
async def get_update_status():
    """Get current update check state."""
    return update_checker.get_status()


def _gpu_state(
    *,
    device: str,
    detected: bool,
    installed: bool,
    downloading: dict,
    enabled: bool = False,
    fallback_reason: str | None = None,
) -> str:
    """Collapse the GPU situation into one badge state for the dashboard/settings UI."""
    from app.matcher.cuda_runtime import is_supported_platform

    # In-flight or failed download takes precedence so the field matches gpu_download.state.
    if downloading.get("state") in ("downloading", "installing", "error"):
        return downloading["state"]
    if device == "cuda":
        return "active"
    if not is_supported_platform():
        return "unsupported_os"  # macOS / non-NVIDIA arch — CTranslate2 has no GPU path
    if not detected:
        return "unavailable"  # supported OS but no NVIDIA GPU
    if enabled:
        # The reason is pinned at startup, so "runtime_missing" goes stale once the user
        # downloads the libraries in-session: by then only a restart is missing.
        if fallback_reason == "runtime_missing" and installed:
            return "restart_pending"
        # Startup tried the GPU and fell back: say so, rather than offering "Enable" again
        # for a setting that is already on (#694).
        if fallback_reason is not None:
            return "enabled_not_active"
        # Enabled since startup with the libraries in place: only a restart is missing.
        if installed:
            return "restart_pending"
    # NVIDIA GPU present but not running on it: either not enabled or libs not downloaded.
    return "available_not_installed" if not installed else "available_not_enabled"


@router.get("/asr-status")
async def get_asr_status():
    """Resolved ASR backend for the dashboard badge + GPU-acceleration settings (no secrets).

    ``device`` is the *effective* device (what the model actually loads on), so the badge
    can't claim CUDA while silently running on CPU. The ``gpu_*`` fields drive the opt-in
    download toggle in settings.
    """
    from app.matcher.asr_models import (
        asr_import_error,
        detect_asr_device,
        gpu_detected,
        gpu_fallback_reason,
        resolve_asr_runtime,
    )
    from app.matcher.cuda_runtime import (
        download_size_bytes,
        get_download_state,
        is_cuda_runtime_installed,
    )
    from app.services.config_service import get_config as _get_app_config

    config = await _get_app_config()
    # The first probe imports faster-whisper (seconds), so keep it off the event loop.
    asr_error = await asyncio.to_thread(asr_import_error)
    device = detect_asr_device()
    runtime = resolve_asr_runtime(device, config.max_concurrent_matches)
    detected = gpu_detected()
    installed = is_cuda_runtime_installed()
    download = get_download_state()
    fallback = gpu_fallback_reason() if device != "cuda" else None
    return {
        # False when faster-whisper cannot even be imported: no track can be matched by
        # speech, so the badge says so instead of quietly reporting a CPU runtime.
        "asr_available": asr_error is None,
        "asr_error": asr_error,
        "device": device,
        "compute_type": runtime.compute_type,
        "model": "small",  # current hardcoded matcher default (EpisodeMatcher.model_name)
        "workers": runtime.workers,
        "cpu_threads": runtime.cpu_threads,
        "max_concurrent_matches": config.max_concurrent_matches,
        # GPU acceleration (opt-in CUDA runtime download)
        "gpu_detected": detected,
        "gpu_enabled": config.enable_gpu_acceleration,
        "gpu_runtime_installed": installed,
        "gpu_download_size_bytes": download_size_bytes(),
        "gpu_download": download,
        "gpu_fallback_reason": fallback,
        "gpu_state": _gpu_state(
            device=device,
            detected=detected,
            installed=installed,
            downloading=download,
            enabled=config.enable_gpu_acceleration,
            fallback_reason=fallback,
        ),
    }


async def _finish_gpu_enable(success: bool, error: str | None) -> None:
    """Post-download hook: flip the config flag on success, broadcast the final state."""
    from app.matcher.cuda_runtime import get_download_state
    from app.services.config_service import update_config as update_db_config
    from app.services.job_manager import event_broadcaster

    if success:
        # Persist the flag, but never let a DB error swallow the completion broadcast —
        # the UI must still learn the download finished.
        try:
            await update_db_config(enable_gpu_acceleration=True)
            logger.info("GPU acceleration enabled after CUDA runtime download; restart to apply")
        except Exception:
            logger.error("Failed to persist enable_gpu_acceleration flag", exc_info=True)
    await event_broadcaster.broadcast_gpu_status(get_download_state())


@router.post("/asr/gpu/enable")
async def enable_gpu_acceleration():
    """Enable GPU ASR: download the CUDA runtime if needed, then arm it for the next restart.

    Rejected when the platform/hardware can't use CUDA. The ~1.2 GB cuDNN/cuBLAS download
    runs in the background (progress via /api/asr-status + the ``gpu_status`` WS message);
    activation takes effect on the next backend restart (registration must precede the first
    model load, especially on Linux).
    """
    from app.matcher.asr_models import gpu_detected
    from app.matcher.cuda_runtime import (
        get_download_state,
        is_cuda_runtime_installed,
        is_supported_platform,
        start_background_download,
    )
    from app.services.config_service import update_config as update_db_config
    from app.services.job_manager import event_broadcaster

    logger.info("GPU acceleration enable requested")
    if not is_supported_platform():
        logger.warning("GPU enable rejected: platform has no CUDA runtime asset")
        raise HTTPException(
            status_code=400,
            detail="GPU acceleration requires an NVIDIA GPU on Windows or Linux "
            "(CTranslate2 has no GPU path on macOS).",
        )
    if not gpu_detected():
        logger.warning("GPU enable rejected: no NVIDIA GPU visible to CTranslate2")
        raise HTTPException(status_code=400, detail="No NVIDIA GPU detected on this machine.")

    # Already have the libraries (downloaded earlier, or dev `uv sync -E gpu`): just arm it.
    if is_cuda_runtime_installed():
        await update_db_config(enable_gpu_acceleration=True)
        logger.info("GPU acceleration enabled (CUDA runtime already installed); restart to apply")
        return {"status": "ready", "restart_required": True, "gpu_download": get_download_state()}

    def _on_done(success: bool, error: str | None) -> None:
        # Runs on the download thread; hop back to the event loop to touch DB + WS. Surface any
        # failure of the coroutine itself (otherwise the discarded Future swallows it silently).
        fut = asyncio.run_coroutine_threadsafe(_finish_gpu_enable(success, error), _loop)
        fut.add_done_callback(
            lambda f: (
                logger.error("_finish_gpu_enable failed", exc_info=f.exception())
                if f.exception()
                else None
            )
        )

    _loop = asyncio.get_running_loop()
    started = start_background_download(on_done=_on_done)
    await event_broadcaster.broadcast_gpu_status(get_download_state())
    return {
        "status": "downloading" if started else "already_downloading",
        "restart_required": True,
        "gpu_download": get_download_state(),
    }


@router.post("/asr/gpu/disable")
async def disable_gpu_acceleration():
    """Disable GPU ASR (revert to CPU on the next restart). The cached libraries are kept."""
    from app.matcher.cuda_runtime import get_download_state
    from app.services.config_service import update_config as update_db_config
    from app.services.job_manager import event_broadcaster

    await update_db_config(enable_gpu_acceleration=False)
    # Broadcast so other connected clients (e.g. a second settings tab) don't show stale state.
    await event_broadcaster.broadcast_gpu_status(get_download_state())
    return {"status": "disabled", "restart_required": True, "gpu_download": get_download_state()}


@router.post("/updates/skip")
async def skip_update_version(body: SkipVersionRequest):
    """Persist user's choice to skip a specific version."""
    try:
        await update_checker.skip_version(body.version)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/restart/status", dependencies=[Depends(require_localhost_or_lan)])
async def restart_status() -> dict:
    """Whether Engram can restart itself, and whether a job is in the way (#722)."""
    support = restart_support()
    try:
        await update_checker._check_no_active_jobs()
        active = False
    except UpdateError:
        active = True
    return {
        "mode": support.mode,
        "can_restart": support.can_restart,
        "hint": support.hint,
        "active_jobs": active,
    }


@router.post(
    "/restart",
    dependencies=[
        Depends(require_localhost_or_lan),
        Depends(require_custom_header),
        Depends(require_trusted_host),
    ],
)
async def restart_backend(background_tasks: BackgroundTasks):
    """Relaunch a packaged build so startup-only settings apply (#722).

    Same guards as ``/updates/restart``: packaged builds only, and never while a
    disc operation is running. The relaunch runs after the response is sent.
    """
    support = restart_support()
    if not support.can_restart:
        raise HTTPException(status_code=400, detail=support.hint)
    try:
        await update_checker._check_no_active_jobs()
    except UpdateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    async def _do_restart() -> None:
        try:
            # Re-check: a disc inserted since the guard above would start makemkvcon,
            # which the exec/exit below would orphan.
            await update_checker._check_no_active_jobs()
            from app.services.job_manager import job_manager

            # Stop the drive sentinel and background tasks first, as shutdown does.
            await job_manager.stop()
            restart_now()
        except UpdateError:
            logger.warning("Restart cancelled: a disc operation started meanwhile")
        except Exception as exc:  # noqa: BLE001 - nothing to return to by now
            logger.error(f"Restart failed: {exc}", exc_info=True)

    background_tasks.add_task(_do_restart)
    return {"ok": True}


@router.post("/updates/restart")
async def restart_for_update(background_tasks: BackgroundTasks):
    """Schedule update application after response is sent.

    Returns 200 immediately; actual restart happens in a BackgroundTask so the
    response has time to reach the client before the process exits/exec's.
    """

    # Guard checks run synchronously before returning 200
    if not update_checker._is_frozen:
        raise HTTPException(
            status_code=400,
            detail=(
                "Updates can only be applied in frozen builds. "
                f"Download manually from {update_checker.release_url or 'GitHub'}."
            ),
        )

    if update_checker.state != UpdateStatus.READY:
        raise HTTPException(status_code=400, detail="No staged update is ready to apply.")

    try:
        await update_checker._check_no_active_jobs()
        # Refuse here, not only in apply_update: that runs after this reply, where a
        # refusal could only be logged (#825).
        await update_checker._check_install_dir()
    except UpdateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    async def _do_restart() -> None:
        try:
            await update_checker.apply_update()
        except PermissionError as exc:
            logger.error(f"Update restart permission error: {exc}", exc_info=True)
        except Exception as exc:
            logger.error(f"Update restart failed: {exc}", exc_info=True)

    background_tasks.add_task(_do_restart)
    return {"ok": True}
