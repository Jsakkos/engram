import '@testing-library/jest-dom';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ReviewQueue from './ReviewQueue';

vi.mock('../hooks/useWebSocket', () => ({
    useWebSocket: () => ({ addMessageListener: () => () => {} }),
}));

const title = (id: number, extra: Record<string, unknown> = {}) => ({
    id,
    job_id: 1,
    title_index: id,
    duration_seconds: 1320,
    file_size_bytes: 1_000_000,
    chapter_count: 5,
    is_selected: true,
    output_filename: null,
    matched_episode: null,
    match_confidence: 0,
    state: 'review',
    ...extra,
});

function mockBackend(
    job: Record<string, unknown>,
    config: Record<string, unknown> = {},
    titles: unknown[] = [title(1), title(2)],
) {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) => {
            const body = url.endsWith('/titles')
                ? titles
                : url.includes('/season-roster')
                  ? { available: false, episodes: [] }
                  : url.startsWith('/api/config')
                    ? { tmdb_configured: true, ...config }
                    : { id: 1, state: 'review_needed', content_type: 'tv', detected_title: 'Frasier', detected_season: 1, ...job };
            return { ok: true, status: 200, json: async () => body, text: async () => '' };
        }),
    );
}

function renderPage() {
    return render(
        <MemoryRouter initialEntries={['/review/1']}>
            <Routes>
                <Route path="/review/:jobId" element={<ReviewQueue />} />
            </Routes>
        </MemoryRouter>,
    );
}

function NavigableReview() {
    const navigate = useNavigate();
    return <><button onClick={() => navigate('/review/1')}>Open first job</button><button onClick={() => navigate('/review/2')}>Open second job</button><ReviewQueue /></>;
}

