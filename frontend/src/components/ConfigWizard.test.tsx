import '@testing-library/jest-dom';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi, type Mock } from 'vitest';
import { toast } from 'sonner';
import ConfigWizard from './ConfigWizard';

/**
 * jsdom lacks scrollIntoView (our GPU deep-link calls it) and the
 * matchMedia/ResizeObserver Radix Select touches. Polyfill them per-test so the
 * Preferences step (which renders several EngramSelects + GpuAccelerationSetting)
 * mounts cleanly and the deep-link scroll is observable.
 */
beforeEach(() => {
    localStorage.clear();
    Element.prototype.scrollIntoView = vi.fn();
    if (!window.matchMedia) {
        window.matchMedia = vi.fn().mockImplementation((query: string) => ({
            matches: false,
            media: query,
            onchange: null,
            addEventListener: vi.fn(),
            removeEventListener: vi.fn(),
            addListener: vi.fn(),
            removeListener: vi.fn(),
            dispatchEvent: vi.fn(),
        })) as unknown as typeof window.matchMedia;
    }
    if (!(globalThis as { ResizeObserver?: unknown }).ResizeObserver) {
        (globalThis as { ResizeObserver?: unknown }).ResizeObserver = class {
            observe() {}
            unobserve() {}
            disconnect() {}
        };
    }
    mockApi();
});

afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
});

const ASR_STATUS = {
    device: 'cpu',
    compute_type: 'int8',
    model: 'small',
    workers: 1,
    cpu_threads: 4,
    max_concurrent_matches: 2,
    gpu_detected: true,
    gpu_enabled: false,
    gpu_runtime_installed: true,
    gpu_download_size_bytes: 1.2e9,
    gpu_download: { state: 'idle', downloaded: 0, total: 0, error: null },
    gpu_state: 'available_not_enabled',
};

/** Route the component's startup fetches (config, asr-status, detect-tools). */
function mockApi(configOverrides: Record<string, unknown> = {}, options: {
    discordWebhookValid?: boolean;
    putResponse?: Record<string, unknown>;
    restartStatus?: Record<string, unknown>;
    osResult?: Record<string, unknown>;
} = {}) {
    const config = {
        setup_complete: true,
        staging_path: '/staging',
        library_movies_path: '/movies',
        library_tv_path: '/tv',
        ...configOverrides,
    };
    const {
        discordWebhookValid = true,
        putResponse,
        restartStatus = { mode: 'packaged', can_restart: true, hint: '', active_jobs: false },
        osResult = { valid: true, version: 'Logged in, 17 downloads left today' },
    } = options;
    vi.stubGlobal(
        'fetch',
        vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
            const url = typeof input === 'string' ? input : input.toString();
            const json = async () => {
                if (init?.method === 'PUT' && putResponse) return putResponse;
                if (url.includes('/api/restart/status')) return restartStatus;
                if (url.includes('/api/validate/opensubtitles')) return osResult;
                if (url.includes('/api/asr-status')) return ASR_STATUS;
                if (url.includes('/api/detect-tools'))
                    return {
                        makemkv: { found: false, path: null, version: null, error: null },
                        ffmpeg: { found: false, path: null, version: null, error: null },
                        platform: 'win32',
                    };
                if (url.includes('/api/network/info'))
                    return { lan_access_enabled: false, active_lan_bound: false, lan_ip: null, port: 8000, lan_url: null };
                if (url.includes('/api/validate/discord-template')) return { valid: true };
                if (url.includes('/api/validate/discord-webhook'))
                    return discordWebhookValid
                        ? { valid: true }
                        : { valid: false, error: 'Discord rejected the webhook URL' };
                return config;
            };
            return Promise.resolve({ ok: true, status: 200, json, text: async () => JSON.stringify(config) });
        }),
    );
}

const noop = { onClose: vi.fn(), onComplete: vi.fn() };

describe('ConfigWizard — settings mode (M1)', () => {
    it('titles the modal "Settings" when opened from the gear', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        expect(await screen.findByRole('heading', { level: 2, name: 'Settings' })).toBeInTheDocument();
        expect(screen.queryByRole('heading', { level: 2, name: 'Setup Wizard' })).not.toBeInTheDocument();
    });

    it('renders a section nav instead of the numbered stepper', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        // Section list, not a linear stepper: the onboarding "Step N:" affordances are gone.
        expect(within(nav).getByRole('button', { name: 'Library Paths' })).toBeInTheDocument();
        expect(within(nav).getByRole('button', { name: 'Preferences' })).toBeInTheDocument();
        expect(screen.queryByLabelText(/^Step 1:/)).not.toBeInTheDocument();
    });

    it('clicking a section in the nav shows that section', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        // Default lands on Library Paths, not Preferences content.
        expect(screen.queryByText('Max Concurrent Matches')).not.toBeInTheDocument();
        fireEvent.click(within(nav).getByRole('button', { name: 'Preferences' }));
        expect(await screen.findByText('Max Concurrent Matches')).toBeInTheDocument();
    });

    it('preserves a single global "Save Changes" action (no stepper Next/Back)', async () => {
        const onComplete = vi.fn();
        render(<ConfigWizard {...noop} onComplete={onComplete} isOnboarding={false} />);
        const save = await screen.findByRole('button', { name: 'Save Changes' });
        expect(screen.queryByRole('button', { name: /next/i })).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /^back/i })).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /complete setup/i })).not.toBeInTheDocument();

        fireEvent.click(save);
        await waitFor(() => expect(onComplete).toHaveBeenCalled());
        const putCall = (fetch as unknown as { mock: { calls: [string, RequestInit?][] } }).mock.calls.find(
            (c) => c[1]?.method === 'PUT',
        );
        expect(putCall).toBeTruthy();
        expect(putCall?.[0]).toContain('/api/config');
    });
});

describe('ConfigWizard — onboarding mode unchanged (M1 regression)', () => {
    it('keeps the "Setup Wizard" title and the numbered stepper', async () => {
        render(<ConfigWizard {...noop} isOnboarding={true} />);
        expect(await screen.findByRole('heading', { level: 2, name: 'Setup Wizard' })).toBeInTheDocument();
        // Stepper affordance present…
        expect(screen.getByLabelText(/^Step 1: Paths/)).toBeInTheDocument();
        // …and the settings section nav absent.
        expect(screen.queryByRole('navigation', { name: /settings sections/i })).not.toBeInTheDocument();
    });
});

describe('ConfigWizard — deep-linking (M2)', () => {
    it('opens directly on a requested section via initialSection', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);
        expect(await screen.findByText('Max Concurrent Matches')).toBeInTheDocument();
    });

    it('initialSection="gpu" opens Preferences and scrolls the GPU control into view', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="gpu" />);
        // Preferences section is shown…
        expect(await screen.findByText('Max Concurrent Matches')).toBeInTheDocument();
        // …the GPU control has a scroll anchor…
        const anchor = document.getElementById('setting-gpu-acceleration');
        expect(anchor).not.toBeNull();
        // …and we scrolled to it.
        await waitFor(() => expect(Element.prototype.scrollIntoView).toHaveBeenCalled());
    });

    it('ignores initialSection in onboarding mode (always starts at step 1)', async () => {
        render(<ConfigWizard {...noop} isOnboarding={true} initialSection="gpu" />);
        // Onboarding always begins on Library Paths regardless of deep-link.
        expect(await screen.findByRole('heading', { level: 3, name: 'Library Paths' })).toBeInTheDocument();
        expect(screen.queryByText('Max Concurrent Matches')).not.toBeInTheDocument();
    });
});

