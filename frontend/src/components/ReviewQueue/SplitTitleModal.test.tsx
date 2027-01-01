import '@testing-library/jest-dom';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SplitTitleModal } from './SplitTitleModal';
import type { DiscTitle } from '../../types';

const title: DiscTitle = {
    id: 7,
    job_id: 3,
    title_index: 0,
    duration_seconds: 4965,
    file_size_bytes: 1_000_000,
    chapter_count: 14,
    is_selected: true,
    output_filename: '/staging/job_3/X_t00.mkv',
    matched_episode: null,
    match_confidence: 0,
    state: 'review',
};

function show(overrides: Partial<DiscTitle> = {}) {
    const onSplit = vi.fn();
    render(
        <SplitTitleModal jobId={3} title={{ ...title, ...overrides }} disabled={false} onSplit={onSplit} />,
    );
    return onSplit;
}

function type(text: string) {
    fireEvent.click(screen.getByRole('button', { name: 'Split…' }));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: text } });
}

function answer(response: Partial<Response>) {
    const fetched = vi.fn().mockResolvedValue({ ok: true, status: 200, ...response });
    vi.stubGlobal('fetch', fetched);
    return fetched;
}

afterEach(() => vi.unstubAllGlobals());

describe('SplitTitleModal', () => {
    it.each<Partial<DiscTitle>>([
        { chapter_count: 1 },
        { output_filename: null },
        { output_filename: '/staging/job_3/X_t00_episodes-ab/X_t00_part01.mkv' },
        { state: 'completed' },
    ])('offers no split for %j', (overrides) => {
        show(overrides);
        expect(screen.queryByRole('button')).toBeNull();
    });

    it('is offered for a long title matched as an extra', () => {
        show({ state: 'matched', matched_episode: 'extra' });
        expect(screen.getByRole('button', { name: 'Split…' })).toBeEnabled();
    });

    it('shows the episodes, then sends the chapters', async () => {
        const fetched = answer({});
        const onSplit = show();
        type('5, 9');
        expect(screen.getByRole('status')).toHaveTextContent('3 episodes, chapters 1–4, 5–8, 9–14');
        fireEvent.click(screen.getByRole('button', { name: 'Split' }));
        await waitFor(() => expect(onSplit).toHaveBeenCalledOnce());
        expect(fetched.mock.calls[0][0]).toBe('/api/jobs/3/titles/7/split');
        expect(JSON.parse(fetched.mock.calls[0][1].body)).toEqual({ starts_at: [5, 9] });
        expect(screen.queryByRole('dialog')).toBeNull();
    });

    it('sends nothing for chapters that cannot be right', () => {
        const fetched = answer({});
        show();
        type('5, 15');
        expect(screen.getByRole('status')).toHaveTextContent('There is no chapter 15');
        expect(screen.getByRole('button', { name: 'Split' })).toBeDisabled();
        fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter' });
        expect(fetched).not.toHaveBeenCalled();
    });

    it("stays open with the server's reason when the split is refused", async () => {
        answer({ ok: false, status: 400, text: async () => '{"detail": "Not now"}' });
        const onSplit = show();
        type('5');
        const split = screen.getByRole('button', { name: 'Split' });
        split.focus();
        fireEvent.click(split);
        await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Not now'));
        expect(screen.getByRole('textbox')).toHaveFocus();
        expect(onSplit).not.toHaveBeenCalled();
        fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Escape' });
        expect(screen.queryByRole('dialog')).toBeNull();
    });
});