describe('ReviewQueue AI provider availability', () => {
    beforeEach(() => vi.unstubAllGlobals());
    afterEach(() => vi.unstubAllGlobals());

    it('ignores a stale detail response even after navigating away and back to the same job', async () => {
        let finishOld: (() => void) | undefined;
        let firstTitles = true;
        vi.stubGlobal('fetch', vi.fn(async (url: string) => {
            if (url.startsWith('/api/config')) return { ok: true, json: async () => ({ tmdb_configured: true }) };
            if (url.includes('/season-roster')) return { ok: true, json: async () => ({ available: false, episodes: [] }) };
            const id = url.startsWith('/api/jobs/2') ? 2 : 1;
            if (url === '/api/jobs/1/titles' && firstTitles) {
                firstTitles = false;
                return { ok: true, json: () => new Promise((resolve) => {
                    finishOld = () => resolve([title(100)]);
                }) };
            }
            return { ok: true, json: async () => url.endsWith('/titles')
                ? [title(id * 100, { job_id: id, matched_episode: 'S01E05' })]
                : { id, state: 'review_needed', content_type: 'tv', detected_title: `Show ${id}`, detected_season: 1, tmdb_id: 3452 },
            };
        }));
        render(<MemoryRouter initialEntries={['/review/1']}><Routes><Route path="/review/:jobId" element={<NavigableReview />} /></Routes></MemoryRouter>);
        await waitFor(() => expect(finishOld).toBeDefined());
        fireEvent.click(screen.getByRole('button', { name: 'Open second job' }));
        await screen.findByLabelText(/manual episode for title 200/i);
        fireEvent.click(screen.getByRole('button', { name: 'Open first job' }));
        await waitFor(() => expect(screen.getByLabelText(/manual episode for title 100/i)).toHaveValue('S01E05'));
        await act(async () => finishOld!());
        expect(screen.getByLabelText(/manual episode for title 100/i)).toHaveValue('S01E05');
    });

    it('keeps an unsaved manual assignment when a pending AI request refreshes the page', async () => {
        mockBackend(
            { tmdb_id: 3452 },
            { ai_episode_matching_enabled: true, ai_provider: 'lmstudio', ai_api_key: '' },
        );
        const backendFetch = fetch;
        let finish: (() => void) | undefined;
        vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
            if (url.includes('/llm-match')) return new Promise<Response>((resolve) => {
                finish = () => resolve({ ok: true, status: 200, json: async () => ({ suggestion: null, reason: 'no_match' }) } as Response);
            });
            return backendFetch(url, init);
        }));
        renderPage();
        const button = await screen.findByRole('button', { name: /try ai match/i });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.click(button);
        await waitFor(() => expect(finish).toBeDefined());
        fireEvent.change(screen.getByLabelText(/manual episode for title 1/i), { target: { value: 'S01E07' } });
        expect(screen.getByLabelText(/manual episode for title 1/i)).toHaveValue('S01E07');
        await act(async () => finish!());
        expect(screen.getByLabelText(/manual episode for title 1/i)).toHaveValue('S01E07');
    });

    it('discards old-season choices when a pending request reports a changed identity', async () => {
        const job = { tmdb_id: 3452, detected_season: 1 };
        mockBackend(job, { ai_episode_matching_enabled: true, ai_provider: 'lmstudio', ai_api_key: '' });
        const backendFetch = fetch;
        let finish: (() => void) | undefined;
        vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
            if (url.includes('/llm-match')) return new Promise<Response>((resolve) => {
                finish = () => {
                    job.detected_season = 2;
                    resolve({ ok: true, status: 200, json: async () => ({ suggestion: null, reason: 'context_changed' }) } as Response);
                };
            });
            return backendFetch(url, init);
        }));
        renderPage();
        const button = await screen.findByRole('button', { name: /try ai match/i });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.click(button);
        await waitFor(() => expect(finish).toBeDefined());
        fireEvent.change(screen.getByLabelText(/manual episode for title 1/i), { target: { value: 'S01E07' } });
        await act(async () => finish!());
        expect(screen.getByLabelText(/manual episode for title 1/i)).toHaveValue('');
        expect(screen.getByText(/Matching details changed while AI was running/)).toBeInTheDocument();
        expect(screen.getByRole('option', { name: 'S02E07' })).toBeInTheDocument();
    });

    it('clears unsaved episode numbers if numbering changes before the AI refresh', async () => {
        const job = { tmdb_id: 3452, episode_namespace: 'tmdb' };
        mockBackend(job, { ai_episode_matching_enabled: true, ai_provider: 'lmstudio', ai_api_key: '' });
        const backendFetch = fetch;
        vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
            if (url.includes('/llm-match')) {
                // The numbering can change after inference but before the page
                // refreshes, even when the result carries no context_changed flag.
                job.episode_namespace = 'tvdb';
                return Promise.resolve({ ok: true, status: 200, json: async () => ({ suggestion: null, reason: 'no_match' }) } as Response);
            }
            return backendFetch(url, init);
        }));
        renderPage();
        const button = await screen.findByRole('button', { name: /try ai match/i });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.change(screen.getByLabelText(/manual episode for title 1/i), { target: { value: 'S01E07' } });
        fireEvent.click(button);
        await waitFor(() => expect(screen.getByLabelText(/manual episode for title 1/i)).toHaveValue(''));
    });

    it.each(['success', 'error'])('ignores an old job’s pending AI %s after navigation', async (outcome) => {
        let complete: (() => void) | undefined;
        const fetchMock = vi.fn(async (url: string) => {
            if (url.includes('/llm-match')) {
                return new Promise<Response>((resolve) => {
                    complete = () => resolve({
                        ok: outcome === 'success', status: outcome === 'success' ? 200 : 503,
                        json: async () => ({ suggestion: null, reason: 'no_match' }),
                        text: async () => JSON.stringify({ reason: 'llm_error', message: 'Old job error' }),
                    } as Response);
                });
            }
            if (url.startsWith('/api/config')) return { ok: true, json: async () => ({
                tmdb_configured: true, ai_episode_matching_enabled: true, ai_provider: 'lmstudio', ai_api_key: '',
            }) };
            if (url.includes('/season-roster')) return { ok: true, json: async () => ({ available: false, episodes: [] }) };
            const id = url.startsWith('/api/jobs/2') ? 2 : 1;
            return { ok: true, json: async () => url.endsWith('/titles')
                ? [title(id * 100, { job_id: id })]
                : { id, state: 'review_needed', content_type: 'tv', detected_title: `Show ${id}`, detected_season: 1, tmdb_id: 3452 },
            };
        });
        vi.stubGlobal('fetch', fetchMock);
        render(<MemoryRouter initialEntries={['/review/1']}><Routes><Route path="/review/:jobId" element={<NavigableReview />} /></Routes></MemoryRouter>);
        const match = await screen.findByRole('button', { name: /try ai match/i });
        await waitFor(() => expect(match).toBeEnabled());
        fireEvent.click(match);
        await waitFor(() => expect(complete).toBeDefined());
        fireEvent.click(screen.getByRole('button', { name: 'Open second job' }));
        await screen.findByLabelText(/manual episode for title 200/i);
        const oldRequests = fetchMock.mock.calls.filter(([url]) => /^\/api\/jobs\/1(?:\/titles)?$/.test(url)).length;
        await act(async () => complete!());
        expect(fetchMock.mock.calls.filter(([url]) => /^\/api\/jobs\/1(?:\/titles)?$/.test(url))).toHaveLength(oldRequests);
        expect(screen.getByLabelText(/manual episode for title 200/i)).toBeInTheDocument();
        expect(screen.queryByText('Old job error')).not.toBeInTheDocument();
    });

    it('tracks each pending title when navigating between concurrent AI matches', async () => {
        mockBackend(
            { tmdb_id: 3452 },
            { ai_episode_matching_enabled: true, ai_provider: 'lmstudio', ai_api_key: '' },
        );
        const backendFetch = fetch;
        const pending = new Map<string, () => void>();
        vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
            if (url.includes('/llm-match')) {
                return new Promise<Response>((resolve) => pending.set(url, () => resolve({
                    ok: true, status: 200, json: async () => ({ suggestion: null, reason: 'no_match' }),
                } as Response)));
            }
            return backendFetch(url, init);
        }));
        renderPage();
        try {
            const first = await screen.findByRole('button', { name: /try ai match/i });
            await waitFor(() => expect(first).toBeEnabled());
            fireEvent.click(first);
            await waitFor(() => expect(pending.has('/api/jobs/1/titles/1/llm-match')).toBe(true));
            fireEvent.keyDown(window, { key: 'j' });
            fireEvent.click(screen.getByRole('button', { name: /try ai match/i }));
            await waitFor(() => expect(pending.has('/api/jobs/1/titles/2/llm-match')).toBe(true));
            fireEvent.keyDown(window, { key: 'k' });
            expect(screen.getByRole('button', { name: /matching/i })).toBeDisabled();
            await act(async () => pending.get('/api/jobs/1/titles/1/llm-match')!());
            await waitFor(() => expect(screen.getByRole('button', { name: /try ai match/i })).toBeEnabled());
            fireEvent.keyDown(window, { key: 'j' });
            expect(screen.getByRole('button', { name: /matching/i })).toBeDisabled();
        } finally {
            await act(async () => { for (const finish of pending.values()) finish(); });
        }
    });

    it('requests fresh inference when retrying an existing suggestion', async () => {
        mockBackend(
            { tmdb_id: 3452 },
            { ai_episode_matching_enabled: true, ai_provider: 'lmstudio', ai_api_key: '' },
            [title(1, { match_details: JSON.stringify({ llm_suggestion: {
                episode: 3, confidence: 0.9, reasoning: 'Cargo.', runner_up: null, model: 'old-model',
            } }) })],
        );
        renderPage();
        const button = await screen.findByRole('button', { name: /try ai again/i });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.click(button);
        await waitFor(() => expect(fetch).toHaveBeenCalledWith(
            '/api/jobs/1/titles/1/llm-match?force=true', { method: 'POST' },
        ));
    });

    it.each(['lmstudio', 'ollama'])('allows %s without an API key', async (provider) => {
        mockBackend(
            { tmdb_id: 3452 },
            { ai_episode_matching_enabled: true, ai_provider: provider, ai_api_key: '' },
        );
        renderPage();

        const button = await screen.findByRole('button', { name: /try ai match/i });
        await waitFor(() => expect(button).toBeEnabled());
        expect(button).toHaveAttribute('title', 'Run AI episode matching');

        fireEvent.click(button);

        await waitFor(() => expect(fetch).toHaveBeenCalledWith(
            '/api/jobs/1/titles/1/llm-match',
            { method: 'POST' },
        ));
    });

    it('requires a key for a hosted provider', async () => {
        mockBackend(
            { tmdb_id: 3452 },
            { ai_episode_matching_enabled: true, ai_provider: 'openai', ai_api_key: '' },
        );
        renderPage();

        const button = await screen.findByRole('button', { name: /try ai match/i });
        expect(button).toBeDisabled();
        expect(button).toHaveAttribute('title', expect.stringMatching(/ai is not set up/i));
    });

    it('allows a hosted provider with a stored key', async () => {
        mockBackend(
            { tmdb_id: 3452 },
            { ai_episode_matching_enabled: true, ai_provider: 'openai', ai_api_key: '***' },
        );
        renderPage();

        const button = await screen.findByRole('button', { name: /try ai match/i });
        await waitFor(() => expect(button).toBeEnabled());
    });
});

