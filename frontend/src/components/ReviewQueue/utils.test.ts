import { describe, it, expect } from 'vitest';
import type { DiscTitle } from '../../types';
import { awaitsOwnFiling, discFilmCount, isFiledFilm, severalFilmsNotice, buildInitialSelections, mergeEditedValues, isHeldMovieExtra, isKeptMovieVersion, movieExtrasOnlyTitles, movieReviewNotice, movieReviewTitles, orderingSelectorHeading, renumberedFiles } from './utils';
import type { OrderingOption, SeasonRoster } from './types';

describe('mergeEditedValues', () => {
    it('keeps manual changes while taking new defaults for untouched titles', () => {
        const server = { 1: 'S01E01', 2: 'S01E03' };
        const local = { 1: 'S01E07', 2: 'S01E02' };
        expect(mergeEditedValues(server, local, new Set([1]))).toEqual({ 1: 'S01E07', 2: 'S01E03' });
        expect(server).toEqual({ 1: 'S01E01', 2: 'S01E03' });
        expect(local).toEqual({ 1: 'S01E07', 2: 'S01E02' });
    });

    it('preserves an explicitly cleared selection instead of restoring its default', () => {
        expect(mergeEditedValues({ 1: 'S01E01', 2: 'S01E02' }, {}, new Set([1])))
            .toEqual({ 2: 'S01E02' });
    });
});

const option = (ordering: string, diverges = false): OrderingOption => ({
    ordering,
    label: ordering,
    tmdb_type: 0,
    diverges,
    projection: {},
});

describe('orderingSelectorHeading (#862)', () => {
    it('shows the selector when an ordering renumbers this disc', () => {
        expect(
            orderingSelectorHeading({
                ordering_available: true,
                ordering_diverges: true,
                ordering_options: [option('aired'), option('dvd', true)],
            }),
        ).toMatch(/numbered differently across releases/);
    });

    it('shows the selector when TheTVDB is offered without a known divergence', () => {
        // A key is configured but the automatic check found nothing: the user
        // still needs a way to move the disc to TheTVDB numbering.
        expect(
            orderingSelectorHeading({
                ordering_available: true,
                ordering_diverges: false,
                ordering_options: [option('aired'), option('tvdb')],
            }),
        ).toMatch(/TheTVDB/);
    });

    it('hides the selector when only non-divergent TMDB orderings exist', () => {
        expect(
            orderingSelectorHeading({
                ordering_available: true,
                ordering_diverges: false,
                ordering_options: [option('aired'), option('dvd')],
            }),
        ).toBeNull();
    });

    it('hides the selector when no alternative ordering is available', () => {
        expect(
            orderingSelectorHeading({ ordering_available: false, ordering_options: [option('aired')] }),
        ).toBeNull();
        expect(orderingSelectorHeading(null)).toBeNull();
    });
});

describe('renumberedFiles (#1008)', () => {
    // TMDB's DVD group for TMNT (1987): volume 4 is S03E13-E24, volume 5 S03E25-E36.
    const roster = (over: Partial<SeasonRoster> = {}): SeasonRoster => ({
        available: true,
        season_number: 3,
        show_id: 160,
        episodes: [],
        reason: null,
        ordering_available: true,
        current_ordering: 'dvd',
        ordering_options: [
            option('aired'),
            {
                ...option('dvd', true),
                projection: { S03E13: 'S04E01', S03E14: 'S04E02', S03E24: 'S04E12', S03E25: 'S05E01' },
                projection_groups: { S03E13: 'Volume 4 (DVD)', S03E25: 'Volume 5 (DVD)' },
            },
        ],
        ...over,
    });

    it('shows that S03E13 will be filed as S04E01, and the group responsible', () => {
        expect(renumberedFiles(roster(), { 1: 'S03E25', 2: 'S3E13', 3: 'extra', 4: 'S03E01' })).toEqual([
            { from: 'S03E13', to: 'S04E01', group: 'Volume 4 (DVD)' },
            { from: 'S03E25', to: 'S05E01', group: 'Volume 5 (DVD)' },
        ]);
    });

    it('is empty when the files keep the numbers shown in review', () => {
        expect(renumberedFiles(roster({ current_ordering: 'aired' }), { 1: 'S03E13' })).toEqual([]);
        expect(renumberedFiles(roster({ ordering_exempt_title_ids: [1] }), { 1: 'S03E13' })).toEqual([]);
        expect(renumberedFiles(null, { 1: 'S03E13' })).toEqual([]);
    });

    it('treats a combined track like the organizer does', () => {
        expect(renumberedFiles(roster(), { 1: 'S03E13-E14' })[0].to).toBe('S04E01-E02');
        // Its parts land in two seasons, so the file keeps its own number.
        expect(renumberedFiles(roster(), { 1: 'S03E24-E25' })).toEqual([]);
    });

    it('surfaces the selector for an assignment the server has not seen yet', () => {
        expect(orderingSelectorHeading(roster(), false)).toBeNull();
        expect(orderingSelectorHeading(roster(), true)).toMatch(/numbered differently/);
    });
});

