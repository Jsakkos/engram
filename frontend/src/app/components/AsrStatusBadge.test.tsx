import '@testing-library/jest-dom';
import { render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AsrStatusBadge } from './AsrStatusBadge';
import type { AsrStatus } from './asrStatus';

const CPU_STATUS: AsrStatus = {
    asr_available: true,
    asr_error: null,
    device: 'cpu',
    compute_type: 'int8',
    model: 'small',
    workers: 2,
    cpu_threads: 4,
    max_concurrent_matches: 2,
    gpu_detected: false,
    gpu_enabled: false,
    gpu_runtime_installed: false,
    gpu_download_size_bytes: 0,
    gpu_download: { state: 'idle', downloaded: 0, total: 0, error: null },
    gpu_fallback_reason: null,
    gpu_state: 'unavailable',
};

function mockStatus(status: Partial<AsrStatus>) {
    vi.stubGlobal(
        'fetch',
        vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve({ ...CPU_STATUS, ...status }) }),
    );
}

describe('AsrStatusBadge', () => {
    afterEach(() => {
        vi.unstubAllGlobals();
    });

    it('shows the CPU runtime when ASR is available', async () => {
        mockStatus({});
        render(<AsrStatusBadge />);
        expect(await screen.findByTestId('asr-status-badge')).toHaveTextContent('ASR: CPU · int8 · 2w');
    });

    it('says ASR is unavailable, with the reason, when faster-whisper cannot import', async () => {
        const reason = "faster-whisper failed to import (ImportError: version 'GLIBC_ABI_DT_X86_64_PLT' not found)";
        mockStatus({ asr_available: false, asr_error: reason });
        render(<AsrStatusBadge />);
        const badge = await screen.findByTestId('asr-status-badge');
        expect(badge).toHaveTextContent('ASR: unavailable');
        expect(badge.getAttribute('title')).toContain(reason);
    });

    it('treats a backend without the field as available', async () => {
        mockStatus({ asr_available: undefined, asr_error: undefined });
        render(<AsrStatusBadge />);
        expect(await screen.findByTestId('asr-status-badge')).toHaveTextContent('ASR: CPU');
    });
});