describe('ReviewQueue season-less recovery (#935)', () => {
    beforeEach(() => vi.unstubAllGlobals());
    afterEach(() => vi.unstubAllGlobals());
    const ai = { ai_episode_matching_enabled: true, ai_provider: 'lmstudio', ai_api_key: '' };

    it('sends the season picked on the page with the AI match request', async () => {
        mockBackend({ tmdb_id: 1408, detected_season: null }, ai);
        renderPage();
        const button = await screen.findByRole('button', { name: /try ai match/i });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.change(screen.getByLabelText('Season'), { target: { value: '2' } });
        fireEvent.click(button);
        await waitFor(() =>
            expect(vi.mocked(fetch).mock.calls.map(([url]) => url)).toContain(
                '/api/jobs/1/titles/1/llm-match?season=2',
            ),
        );
    });

    it('asks for a season instead of sending a request that cannot run', async () => {
        mockBackend({ tmdb_id: 1408, detected_season: null }, ai);
        renderPage();
        const button = await screen.findByRole('button', { name: /try ai match/i });
        await waitFor(() => expect(button).toBeEnabled());
        fireEvent.click(button);
        expect(await screen.findByText(/pick this disc's season above/i)).toBeInTheDocument();
        expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes('/llm-match'))).toBe(false);
    });
});

