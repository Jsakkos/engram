import '@testing-library/jest-dom';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ReviewQueue from './ReviewQueue';
import type { WebSocketMessage } from '../types';

// Capture the page's WebSocket listener so the test can push events.
const listeners: Array<(msg: WebSocketMessage) => void> = [];
vi.mock('../hooks/useWebSocket', () => ({
    useWebSocket: () => ({
        addMessageListener: (fn: (msg: WebSocketMessage) => void) => {
            listeners.push(fn);
            return () => {
                const i = listeners.indexOf(fn);
                if (i !== -1) listeners.splice(i, 1);
            };
        },
    }),
}));

const SECRET_JWT = 'eyJhbGciOiJIUzI1NiJ9.c2VlZGVkLXNlY3JldA.SEEDEDSECRETSIG';
const SECRET_TOKEN = 'SEEDED-TOKEN-0xDEADBEEF';

const title = (id: number, extra: Record<string, unknown> = {}) => ({
    id,
    job_id: 1,
    title_index: id,
    duration_seconds: 1320,
    file_size_bytes: 1_000_000,
    chapter_count: 5,
    is_selected: true,
    output_filename: `/staging/t0${id}.mkv`,
    matched_episode: `S01E0${id}`,
    match_confidence: 0.95,
    state: 'review',
    ...extra,
});

type Reply = { status: number; body?: unknown; text?: string } | 'pending' | 'network';

interface Routes {
    process?: Reply;
    operation?: () => Reply;
    batch?: Reply;
    processMatched?: Reply;
}

const calls: Array<{ method: string; url: string }> = [];

function mockBackend(routes: Routes) {
    calls.length = 0;
    vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string, init?: RequestInit) => {
            const method = (init?.method ?? 'GET').toUpperCase();
            calls.push({ method, url });
            let reply: Reply | undefined;
            if (url === '/api/jobs/1/process' && method === 'POST') reply = routes.process;
            else if (url.startsWith('/api/jobs/1/operation')) reply = routes.operation?.();
            else if (url === '/api/jobs/1/review/batch') reply = routes.batch;
            else if (url === '/api/jobs/1/process-matched') reply = routes.processMatched;
            if (reply === 'pending') return new Promise(() => {});
            if (reply === 'network') throw new TypeError('Failed to fetch');
            if (reply) {
                const r = reply;
                return {
                    ok: r.status >= 200 && r.status < 300,
                    status: r.status,
                    statusText: '',
                    json: async () => r.body,
                    text: async () => r.text ?? JSON.stringify(r.body ?? ''),
                };
            }
            const body = url.endsWith('/titles')
                ? [title(1), title(2)]
                : url.includes('/season-roster')
                  ? { available: false, episodes: [] }
                  : url.startsWith('/api/config')
                    // A secret the page must never render, even when the server leaks one.
                    ? { tmdb_configured: true, tmdb_api_key: SECRET_JWT, makemkv_key: SECRET_TOKEN }
                    : { id: 1, state: 'review_needed', content_type: 'tv', detected_title: 'Frasier', detected_season: 1, tmdb_id: 3452 };
            return { ok: true, status: 200, statusText: 'OK', json: async () => body, text: async () => '' };
        }),
    );
}

function push(msg: WebSocketMessage) {
    act(() => {
        for (const fn of [...listeners]) fn(msg);
    });
}

function renderPage() {
    return render(
        <MemoryRouter initialEntries={['/review/1']}>
            <Routes>
                <Route path="/review/:jobId" element={<ReviewQueue />} />
                <Route path="/" element={<div>DASHBOARD</div>} />
            </Routes>
        </MemoryRouter>,
    );
}

