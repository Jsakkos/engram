"""TheDiscDB Contribution Exporter.

Generates JSON export files containing disc metadata for submission to TheDiscDB.
Exports are written to a configurable directory (default: ~/.engram/discdb-exports/)
organized by content hash.
"""

import json
import logging
import re
import shutil
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.episode_codes import discdb_episode_fields
from app.core.joined_episodes import is_episode_part
from app.core.movie_films import has_own_film
from app.core.security import sanitize_log_value
from app.models.app_config import AppConfig
from app.models.disc_job import ContentType, DiscJob, DiscTitle, JobState

logger = logging.getLogger(__name__)

# 1.2: ``disc.content_type`` carries the disc FORMAT (what TheDiscDB reads it as);
# the TV/movie kind moved to ``disc.media_type``. Ambiguous segment maps are null.
EXPORT_SCHEMA_VERSION = "1.2"


def get_export_directory(config: AppConfig) -> Path:
    """Return the export directory, creating it if needed."""
    if config.discdb_export_path:
        export_dir = Path(config.discdb_export_path)
    else:
        export_dir = Path.home() / ".engram" / "discdb-exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    return export_dir


def get_makemkv_log_dir(job_id: int) -> Path:
    """Return the MakeMKV log directory for a job."""
    return Path.home() / ".engram" / "logs" / "makemkv" / str(job_id)


def _read_scan_log(job_id: int | None) -> str | None:
    """The job's MakeMKV scan log text: the same file submitted to TheDiscDB."""
    if not job_id:
        return None
    scan_log = get_makemkv_log_dir(job_id) / "scan.log"
    try:
        return scan_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


_DISC_TYPE_RE = re.compile(r'^CINFO:1,\d+,"([^"]*)"', re.MULTILINE)
_VIDEO_SIZE_RE = re.compile(r'^SINFO:\d+,\d+,19,\d+,"(\d+)x(\d+)', re.MULTILINE)
_SEGMENT_MAP_RE = re.compile(r'^TINFO:(\d+),26,\d+,"([^"]*)"', re.MULTILINE)


def disc_format_from_scan_log(scan_log: str | None) -> str | None:
    """The disc format TheDiscDB expects in ``disc.content_type``.

    ``"dvd"`` | ``"blu-ray"`` | ``"4k"``, or None when the scan does not say. TheDiscDB
    turns anything it does not recognise (including Engram's old ``"tv"``/``"movie"``)
    into Blu-ray, which is how every DVD contribution was recorded as Blu-ray (#903).
    MakeMKV reports a UHD disc as "Blu-ray disc"; the 2160-line video stream tells it apart.
    """
    if not scan_log:
        return None
    match = _DISC_TYPE_RE.search(scan_log)
    if not match:
        return None
    kind = match.group(1).strip().lower()
    if kind.startswith("dvd"):
        return "dvd"
    if kind.startswith("blu-ray") or kind.startswith("bluray"):
        if any(int(height) >= 2000 for _w, height in _VIDEO_SIZE_RE.findall(scan_log)):
            return "4k"
        return "blu-ray"
    return None


def _ambiguous_segment_maps(scan_log: str | None, titles: list[DiscTitle]) -> set[str]:
    """Segment maps that more than one title on the disc carries.

    TheDiscDB pairs each title in the scan log with an Engram title by segment map
    first (assuming it is unique per disc) and by title index only when no map
    matches. On a DVD the map lists cells inside each title's own program chain, so
    "1,2" can be every episode on the disc, and TheDiscDB then gives all of them the
    first such title's episode (#903). Withholding a shared map makes it fall back to
    the index, which is exact. Counted over the scan log when there is one, since that
    is what TheDiscDB matches against (it includes titles Engram does not export).
    Without a scan log only the exported titles are counted, which can miss a map an
    unexported title shares; TheDiscDB then has no log to pair against either. A
    Blu-ray map repeated by seamless-branching playlists is withheld too, and those
    titles pair by index the same way.
    """
    if scan_log:
        maps = [m for _idx, m in _SEGMENT_MAP_RE.findall(scan_log) if m]
    else:
        maps = [t.segment_map for t in titles if t.segment_map]
    return {m for m, n in Counter(maps).items() if n > 1}


