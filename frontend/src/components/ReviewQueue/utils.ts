/**
 * Utility functions for ReviewQueue component
 */

import { DiscTitle } from '../../types';
import { MatchDetails, SeasonRoster } from './types';
import { normalizeEpisodeCode } from './coverage';
import { MATCHING_CONFIG } from '../../config/constants';
import { formatSizeGB, formatDurationLong } from '../../utils/formatting';
import { sv } from '../../app/components/synapse';

/**
 * Format file size in bytes to human-readable format.
 * Re-exported under the original name for existing call sites.
 */
export { formatSizeGB as formatSize };

/**
 * Format duration in seconds to HH:MM:SS or MM:SS format.
 * Re-exported under the original name for existing call sites.
 */
export { formatDurationLong as formatDuration };

/**
 * Parse match_details JSON from a title
 */
export function parseMatchDetails(title: DiscTitle): MatchDetails {
    if (!title.match_details) return {};
    try {
        return typeof title.match_details === 'string'
            ? JSON.parse(title.match_details)
            : title.match_details;
    } catch {
        return {};
    }
}

/**
 * Get review reasons for a title
 */
export function getReviewReasons(title: DiscTitle): string[] {
    const details = parseMatchDetails(title);
    const reasons: string[] = [];

    if (title.match_confidence < MATCHING_CONFIG.HIGH_CONFIDENCE) {
        reasons.push('Low confidence');
    }
    if (details.vote_count && details.vote_count < MATCHING_CONFIG.MIN_VOTES) {
        reasons.push('Few votes');
    }
    if (details.conflict_reason) {
        reasons.push(details.conflict_reason);
    }
    if (details.runner_ups && details.runner_ups.length > 0) {
        reasons.push(`${details.runner_ups.length} alternatives`);
    }

    return reasons;
}

/**
 * English name of a language code from the backend ("de" → "German"). The
 * platform supplies the names, so the frontend keeps no language table of its own.
 */
export function languageDisplayName(code: string): string {
    try {
        return new Intl.DisplayNames(['en'], { type: 'language' }).of(code) ?? code.toUpperCase();
    } catch {
        return code.toUpperCase();
    }
}

/**
 * Display name for a title — filename basename, or a generic fallback.
 */
export function titleDisplayName(title: DiscTitle): string {
    return title.output_filename
        ? title.output_filename.split(/[/\\]/).pop() ?? `Title ${title.title_index}`
        : `Title ${title.title_index}`;
}

/**
 * A movie extra held for a keep/discard choice (extras policy "ask", #773). It
 * is filed into Extras/ when the feature is selected unless discarded first.
 */
export function isHeldMovieExtra(title: DiscTitle): boolean {
    return !!title.is_extra && title.state === 'review';
}

/**
 * A movie title whose rip was deleted when another title was selected (#812).
 * The backend writes this reason (`UNSELECTED_BY_USER_REASON` in
 * finalization_coordinator.py) and refuses to select such a title.
 */
export function isRemovedBySelect(title: DiscTitle): boolean {
    return title.state === 'failed' && parseMatchDetails(title).reason === 'Unselected by user';
}

/**
 * Titles the movie review lists. Extras the "skip" policy already discarded
 * (before the rip, or after it), titles the reviewer discarded here, and titles
 * whose file an earlier Select deleted are settled and would only offer a
 * misleading Select.
 */
export function movieReviewTitles(titles: DiscTitle[]): DiscTitle[] {
    return titles.filter(
        (t) =>
            t.state !== 'skipped' &&
            !(t.is_extra && t.state === 'completed') &&
            t.matched_episode !== 'skip' &&
            !isRemovedBySelect(t),
    );
}

/**
 * The titles "file all as extras" would file (#813): every listed title still
 * holding a rip. Mirrors the server's filter in
 * `FinalizationCoordinator.file_movie_as_extras`.
 */
export function movieExtrasOnlyTitles(titles: DiscTitle[]): DiscTitle[] {
    return movieReviewTitles(titles).filter((t) => t.state !== 'failed' && t.state !== 'completed');
}