describe('ConfigWizard — background pre-transcription toggles', () => {
    it('renders both toggles with defaults and sends the flipped value on save', async () => {
        const onComplete = vi.fn();
        render(<ConfigWizard {...noop} onComplete={onComplete} isOnboarding={false} initialSection="preferences" />);

        // Master switch ships enabled; the expensive full-file option ships off.
        const master = await screen.findByRole('checkbox', { name: /background pre-transcription/i });
        expect(master).toBeChecked();
        const fullFile = screen.getByRole('checkbox', { name: /pre-transcribe entire files/i });
        expect(fullFile).not.toBeChecked();

        // Disabling the master switch hides the dependent full-file option.
        fireEvent.click(master);
        expect(screen.queryByRole('checkbox', { name: /pre-transcribe entire files/i })).not.toBeInTheDocument();

        // The flipped value reaches the PUT payload (three-way sync, frontend leg).
        fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
        await waitFor(() => expect(onComplete).toHaveBeenCalled());
        const putCall = (fetch as unknown as { mock: { calls: [string, RequestInit?][] } }).mock.calls.find(
            (c) => c[1]?.method === 'PUT',
        );
        const body = JSON.parse(putCall?.[1]?.body as string);
        expect(body.enable_background_pretranscription).toBe(false);
        expect(body.pretranscribe_full_file).toBe(false);
    });

    it('reads snake_case GET fields and does not fall back to defaults when values are present', async () => {
        // Verifies the camelCase←snake_case GET mapping: a typo in the reader key would
        // let the ?? fallback silently paper over the bug and this test would fail.
        mockApi({ enable_background_pretranscription: false, pretranscribe_full_file: true });
        const onComplete = vi.fn();
        render(<ConfigWizard {...noop} onComplete={onComplete} isOnboarding={false} initialSection="preferences" />);

        // Master off — GET value (false) must win over the ?? true default.
        const master = await screen.findByRole('checkbox', { name: /background pre-transcription/i });
        expect(master).not.toBeChecked();

        // Sub-toggle is hidden while master is off; re-enable master to reveal it.
        fireEvent.click(master);
        const fullFile = await screen.findByRole('checkbox', { name: /pre-transcribe entire files/i });
        // GET value (true) must win over the ?? false default — not just the default.
        expect(fullFile).toBeChecked();
    });

    it('sends pretranscribe_full_file=true in PUT when sub-toggle is explicitly enabled', async () => {
        // Pins the non-default value on the PUT leg (camelCase→snake_case serialisation).
        const onComplete = vi.fn();
        render(<ConfigWizard {...noop} onComplete={onComplete} isOnboarding={false} initialSection="preferences" />);

        // Master is on by default; turn on the sub-toggle (ships off).
        await screen.findByRole('checkbox', { name: /background pre-transcription/i });
        const fullFile = screen.getByRole('checkbox', { name: /pre-transcribe entire files/i });
        expect(fullFile).not.toBeChecked();
        fireEvent.click(fullFile);
        expect(fullFile).toBeChecked();

        fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
        await waitFor(() => expect(onComplete).toHaveBeenCalled());
        const putCall = (fetch as unknown as { mock: { calls: [string, RequestInit?][] } }).mock.calls.find(
            (c) => c[1]?.method === 'PUT',
        );
        const body = JSON.parse(putCall?.[1]?.body as string);
        // Both fields sent; sub-toggle carries non-default true value.
        expect(body.enable_background_pretranscription).toBe(true);
        expect(body.pretranscribe_full_file).toBe(true);
    });
});

describe('ConfigWizard — background effects preference', () => {
    it('shows a Background Animation checkbox in Preferences, on by default, and persists a toggle to localStorage without an API call', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        fireEvent.click(within(nav).getByRole('button', { name: 'Preferences' }));

        const toggle = await screen.findByRole('checkbox', { name: /background animation/i });
        expect(toggle).toBeChecked();

        await waitFor(() => expect((fetch as unknown as Mock).mock.calls.length).toBeGreaterThan(0));
        const callsBeforeToggle = (fetch as unknown as Mock).mock.calls.length;

        fireEvent.click(toggle);

        expect(toggle).not.toBeChecked();
        expect(localStorage.getItem('engram:backgroundEffectsEnabled')).toBe('false');
        expect((fetch as unknown as Mock).mock.calls.length).toBe(callsBeforeToggle);
    });
});