describe('ReviewQueue — non-blocking Process status bar (SPEC-052)', () => {
    beforeEach(() => {
        vi.unstubAllGlobals();
        listeners.length = 0;
    });
    afterEach(() => vi.unstubAllGlobals());

    it('shows the status bar with a stage label immediately after the click', async () => {
        mockBackend({ process: 'pending' });
        renderPage();
        const button = await screen.findByRole('button', { name: /^process 2$/i });

        fireEvent.click(button);

        // Before the server has answered at all.
        const panel = screen.getByTestId('operation-status');
        expect(panel).toBeInTheDocument();
        expect(screen.getByTestId('operation-stage')).toHaveTextContent(/starting/i);
        expect(screen.getByTestId('operation-progress-indeterminate')).toBeInTheDocument();
        expect(screen.getByTestId('operation-elapsed')).toHaveTextContent(/\ds/);
    });

    it('follows operation_progress, switches to the real percent on move bytes, and goes home on success', async () => {
        mockBackend({
            process: { status: 202, body: { job_id: 1, operation_id: 'op1', status: 'running' } },
            operation: () => ({ status: 200, body: { operation_id: 'op1', job_id: 1, status: 'running', stage: 'organizing', message: '', error: null } }),
        });
        renderPage();
        fireEvent.click(await screen.findByRole('button', { name: /^process 2$/i }));
        await waitFor(() => expect(calls.some((c) => c.url === '/api/jobs/1/process')).toBe(true));
        // The 202 carried the decisions, not a /review/batch call.
        expect(calls.some((c) => c.url === '/api/jobs/1/review/batch')).toBe(false);

        push({ type: 'operation_progress', job_id: 1, operation_id: 'op1', status: 'running', stage: 'organizing', message: 'Organizing matched titles', error: null });
        expect(await screen.findByTestId('operation-stage')).toHaveTextContent(/organizing files/i);

        push({
            type: 'move_progress', job_id: 1, title_index: 1, source_name: 't01.mkv',
            current_bytes: 5_000_000_000, total_bytes: 10_000_000_000, speed: '40 MB/s', eta: 120, done: false,
        });
        expect(screen.getByTestId('operation-stage')).toHaveTextContent(/moving bytes/i);
        expect(screen.queryByTestId('operation-progress-indeterminate')).not.toBeInTheDocument();
        expect(screen.getAllByTestId('sv-bar-progress')[0]).toHaveAttribute('data-value', '50');

        mockBackend({}); // the job now reads as completed
        vi.stubGlobal('fetch', vi.fn(async (url: string) => ({
            ok: true, status: 200, statusText: 'OK', text: async () => '',
            json: async () => (url === '/api/jobs/1' ? { id: 1, state: 'completed', content_type: 'tv' } : {}),
        })));
        push({ type: 'operation_progress', job_id: 1, operation_id: 'op1', status: 'succeeded', stage: 'done', message: 'Job completed', error: null });
        expect(await screen.findByText('DASHBOARD')).toBeInTheDocument();
    });

    it('stays on the page with the error when the operation fails', async () => {
        mockBackend({
            process: { status: 202, body: { job_id: 1, operation_id: 'op2', status: 'running' } },
            operation: () => ({ status: 200, body: { operation_id: 'op2', job_id: 1, status: 'running', stage: 'organizing', message: '', error: null } }),
        });
        renderPage();
        fireEvent.click(await screen.findByRole('button', { name: /^process 2$/i }));
        await waitFor(() => expect(calls.some((c) => c.url === '/api/jobs/1/process')).toBe(true));

        push({ type: 'operation_progress', job_id: 1, operation_id: 'op2', status: 'failed', stage: 'done', message: 'Processing failed', error: 'destination share went away' });

        expect(await screen.findByTestId('operation-error')).toHaveTextContent('destination share went away');
        expect(screen.getByText(/› ERROR:/)).toBeInTheDocument();
        expect(screen.queryByText('DASHBOARD')).not.toBeInTheDocument();
    });

    it('keeps the status bar visible on a 504 and never renders the raw gateway HTML', async () => {
        const html = '<html><head><title>504 Gateway Time-out</title></head><body><center><h1>504 Gateway Time-out</h1></center><hr><center>openresty</center></body></html>';
        mockBackend({
            process: { status: 504, text: html },
            operation: () => ({ status: 200, body: { operation_id: null, job_id: 1, status: 'unknown', stage: 'unknown', message: '', error: null } }),
            batch: { status: 504, text: html },
        });
        renderPage();
        fireEvent.click(await screen.findByRole('button', { name: /^process 2$/i }));

        // Falls back to the legacy sequence.
        await waitFor(() => expect(calls.some((c) => c.url === '/api/jobs/1/review/batch')).toBe(true));
        await waitFor(() => expect(screen.getByText(/› ERROR:/)).toBeInTheDocument());
        expect(screen.getByTestId('operation-status')).toBeInTheDocument();
        expect(document.body.innerHTML).not.toContain('openresty');
        expect(document.body.textContent).not.toContain('<html>');
    });

    it('treats a 504 mid-move as still working and keeps the bar up', async () => {
        mockBackend({ process: { status: 504, text: '<html>504</html>' }, operation: () => ({ status: 200, body: { status: 'unknown', stage: 'unknown' } }), batch: 'pending' });
        renderPage();
        fireEvent.click(await screen.findByRole('button', { name: /^process 2$/i }));
        await waitFor(() => expect(calls.some((c) => c.url === '/api/jobs/1/review/batch')).toBe(true));
        push({
            type: 'move_progress', job_id: 1, title_index: 1, source_name: 't01.mkv',
            current_bytes: 1, total_bytes: 10, speed: null, eta: null, done: false,
        });
        expect(screen.getByTestId('operation-status')).toBeInTheDocument();
        expect(screen.getByTestId('move-progress')).toBeInTheDocument();
    });

    it('falls back to the legacy sequence when the endpoint is absent (404)', async () => {
        mockBackend({
            process: { status: 404, body: { detail: 'Not Found' } },
            batch: { status: 200, body: {} },
            processMatched: { status: 200, body: { status: 'processed', unresolved: 0 } },
        });
        renderPage();
        fireEvent.click(await screen.findByRole('button', { name: /^process 2$/i }));
        expect(await screen.findByText('DASHBOARD')).toBeInTheDocument();
        const urls = calls.map((c) => c.url);
        expect(urls.indexOf('/api/jobs/1/review/batch')).toBeGreaterThan(urls.indexOf('/api/jobs/1/process'));
        expect(urls).toContain('/api/jobs/1/process-matched');
    });
});