export type MovieReviewNotice = 'conflict' | 'nothing_selectable' | 'held_extras' | 'pick_version';

/**
 * Which notice heads the movie review. "pick_version" is only the right ask
 * when something is left to pick: with every listed title a held extra (or
 * nothing listed at all) the page must say there is no feature to select.
 */
export function movieReviewNotice(titles: DiscTitle[]): MovieReviewNotice {
    if (titles.some((t) => t.state === 'review' && parseMatchDetails(t).error === 'file_exists')) {
        return 'conflict';
    }
    if (!movieReviewTitles(titles).some((t) => !isHeldMovieExtra(t))) {
        return 'nothing_selectable';
    }
    return titles.some(isHeldMovieExtra) ? 'held_extras' : 'pick_version';
}

/**
 * Color a confidence score: green (auto-match), yellow (plausible), red (weak).
 */
export function confidenceColor(confidence: number): string {
    if (confidence >= MATCHING_CONFIG.AUTO_MATCH_THRESHOLD) return sv.green;
    if (confidence >= MATCHING_CONFIG.MIN_CONFIDENCE) return sv.yellow;
    return sv.red;
}

/**
 * Generate episode options for a given season
 */
export function generateEpisodeOptions(season: number, maxEpisodes: number): string[] {
    const options: string[] = [];
    for (let i = 1; i <= maxEpisodes; i++) {
        options.push(`S${season.toString().padStart(2, '0')}E${i.toString().padStart(2, '0')}`);
    }
    return options;
}

/**
 * A staged review decision for a single title. The one definition: Inspector
 * imports it from here. `copyright` is a Discard that records why (SPEC-054).
 */
export type TitleAction = 'episode' | 'extra' | 'discard' | 'copyright' | 'skip';

/**
 * Why a title was discarded. An allowlist the server enforces too
 * (`DiscardReason` in backend/app/api/routes.py): never free text.
 */
export type DiscardReason = 'copyright_loop' | 'trailer' | 'game_footage' | 'play_all';

export const COPYRIGHT_LOOP_REASON: DiscardReason = 'copyright_loop';
export const TRAILER_REASON: DiscardReason = 'trailer';
export const GAME_FOOTAGE_REASON: DiscardReason = 'game_footage';
export const PLAY_ALL_REASON: DiscardReason = 'play_all';
const DISCARD_REASONS: readonly DiscardReason[] = [
    COPYRIGHT_LOOP_REASON,
    TRAILER_REASON,
    GAME_FOOTAGE_REASON,
    PLAY_ALL_REASON,
];

/**
 * The discard reason the server recorded on a title, read from its
 * `match_details`. Only a discarded title (`matched_episode === "skip"`)
 * carries one; an unknown value is ignored rather than shown.
 */
export function savedDiscardReason(title: DiscTitle): DiscardReason | undefined {
    if (title.matched_episode !== 'skip') return undefined;
    const raw = parseMatchDetails(title).discard_reason;
    return DISCARD_REASONS.find((reason) => reason === raw);
}

/** Staged review state a title action changes. */
export interface StagedReviewState {
    episodes: Record<number, string>;
    reasons: Record<number, DiscardReason>;
}

/**
 * Stage one title action. Discard and Copyright loop both select "skip" (same
 * save semantics); only Copyright loop carries a reason, and every other action
 * clears one so a re-decided title never keeps a stale reason.
 */
export function applyTitleAction(
    state: StagedReviewState,
    titleId: number,
    action: TitleAction,
): StagedReviewState {
    const episodes = { ...state.episodes };
    const reasons = { ...state.reasons };
    delete reasons[titleId];
    if (action === 'extra') {
        episodes[titleId] = 'extra';
    } else if (action === 'discard') {
        episodes[titleId] = 'skip';
    } else if (action === 'copyright') {
        episodes[titleId] = 'skip';
        reasons[titleId] = COPYRIGHT_LOOP_REASON;
    } else if (action === 'skip') {
        // Remove from selections — leave unresolved
        delete episodes[titleId];
    }
    return { episodes, reasons };
}