describe('ConfigWizard — Discord notification templates', () => {
    it('reads the saved templates from GET and sends edits on PUT', async () => {
        mockApi({
            discord_template_completed: '{{title}} is done',
            discord_template_failed: '{{title}} failed: {{error}}',
        });
        const onComplete = vi.fn();
        render(<ConfigWizard {...noop} onComplete={onComplete} isOnboarding={false} initialSection="preferences" />);

        const completedField = await screen.findByLabelText(/completed message/i);
        expect(completedField).toHaveValue('{{title}} is done');
        const failedField = screen.getByLabelText(/failed message/i);
        expect(failedField).toHaveValue('{{title}} failed: {{error}}');

        fireEvent.change(completedField, { target: { value: '{{title}} - {{duration}}' } });

        fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
        await waitFor(() => expect(onComplete).toHaveBeenCalled());
        const putCall = (fetch as unknown as { mock: { calls: [string, RequestInit?][] } }).mock.calls.find(
            (c) => c[1]?.method === 'PUT',
        );
        const body = JSON.parse(putCall?.[1]?.body as string);
        expect(body.discord_template_completed).toBe('{{title}} - {{duration}}');
        expect(body.discord_template_failed).toBe('{{title}} failed: {{error}}');
    });

    it('surfaces a 422 validation error from the server as a toast', async () => {
        mockApi();
        vi.stubGlobal(
            'fetch',
            vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
                const url = typeof input === 'string' ? input : input.toString();
                if (init?.method === 'PUT') {
                    return Promise.resolve({
                        ok: false,
                        status: 422,
                        json: async () => ({ detail: 'discord_template_completed: Unknown template variable(s): bogus' }),
                        text: async () => JSON.stringify({ detail: 'discord_template_completed: Unknown template variable(s): bogus' }),
                    });
                }
                const config = { setup_complete: true, staging_path: '/staging', library_movies_path: '/movies', library_tv_path: '/tv' };
                if (url.includes('/api/asr-status')) return Promise.resolve({ ok: true, status: 200, json: async () => ASR_STATUS, text: async () => '' });
                if (url.includes('/api/detect-tools'))
                    return Promise.resolve({
                        ok: true,
                        status: 200,
                        json: async () => ({
                            makemkv: { found: false, path: null, version: null, error: null },
                            ffmpeg: { found: false, path: null, version: null, error: null },
                            platform: 'win32',
                        }),
                        text: async () => '',
                    });
                if (url.includes('/api/network/info'))
                    return Promise.resolve({ ok: true, status: 200, json: async () => ({ lan_access_enabled: false, active_lan_bound: false, lan_ip: null, port: 8000, lan_url: null }), text: async () => '' });
                return Promise.resolve({ ok: true, status: 200, json: async () => config, text: async () => JSON.stringify(config) });
            }),
        );

        const toastErrorSpy = vi.spyOn(toast, 'error');
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);
        const completedField = await screen.findByLabelText(/completed message/i);
        fireEvent.change(completedField, { target: { value: '{{bogus}}' } });
        fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

        await waitFor(() =>
            expect(toastErrorSpy).toHaveBeenCalledWith(expect.stringContaining('Unknown template variable')),
        );
    });

    it('shows a live validation error and disables Save Changes while a template is invalid', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
                const url = typeof input === 'string' ? input : input.toString();
                const config = { setup_complete: true, staging_path: '/staging', library_movies_path: '/movies', library_tv_path: '/tv' };
                const json = async () => {
                    if (url.includes('/api/asr-status')) return ASR_STATUS;
                    if (url.includes('/api/detect-tools'))
                        return {
                            makemkv: { found: false, path: null, version: null, error: null },
                            ffmpeg: { found: false, path: null, version: null, error: null },
                            platform: 'win32',
                        };
                    if (url.includes('/api/network/info'))
                        return { lan_access_enabled: false, active_lan_bound: false, lan_ip: null, port: 8000, lan_url: null };
                    if (url.includes('/api/validate/discord-template')) {
                        const { template } = JSON.parse((init?.body as string) || '{}');
                        return template === '{{bogus}}'
                            ? { valid: false, error: 'Unknown template variable(s): bogus' }
                            : { valid: true };
                    }
                    return config;
                };
                return Promise.resolve({ ok: true, status: 200, json, text: async () => JSON.stringify(config) });
            }),
        );

        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);
        const completedField = await screen.findByLabelText(/completed message/i);
        const saveButton = screen.getByRole('button', { name: 'Save Changes' });
        expect(saveButton).toBeEnabled();

        fireEvent.change(completedField, { target: { value: '{{bogus}}' } });

        expect(await screen.findByText(/unknown template variable/i)).toBeInTheDocument();
        await waitFor(() => expect(saveButton).toBeDisabled());
    });

    it('clears the validation error and re-enables Save Changes once the template becomes valid', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
                const url = typeof input === 'string' ? input : input.toString();
                const config = { setup_complete: true, staging_path: '/staging', library_movies_path: '/movies', library_tv_path: '/tv' };
                const json = async () => {
                    if (url.includes('/api/asr-status')) return ASR_STATUS;
                    if (url.includes('/api/detect-tools'))
                        return {
                            makemkv: { found: false, path: null, version: null, error: null },
                            ffmpeg: { found: false, path: null, version: null, error: null },
                            platform: 'win32',
                        };
                    if (url.includes('/api/network/info'))
                        return { lan_access_enabled: false, active_lan_bound: false, lan_ip: null, port: 8000, lan_url: null };
                    if (url.includes('/api/validate/discord-template')) {
                        const { template } = JSON.parse((init?.body as string) || '{}');
                        return template === '{{bogus}}'
                            ? { valid: false, error: 'Unknown template variable(s): bogus' }
                            : { valid: true };
                    }
                    return config;
                };
                return Promise.resolve({ ok: true, status: 200, json, text: async () => JSON.stringify(config) });
            }),
        );

        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);
        const completedField = await screen.findByLabelText(/completed message/i);
        const saveButton = screen.getByRole('button', { name: 'Save Changes' });

        fireEvent.change(completedField, { target: { value: '{{bogus}}' } });
        expect(await screen.findByText(/unknown template variable/i)).toBeInTheDocument();
        await waitFor(() => expect(saveButton).toBeDisabled());

        fireEvent.change(completedField, { target: { value: '{{title}}' } });

        await waitFor(() => expect(screen.queryByText(/unknown template variable/i)).not.toBeInTheDocument());
        await waitFor(() => expect(saveButton).toBeEnabled());
    });
});

describe('ConfigWizard: Discord notification settings', () => {
    async function openPreferences() {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        fireEvent.click(within(nav).getByRole('button', { name: 'Preferences' }));
    }

    it('renders the review notification controls', async () => {
        await openPreferences();

        expect(await screen.findByLabelText(/Review Needed Message/i)).toBeInTheDocument();
        expect(screen.getByLabelText(/Review Mention/i)).toBeInTheDocument();
        expect(screen.getByLabelText(/Dashboard URL/i)).toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Send test message/i })).toBeInTheDocument();
    });

    it('reports success after a webhook test', async () => {
        await openPreferences();

        fireEvent.click(await screen.findByRole('button', { name: /Send test message/i }));

        const status = await screen.findByTestId('webhook-test-status');
        expect(status).toHaveTextContent('Sent');
    });

    it('surfaces a rejected webhook instead of reporting success', async () => {
        mockApi({}, { discordWebhookValid: false });
        await openPreferences();

        fireEvent.click(await screen.findByRole('button', { name: /Send test message/i }));

        const status = await screen.findByTestId('webhook-test-status');
        expect(status).toHaveTextContent(/rejected|failed/i);
        expect(status).not.toHaveTextContent(/^\s*✓/);
    });

    it('clears a previous test result when the webhook url is edited', async () => {
        await openPreferences();

        fireEvent.click(await screen.findByRole('button', { name: /Send test message/i }));
        expect(await screen.findByTestId('webhook-test-status')).toBeInTheDocument();

        fireEvent.change(screen.getByLabelText(/Discord Webhook URL/i), {
            target: { value: 'https://discord.com/api/webhooks/2/other' },
        });

        expect(screen.queryByTestId('webhook-test-status')).not.toBeInTheDocument();
    });
});