describe('movie extras in review (#773)', () => {
    const title = (id: number, state: DiscTitle['state'], is_extra: boolean): DiscTitle =>
        ({ id, state, is_extra } as DiscTitle);

    it('treats only an extra in review as held for a keep/discard choice', () => {
        expect(isHeldMovieExtra(title(1, 'review', true))).toBe(true);
        // A feature parked on a library conflict is in review but is no extra.
        expect(isHeldMovieExtra(title(2, 'review', false))).toBe(false);
        expect(isHeldMovieExtra(title(3, 'matched', true))).toBe(false);
    });

    it('drops extras the skip policy already settled from the version picker', () => {
        const kept = movieReviewTitles([
            title(1, 'matched', false),
            title(2, 'completed', true),
            title(3, 'skipped', false),
            title(4, 'review', true),
            title(5, 'matched', true),
            { ...title(6, 'failed', true), matched_episode: 'skip' },
        ]);
        expect(kept.map((t) => t.id)).toEqual([1, 4, 5]);
    });

    it('keeps a title whose rip failed, so its re-rip notice still shows', () => {
        expect(movieReviewTitles([title(1, 'failed', false)])).toHaveLength(1);
    });
});

describe('movie review after a Select deleted the other rips (#812)', () => {
    const title = (id: number, state: DiscTitle['state'], is_extra: boolean, match_details?: string): DiscTitle =>
        ({ id, state, is_extra, match_details } as DiscTitle);
    const removed = (id: number) => title(id, 'failed', true, JSON.stringify({ reason: 'Unselected by user' }));

    it('drops titles whose file the Select cleanup removed', () => {
        const kept = movieReviewTitles([title(1, 'review', false), removed(2), removed(3)]);
        expect(kept.map((t) => t.id)).toEqual([1]);
    });

    it('says so when nothing is left to select, instead of asking for a version', () => {
        expect(movieReviewNotice([removed(1), removed(2)])).toBe('nothing_selectable');
        // Held extras are kept or discarded, never selected as the feature.
        expect(movieReviewNotice([title(1, 'review', true), removed(2)])).toBe('nothing_selectable');
    });

    it('counts what "file all as extras" would file, as the server does (#813)', () => {
        const kept = movieExtrasOnlyTitles([
            title(1, 'review', false, JSON.stringify({ error: 'file_exists' })),
            title(2, 'matched', true),
            removed(3),
            { ...title(4, 'failed', true), matched_episode: 'skip' },
            title(5, 'completed', true),
            title(6, 'failed', false),
        ]);
        expect(kept.map((t) => t.id)).toEqual([1, 2]);
    });

    it('keeps the existing notices when there is still a choice', () => {
        const conflict = title(1, 'review', false, JSON.stringify({ error: 'file_exists' }));
        expect(movieReviewNotice([conflict, removed(2)])).toBe('conflict');
        expect(movieReviewNotice([title(1, 'matched', false), title(2, 'review', true)])).toBe('held_extras');
        expect(movieReviewNotice([title(1, 'matched', false), title(2, 'matched', false)])).toBe('pick_version');
    });
});

const t = (id: number, matched_episode: string | null): DiscTitle =>
    ({ id, matched_episode } as DiscTitle);

