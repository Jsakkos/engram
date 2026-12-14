import { describe, it, expect } from 'vitest';
import type { DiscTitle } from '../../types';
import { buildInitialSelections, mergeEditedValues, isHeldMovieExtra, movieExtrasOnlyTitles, movieReviewNotice, movieReviewTitles, orderingSelectorHeading, savedDiscardReason } from './utils';
import type { OrderingOption } from './types';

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

describe('savedDiscardReason (SPEC-056)', () => {
    type T = Parameters<typeof savedDiscardReason>[0];
    it('reads a trailer reason on a discarded title', () => {
        const t = { matched_episode: 'skip', match_details: JSON.stringify({ discard_reason: 'trailer' }) } as unknown as T;
        expect(savedDiscardReason(t)).toBe('trailer');
    });
    it('ignores an unknown reason', () => {
        const t = { matched_episode: 'skip', match_details: JSON.stringify({ discard_reason: 'boring' }) } as unknown as T;
        expect(savedDiscardReason(t)).toBeUndefined();
    });
});