describe('ConfigWizard — local AI provider settings', () => {
    /** Data Sharing → AI assistance is collapsed by default; expand it and turn
     *  the feature on so the provider/model fields render. */
    async function openAiAssistance() {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        fireEvent.click(within(nav).getByRole('button', { name: 'Data Sharing' }));

        const summary = await screen.findByText('AI assistance');
        fireEvent.click(summary);

        const enable = await screen.findByRole('checkbox', { name: /AI-Powered Title Resolution/i });
        fireEvent.click(enable);
    }

    async function selectProvider(label: string) {
        const trigger = screen.getByLabelText('AI Provider');
        fireEvent.click(trigger);
        fireEvent.click(await screen.findByText(label));
    }

    it('selecting a local provider hides the API-key field and shows Server Address', async () => {
        await openAiAssistance();

        expect(screen.getByLabelText(/Anthropic API Key/i)).toBeInTheDocument();
        expect(screen.queryByLabelText('Server Address')).not.toBeInTheDocument();

        await selectProvider('Ollama (local)');

        expect(document.getElementById('aiApiKey')).toBeNull();
        expect(await screen.findByLabelText('Server Address')).toBeInTheDocument();
    });

    it('does not offer the key saved for one provider to another one', async () => {
        mockApi({ ai_provider: 'openrouter', ai_api_key: '***' });
        await openAiAssistance();

        expect(screen.getByLabelText(/OpenRouter API Key/i)).toHaveAttribute('placeholder', 'Enter new key to replace existing');
        expect(screen.getByRole('button', { name: 'Test Connection' })).toBeEnabled();

        await selectProvider('Google Gemini');

        expect(await screen.findByLabelText(/Google Gemini API Key/i)).toHaveAttribute('placeholder', 'AIzaSy...');
        expect(screen.getByRole('button', { name: 'Test Connection' })).toBeDisabled();
    });

    describe('when the saved provider is no longer offered', () => {
        // What init_db leaves behind: AI still on, provider and key cleared.
        async function openDataSharing() {
            mockApi({ ai_identification_enabled: true, ai_provider: '', ai_api_key: '' });
            render(<ConfigWizard {...noop} isOnboarding={false} />);
            const nav = await screen.findByRole('navigation', { name: /settings sections/i });
            fireEvent.click(within(nav).getByRole('button', { name: 'Data Sharing' }));
            return (await screen.findByText('AI assistance')).closest('details')!;
        }

        function savedBody() {
            const fetchMock = globalThis.fetch as unknown as Mock;
            const put = fetchMock.mock.calls.find(([, init]) => init?.method === 'PUT');
            expect(put).toBeDefined();
            return JSON.parse(put![1].body);
        }

        it('opens AI assistance and asks for another provider before anything else', async () => {
            const group = await openDataSharing();

            expect(group).toHaveAttribute('open');
            expect(screen.getByLabelText('AI Provider')).toHaveTextContent('Choose a provider');
            expect(screen.getByText(/no longer available in Engram/i)).toBeInTheDocument();
            expect(document.getElementById('aiApiKey')).toBeNull();
            expect(screen.queryByRole('button', { name: 'Test Connection' })).not.toBeInTheDocument();
        });

        it('takes a new provider and key, and keeps the group open', async () => {
            const group = await openDataSharing();
            await selectProvider('OpenRouter');

            const key = await screen.findByLabelText(/OpenRouter API Key/i);
            expect(key).toHaveAttribute('placeholder', 'sk-or-...');
            expect(screen.getByRole('button', { name: 'Test Connection' })).toBeDisabled();
            expect(screen.queryByText(/no longer available in Engram/i)).not.toBeInTheDocument();
            expect(group).toHaveAttribute('open');

            fireEvent.change(key, { target: { value: 'sk-or-new' } });
            fireEvent.click(screen.getByRole('button', { name: /Save Changes/i }));
            await waitFor(() => expect(savedBody()).toMatchObject({ ai_provider: 'openrouter', ai_api_key: 'sk-or-new' }));
        });

        it('still saves other settings without choosing one', async () => {
            await openDataSharing();
            fireEvent.click(screen.getByRole('button', { name: /Save Changes/i }));
            await waitFor(() => expect(savedBody().ai_provider).toBe(''));
        });
    });

    it('shows the concurrency hint only for a local provider with Max Concurrent Matches > 1', async () => {
        mockApi({ max_concurrent_matches: 3 });
        await openAiAssistance();

        // Remote provider (default): no hint even though concurrency is 3.
        expect(screen.queryByText(/processes one request at a time/i)).not.toBeInTheDocument();

        await selectProvider('Ollama (local)');

        expect(await screen.findByText(/processes one request at a time/i)).toBeInTheDocument();
    });

    it('does not show the concurrency hint for a local provider when Max Concurrent Matches is 1', async () => {
        mockApi({ max_concurrent_matches: 1 });
        await openAiAssistance();

        await selectProvider('Ollama (local)');

        expect(screen.queryByText(/processes one request at a time/i)).not.toBeInTheDocument();
    });
});

describe('ConfigWizard: webhook test targets the saved value', () => {
    it('refuses to test an unsaved webhook edit instead of silently testing the old one', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        fireEvent.click(within(nav).getByRole('button', { name: 'Preferences' }));

        fireEvent.change(await screen.findByLabelText(/Discord Webhook URL/i), {
            target: { value: 'https://discord.com/api/webhooks/9/unsaved' },
        });
        fireEvent.click(screen.getByRole('button', { name: /Send test message/i }));

        const status = await screen.findByTestId('webhook-test-status');
        expect(status).toHaveTextContent(/save your changes first/i);
    });
});

describe('ConfigWizard: Discord finished-ripping notification', () => {
    it('round-trips the ripped notification toggle and template', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);

        const toggle = await screen.findByLabelText(/notify when a disc finishes ripping/i);
        expect(toggle).not.toBeChecked();

        fireEvent.click(toggle);
        const template = screen.getByLabelText(/finished ripping message/i);
        fireEvent.change(template, { target: { value: '{{title}} done' } });

        fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

        await waitFor(() =>
            expect((fetch as unknown as { mock: { calls: [string, RequestInit?][] } }).mock.calls.some((c) => c[1]?.method === 'PUT')).toBe(true),
        );
        const putCall = (fetch as unknown as { mock: { calls: [string, RequestInit?][] } }).mock.calls.find(
            (c) => c[1]?.method === 'PUT',
        );
        const body = JSON.parse(putCall?.[1]?.body as string);
        expect(body.discord_notify_ripped).toBe(true);
        expect(body.discord_template_ripped).toBe('{{title}} done');
    });
});

describe('ConfigWizard: disc backup before ripping', () => {
    it('reveals the backup folder field only once the toggle is on', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="paths" />);

        const toggle = await screen.findByLabelText(/back up disc before ripping/i);
        expect(toggle).not.toBeChecked();
        expect(screen.queryByLabelText('Disc Backup Folder')).not.toBeInTheDocument();

        fireEvent.click(toggle);
        expect(await screen.findByLabelText('Disc Backup Folder')).toBeInTheDocument();
    });

    it('sends both backup keys when saving', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="paths" />);

        fireEvent.click(await screen.findByLabelText(/back up disc before ripping/i));
        fireEvent.change(await screen.findByLabelText('Disc Backup Folder'), {
            target: { value: '/mnt/backups' },
        });
        fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

        await waitFor(() =>
            expect((fetch as unknown as { mock: { calls: [string, RequestInit?][] } }).mock.calls.some((c) => c[1]?.method === 'PUT')).toBe(true),
        );
        const putCall = (fetch as unknown as { mock: { calls: [string, RequestInit?][] } }).mock.calls.find(
            (c) => c[1]?.method === 'PUT',
        );
        const body = JSON.parse(putCall?.[1]?.body as string);
        expect(body.backup_before_rip).toBe(true);
        expect(body.backup_path).toBe('/mnt/backups');
    });
});