describe('buildInitialSelections', () => {
    it('pre-fills a deferred extra as the "extra" action', () => {
        const { episodes, actions } = buildInitialSelections([t(1, 'extra')]);
        expect(episodes[1]).toBe('extra');
        expect(actions[1]).toBe('extra');
    });

    it('pre-fills a matched episode as an "episode" action, canonicalized', () => {
        const { episodes, actions } = buildInitialSelections([t(2, 'S1E3')]);
        expect(episodes[2]).toBe('S01E03');
        expect(actions[2]).toBe('episode');
    });

    it('omits unmatched titles', () => {
        const { episodes, actions } = buildInitialSelections([t(3, null)]);
        expect(episodes[3]).toBeUndefined();
        expect(actions[3]).toBeUndefined();
    });
});

describe('movie versions kept beside the feature (#966)', () => {
    const title = (id: number, state: DiscTitle['state'], match_details?: string): DiscTitle =>
        ({ id, state, is_extra: false, match_details } as DiscTitle);
    const kept = '{"kept_version": true}';

    it('recognises a filed version only once it is completed', () => {
        expect(isKeptMovieVersion(title(1, 'completed', kept))).toBe(true);
        expect(isKeptMovieVersion(title(2, 'review', kept))).toBe(false);
        expect(isKeptMovieVersion(title(3, 'completed'))).toBe(false);
    });

    it('keeps the version listed but does not count it as selectable', () => {
        const titles = [title(1, 'completed', kept)];
        expect(movieReviewTitles(titles)).toHaveLength(1);
        expect(movieReviewNotice(titles)).toBe('nothing_selectable');
        expect(movieReviewNotice([...titles, title(2, 'matched')])).toBe('pick_version');
    });
});

describe('a disc that holds several films (#1012)', () => {
    const title = (id: number, state: string, fields: Partial<DiscTitle> = {}) =>
        ({ id, state, ...fields }) as DiscTitle;
    const milo = { film_title: "Milo's Return", film_year: 2003 };
    const listed = { match_details: JSON.stringify({ disc_films: ['A (2001)', 'B (2003)'] }) };

    it('counts the films its name lists, or the ones people set', () => {
        expect(discFilmCount([title(1, 'matched'), title(2, 'matched')])).toBe(1);
        expect(discFilmCount([title(1, 'matched'), title(2, 'matched', milo)])).toBe(2);
        expect(discFilmCount([title(1, 'matched', listed), title(2, 'matched', listed)])).toBe(2);
        expect(discFilmCount([title(1, 'matched'), title(2, 'failed', milo)])).toBe(1);
    });

    it('asks to check the films instead of picking a version', () => {
        const titles = [title(1, 'matched', listed), title(2, 'matched', { ...listed, ...milo })];
        expect(movieReviewNotice(titles)).toBe('several_films');
        expect(severalFilmsNotice(titles)).toContain('LISTS 2 FILMS: A (2001), B (2003)');
        expect(severalFilmsNotice([title(2, 'matched', milo)])).toContain('MORE THAN ONE FILM');
    });

    it('never offers to file a waiting film as an extra', () => {
        expect(movieExtrasOnlyTitles([title(1, 'matched'), title(2, 'matched', milo)])).toEqual([]);
        const filed = title(2, 'completed', { ...milo, organized_to: '/b.mkv' });
        expect(movieExtrasOnlyTitles([title(1, 'matched'), filed]).map((t) => t.id)).toEqual([1]);
    });

    it('keeps a filed film listed as a record with nothing to decide', () => {
        const filed = title(2, 'completed', { ...milo, organized_to: '/b.mkv' });
        expect(isFiledFilm(filed)).toBe(true);
        expect(awaitsOwnFiling(filed)).toBe(false);
        expect(movieReviewTitles([filed])).toHaveLength(1);
        expect(movieReviewNotice([filed])).toBe('nothing_selectable');
    });

    it('drops a film whose rip was left because the library has it, but not a failed rip', () => {
        const reason = (r: string) => ({ ...milo, match_details: JSON.stringify({ reason: r }) });
        expect(movieReviewTitles([title(1, 'failed', reason('Skipped: file already exists in library'))])).toEqual([]);
        expect(movieReviewTitles([title(1, 'failed', reason('Read error'))])).toHaveLength(1);
    });
});