def _tvdb_safe_code(job: DiscJob, code: str | None) -> str | None:
    """The TMDB code TheDiscDB should receive, or None for a TheTVDB-numbered
    title with no 1:1 TMDB equivalent (it is then exported without an episode)."""
    from app.core.episode_namespace import to_tmdb_code

    return to_tmdb_code(job.episode_namespace, job.episode_crosswalk_json, code)


_UNSET = object()


def _derive_title_type(
    title: DiscTitle,
    content_type: ContentType,
    discdb_mappings: list[dict] | None,
    episode_code: str | None | object = _UNSET,
) -> str | None:
    """Derive the title type for export.

    Uses DiscDB mappings if available, otherwise infers from Engram data.
    ``episode_code`` is the TMDB-numbered code (see ``_tvdb_safe_code``), not the raw
    ``matched_episode``, so an untranslatable TheTVDB title is not typed "Episode".
    """
    if episode_code is _UNSET:
        episode_code = title.matched_episode
    # Another film (#1012) goes out untyped: "MainMovie" under this disc's one film id
    # would publish it as a cut of that film.
    if has_own_film(title):
        return None
    # Check DiscDB mappings first
    if discdb_mappings:
        for mapping in discdb_mappings:
            if mapping.get("index") == title.title_index:
                return mapping.get("title_type") or None

    # Infer from Engram data
    if title.is_extra:
        return "Extra"
    if content_type == ContentType.TV and episode_code:
        return "Episode"
    if content_type == ContentType.MOVIE and title.is_selected:
        return "MainMovie"
    # A version kept beside the feature (#966) is the film too; its ``edition``
    # rides in the same entry and tells the two apart.
    if content_type == ContentType.MOVIE:
        from app.core.variants import is_kept_movie_version

        if is_kept_movie_version(getattr(title, "match_details", None)):
            return "MainMovie"
    return None