describe('ConfigWizard: extras names (#1010)', () => {
    it('is off by default and is sent when switched on', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);

        const toggle = await screen.findByLabelText(/keep descriptive names for extras/i);
        expect(toggle).not.toBeChecked();
        fireEvent.click(toggle);
        fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

        const calls = () => (fetch as unknown as Mock).mock.calls as [string, RequestInit?][];
        await waitFor(() => expect(calls().some((c) => c[1]?.method === 'PUT')).toBe(true));
        const put = calls().find((c) => c[1]?.method === 'PUT');
        expect(JSON.parse(put![1]!.body as string).keep_extra_names).toBe(true);
    });
});

describe('ConfigWizard — scroll reset on step change (#725)', () => {
    const getBody = (container: HTMLElement) => container.querySelector('.wizard-body') as HTMLElement;

    it('settings: switching section via the sidebar scrolls the body back to the top', async () => {
        const { container } = render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        const body = getBody(container);

        body.scrollTop = 300;
        fireEvent.click(within(nav).getByRole('button', { name: 'Preferences' }));

        expect(await screen.findByText('Max Concurrent Matches')).toBeInTheDocument();
        expect(body.scrollTop).toBe(0);
    });

    it('settings: every section switch resets the scroll position, not just the first', async () => {
        const { container } = render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        const body = getBody(container);

        for (const name of ['Tools & License', 'Data Sharing', 'Library Paths']) {
            body.scrollTop = 250;
            fireEvent.click(within(nav).getByRole('button', { name }));
            await waitFor(() => expect(body.scrollTop).toBe(0));
        }
    });

    it('onboarding: Next and Back both open the step at the top', async () => {
        const { container } = render(<ConfigWizard {...noop} isOnboarding={true} />);
        await screen.findByRole('heading', { level: 2, name: 'Setup Wizard' });
        const body = getBody(container);

        body.scrollTop = 302;
        fireEvent.click(screen.getByRole('button', { name: /next/i }));
        await waitFor(() => expect(screen.getByLabelText(/^Step 2: Tools \(current\)/)).toBeInTheDocument());
        expect(body.scrollTop).toBe(0);

        body.scrollTop = 180;
        fireEvent.click(screen.getByRole('button', { name: /back/i }));
        await waitFor(() => expect(screen.getByLabelText(/^Step 1: Paths \(current\)/)).toBeInTheDocument());
        expect(body.scrollTop).toBe(0);
    });

    it('does not move the scroll position when the step has not changed', async () => {
        const { container } = render(<ConfigWizard {...noop} isOnboarding={false} />);
        await screen.findByRole('navigation', { name: /settings sections/i });
        const body = getBody(container);

        body.scrollTop = 120;
        fireEvent.change(await screen.findByLabelText('Movies Library'), { target: { value: '/other' } });
        expect(body.scrollTop).toBe(120);
    });

    it('a deep link lands on its anchor and is not reset to the top', async () => {
        const scrollIntoView = vi.fn(function (this: Element) {
            // Stand in for the browser: scrolling the anchor into view moves the pane.
            (this.closest('.wizard-body') as HTMLElement).scrollTop = 240;
        });
        const originalScrollIntoView = Element.prototype.scrollIntoView;
        Element.prototype.scrollIntoView = scrollIntoView;
        onTestFinished(() => {
            Element.prototype.scrollIntoView = originalScrollIntoView;
        });
        const { container } = render(<ConfigWizard {...noop} isOnboarding={false} initialSection="gpu" />);
        await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
        const anchor = document.getElementById('setting-gpu-acceleration');
        expect(scrollIntoView.mock.contexts[0]).toBe(anchor);
        expect(getBody(container).scrollTop).toBe(240);

        // The anchor is consumed once: a later section switch resets to the top again.
        const nav = screen.getByRole('navigation', { name: /settings sections/i });
        fireEvent.click(within(nav).getByRole('button', { name: 'Library Paths' }));
        await waitFor(() => expect(getBody(container).scrollTop).toBe(0));
    });
});

describe('ConfigWizard: TV naming convention', () => {
    async function selectNaming(label: string) {
        fireEvent.click(screen.getByLabelText('Naming Convention'));
        fireEvent.click(await screen.findByRole('option', { name: label }));
    }

    it('choosing Custom from a preset reveals the editable format fields', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);
        await screen.findByLabelText('Naming Convention');
        expect(screen.queryByLabelText('Season Folder Format')).not.toBeInTheDocument();

        await selectNaming('Custom');

        expect(await screen.findByLabelText('Season Folder Format')).toHaveValue('Season {season:02d}');
        expect(screen.getByLabelText('Episode Filename Format')).toBeInTheDocument();
        expect(screen.getByLabelText('Naming Convention')).toHaveTextContent('Custom');
    });

    it('stays on Custom while a preset-equal value is typed, and a preset pick leaves Custom', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);
        await screen.findByLabelText('Naming Convention');
        await selectNaming('Custom');

        // Typing a value that happens to equal a preset must not yank the fields away.
        fireEvent.change(await screen.findByLabelText('Season Folder Format'), {
            target: { value: 'Season {season:d}' },
        });
        expect(screen.getByLabelText('Season Folder Format')).toBeInTheDocument();

        await selectNaming('Minimal (S01 / Show - S01E01)');
        expect(screen.queryByLabelText('Season Folder Format')).not.toBeInTheDocument();
    });

    it('shows the fields for a saved custom episode format even when the season folder is a preset', async () => {
        mockApi({ naming_season_format: 'Season {season:02d}', naming_episode_format: '{show} {season}x{episode:02d}' });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);

        expect(await screen.findByLabelText('Episode Filename Format')).toHaveValue('{show} {season}x{episode:02d}');
    });

    it('previews {episode_title} and lists it as a placeholder (#826)', async () => {
        mockApi({
            naming_season_format: 'Season {season:02d}',
            naming_episode_format: '{show} - S{season:02d}E{episode:02d} - {episode_title}',
        });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);

        await screen.findByLabelText('Episode Filename Format');
        expect(screen.getByText(/Preview: TV\/Season 01\/Breaking Bad - S01E05 - Gray Matter\.mkv/)).toBeInTheDocument();
        expect(screen.getByText(/Placeholders:.*\{episode_title\}/)).toBeInTheDocument();
    });

    it('previews the default episode format unchanged', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);

        await screen.findByLabelText('Naming Convention');
        expect(screen.getByText(/Preview: TV\/Season 01\/Breaking Bad - S01E05\.mkv/)).toBeInTheDocument();
    });

    it('previews {year} and {tmdb_id} in the episode format', async () => {
        mockApi({
            naming_season_format: 'Season {season:02d}',
            naming_episode_format: '{show} ({year}) {{tmdb-{tmdb_id}}} S{season}E{episode}',
        });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);

        await screen.findByLabelText('Episode Filename Format');
        expect(screen.getByText(/Breaking Bad \(2008\) \{tmdb-1396\} S1E5\.mkv/)).toBeInTheDocument();
    });

    it.each([
        ['Season {season}', 'Season 1'],
        ['Season {season:d}', 'Season 1'],
        ['Season {season:02d}', 'Season 01'],
        ['S{season:03d}', 'S001'],
    ])('previews the season folder format %s as %s (#994)', async (seasonFormat, expected) => {
        mockApi({
            naming_season_format: seasonFormat,
            naming_episode_format: '{show} - S{season:02d}E{episode:02d}',
        });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);

        await screen.findByLabelText('Naming Convention');
        expect(screen.getByText(`Preview: TV/${expected}/Breaking Bad - S01E05.mkv`)).toBeInTheDocument();
    });

    it.each([
        '{show} Season {season}',
        'Season {}',
        'Season {0}',
        'Season {season',
        'Season {season:>3}',
    ])('previews the fallback folder for %s, which the organizer cannot render (#994)', async (seasonFormat) => {
        // format_season_folder only knows {season}; a format it cannot render falls back to "Season 01".
        mockApi({
            naming_season_format: seasonFormat,
            naming_episode_format: '{show} - S{season:02d}E{episode:02d}',
        });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);

        await screen.findByLabelText('Season Folder Format');
        expect(screen.getByText('Preview: TV/Season 01/Breaking Bad - S01E05.mkv')).toBeInTheDocument();
    });
});

