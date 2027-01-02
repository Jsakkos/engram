import '@testing-library/jest-dom';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { OrderingSelector } from './OrderingSelector';
import { effectiveOrdering } from './utils';
import type { OrderingOption } from './types';

const AIRED: OrderingOption = { ordering: 'aired', label: 'Aired Order', tmdb_type: 1, diverges: false, projection: {} };
const DVD: OrderingOption = { ordering: 'dvd', label: 'DVD Order', tmdb_type: 3, diverges: true, projection: {} };
const TVDB: OrderingOption = { ordering: 'tvdb', label: 'TheTVDB', tmdb_type: 0, diverges: true, projection: {} };

describe('OrderingSelector', () => {
    it('shows the TheTVDB attribution link only when a tvdb option exists', () => {
        const { unmount } = render(<OrderingSelector options={[AIRED, DVD]} current="aired" onChange={vi.fn()} />);
        expect(screen.queryByRole('link', { name: /TheTVDB/ })).toBeNull();
        unmount();
        render(<OrderingSelector options={[AIRED, TVDB]} current="aired" onChange={vi.fn()} />);
        expect(screen.getByRole('link', { name: /TheTVDB/ })).toBeTruthy();
    });

    it('lists the files the active ordering will renumber, with the reason (#1008)', () => {
        const { rerender } = render(
            <OrderingSelector
                options={[AIRED, DVD]}
                current="dvd"
                onChange={vi.fn()}
                renumbered={[{ from: 'S03E13', to: 'S04E01', group: 'Volume 4 (DVD)' }]}
            />,
        );
        const panel = screen.getByTestId('ordering-renumbered');
        expect(panel).toHaveTextContent('S03E13 → S04E01');
        expect(panel).toHaveTextContent('Volume 4 (DVD)');
        rerender(<OrderingSelector options={[AIRED, DVD]} current="aired" onChange={vi.fn()} />);
        expect(screen.queryByTestId('ordering-renumbered')).toBeNull();
    });

    it('selecting TheTVDB in the fallback state retries the switch', async () => {
        // The show prefers TheTVDB but this job fell back to TMDB during an
        // outage: the effective current is "aired", so TheTVDB is clickable.
        const current = effectiveOrdering({ current_ordering: 'tvdb', episode_source: 'tmdb' });
        expect(current).toBe('aired');
        const onChange = vi.fn();
        render(<OrderingSelector options={[AIRED, TVDB]} current={current} onChange={onChange} />);
        await userEvent.click(screen.getByRole('button', { name: /TheTVDB/ }));
        expect(onChange).toHaveBeenCalledWith('tvdb');
    });

    it('selecting the already-active TheTVDB ordering does not change the ordering', async () => {
        const current = effectiveOrdering({ current_ordering: 'tvdb', episode_source: 'tvdb' });
        expect(current).toBe('tvdb');
        const onChange = vi.fn();
        render(<OrderingSelector options={[AIRED, TVDB]} current={current} onChange={onChange} />);
        await userEvent.click(screen.getByRole('button', { name: /TheTVDB/ }));
        expect(onChange).not.toHaveBeenCalled();
    });

    it.each([['tvdb', /TheTVDB/], ['aired', /Aired/]] as const)(
        're-picking the active %s ordering retries matching (#936)',
        async (current, name) => {
            const onChange = vi.fn();
            const onRetry = vi.fn();
            render(<OrderingSelector options={[AIRED, TVDB]} current={current} onChange={onChange} onRetry={onRetry} />);
            const active = screen.getByRole('button', { name });
            expect(active).toHaveAttribute('title', expect.stringMatching(/re-run matching/i));
            await userEvent.click(active);
            expect(onRetry).toHaveBeenCalledTimes(1);
            expect(onChange).not.toHaveBeenCalled();
        },
    );

    it('a reselectable current ordering still changes the ordering rather than retrying', async () => {
        const onChange = vi.fn();
        const onRetry = vi.fn();
        render(<OrderingSelector options={[AIRED, TVDB]} current="aired" reselectable="aired" onChange={onChange} onRetry={onRetry} />);
        await userEvent.click(screen.getByRole('button', { name: /Aired/ }));
        expect(onChange).toHaveBeenCalledWith('aired');
        expect(onRetry).not.toHaveBeenCalled();
    });

    it('fires onChange for the current ordering when it is marked reselectable', async () => {
        // Fallback state: aired is "current" but the show still prefers TheTVDB,
        // so re-clicking Aired must be able to clear that preference.
        const onChange = vi.fn();
        render(<OrderingSelector options={[AIRED, TVDB]} current="aired" reselectable="aired" onChange={onChange} />);
        await userEvent.click(screen.getByRole('button', { name: /Aired/ }));
        expect(onChange).toHaveBeenCalledWith('aired');
    });

    it('does not fire for other same-value clicks when another option is reselectable', async () => {
        const onChange = vi.fn();
        render(<OrderingSelector options={[AIRED, DVD]} current="dvd" reselectable="aired" onChange={onChange} />);
        await userEvent.click(screen.getByRole('button', { name: /DVD/ }));
        expect(onChange).not.toHaveBeenCalled();
    });
});

describe('effectiveOrdering', () => {
    it('defaults to aired and passes TMDB orderings through', () => {
        expect(effectiveOrdering({})).toBe('aired');
        expect(effectiveOrdering({ current_ordering: 'dvd', episode_source: 'tmdb' })).toBe('dvd');
    });
});
