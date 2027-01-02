/**
 * Type definitions for ReviewQueue component
 */

import { DiscTitle } from '../../types';

export interface LLMSuggestion {
    episode: number;
    confidence: number;
    reasoning: string;
    runner_up: { episode: number; confidence: number } | null;
    model: string;
}

export interface MatchDetails {
    /** Set on a movie title filed beside the feature as another version (#966). */
    kept_version?: boolean;
    /** Set on a playlist waiting to be picked before the rip (#1009). */
    playlist_hold?: boolean;
    /** Set on a film ripped on MakeMKV's word: how many playlists it was picked over. */
    playlist_decoys?: number;
    /** The films the disc's name lists, on each title that may be one (#1012). */
    disc_films?: string[];
    vote_count?: number;
    target_votes?: number;
    file_cov?: number;
    score?: number;
    score_gap?: number;
    runner_ups?: Array<{
        episode: string;
        confidence: number;
        vote_count?: number;
        target_votes?: number;
    }>;
    error?: string;
    message?: string;
    matches_found?: number;
    conflict_reason?: string;
    /** Why a title was settled without a match, e.g. "Unselected by user". */
    reason?: string;
    auto_sorted?: string;
    /** LLM-based episode suggestion, if one has been run for this title. */
    llm_suggestion?: LLMSuggestion;
    /** Language the track was matched in (#241); "en" for English. */
    match_language?: string;
    /** Set when a confident match in an unspaced script (ja/zh/th) was held for review. */
    uncalibrated_language?: string;
}

/** One episode slot from GET /api/jobs/{id}/season-roster. */
export interface RosterEpisode {
    episode_code: string;
    episode_number: number;
    name: string;
    /**
     * TMDB runtime in minutes, when TMDB carries one. Lets review recognise a
     * track holding several episodes: a segment-format show lists ~7min episodes
     * while its DVD track is a ~22min three-segment block.
     */
    runtime?: number | null;
    /** Persisted coverage from the server; the UI recomputes live while editing. */
    status?: 'assigned' | 'duplicate' | 'missing' | 'off';
    assigned_title_ids?: number[];
    /**
     * Subtitle-reference availability — the source of truth for auto-matching.
     * `missing` means no precomputed vector and no downloaded SRT exist, so the
     * matcher had nothing to identify the episode against (the silent gap the
     * roster flags). `null`/undefined when the coverage scan was unavailable.
     */
    reference_source?: 'precomputed' | 'downloaded' | 'missing' | null;
    has_reference?: boolean;
}

/** One selectable output ordering for a show (#200). */
export interface OrderingOption {
    ordering: string; // "aired" | "dvd" | "tvdb"
    label: string; // human label (e.g. "DVD Order")
    tmdb_type: number;
    /** Whether this ordering renumbers any episode matched on this disc. */
    diverges: boolean;
    /** Canonical "SxxExx" -> projected "SxxExx" for the season's episodes. */
    projection: Record<string, string>;
    /** Canonical "SxxExx" -> the TMDB group entry it was renumbered by ("Volume 4 (DVD)"). */
    projection_groups?: Record<string, string>;
}

/** Response shape of the season-roster endpoint. */
export interface SeasonRoster {
    available: boolean;
    season_number: number | null;
    show_id: number | null;
    episodes: RosterEpisode[];
    reason: string | null;
    /** Episode ordering (#200) — selector is only shown when ordering_diverges. */
    ordering_available?: boolean;
    ordering_diverges?: boolean;
    current_ordering?: string;
    ordering_options?: OrderingOption[];
    /** Titles the organizer keeps on their own number whatever the ordering. */
    ordering_exempt_title_ids?: number[];
    /** Total seasons for the show — populated while the season picker is in play (#370). */
    season_count?: number | null;
    /** Which catalogue the roster came from; "tvdb" requires the attribution link. */
    episode_source?: 'tmdb' | 'tvdb';
    /** Set when TheTVDB numbers this season differently and the user has not dismissed it. */
    tvdb_suggestion?: { season: number; tmdb: number; tvdb: number } | null;
    /** Prose fallback note, e.g. "TheTVDB unavailable; matched with TMDB numbering". */
    namespace_note?: string | null;
}

export type { DiscTitle };