describe('ReviewQueue episodes from another season (#1005)', () => {
    beforeEach(() => vi.unstubAllGlobals());
    afterEach(() => vi.unstubAllGlobals());

    const browse = async () => {
        renderPage();
        fireEvent.click(await screen.findByRole('button', { name: /browse another season/i }));
    };
    const pick = (name: RegExp, value: string) =>
        fireEvent.change(screen.getByLabelText(name), { target: { value } });

    it('assigns tracks to different seasons and specials on a disc with a detected season', async () => {
        mockBackend({ tmdb_id: 15871, detected_season: 1, subtitle_status: 'failed' });
        await browse();
        pick(/^season$/i, '3');
        pick(/manual episode for title 1/i, 'S03E02');
        pick(/^season$/i, '0');
        // The earlier pick is still shown, not reset to "Pick episode".
        expect(screen.getByLabelText(/manual episode for title 1/i)).toHaveValue('S03E02');
        pick(/manual episode for title 1/i, 'S00E04');
        expect(screen.getByLabelText(/manual episode for title 1/i)).toHaveValue('S00E04');
    });

    it('keeps an AI suggestion in the detected season while another is browsed', async () => {
        mockBackend({ tmdb_id: 15871, detected_season: 1 }, {}, [
            title(1, {
                match_details: JSON.stringify({
                    llm_suggestion: { episode: 5, confidence: 0.9, reasoning: 'r', runner_up: null, model: 'm' },
                }),
            }),
        ]);
        await browse();
        pick(/^season$/i, '3');
        expect(screen.getByText('S01E05')).toBeInTheDocument();
    });
});