describe('ConfigWizard: TheTVDB key copy', () => {
    it('says the built-in key is in use only when a key is configured', async () => {
        mockApi({ tvdb_configured: true });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="metadata" />);
        expect(await screen.findByText('Built-in key in use.')).toBeInTheDocument();
        expect(screen.queryByText(/No TheTVDB key is configured/)).not.toBeInTheDocument();
        expect(screen.getByRole('link', { name: 'Episode data: TheTVDB' })).toBeInTheDocument();
    });

    it('explains how to add a key when none is configured', async () => {
        mockApi({ tvdb_configured: false });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="metadata" />);
        expect(await screen.findByText(/No TheTVDB key is configured/)).toBeInTheDocument();
        expect(screen.getByText(/TVDB_API_KEY/)).toBeInTheDocument();
        expect(screen.queryByText(/A key is built in/)).not.toBeInTheDocument();
        expect(screen.getByRole('link', { name: 'Episode data: TheTVDB' })).toBeInTheDocument();
    });

    // #959: a saved override could not be removed, so "use the built-in key"
    // silently kept using the user's key.
    it('removes a saved key override and falls back to the built-in key', async () => {
        mockApi({ tvdb_api_key: '***', tvdb_configured: true });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="metadata" />);
        const remove = await screen.findByRole('button', { name: 'Remove saved key' });
        expect(screen.queryByText('Built-in key in use.')).not.toBeInTheDocument();

        fireEvent.click(remove);

        expect(await screen.findByText('Built-in key in use.')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Remove saved key' })).not.toBeInTheDocument();
        const calls = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls;
        expect(
            calls.some(([url, init]) => url === '/api/config/tvdb-api-key' && init?.method === 'DELETE'),
        ).toBe(true);
    });

    it('after removing the only key, explains how to add one', async () => {
        mockApi({ tvdb_api_key: '***', tvdb_configured: false });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="metadata" />);
        fireEvent.click(await screen.findByRole('button', { name: 'Remove saved key' }));

        expect(await screen.findByText(/No TheTVDB key is configured/)).toBeInTheDocument();
        expect(screen.queryByText('Built-in key in use.')).not.toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Remove saved key' })).not.toBeInTheDocument();
        expect(screen.getByLabelText(/API Key override/)).toHaveValue('');
    });

    it('offers no remove button when no override is saved', async () => {
        mockApi({ tvdb_api_key: '', tvdb_configured: true });
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="metadata" />);
        expect(await screen.findByText('Built-in key in use.')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Remove saved key' })).not.toBeInTheDocument();
    });
});

