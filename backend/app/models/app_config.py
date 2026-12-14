"""Application configuration stored in SQLite.

This model stores user-configurable settings that persist across restarts
and can be modified via the UI.
"""

from datetime import datetime

from sqlalchemy import text
from sqlmodel import Field, SQLModel

# Base origin of the fingerprint network — WITHOUT a /v1 suffix. The uploader
# appends /v1/contribute and the forget endpoint appends /v1/forget, so a stored
# /v1 here would double to /v1/v1/... and 404. Used as the effective default at
# point-of-use (see ContributionUploader / forget endpoint) so EXISTING installs
# — whose app_config row predates this column and stores NULL — still engage the
# network. The opt-out toggle (enable_fingerprint_contributions), not a blank
# URL, is the single source of truth for "do I contribute".
DEFAULT_FINGERPRINT_SERVER_URL = "https://api.engramfp.com"


class AppConfig(SQLModel, table=True):
    """User-configurable application settings stored in database.

    Covers paths, API keys, matching parameters, ripping coordination, staging
    cleanup, extras policy, naming conventions, and drive behavior (auto-eject).
    """

    __tablename__ = "app_config"

    id: int | None = Field(default=None, primary_key=True)

    # MakeMKV Configuration
    makemkv_path: str = ""  # Auto-detected on startup
    makemkv_key: str = ""  # License key
    # MakeMKV --minlength (seconds): shorter titles are hidden from scans and never
    # ripped. 120 is MakeMKV's own default; lower it for discs with short specials
    # (#771). server_default so upgraded databases get the same value.
    makemkv_min_title_length: int = Field(
        default=120, sa_column_kwargs={"server_default": text("120")}
    )

    # Paths - User's media library locations
    staging_path: str = ""  # Platform-aware default set on first run
    library_movies_path: str = ""
    library_tv_path: str = ""
    # Root for full decrypted disc backups. Empty means the feature cannot run,
    # which the backup phase reports as skipped:not_configured rather than failing.
    backup_path: str = ""

    # Episode Matcher Settings
    subtitles_cache_path: str = "~/.engram/cache"
    matcher_min_confidence: float = 0.6

    # Precomputed subtitle-vector cache (downloaded from GitHub Releases on first run).
    # server_default="1" so the column is added enabled for pre-existing databases.
    precomputed_cache_enabled: bool = Field(
        default=True, sa_column_kwargs={"server_default": text("1")}
    )
    precomputed_cache_version: str = ""  # content version of the installed cache

    # TMDB API (for show metadata)
    tmdb_api_key: str = ""
    # TheTVDB v4 project key override. Blank means "use the key built into this
    # release" (TVDB_API_KEY env var, baked into frozen builds). Redacted on GET.
    tvdb_api_key: str = ""

    # Matching concurrency (limits parallel Whisper ASR tasks to avoid GPU OOM)
    max_concurrent_matches: int = 2

    # GPU acceleration for ASR (faster-whisper/CTranslate2). Opt-in: when enabled AND an
    # NVIDIA GPU is present AND the cuDNN/cuBLAS runtime has been downloaded to
    # ~/.engram/cuda/, matching runs on the GPU. Off by default — the ~1.2 GB CUDA libraries
    # are fetched on demand, not bundled. macOS/AMD have no CUDA path and stay on CPU.
    enable_gpu_acceleration: bool = Field(
        default=False, sa_column_kwargs={"server_default": text("0")}
    )

    # Background pre-transcription (persistent ASR transcript cache). When a job
    # parks in review, a prewarmer background-transcribes the canonical scan-grid
    # chunks for its unresolved tracks so a later re-match is near-instant.
    # server_default="1" so the column arrives enabled for pre-existing databases.
    enable_background_pretranscription: bool = Field(
        default=True, sa_column_kwargs={"server_default": text("1")}
    )
    # Also pre-transcribe the ENTIRE file (the full-file fallback input). Expensive
    # (~5-10 min GPU per file) — for users with idle GPUs who hit the full-file
    # fallback often. Off by default.
    pretranscribe_full_file: bool = Field(
        default=False, sa_column_kwargs={"server_default": text("0")}
    )

    # Remote ASR: any service speaking the OpenAI-compatible /audio/transcriptions
    # contract. The base URL is required when the provider is remote; there is no
    # built-in endpoint. A blank language lets the server auto-detect. A blank key falls
    # back to the ASR_REMOTE_API_KEY env var, then to no auth. Redacted on GET.
    # server_default so upgraded databases get the same values as new ones.
    asr_remote_base_url: str = ""
    asr_remote_model: str = Field(
        default="whisper-1", sa_column_kwargs={"server_default": text("'whisper-1'")}
    )
    asr_remote_language: str = ""
    asr_remote_api_key: str = ""
    # Dotted path to the transcript in the JSON response, e.g. "data.transcript"
    asr_remote_text_path: str = Field(
        default="text", sa_column_kwargs={"server_default": text("'text'")}
    )
    asr_remote_timeout_read: int = Field(
        default=120, sa_column_kwargs={"server_default": text("120")}
    )

    # FFmpeg path (empty string = use PATH)
    ffmpeg_path: str = ""

    # Default conflict resolution behavior
    conflict_resolution_default: str = "ask"  # Options: "ask", "overwrite", "rename", "skip"

    # Analyst Classification Thresholds
    analyst_movie_min_duration: int = 80 * 60  # 80 minutes in seconds
    analyst_tv_duration_variance: int = 2 * 60  # ±2 minutes cluster tolerance
    analyst_tv_min_cluster_size: int = 3  # Minimum titles to form TV cluster
    analyst_tv_min_duration: int = 18 * 60  # 18 minutes minimum for TV episodes
    analyst_tv_max_duration: int = 70 * 60  # 70 minutes maximum for TV episodes
    analyst_movie_dominance_threshold: float = 0.6  # 60% threshold for movie detection

    # Ripping Coordination
    ripping_file_poll_interval: float = 5.0  # Seconds between file readiness checks
    ripping_stability_checks: int = 3  # Consecutive checks before file is ready
    ripping_file_ready_timeout: float = 600.0  # 10 minutes max wait for file
    ripping_stall_timeout: float = (
        120.0  # Seconds of no file growth before skipping track (0=disabled)
    )

    # Sentinel Drive Monitoring
    sentinel_poll_interval: float = 2.0  # Seconds between drive polls

    # Stale-job watchdog — auto-advances jobs that stop making progress.
    # Per-phase "no activity" ceilings (seconds). server_default carries the same
    # value so pre-existing databases get a sane timeout, not the _add_missing_columns
    # int fallback of 0 (which would fire the watchdog instantly).
    watchdog_enabled: bool = Field(default=True, sa_column_kwargs={"server_default": text("1")})
    watchdog_poll_seconds: int = Field(default=60, sa_column_kwargs={"server_default": text("60")})
    timeout_identifying_seconds: int = Field(
        default=600, sa_column_kwargs={"server_default": text("600")}
    )
    timeout_ripping_seconds: int = Field(
        default=1200, sa_column_kwargs={"server_default": text("1200")}
    )
    timeout_matching_seconds: int = Field(
        default=1800, sa_column_kwargs={"server_default": text("1800")}
    )
    timeout_organizing_seconds: int = Field(
        default=600, sa_column_kwargs={"server_default": text("600")}
    )
    # A 40 GB sequential copy is slower than any other phase and, on the scratched
    # discs this feature exists for, deliberately slow. Two hours of no output
    # growth, not of wall clock.
    timeout_backing_up_seconds: int = Field(
        default=7200, sa_column_kwargs={"server_default": text("7200")}
    )

    # Drive behavior
    auto_eject_enabled: bool = Field(default=True, sa_column_kwargs={"server_default": text("1")})

    # Staging Cleanup
    staging_cleanup_policy: str = (
        "on_success"  # "on_success" | "on_completion" | "manual" | "after_days"
    )
    staging_cleanup_days: int = 7  # Only used when policy is "after_days"

    # Extras handling
    extras_policy: str = "keep"  # "keep" | "skip" | "ask"

    # Manual review override: hold EVERY disc in the review queue before anything
    # is organized, however confident the matcher was. For libraries the matcher
    # handles badly (segment-format cartoons, DVD orderings TMDB doesn't carry)
    # confirming each disc by hand beats discovering a mis-file after the move.
    always_review: bool = Field(default=False, sa_column_kwargs={"server_default": text("0")})

    # SPEC-056: Engram curates by itself. Discards copyright loops and trailers,
    # picks the cut closest to the TMDB runtime among distinct alternate cuts.
    # server_default 0: an opt-in feature must read a NULL as disabled.
    auto_curate: bool = Field(default=False, sa_column_kwargs={"server_default": text("0")})
    # SPEC-057: with always_review on, a held movie review the principal leaves
    # untouched this many minutes is resolved by auto_curate with the machine's
    # selected feature. Only movie reviews with a selected, ripped feature qualify.
    auto_curate_review_timeout_minutes: int = Field(
        default=180, sa_column_kwargs={"server_default": text("180")}
    )

    # Write a full decrypted disc copy under backup_path after identification and
    # extract from that copy instead of the drive. server_default 0, like
    # discord_notify_ripped: an opt-in feature must read a NULL as disabled.
    backup_before_rip: bool = Field(default=False, sa_column_kwargs={"server_default": text("0")})

    # Read the disc's own playlist structure (BDMV/*.mpls) at scan time — evidence for the
    # analyst and for title-loss detection. Capture only; never gates a rip (SPEC-058).
    # DB-level switch, no UI toggle: server_default 1 so existing installs capture too.
    structure_capture_enabled: bool = Field(
        default=True, sa_column_kwargs={"server_default": text("1")}
    )

    # Household audio languages in preference order, comma-separated codes
    # ("spa,eng,deu"); 639-2 or 639-1, compared through normalize_language. A disc
    # carrying one content in several languages ranks its copies by the film's
    # original language, then this list: the best copy wins without review, a tie
    # at the top is held. "" with no original language known holds every such disc
    # (SPEC-058 §8a variant policy).
    # DB/API-level setting, no UI field, like structure_capture_enabled.
    preferred_audio_languages: str = Field(
        default="", sa_column_kwargs={"server_default": text("''")}
    )

    # Naming conventions (Python format strings)
    naming_season_format: str = "Season {season:02d}"
    naming_episode_format: str = "{show} - S{season:02d}E{episode:02d}"
    naming_movie_format: str = "{title} ({year})"
    # Movie *filename* format (#576). Default "" means "reuse naming_movie_format",
    # so customizing the folder format propagates to the filename instead of the
    # two silently disagreeing. When an edition exists, organize_movie appends the
    # Plex "{edition-...}" tag to the inherited format, since Plex reads that tag
    # off the FILE. Set an explicit format to take full control of the filename.
    naming_movie_file_format: str = ""
    # Show *folder* format. Default "{show}" == today's bare-name behavior so
    # existing libraries are untouched. server_default ensures EXISTING DBs get
    # "{show}" (not the _add_missing_columns String fallback of '') when the
    # column is added. Opt into disambiguation with e.g.
    # "{show} ({year}) {{tmdb-{tmdb_id}}}" (Plex) or
    # "{show} ({year}) [tmdbid-{tmdb_id}]" (Jellyfin).
    naming_tv_show_format: str = Field(
        default="{show}", sa_column_kwargs={"server_default": text("'{show}'")}
    )

    # Episode ordering (#200) — global default output ordering for TV libraries.
    # "aired" keeps TMDB's canonical numbering (== the fingerprint-network key,
    # == current behavior); per-show overrides live in show_ordering_preferences.
    # server_default 'aired' so pre-existing rows upgrade to a no-op default
    # rather than the _add_missing_columns String fallback of ''.
    episode_ordering_preference: str = Field(
        default="aired", sa_column_kwargs={"server_default": text("'aired'")}
    )

    # AI-powered disc identification
    ai_identification_enabled: bool = False  # Enable AI-powered title resolution
    # "anthropic" | "openai" | "openrouter" | "gemini" | "ollama" | "lmstudio" | "custom"
    ai_provider: str = "anthropic"
    ai_api_key: str = ""  # API key for the selected provider
    # Optional model override; "" means "use ai_client.DEFAULT_MODELS[provider]".
    # Exists because a key is not guaranteed access to the default model — a
    # Gemini key whose project cannot see gemini-2.5-flash-lite gets a 404, and
    # without this field there is no way to point Engram at a model it can use.
    # Required (not optional) for the local and custom providers, which have no
    # default.
    ai_model: str = ""
    # Base URL for a local AI server (ollama / lmstudio only). "" means "use the
    # slug's conventional default port", which is what makes the common case
    # zero-config. Not a secret: it must stay out of the sensitive_fields set in
    # config_service, because clearing it back to the default is a legitimate
    # action and that set exists to prevent blanking.
    ai_local_base_url: str = ""
    # Base URL for the custom provider: any OpenAI-compatible endpoint the user
    # supplies. Kept separate from ai_local_base_url because the two have
    # different defaults and different lifetimes — switching between a local
    # server and a custom gateway must not carry one address over to the other.
    # Required when ai_provider == "custom"; blank is a configuration error.
    ai_custom_base_url: str = ""
    ai_episode_matching_enabled: bool = (
        False  # Enable LLM-based episode identification fallback (uses ai_provider/ai_api_key)
    )
    # Staging auto-import watcher
    staging_watch_enabled: bool = False  # Auto-import MKV folders from staging directory

    # Import watch folder (for ARM / external ripper ingestion)
    import_watch_path: str | None = Field(default=None)
    import_destination_mode: str = Field(
        default="library", sa_column_kwargs={"server_default": text("'library'")}
    )

    # TheDiscDB
    discdb_enabled: bool = True  # Enable TheDiscDB lookups for disc identification

    # TheDiscDB Contributions
    discdb_contributions_enabled: bool = False  # Opt-in to export disc data
    discdb_contribution_tier: int = 2  # 1=don't share, 2=auto, 3=full (with UPC/images)
    discdb_export_path: str = ""  # Override export directory (default: ~/.engram/discdb-exports)
    discdb_api_key: str = ""  # API key for TheDiscDB submission
    discdb_api_url: str = "https://thediscdb.com"  # TheDiscDB API base URL

    # OpenSubtitles.com REST API (for subtitle downloads)
    opensubtitles_api_key: str = ""
    opensubtitles_username: str = ""
    opensubtitles_password: str = ""

    # Network access
    # When True, the server binds 0.0.0.0 (reachable on the LAN) instead of localhost.
    # Read at startup before uvicorn binds; an explicit HOST env var takes precedence.
    allow_lan_access: bool = Field(default=False, sa_column_kwargs={"server_default": text("0")})

    # Notifications
    discord_webhook_url: str = ""  # Discord webhook URL for job completion alerts
    # Discord embed description templates (chevron/mustache {{var}} syntax).
    # "" means use the built-in default (see app.core.discord_notifier).
    discord_template_completed: str = ""
    discord_template_failed: str = ""
    discord_template_review: str = ""
    discord_template_ripped: str = ""
    # The three below are per-event enable toggles, stored NOT NULL with a
    # server_default of 1; the notifier treats None as enabled anyway (see
    # _send_discord_notification) so a NULL left by an out-of-band schema
    # change can never silently mute notifications.
    discord_notify_completed: bool = Field(
        default=True, sa_column_kwargs={"server_default": text("1")}
    )
    discord_notify_failed: bool = Field(
        default=True, sa_column_kwargs={"server_default": text("1")}
    )
    discord_notify_review: bool = Field(
        default=True, sa_column_kwargs={"server_default": text("1")}
    )
    # The one toggle that defaults OFF, and the one whose server_default is 0.
    # The three above read a NULL as enabled (see _send_discord_notification's
    # `is False` check) so an out-of-band schema change can never silently mute
    # a user's notifications. This event is new and opt-in, so that rationale
    # inverts: a NULL here must read as off, or upgrading switches it on for
    # everyone and doubles the message volume of anyone already using
    # discord_notify_completed.
    discord_notify_ripped: bool = Field(
        default=False, sa_column_kwargs={"server_default": text("0")}
    )
    # Message `content` sent alongside the embed on review events, e.g. "<@1234>"
    # or "@here". Embeds do not resolve mentions; only `content` does, which is
    # what makes a review ping actually reach a phone.
    discord_mention_review: str = ""
    # Base URL of this Engram dashboard, e.g. "http://192.168.1.50:5173". When
    # set, notifications link to /history/{job_id}. Deliberately NOT validated
    # with is_safe_remote_url: a LAN address is the expected value here.
    dashboard_base_url: str = ""

    # Onboarding
    setup_complete: bool = False  # Set True after user completes setup wizard

    # Auto-update preferences
    skipped_update_version: str | None = None  # e.g. "0.8.2" — user dismissed this version
    last_update_check: datetime | None = None  # informational timestamp

    # Chromaprint / fingerprint contributions
    fpcalc_path: str | None = Field(default=None)
    contribution_pseudonym: str | None = Field(default=None)
    enable_fingerprint_contributions: bool = Field(
        default=True, sa_column_kwargs={"server_default": text("1")}
    )
    # Stored override for the fingerprint network base origin. NULL/blank means
    # "use DEFAULT_FINGERPRINT_SERVER_URL" — the runtime resolves it at point of
    # use, so existing rows that predate this column (stored NULL) still work.
    # To stop contributing, untick enable_fingerprint_contributions; clearing
    # this field does NOT disable uploads.
    fingerprint_server_url: str | None = Field(default=DEFAULT_FINGERPRINT_SERVER_URL)
    fingerprint_disclosure_accepted: bool = Field(
        default=False, sa_column_kwargs={"server_default": text("0")}
    )
    fingerprint_disclosure_accepted_at: datetime | None = Field(default=None)

    # Phase 3: chromaprint / disc-hash identification. Default ON: the catalog is
    # seeded and disc-hash matches fall back safely to TMDB/AI/heuristics on a miss.
    # Retained as a DB-level kill switch / test override (no user-facing toggle).
    enable_fingerprint_identification: bool = Field(
        default=True, sa_column_kwargs={"server_default": text("1")}
    )