/** One title's decision as `/review/batch` and `/process` accept it. */
export interface StagedDecision {
    title_id: number;
    episode_code: string;
    edition?: string;
    discard_reason?: DiscardReason;
}

/**
 * Every staged selection as a review decision. The reason rides only on a
 * "skip": the server answers 422 for a reason paired with anything else.
 */
export function buildReviewDecisions(
    episodes: Record<number, string>,
    editions: Record<number, string>,
    reasons: Record<number, DiscardReason>,
): StagedDecision[] {
    return Object.entries(episodes).map(([titleId, episodeCode]) => {
        const id = parseInt(titleId);
        const reason = episodeCode === 'skip' ? reasons[id] : undefined;
        return {
            title_id: id,
            episode_code: episodeCode,
            ...(editions[id] ? { edition: editions[id] } : {}),
            ...(reason ? { discard_reason: reason } : {}),
        };
    });
}

/** Keep unsaved review choices when an advisory AI result refreshes server data. */
export function mergeEditedValues<T>(
    server: Record<number, T>,
    local: Record<number, T>,
    editedIds: ReadonlySet<number>,
): Record<number, T> {
    const merged = { ...server };
    for (const id of editedIds) {
        // A removed local value is intentional too (for example, Skip for now).
        if (id in local) merged[id] = local[id];
        else delete merged[id];
    }
    return merged;
}

/**
 * Build the initial staged selections/actions from persisted match results.
 *
 * An auto-deferred extra (matched_episode === "extra") pre-fills as the "extra"
 * action so the review UI shows it selected as an extra and a no-op save re-files
 * it as one. Any other matched_episode pre-fills as a (canonicalized) episode pick.
 */
export function buildInitialSelections(titles: DiscTitle[]): {
    episodes: Record<number, string>;
    actions: Record<number, TitleAction>;
    reasons: Record<number, DiscardReason>;
} {
    const episodes: Record<number, string> = {};
    const actions: Record<number, TitleAction> = {};
    const reasons: Record<number, DiscardReason> = {};
    for (const title of titles) {
        const reason = savedDiscardReason(title);
        if (title.matched_episode === 'extra') {
            episodes[title.id] = 'extra';
            actions[title.id] = 'extra';
        } else if (reason) {
            // A saved copyright-loop discard reloads as one (SPEC-054).
            episodes[title.id] = 'skip';
            actions[title.id] = 'copyright';
            reasons[title.id] = reason;
        } else if (title.matched_episode) {
            episodes[title.id] = normalizeEpisodeCode(title.matched_episode);
            actions[title.id] = 'episode';
        }
    }
    return { episodes, actions, reasons };
}

/**
 * The heading for the review page's ordering selector, or null to hide it.
 */
export function orderingSelectorHeading(
    roster: Pick<SeasonRoster, 'ordering_available' | 'ordering_diverges' | 'ordering_options'> | null,
): string | null {
    if (!roster?.ordering_available || !roster.ordering_options) return null;
    if (roster.ordering_diverges) {
        return 'Episode ordering: this show is numbered differently across releases';
    }
    // TheTVDB is offered whenever a key is configured, even when the automatic
    // divergence check found nothing; that check is one-shot and can miss, and
    // without the selector the disc has no way onto TheTVDB numbering (#862).
    if (roster.ordering_options.some((o) => o.ordering === 'tvdb')) {
        return 'Episode numbering: switch to TheTVDB if this disc follows its numbering';
    }
    return null;
}

/**
 * The ordering the selector should treat as active for THIS job.
 *
 * `current_ordering` is the show's preference, but a job can fall back to TMDB
 * numbering (TheTVDB unavailable when it matched). In that case the job is
 * really on the canonical aired numbering, so report "aired": selecting
 * TheTVDB is then a real move (a retry of the switch), not a no-op.
 */
export function effectiveOrdering(roster: {
    current_ordering?: string;
    episode_source?: 'tmdb' | 'tvdb';
}): string {
    if (roster.episode_source === 'tvdb') return 'tvdb';
    const current = roster.current_ordering ?? 'aired';
    return current === 'tvdb' ? 'aired' : current;
}