describe('ReviewQueue disc info (#977)', () => {
    beforeEach(() => vi.unstubAllGlobals());
    afterEach(() => vi.unstubAllGlobals());

    it('shows which disc this is beside the season picker when the season is unknown', async () => {
        mockBackend({
            tmdb_id: 1408,
            detected_season: null,
            drive_id: 'import',
            volume_label: 'FRASIER_D3',
            staging_path: 'D:\\Rips\\Frasier\\Disc 3',
            total_titles: 6,
        });
        renderPage();
        const strip = await screen.findByTestId('season-picker-disc-info');
        // Same panel as the picker, so the user reads it while choosing.
        const panel = screen.getByTestId('season-picker-panel');
        expect(within(panel).getByTestId('season-picker-disc-info')).toBe(strip);
        expect(within(panel).getByLabelText('Season')).toBeInTheDocument();
        expect(strip).toHaveTextContent('#1');
        expect(strip).toHaveTextContent('FRASIER_D3');
        expect(strip).toHaveTextContent('…/Frasier/Disc 3');
        // The picker carries the strip; a second copy above it would repeat it.
        expect(screen.queryByTestId('disc-info-strip')).not.toBeInTheDocument();
    });

    it('shows the strip under the header when the season is known', async () => {
        mockBackend({ tmdb_id: 1408, detected_season: 2, volume_label: 'FRASIER_D3' });
        renderPage();
        expect(await screen.findByTestId('disc-info-strip')).toHaveTextContent('FRASIER_D3');
        expect(screen.queryByTestId('season-picker-disc-info')).not.toBeInTheDocument();
    });
});

describe('ReviewQueue ordering retry (#936)', () => {
    beforeEach(() => vi.unstubAllGlobals());
    afterEach(() => vi.unstubAllGlobals());

    it.each(['tmdb', 'tvdb'] as const)(
        're-picking the active ordering re-runs matching in the %s numbering',
        async (namespace) => {
            const roster = {
                available: true,
                show_id: 1408,
                episodes: [],
                episode_source: namespace,
                current_ordering: namespace === 'tvdb' ? 'tvdb' : 'aired',
                ordering_available: true,
                ordering_diverges: true,
                ordering_options: [
                    { ordering: 'aired', label: 'Aired Order', tmdb_type: 1, diverges: false, projection: {} },
                    { ordering: 'tvdb', label: 'TheTVDB', tmdb_type: 0, diverges: true, projection: {} },
                ],
            };
            const calls: Array<[string, RequestInit | undefined]> = [];
            vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
                calls.push([url, init]);
                const body = url.endsWith('/titles')
                    ? [title(1), title(2)]
                    : url.includes('/season-roster')
                      ? roster
                      : url.startsWith('/api/config')
                        ? { tmdb_configured: true }
                        : url.includes('/episode-namespace')
                          ? {}
                          : { id: 1, state: 'review_needed', content_type: 'tv', detected_title: 'House', detected_season: 2, tmdb_id: 1408, episode_namespace: namespace };
                return { ok: true, status: 200, json: async () => body, text: async () => '' };
            }));
            renderPage();
            const active = await screen.findByRole('button', { name: namespace === 'tvdb' ? /TheTVDB/ : /Aired Order/ });
            fireEvent.click(active);
            await waitFor(() => {
                const post = calls.find(([url]) => url === '/api/jobs/1/episode-namespace');
                expect(post).toBeDefined();
                expect(JSON.parse(String(post![1]!.body))).toEqual({ namespace });
            });
        },
    );
});

