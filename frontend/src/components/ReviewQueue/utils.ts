/**
 * Utility functions for ReviewQueue component
 */

import { DiscTitle } from '../../types';
import { MatchDetails, SeasonRoster } from './types';
import { episodeParts, formatEpisodeCode, normalizeEpisodeCode, parseEpisodeCode } from './coverage';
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
 * A playlist of a disc held before its rip, waiting for someone to pick the film
 * (#1009). Mirrors HOLD_MARKER in backend/app/core/playlist_obfuscation.py.
 */
export function isPlaylistHold(title: DiscTitle): boolean {
    return title.state === 'pending' && parseMatchDetails(title).playlist_hold === true;
}

/** Ripped because MakeMKV picked it among scrambled copies (DECOYS_MARKER, #1009). */
export function isMakemkvPick(title: DiscTitle): boolean {
    return !!parseMatchDetails(title).playlist_decoys;
}

/** "Atlantis: Milo's Return (2003)": a title's own film (#1012), or null for the job's. */
export function ownFilmLabel(title: Pick<DiscTitle, 'film_title' | 'film_year'>): string | null {
    if (!title.film_title) return null;
    return title.film_year ? `${title.film_title} (${title.film_year})` : title.film_title;
}

/** Another film on the disc that is already in the library: a record, nothing to decide. */
export function isFiledFilm(title: DiscTitle): boolean {
    return !!title.film_title && !!title.organized_to;
}

/** Another film still to be filed. Mirrors `awaits_own_filing` in core/movie_films.py. */
export function awaitsOwnFiling(title: DiscTitle): boolean {
    return (
        !!title.film_title &&
        !title.organized_to &&
        title.matched_episode !== 'skip' &&
        title.state !== 'failed' &&
        title.state !== 'skipped'
    );
}

/** The films on the disc as far as anyone has said: its name's list, or the job's plus the others. */
export function discFilmCount(titles: DiscTitle[]): number {
    const listed = titles.map((t) => parseMatchDetails(t).disc_films?.length ?? 0);
    const others = new Set(titles.filter((t) => awaitsOwnFiling(t) || isFiledFilm(t)).map(ownFilmLabel));
    return Math.max(1, 1 + others.size, ...listed);
}

/** The movie review's heading when the disc holds more than one film. */
export function severalFilmsNotice(titles: DiscTitle[]): string {
    const listed = titles.map((t) => parseMatchDetails(t).disc_films).find((f) => f?.length);
    const what = listed
        ? `This disc\u2019s name lists ${listed.length} films: ${listed.join(', ')}.`
        : 'This disc holds more than one film.';
    return `\u203a ${what} Check what each title files as, then file them.`.toUpperCase();
}

/** Another film whose rip was left alone because the library already has that film. */
function isSkippedFilm(title: DiscTitle): boolean {
    return (
        !!title.film_title &&
        title.state === 'failed' &&
        !!parseMatchDetails(title).reason?.startsWith('Skipped:')
    );
}

/**
 * Titles the movie review lists. Extras the "skip" policy already discarded
 * (before the rip, or after it), titles the reviewer discarded here, and titles
 * whose file an earlier Select deleted are settled and would only offer a
 * misleading Select.
 */
/**
 * A movie title already filed beside the feature as another version of it
 * (#966). It stays listed, but only as a record: it has nothing left to decide.
 * Mirrors the backend's `is_kept_movie_version`.
 */
export function isKeptMovieVersion(title: DiscTitle): boolean {
    return title.state === 'completed' && parseMatchDetails(title).kept_version === true;
}

export function movieReviewTitles(titles: DiscTitle[]): DiscTitle[] {
    return titles.filter(
        (t) =>
            t.state !== 'skipped' &&
            !(t.is_extra && t.state === 'completed') &&
            t.matched_episode !== 'skip' &&
            !isSkippedFilm(t) &&
            !isRemovedBySelect(t),
    );
}

/**
 * The titles "file all as extras" would file (#813): every listed title still
 * holding a rip. None while another film waits: it is not an extra (#1012). Mirrors the server's filter in
 * `FinalizationCoordinator.file_movie_as_extras`.
 */
export function movieExtrasOnlyTitles(titles: DiscTitle[]): DiscTitle[] {
    if (titles.some(awaitsOwnFiling)) return [];
    return movieReviewTitles(titles).filter((t) => t.state !== 'failed' && t.state !== 'completed');
}

export type MovieReviewNotice = 'conflict' | 'nothing_selectable' | 'several_films' | 'held_extras' | 'pick_version';

/**
 * Which notice heads the movie review. "pick_version" is only the right ask
 * when something is left to pick: with every listed title a held extra (or
 * nothing listed at all) the page must say there is no feature to select.
 */
export function movieReviewNotice(titles: DiscTitle[]): MovieReviewNotice {
    if (titles.some((t) => t.state === 'review' && parseMatchDetails(t).error === 'file_exists')) {
        return 'conflict';
    }
    if (!movieReviewTitles(titles).some((t) => !isHeldMovieExtra(t) && !isKeptMovieVersion(t) && !isFiledFilm(t))) {
        return 'nothing_selectable';
    }
    if (discFilmCount(titles) > 1) return 'several_films';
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

/** A staged review decision for a single title. */
export type TitleAction = 'episode' | 'extra' | 'discard' | 'skip';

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
} {
    const episodes: Record<number, string> = {};
    const actions: Record<number, TitleAction> = {};
    for (const title of titles) {
        if (title.matched_episode === 'extra') {
            episodes[title.id] = 'extra';
            actions[title.id] = 'extra';
        } else if (title.matched_episode) {
            episodes[title.id] = normalizeEpisodeCode(title.matched_episode);
            actions[title.id] = 'episode';
        }
    }
    return { episodes, actions };
}

/** One assignment whose file gets a different number than the one in review. */
export interface RenumberedFile {
    from: string;
    to: string;
    /** The TMDB group entry responsible, e.g. "Volume 4 (DVD)". */
    group?: string;
}

/**
 * The current assignments the active ordering will file under another number
 * (#1008), in episode order. Mirrors the organizer (`organize_tv_episode`): every
 * part of a combined code is projected, and a code whose parts land in different
 * seasons keeps its own number.
 */
export function renumberedFiles(
    roster: SeasonRoster | null,
    selections: Record<number, string>,
): RenumberedFile[] {
    if (!roster) return [];
    const active = effectiveOrdering(roster);
    const option = roster.ordering_options?.find((o) => o.ordering === active);
    if (!option) return [];
    const exempt = new Set(roster.ordering_exempt_title_ids ?? []);
    const byCode = new Map<string, RenumberedFile>();
    for (const [titleId, code] of Object.entries(selections)) {
        const parts = episodeParts(code);
        if (parts.length === 0 || exempt.has(Number(titleId))) continue;
        const targets = parts.map((p) => parseEpisodeCode(option.projection[p] ?? p)!);
        if (new Set(targets.map((t) => t.season)).size !== 1) continue;
        const from = normalizeEpisodeCode(code);
        const to = formatEpisodeCode(targets[0].season, targets.flatMap((t) => t.episodes));
        if (to === from) continue;
        const source = parts.find((p) => option.projection_groups?.[p]);
        byCode.set(from, { from, to, group: source && option.projection_groups?.[source] });
    }
    return [...byCode.values()].sort((a, b) => a.from.localeCompare(b.from));
}

/**
 * The heading for the review page's ordering selector, or null to hide it.
 * `renumbersFiles` covers assignments made here that the server, which only
 * knows the saved ones, could not count as divergent.
 */
export function orderingSelectorHeading(
    roster: Pick<SeasonRoster, 'ordering_available' | 'ordering_diverges' | 'ordering_options'> | null,
    renumbersFiles = false,
): string | null {
    if (!roster?.ordering_available || !roster.ordering_options) return null;
    if (roster.ordering_diverges || renumbersFiles) {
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