def generate_export(
    job: DiscJob,
    titles: list[DiscTitle],
    config: AppConfig,
    app_version: str = "unknown",
) -> Path | None:
    """Generate a JSON export file for a completed job.

    Returns the path to the export directory, or None if export cannot be generated.
    """
    if any(is_episode_part(t) for t in titles):
        logger.info(
            f"Job {sanitize_log_value(job.id)}: not exporting, its titles were split and are not the disc's"
        )
        return None
    if not job.content_hash:
        logger.warning(f"Job {job.id}: Cannot export — no content hash available")
        return None

    export_base = get_export_directory(config)
    export_dir = export_base / job.content_hash
    export_dir.mkdir(parents=True, exist_ok=True)

    # Parse DiscDB mappings if available
    discdb_mappings = None
    if job.discdb_mappings_json:
        try:
            discdb_mappings = json.loads(job.discdb_mappings_json)
        except json.JSONDecodeError:
            logger.warning(f"Job {job.id}: Malformed discdb_mappings_json, skipping mappings")

    scan_log = _read_scan_log(job.id)
    ambiguous_maps = _ambiguous_segment_maps(scan_log, titles)

    # Build title entries and track match sources for skip logic
    title_entries = []
    match_sources = []
    for title in titles:
        # Determine match source
        match_source = None
        if title.match_details:
            try:
                details = json.loads(title.match_details)
                match_source = details.get("source")
            except json.JSONDecodeError:
                logger.warning(
                    f"Job {job.id}: Malformed match_details for title {title.title_index}"
                )
        if match_source:
            match_sources.append(match_source)

        export_code = _tvdb_safe_code(job, title.matched_episode)
        season, episode = discdb_episode_fields(export_code)

        title_entries.append(
            {
                "index": title.title_index,
                "source_filename": title.source_filename,
                "duration_seconds": title.duration_seconds,
                "size_bytes": title.file_size_bytes,
                "chapter_count": title.chapter_count,
                "segment_count": title.segment_count,
                "segment_map": (None if title.segment_map in ambiguous_maps else title.segment_map),
                "title_type": _derive_title_type(
                    title, job.content_type, discdb_mappings, export_code
                ),
                "season": season,
                "episode": episode,
                "match_confidence": title.match_confidence,
                "match_source": match_source,
                "edition": title.edition,
                "extra_description": title.extra_description,
            }
        )

    # Skip export if all matched titles came from TheDiscDB (avoids resubmission)
    if match_sources and all(s == "discdb" for s in match_sources):
        logger.info(f"Job {job.id}: Skipping export — all matches sourced from TheDiscDB")
        return None

    # Build the export payload
    payload = {
        "engram_version": app_version,
        "export_version": EXPORT_SCHEMA_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "contribution_tier": config.discdb_contribution_tier,
        "disc": {
            "content_hash": job.content_hash,
            "volume_label": job.volume_label,
            # TheDiscDB reads this key as the disc format, not the TV/movie kind.
            "content_type": disc_format_from_scan_log(scan_log),
            "media_type": job.content_type,
            "disc_number": job.disc_number,
            "release_id": getattr(job, "release_group_id", None),
        },
        "identification": {
            "tmdb_id": job.tmdb_id,
            "detected_title": job.detected_title,
            # Exported as-is for TheTVDB-numbered jobs: a season, not an episode code.
            "detected_season": job.detected_season,
            "classification_source": job.classification_source,
            "classification_confidence": job.classification_confidence,
        },
        "titles": title_entries,
        "upc": job.upc_code,
        "asin": job.asin,
        "release_date": job.release_date,
        "images": _list_images(export_dir),
        "scan_log": _collect_scan_log(job.id, export_dir),
    }

    # Write JSON
    json_path = export_dir / "disc_data.json"
    json_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    logger.info(f"Job {job.id}: Exported disc data to {export_dir}")

    return export_dir


def _collect_scan_log(job_id: int | None, export_dir: Path) -> str | None:
    """Copy MakeMKV scan log to export directory and return the filename."""
    if not job_id:
        return None

    log_dir = get_makemkv_log_dir(job_id)
    if not log_dir.exists():
        return None

    scan_log = log_dir / "scan.log"
    if scan_log.exists():
        dest = export_dir / "makemkv_scan.log"
        shutil.copy2(scan_log, dest)
        return "makemkv_scan.log"

    return None


def _list_images(export_dir: Path) -> list[str]:
    """List image files in the export directory (tier 3 contributions)."""
    return sorted(img.name for ext in ("*.jpg", "*.jpeg", "*.png") for img in export_dir.glob(ext))


async def get_pending_exports(session: AsyncSession) -> list[DiscJob]:
    """Get completed jobs that haven't been exported yet."""
    result = await session.execute(
        select(DiscJob).where(
            DiscJob.state == JobState.COMPLETED,
            DiscJob.exported_at.is_(None),
            DiscJob.content_hash.is_not(None),
        )
    )
    return list(result.scalars().all())


async def mark_exported(job_id: int, session: AsyncSession) -> None:
    """Mark a job as exported."""
    result = await session.execute(select(DiscJob).where(DiscJob.id == job_id))
    job = result.scalar_one_or_none()
    if job:
        job.exported_at = datetime.now(UTC)
        session.add(job)
        await session.commit()


async def mark_skipped(job_id: int, session: AsyncSession) -> None:
    """Mark a job as skipped for contribution (sets exported_at to epoch)."""
    result = await session.execute(select(DiscJob).where(DiscJob.id == job_id))
    job = result.scalar_one_or_none()
    if job:
        # Use epoch as sentinel for "explicitly skipped"
        job.exported_at = datetime(1970, 1, 1, tzinfo=UTC)
        session.add(job)
        await session.commit()