describe('ReviewQueue identity step (#715)', () => {
    beforeEach(() => vi.unstubAllGlobals());
    afterEach(() => vi.unstubAllGlobals());

    it('leads with identifying an unknown disc and withholds episode assignment', async () => {
        mockBackend({ tmdb_id: null });
        renderPage();
        expect(await screen.findByRole('heading', { name: /identify this disc/i })).toBeInTheDocument();
        expect(screen.queryByText(/pick episode/i)).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /re-match all/i })).not.toBeInTheDocument();
    });

    it('opens straight into episode review once the show is confirmed', async () => {
        mockBackend({ tmdb_id: 3452 });
        renderPage();
        expect(await screen.findByLabelText(/manual episode for title 1/i)).toBeInTheDocument();
        expect(screen.queryByRole('heading', { name: /identify this disc/i })).not.toBeInTheDocument();
    });

    it('does not strand heuristic-only mode behind an identity step', async () => {
        mockBackend({ tmdb_id: null }, { tmdb_configured: false });
        renderPage();
        await waitFor(() =>
            expect(screen.queryByRole('heading', { name: /identify this disc/i })).not.toBeInTheDocument(),
        );
        expect(await screen.findByLabelText(/manual episode for title 1/i)).toBeInTheDocument();
    });
});

describe('ReviewQueue keyboard shortcuts (#716)', () => {
    const ranked = (id: number) =>
        title(id, {
            matched_episode: 'S01E02',
            match_confidence: 0.4,
            match_details: JSON.stringify({
                runner_ups: [
                    { episode: 'S01E05', score: 0.3 },
                    { episode: 'S01E07', score: 0.2 },
                ],
            }),
        });

    beforeEach(() => vi.unstubAllGlobals());
    afterEach(() => vi.unstubAllGlobals());

    async function open(titles: unknown[] = [ranked(1), ranked(2), ranked(3)]) {
        mockBackend({ tmdb_id: 3452 }, {}, titles);
        renderPage();
        await screen.findByLabelText(/manual episode for title 1/i);
    }

    const selectedRow = () => document.querySelector('[data-title-row][aria-current="true"]');

    it('moves between tracks with j/k and the arrow keys, clamped at the ends', async () => {
        await open();
        expect(selectedRow()).toHaveAttribute('data-title-row', '1');
        fireEvent.keyDown(window, { key: 'j' });
        expect(selectedRow()).toHaveAttribute('data-title-row', '2');
        fireEvent.keyDown(window, { key: 'ArrowDown' });
        fireEvent.keyDown(window, { key: 'ArrowDown' });
        expect(selectedRow()).toHaveAttribute('data-title-row', '3');
        fireEvent.keyDown(window, { key: 'k' });
        expect(selectedRow()).toHaveAttribute('data-title-row', '2');
        fireEvent.keyDown(window, { key: 'ArrowUp' });
        fireEvent.keyDown(window, { key: 'ArrowUp' });
        expect(selectedRow()).toHaveAttribute('data-title-row', '1');
    });

    it('accepts the ranked candidate for the number pressed', async () => {
        await open();
        fireEvent.keyDown(window, { key: '2' });
        const row = document.querySelector('[data-title-row="1"]') as HTMLElement;
        expect(row).toHaveTextContent('S01E05');
    });

    it('ignores a rank with no candidate', async () => {
        await open([title(1), title(2)]);
        fireEvent.keyDown(window, { key: '3' });
        expect(document.querySelector('[data-title-row="1"]')).toHaveTextContent(/needs review/i);
    });

    it('marks the track as extra with e and leaves it unresolved with s', async () => {
        await open();
        fireEvent.keyDown(window, { key: 'e' });
        const row = () => document.querySelector('[data-title-row="1"]') as HTMLElement;
        expect(row()).toHaveTextContent(/extra/i);
        fireEvent.keyDown(window, { key: 's' });
        expect(row()).toHaveTextContent(/needs review/i);
    });

    it('focuses the episode picker on /', async () => {
        await open();
        fireEvent.keyDown(window, { key: '/' });
        expect(screen.getByLabelText(/manual episode for title 1/i)).toHaveFocus();
    });

    it('does nothing while a form control has focus', async () => {
        await open();
        const picker = screen.getByLabelText(/manual episode for title 1/i);
        picker.focus();
        fireEvent.keyDown(picker, { key: 'j' });
        fireEvent.keyDown(picker, { key: 'e' });
        expect(selectedRow()).toHaveAttribute('data-title-row', '1');
        expect(document.querySelector('[data-title-row="1"]')).not.toHaveTextContent(/extra/i);
    });

    it('opens the ? overlay from the header hint and the key, and closes it with Escape', async () => {
        await open();
        fireEvent.keyDown(window, { key: '?', shiftKey: true });
        const dialog = await screen.findByRole('dialog', { name: /keyboard shortcuts/i });
        expect(dialog).toHaveTextContent(/next track/i);
        fireEvent.keyDown(dialog, { key: 'Escape' });
        await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
        fireEvent.click(screen.getByRole('button', { name: /keyboard shortcuts/i }));
        expect(await screen.findByRole('dialog', { name: /keyboard shortcuts/i })).toBeInTheDocument();
    });

    it('stays off while the identity step is showing', async () => {
        mockBackend({ tmdb_id: null }, {}, [ranked(1)]);
        renderPage();
        await screen.findByRole('heading', { name: /identify this disc/i });
        fireEvent.keyDown(window, { key: '?', shiftKey: true });
        expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
});

describe('ReviewQueue copy-protected movie (#1009)', () => {
    afterEach(() => vi.unstubAllGlobals());
    const film = { content_type: 'movie', detected_title: "Ender's Game", tmdb_id: 80274 };

    it('lists the held playlists instead of cards and sends the picked one', async () => {
        const held = (id: number, source_filename: string) =>
            title(id, { state: 'pending', source_filename, segment_map: '513,501', match_details: '{"playlist_hold": true}' });
        mockBackend({ ...film, review_reason: 'Nothing was ripped.' }, {}, [
            held(1, '00005.mpls'),
            held(2, '00010.mpls'),
            title(3, { state: 'pending', source_filename: '00451.mpls' }),
        ]);
        renderPage();

        fireEvent.click(await screen.findByRole('button', { name: 'Rip 00010.mpls' }));
        expect(screen.getAllByTestId('playlist-row')).toHaveLength(2);
        expect(screen.queryByTestId('movie-extras-only')).not.toBeInTheDocument();
        expect(screen.getByText(/NOTHING WAS RIPPED/)).toBeInTheDocument();
        await waitFor(() =>
            expect(fetch).toHaveBeenCalledWith(
                '/api/jobs/1/review',
                expect.objectContaining({ body: expect.stringContaining('"title_id":2') }),
            ),
        );
    });

    it("marks MakeMKV's pick and says why it waits, held extras or not", async () => {
        mockBackend({ ...film, review_reason: 'MakeMKV picked this playlist.' }, {}, [
            title(1, { state: 'matched', output_filename: 'a.mkv', source_filename: '00059.mpls', match_details: '{"playlist_decoys": 191}' }),
            title(2, { is_extra: true, output_filename: 'b.mkv' }),
        ]);
        renderPage();
        expect(await screen.findByText(/MakeMKV’s pick · 00059\.mpls/)).toBeInTheDocument();
        expect(screen.getByText(/MAKEMKV PICKED THIS PLAYLIST/)).toBeInTheDocument();
    });
});