describe('ReviewQueue — Debug view (SPEC-052)', () => {
    beforeEach(() => {
        vi.unstubAllGlobals();
        listeners.length = 0;
    });
    afterEach(() => vi.unstubAllGlobals());

    it('opens and closes, and renders captured REST and WS entries', async () => {
        mockBackend({});
        renderPage();
        const toggle = await screen.findByTestId('review-debug-toggle');
        expect(toggle).toHaveAttribute('aria-label');
        expect(screen.queryByTestId('review-debug-panel')).not.toBeInTheDocument();

        push({ type: 'job_update', job_id: 1, state: 'review_needed' } as WebSocketMessage);
        push({
            type: 'move_progress', job_id: 1, title_index: 2, source_name: 'episode_t02.mkv',
            current_bytes: 2_000_000_000, total_bytes: 4_000_000_000, speed: '30 MB/s', eta: 60, done: false,
        });
        push({ type: 'job_update', job_id: 99, state: 'ripping' } as WebSocketMessage); // another job: not logged

        fireEvent.click(toggle);
        const panel = screen.getByTestId('review-debug-panel');
        expect(panel).toBeInTheDocument();
        expect(screen.getByTestId('review-debug-rest')).toHaveTextContent('GET /api/jobs/1/titles');
        expect(screen.getByTestId('review-debug-rest')).toHaveTextContent('200');
        const ws = screen.getByTestId('review-debug-ws');
        expect(ws).toHaveTextContent('job_update state=review_needed');
        expect(ws).toHaveTextContent('move_progress');
        expect(ws).not.toHaveTextContent('ripping');
        expect(screen.getByTestId('review-debug-move')).toHaveTextContent('episode_t02.mkv');
        expect(screen.getByTestId('review-debug-move')).toHaveTextContent('50.0%');
        expect(screen.getByTestId('review-debug-job')).toHaveTextContent('review_needed');

        fireEvent.click(toggle);
        expect(screen.queryByTestId('review-debug-panel')).not.toBeInTheDocument();
    });

    it('is offered on the movie review too', async () => {
        vi.stubGlobal('fetch', vi.fn(async (url: string) => ({
            ok: true, status: 200, statusText: 'OK', text: async () => '',
            json: async () => (url.endsWith('/titles')
                ? [title(1, { matched_episode: null })]
                : url.startsWith('/api/config')
                  ? { tmdb_configured: true }
                  : { id: 1, state: 'review_needed', content_type: 'movie', detected_title: 'Heat', volume_label: 'HEAT' }),
        })));
        renderPage();
        fireEvent.click(await screen.findByTestId('review-debug-toggle'));
        expect(screen.getByTestId('review-debug-panel')).toBeInTheDocument();
    });

    it('never renders a seeded secret, even inside an operation error', async () => {
        mockBackend({
            process: { status: 202, body: { job_id: 1, operation_id: 'op3', status: 'running' } },
            operation: () => ({ status: 200, body: { operation_id: 'op3', job_id: 1, status: 'running', stage: 'organizing', message: '', error: null } }),
        });
        renderPage();
        fireEvent.click(await screen.findByTestId('review-debug-toggle'));
        fireEvent.click(await screen.findByRole('button', { name: /^process 2$/i }));
        await waitFor(() => expect(calls.some((c) => c.url === '/api/jobs/1/process')).toBe(true));

        push({
            type: 'operation_progress', job_id: 1, operation_id: 'op3', status: 'failed', stage: 'done',
            message: `token=${SECRET_TOKEN}`, error: `TMDB rejected Bearer ${SECRET_JWT} (api_key=${SECRET_TOKEN})`,
        });
        await screen.findByTestId('operation-error');

        const text = document.body.textContent ?? '';
        expect(text).not.toContain(SECRET_JWT);
        expect(text).not.toContain(SECRET_TOKEN);
        expect(text).toContain('[redacted]');
        // REST log holds paths only — the config call is there, its body is not.
        expect(screen.getByTestId('review-debug-rest')).toHaveTextContent('/api/config');
    });
});