describe('ConfigWizard: closing with unsaved edits (#711)', () => {
    async function openSettings(isOnboarding = false) {
        const onClose = vi.fn();
        const utils = render(<ConfigWizard onClose={onClose} onComplete={vi.fn()} isOnboarding={isOnboarding} />);
        const staging = await screen.findByLabelText('Staging Directory');
        // Wait for the loaded config to land so the baseline is the server value.
        await waitFor(() => expect(staging).toHaveValue('/staging'));
        return { onClose, staging, ...utils };
    }
    const backdrop = () => screen.getByRole('dialog', { name: /settings|setup wizard/i });

    it('Escape closes at once when nothing has changed', async () => {
        const { onClose } = await openSettings();
        fireEvent.keyDown(document, { key: 'Escape' });
        expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('an outside click closes at once when nothing has changed', async () => {
        const { onClose } = await openSettings();
        fireEvent.click(backdrop());
        expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('does not count merely opening a section as an edit', async () => {
        const { onClose } = await openSettings();
        const nav = screen.getByRole('navigation', { name: /settings sections/i });
        fireEvent.click(within(nav).getByRole('button', { name: 'Tools & License' }));
        // Entering Tools runs auto-detection; wait for it to settle.
        await waitFor(() =>
            expect(
                (fetch as unknown as Mock).mock.calls.some((c) => String(c[0]).includes('/api/detect-tools')),
            ).toBe(true),
        );
        fireEvent.keyDown(document, { key: 'Escape' });
        expect(onClose).toHaveBeenCalledTimes(1);
    });

    it.each([
        ['Escape', () => fireEvent.keyDown(document, { key: 'Escape' })],
        ['the backdrop', () => fireEvent.click(backdrop())],
        ['the close button', () => fireEvent.click(screen.getByRole('button', { name: 'Close settings' }))],
    ])('asks before discarding when %s is used with unsaved edits', async (_name, dismiss) => {
        const { onClose, staging } = await openSettings();
        fireEvent.change(staging, { target: { value: '/elsewhere' } });
        dismiss();

        expect(onClose).not.toHaveBeenCalled();
        const confirm = await screen.findByRole('dialog', { name: /discard unsaved changes/i });
        expect(within(confirm).getByRole('button', { name: 'Keep editing' })).toHaveFocus();
    });

    it('Keep editing dismisses the prompt and preserves the edit', async () => {
        const { onClose, staging } = await openSettings();
        fireEvent.change(staging, { target: { value: '/elsewhere' } });
        fireEvent.click(backdrop());
        fireEvent.click(await screen.findByRole('button', { name: 'Keep editing' }));

        await waitFor(() =>
            expect(screen.queryByRole('dialog', { name: /discard unsaved changes/i })).not.toBeInTheDocument(),
        );
        expect(onClose).not.toHaveBeenCalled();
        expect(screen.getByLabelText('Staging Directory')).toHaveValue('/elsewhere');
    });

    it('Escape on the prompt keeps editing rather than closing Settings', async () => {
        const { onClose, staging } = await openSettings();
        fireEvent.change(staging, { target: { value: '/elsewhere' } });
        fireEvent.keyDown(document, { key: 'Escape' });
        await screen.findByRole('dialog', { name: /discard unsaved changes/i });

        fireEvent.keyDown(document, { key: 'Escape' });
        await waitFor(() =>
            expect(screen.queryByRole('dialog', { name: /discard unsaved changes/i })).not.toBeInTheDocument(),
        );
        expect(onClose).not.toHaveBeenCalled();
    });

    it('Discard closes Settings', async () => {
        const { onClose, staging } = await openSettings();
        fireEvent.change(staging, { target: { value: '/elsewhere' } });
        fireEvent.keyDown(document, { key: 'Escape' });
        fireEvent.click(await screen.findByRole('button', { name: 'Discard' }));
        expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('reverting an edit by hand makes the form clean again', async () => {
        const { onClose, staging } = await openSettings();
        fireEvent.change(staging, { target: { value: '/elsewhere' } });
        fireEvent.change(staging, { target: { value: '/staging' } });
        fireEvent.keyDown(document, { key: 'Escape' });
        expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('the first-run wizard ignores Escape and outside clicks, even with edits', async () => {
        const { onClose, staging } = await openSettings(true);
        fireEvent.keyDown(document, { key: 'Escape' });
        fireEvent.click(backdrop());
        fireEvent.change(staging, { target: { value: '/elsewhere' } });
        fireEvent.keyDown(document, { key: 'Escape' });
        fireEvent.click(backdrop());
        expect(onClose).not.toHaveBeenCalled();
        expect(screen.queryByRole('dialog', { name: /discard unsaved changes/i })).not.toBeInTheDocument();
    });
});

describe('ConfigWizard: AI provider and key are reachable per feature (#546)', () => {
    async function openAi(overrides: Record<string, unknown>) {
        mockApi(overrides);
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="sharing" />);
        fireEvent.click(await screen.findByText('AI assistance'));
    }

    it('shows provider and key when only episode matching is enabled', async () => {
        await openAi({ ai_episode_matching_enabled: true, ai_identification_enabled: false });
        expect(await screen.findByLabelText('AI Provider')).toBeInTheDocument();
        expect(screen.getByLabelText(/Anthropic API Key/i)).toBeInTheDocument();
    });

    it('lets a user turn on episode matching without enabling title resolution first', async () => {
        await openAi({});
        expect(screen.queryByLabelText('AI Provider')).not.toBeInTheDocument();
        fireEvent.click(await screen.findByRole('checkbox', { name: /AI-Powered Episode Matching/i }));
        expect(await screen.findByLabelText('AI Provider')).toBeInTheDocument();
    });

    it('hides provider and key when neither feature is on', async () => {
        await openAi({});
        await screen.findByRole('checkbox', { name: /AI-Powered Episode Matching/i });
        expect(screen.queryByLabelText('AI Provider')).not.toBeInTheDocument();
    });

    it('keeps the provider fields while at least one feature stays on', async () => {
        await openAi({ ai_identification_enabled: true, ai_episode_matching_enabled: true });
        fireEvent.click(await screen.findByRole('checkbox', { name: /AI-Powered Title Resolution/i }));
        expect(screen.getByLabelText('AI Provider')).toBeInTheDocument();
    });

    it('names both consumers in the key hint', async () => {
        await openAi({ ai_episode_matching_enabled: true });
        expect(await screen.findByText(/title resolution.*episode matching/i)).toBeInTheDocument();
    });
});

describe('ConfigWizard: settings export/import (#731)', () => {
    it('adds an Import & Export section to settings mode only', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        fireEvent.click(within(nav).getByRole('button', { name: 'Import & Export' }));
        expect(await screen.findByRole('button', { name: 'Download settings file' })).toBeInTheDocument();
        expect(screen.getByLabelText('Choose a settings file')).toBeInTheDocument();
    });

    it('keeps the onboarding stepper at five steps', async () => {
        render(<ConfigWizard {...noop} />);
        expect(await screen.findByLabelText(/^Step 5:/)).toBeInTheDocument();
        expect(screen.queryByLabelText(/^Step 6:/)).not.toBeInTheDocument();
    });

    it('offers import, not export, on the first onboarding step', async () => {
        render(<ConfigWizard {...noop} />);
        fireEvent.click(await screen.findByRole('button', { name: 'Restoring from another install? Import a settings file' }));
        expect(screen.getByLabelText('Choose a settings file')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Download settings file' })).not.toBeInTheDocument();
    });

    it('reloads the form from the server after an import is applied', async () => {
        let tvPath = '/tv';
        const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
            const url = typeof input === 'string' ? input : input.toString();
            const body = (() => {
                if (url === '/api/config/import/preview')
                    return {
                        schema_version: 1, engram_version: '0.41.0', includes_secrets: false, warnings: [], unknown: [],
                        fields: [{
                            key: 'library_tv_path', status: 'change', current: '/tv', incoming: '/imported/tv',
                            secret: false, path_missing: false, path_unchecked: false, needs_review: false, error: null, selected: true,
                        }],
                    };
                if (url === '/api/config/import/apply') {
                    tvPath = '/imported/tv';
                    return { applied: ['library_tv_path'] };
                }
                if (url === '/api/config' && !init?.method)
                    return { setup_complete: true, staging_path: '/staging', library_movies_path: '/movies', library_tv_path: tvPath };
                return {};
            })();
            return Promise.resolve({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) });
        });
        vi.stubGlobal('fetch', fetchMock);

        render(<ConfigWizard {...noop} isOnboarding={false} />);
        expect(await screen.findByDisplayValue('/tv')).toBeInTheDocument();
        fireEvent.click(within(screen.getByRole('navigation', { name: /settings sections/i })).getByRole('button', { name: 'Import & Export' }));
        const file = new File([JSON.stringify({ format: 'engram-settings', settings: { library_tv_path: '/imported/tv' } })], 's.json');
        fireEvent.change(await screen.findByLabelText('Choose a settings file'), { target: { files: [file] } });
        fireEvent.click(await screen.findByRole('button', { name: 'Apply 1 setting' }));

        fireEvent.click(within(screen.getByRole('navigation', { name: /settings sections/i })).getByRole('button', { name: 'Library Paths' }));
        expect(await screen.findByDisplayValue('/imported/tv')).toBeInTheDocument();
    });
});

describe('ConfigWizard: restart prompt (#722)', () => {
    const PUT_NEEDS_RESTART = {
        status: 'updated',
        restart_required: ['max_concurrent_matches'],
        restart_required_labels: ['Concurrent matches'],
    };

    async function saveInSettings() {
        const onComplete = vi.fn();
        render(<ConfigWizard {...noop} onComplete={onComplete} isOnboarding={false} />);
        fireEvent.click(await screen.findByRole('button', { name: 'Save Changes' }));
        return onComplete;
    }

    const restartPosts = () =>
        (fetch as unknown as Mock).mock.calls.filter(
            (c) => c[1]?.method === 'POST' && String(c[0]).endsWith('/api/restart'),
        );

    it('offers Restart now instead of closing when a startup-only setting changed', async () => {
        mockApi({}, { putResponse: PUT_NEEDS_RESTART });
        const onComplete = await saveInSettings();

        const prompt = await screen.findByTestId('restart-prompt');
        expect(prompt).toHaveTextContent('Concurrent matches');
        expect(await screen.findByRole('button', { name: 'Restart now' })).toBeEnabled();
        expect(onComplete).not.toHaveBeenCalled();
        // Never restarts on its own: no POST until the user clicks.
        expect(restartPosts()).toHaveLength(0);
    });

    it('Later closes the settings without restarting', async () => {
        mockApi({}, { putResponse: PUT_NEEDS_RESTART });
        const onComplete = await saveInSettings();
        await screen.findByRole('button', { name: 'Restart now' });
        fireEvent.click(screen.getByRole('button', { name: 'Later' }));
        expect(onComplete).toHaveBeenCalled();
        expect(restartPosts()).toHaveLength(0);
    });

    it('disables Restart now with a reason while a job is active', async () => {
        mockApi(
            {},
            {
                putResponse: PUT_NEEDS_RESTART,
                restartStatus: { mode: 'packaged', can_restart: true, hint: '', active_jobs: true },
            },
        );
        await saveInSettings();
        expect(await screen.findByRole('button', { name: 'Restart now' })).toBeDisabled();
        expect(screen.getByText(/disc operation is in progress/i)).toBeInTheDocument();
    });

    it('shows instructions, not a button, on a source or Docker run', async () => {
        mockApi(
            {},
            {
                putResponse: PUT_NEEDS_RESTART,
                restartStatus: {
                    mode: 'source',
                    can_restart: false,
                    hint: 'Stop and start the backend (uvicorn) to apply this.',
                    active_jobs: false,
                },
            },
        );
        await saveInSettings();
        expect(await screen.findByTestId('restart-instructions')).toHaveTextContent('Stop and start');
        expect(screen.queryByRole('button', { name: 'Restart now' })).not.toBeInTheDocument();
    });

    it('closes as before when nothing needing a restart changed', async () => {
        const onComplete = await saveInSettings();
        await waitFor(() => expect(onComplete).toHaveBeenCalled());
        expect(screen.queryByTestId('restart-prompt')).not.toBeInTheDocument();
    });

    it('POSTs /api/restart only when Restart now is clicked', async () => {
        mockApi({}, { putResponse: PUT_NEEDS_RESTART });
        await saveInSettings();
        fireEvent.click(await screen.findByRole('button', { name: 'Restart now' }));
        await waitFor(() => expect(restartPosts()).toHaveLength(1));
    });
});

describe('ConfigWizard: OpenSubtitles login test (#723)', () => {
    async function openSubtitlesSection() {
        render(<ConfigWizard {...noop} isOnboarding={false} />);
        const nav = await screen.findByRole('navigation', { name: /settings sections/i });
        const button = within(nav)
            .getAllByRole('button')
            .find((b) => /metadata|subtitle/i.test(b.textContent ?? ''));
        fireEvent.click(button!);
    }

    function fillCredentials() {
        const field = (id: string) => document.getElementById(id) as HTMLInputElement;
        fireEvent.change(field('osApiKey'), { target: { value: 'k' } });
        fireEvent.change(field('osUsername'), { target: { value: 'u' } });
        fireEvent.change(field('osPassword'), { target: { value: 'p' } });
    }

    it('disables Test login until a key, username and password are entered', async () => {
        await openSubtitlesSection();
        const test = await screen.findByRole('button', { name: 'Test login' });
        expect(test).toBeDisabled();
        fillCredentials();
        expect(test).toBeEnabled();
    });

    it('reports the remaining downloads on success', async () => {
        await openSubtitlesSection();
        await screen.findByRole('button', { name: 'Test login' });
        fillCredentials();
        fireEvent.click(screen.getByRole('button', { name: 'Test login' }));
        expect(await screen.findByText(/17 downloads left today/)).toBeInTheDocument();
    });

    it('shows the specific failure and clears it when a field changes', async () => {
        mockApi({}, { osResult: { valid: false, error: 'OpenSubtitles rejected the API key.' } });
        await openSubtitlesSection();
        await screen.findByRole('button', { name: 'Test login' });
        fillCredentials();
        fireEvent.click(screen.getByRole('button', { name: 'Test login' }));
        expect(await screen.findByText(/rejected the API key/)).toBeInTheDocument();
        fireEvent.change(document.getElementById('osPassword') as HTMLInputElement, { target: { value: 'pp' } });
        expect(screen.queryByText(/rejected the API key/)).not.toBeInTheDocument();
    });
});

describe('ConfigWizard: first-run Preferences step (#726)', () => {
    async function goToPreferences() {
        mockApi({ tmdb_api_key: '***' });
        render(<ConfigWizard {...noop} isOnboarding={true} />);
        for (const heading of ['Tools & License', 'TMDB Read Access Token', 'Data Sharing', 'Preferences']) {
            fireEvent.click(await screen.findByRole('button', { name: /^Next/ }));
            await screen.findByRole('heading', { level: 3, name: heading });
        }
    }

    it('asks only the library-dependent choices and points to Settings for the rest', async () => {
        await goToPreferences();

        expect(screen.getByText(/recommended defaults/i)).toBeInTheDocument();
        expect(screen.getByLabelText('Naming Convention')).toBeInTheDocument();
        expect(screen.getByLabelText('Extras Handling')).toBeInTheDocument();
        // The tuning knobs are not asked on first run...
        expect(screen.queryByText('Max Concurrent Matches')).not.toBeInTheDocument();
        expect(screen.queryByText('GPU Acceleration')).not.toBeInTheDocument();
        expect(screen.queryByText(/Maintenance & watchdog/)).not.toBeInTheDocument();
        expect(screen.queryByText('Minimum Title Length (seconds)')).not.toBeInTheDocument();
    });

    it('still sends every default unchanged when setup completes', async () => {
        await goToPreferences();
        fireEvent.click(screen.getByRole('button', { name: 'Complete Setup' }));
        await waitFor(() => expect(noop.onComplete).toHaveBeenCalled());
        const put = (fetch as unknown as Mock).mock.calls.find((c) => c[1]?.method === 'PUT');
        const body = JSON.parse(put![1].body);
        expect(body).toMatchObject({
            max_concurrent_matches: 2,
            enable_background_pretranscription: true,
            pretranscribe_full_file: false,
            conflict_resolution_default: 'ask',
            episode_ordering_preference: 'aired',
            staging_cleanup_policy: 'on_success',
            extras_policy: 'keep',
            keep_extra_names: false,
            watchdog_enabled: true,
            always_review: false,
            naming_season_format: 'Season {season:02d}',
            naming_episode_format: '{show} - S{season:02d}E{episode:02d}',
        });
    });

    it('keeps every one of those options reachable in Settings', async () => {
        render(<ConfigWizard {...noop} isOnboarding={false} initialSection="preferences" />);
        expect(await screen.findByText('Max Concurrent Matches')).toBeInTheDocument();
        expect(screen.getByLabelText('Extras Handling')).toBeInTheDocument();
        expect(screen.getByLabelText('Naming Convention')).toBeInTheDocument();
        expect(screen.getByText(/Maintenance & watchdog/)).toBeInTheDocument();
    });
});
