import '@testing-library/jest-dom';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { Inspector } from './Inspector';
import type { DiscTitle } from '../../types';
import type { LLMFeedback } from './llmFeedback';
import type { RosterEpisode } from './types';

vi.mock('sonner', () => ({
    toast: { success: vi.fn(), error: vi.fn() },
}));

function makeTitle(overrides: Partial<DiscTitle> = {}): DiscTitle {
    return {
        id: 1,
        job_id: 1,
        title_index: 1,
        duration_seconds: 1320,
        file_size_bytes: 1_000_000,
        chapter_count: 5,
        is_selected: true,
        output_filename: null,
        matched_episode: null,
        match_confidence: 0,
        state: 'review',
        ...overrides,
    };
}

function renderInspector(props: {
    title?: DiscTitle;
    llmFeedback?: LLMFeedback | null;
    isLlmMatching?: boolean;
    aiEpisodeMatchingEnabled?: boolean;
    aiProviderConfigured?: boolean;
    season?: number;
    selection?: string;
    episodes?: RosterEpisode[];
    holders?: Map<string, number[]>;
    onAssign?: (code: string) => void;
    onTryLLMMatch?: (titleId: number, force?: boolean) => void;
} = {}) {
    return render(
        <Inspector
            title={props.title ?? makeTitle()}
            candidates={[]}
            suggestion={null}
            selection={props.selection}
            action={undefined}
            episodes={props.episodes ?? []}
            season={props.season ?? 1}
            coverage={{}}
            holders={props.holders ?? new Map()}
            titleIndexById={{ 1: 1, 2: 2 }}
            isRematching={false}
            aiEpisodeMatchingEnabled={props.aiEpisodeMatchingEnabled ?? true}
            aiProviderConfigured={props.aiProviderConfigured ?? true}
            llmFeedback={props.llmFeedback ?? null}
            isLlmMatching={props.isLlmMatching ?? false}
            onAssign={props.onAssign ?? vi.fn()}
            onAction={vi.fn()}
            onRematch={vi.fn()}
            onDeepRematch={vi.fn()}
            onTryLLMMatch={props.onTryLLMMatch ?? vi.fn()}
            onAcceptLLMSuggestion={vi.fn()}
        />,
    );
}

describe('Inspector — AI match feedback', () => {
    it('shows a notice when llmFeedback is set and there is no suggestion', () => {
        renderInspector({ llmFeedback: { tone: 'warn', text: 'No confident AI match found.' } });
        expect(screen.getByText(/No confident AI match found\./)).toBeInTheDocument();
    });

    it('shows no notice when there is no feedback', () => {
        renderInspector({ llmFeedback: null });
        expect(screen.queryByText(/No confident AI match found\./)).not.toBeInTheDocument();
    });

    it('disables the button and shows Matching… while in flight', () => {
        renderInspector({ isLlmMatching: true });
        const btn = screen.getByRole('button', { name: /matching/i });
        expect(btn).toBeDisabled();
    });

    it('shows the default Try AI match label when idle', () => {
        renderInspector({ isLlmMatching: false });
        expect(screen.getByRole('button', { name: /try ai match/i })).toBeInTheDocument();
    });

    it('disables the button when no AI key is configured', () => {
        renderInspector({ aiProviderConfigured: false });
        const btn = screen.getByRole('button', { name: /try ai match/i });
        expect(btn).toBeDisabled();
        expect(btn).toHaveAttribute('title', expect.stringMatching(/ai is not set up/i));
    });

    it('enables the button when matching is on and a key is set', () => {
        renderInspector({ aiProviderConfigured: true, isLlmMatching: false });
        expect(screen.getByRole('button', { name: /try ai match/i })).toBeEnabled();
    });

    it('keeps the previous suggestion visible alongside retry feedback', () => {
        const title = makeTitle({
            match_details: JSON.stringify({
                llm_suggestion: { episode: 3, confidence: 0.9, reasoning: 'ok', runner_up: null },
            }),
        });
        renderInspector({
            title,
            llmFeedback: { tone: 'warn', text: 'No confident AI match found.' },
        });
        expect(screen.getByText(/Suggested:/)).toBeInTheDocument();
        expect(screen.getByText(/No confident AI match found\./)).toBeInTheDocument();
    });

    it('offers a fresh attempt when a suggestion already exists', () => {
        const onTryLLMMatch = vi.fn();
        renderInspector({
            title: makeTitle({ match_details: JSON.stringify({ llm_suggestion: {
                episode: 3, confidence: 0.9, reasoning: 'Cargo.', runner_up: null, model: 'previous-model',
            } }) }),
            onTryLLMMatch,
        });
        expect(screen.getByText('Requested model: previous-model')).toBeInTheDocument();
        const button = screen.getByRole('button', { name: /try ai again/i });
        expect(button).toHaveAttribute('title', 'Run again using the current AI settings');
        fireEvent.click(button);
        expect(onTryLLMMatch).toHaveBeenCalledWith(1, true);
    });

    it('disables acceptance of the previous suggestion during a retry', () => {
        renderInspector({
            title: makeTitle({ match_details: JSON.stringify({ llm_suggestion: {
                episode: 3, confidence: 0.9, reasoning: 'Cargo.', runner_up: null,
            } }) }),
            isLlmMatching: true,
        });
        expect(screen.getByRole('button', { name: /accept ai suggestion/i })).toBeDisabled();
        expect(screen.getByRole('button', { name: /matching/i })).toBeDisabled();
    });
});

describe('Inspector — manual dropdown season (#370)', () => {
    it('generates fallback episode codes for the provided season, not S01', () => {
        renderInspector({ season: 3 });
        expect(screen.getByRole('option', { name: 'S03E01' })).toBeInTheDocument();
        expect(screen.queryByRole('option', { name: 'S01E01' })).not.toBeInTheDocument();
    });

    it('defaults to season 1 codes when season is 1', () => {
        renderInspector({ season: 1 });
        expect(screen.getByRole('option', { name: 'S01E01' })).toBeInTheDocument();
    });
});

describe('Inspector: organize failure (#563)', () => {
    const permissionError = "[Errno 13] Permission denied: '/library/tv'";

    it('shows the real cause when a file could not be moved', () => {
        renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({
                    error: 'organize_failed',
                    message: permissionError,
                }),
            }),
        });
        expect(
            screen.getByText((content) => content.includes(permissionError)),
        ).toBeInTheDocument();
    });

    it('badges the track as a save failure, not as needing review', () => {
        renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({
                    error: 'organize_failed',
                    message: permissionError,
                }),
            }),
        });
        expect(screen.getByText('Save failed')).toBeInTheDocument();
        expect(screen.queryByText('Needs review')).not.toBeInTheDocument();
    });

    it('leaves an ordinary unmatched track alone', () => {
        renderInspector({ title: makeTitle() });
        expect(screen.queryByText('Save failed')).not.toBeInTheDocument();
        expect(screen.getByText('Needs review')).toBeInTheDocument();
    });
});

describe('Inspector — external player controls', () => {
    // Behaviour of the controls themselves is covered in PlayerControls.test.tsx;
    // this only pins that the TV inspector still mounts them.
    it('renders the controls when the track has a ripped file', () => {
        renderInspector({
            title: makeTitle({ output_filename: 'C:\\staging\\title_01.mkv' }),
        });

        expect(screen.getByRole('link', { name: /open in player/i })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: /copy stream url/i })).toBeInTheDocument();
    });

    it('hides the controls when the track has no file at all', () => {
        renderInspector({
            title: makeTitle({ output_filename: null, organized_to: null }),
        });

        expect(screen.queryByRole('link', { name: /open in player/i })).not.toBeInTheDocument();
    });
});

describe('Inspector: review reason notice', () => {
    it('shows why the matcher could not match the track', () => {
        const message =
            'Only 1 reference subtitle is available for this season, too few to tell its episodes apart, so this track could not be matched by its dialogue. Assign the episode by hand.';
        renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({ error: 'references_unreadable', message }),
            }),
        });
        expect(
            screen.getByText((content) => content.includes('too few to tell its episodes apart')),
        ).toBeInTheDocument();
    });

    it('shows the multi-episode explanation', () => {
        const message = 'This track appears to contain 3 episodes (S01E01, S01E02, S01E03).';
        renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({ error: 'multi_episode_detected', message }),
            }),
        });
        expect(
            screen.getByText((content) => content.includes('appears to contain 3 episodes')),
        ).toBeInTheDocument();
    });

    it('shows why a half-hour-numbered match was held', () => {
        const message =
            'The reference subtitles for this season are numbered differently from TMDB (usually by broadcast half-hour instead of by segment), so S02E06 may name the wrong episode. Check it and assign the TMDB episode(s) this track holds.';
        renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({ error: 'numbering_divergent', message }),
            }),
        });
        expect(
            screen.getByText((content) => content.includes('numbered differently from TMDB')),
        ).toBeInTheDocument();
    });

    it('shows both candidates when TheDiscDB contradicts the audio match', () => {
        const message =
            'The audio match says S01E01 (81% confidence), but TheDiscDB lists this track on this disc as S01E09 (The Monster You Created). Check which episode it is before assigning it.';
        renderInspector({
            title: makeTitle({
                matched_episode: 'S01E01',
                match_details: JSON.stringify({ error: 'discdb_disagreement', message }),
            }),
        });
        expect(
            screen.getByText((content) => content.includes('TheDiscDB lists this track on this disc as S01E09')),
        ).toBeInTheDocument();
    });

    it('shows why a non-English track was not matched', () => {
        const message =
            "This track's only audio is Japanese, and Engram matches episodes by English dialogue, so it could not be matched automatically. Assign the episode by hand.";
        renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({
                    error: 'audio_language_unsupported',
                    audio_languages: ['ja'],
                    message,
                }),
            }),
        });
        expect(
            screen.getByText((content) => content.includes('only audio is Japanese')),
        ).toBeInTheDocument();
    });

    it('names the language a track was matched in', () => {
        renderInspector({
            title: makeTitle({ match_details: JSON.stringify({ match_language: 'de' }) }),
        });
        expect(
            screen.getByText((content) => content.includes('matched in German')),
        ).toBeInTheDocument();
    });

    it('says nothing about English, the default', () => {
        renderInspector({
            title: makeTitle({ match_details: JSON.stringify({ match_language: 'en' }) }),
        });
        expect(screen.queryByText((content) => content.includes('matched in'))).toBeNull();
    });

    it('explains why a confident Japanese match is held', () => {
        renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({ match_language: 'ja', uncalibrated_language: 'ja' }),
            }),
        });
        expect(
            screen.getByText((content) => content.includes('Matched in Japanese. Matches')),
        ).toBeInTheDocument();
    });

    it('adds no notice when there is no message to show', () => {
        const plain = renderInspector({ title: makeTitle() });
        const baseline = plain.container.querySelectorAll('[data-testid="sv-notice"]').length;
        plain.unmount();
        const withCodeOnly = renderInspector({
            title: makeTitle({ match_details: JSON.stringify({ error: 'references_unreadable' }) }),
        });
        expect(withCodeOnly.container.querySelectorAll('[data-testid="sv-notice"]').length).toBe(
            baseline,
        );
    });

    it('does not repeat the file-exists message', () => {
        const message = 'S01E02 is already organized by another track on this disc.';
        renderInspector({
            title: makeTitle({ match_details: JSON.stringify({ error: 'file_exists', message }) }),
        });
        expect(screen.getAllByText((content) => content.includes(message))).toHaveLength(1);
    });

    it('leaves damaged-rip messages to the damaged track notice', () => {
        const plain = renderInspector({ title: makeTitle() });
        const baseline = plain.container.querySelectorAll('[data-testid="sv-notice"]').length;
        plain.unmount();
        const damaged = renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({
                    error: 'incomplete_rip',
                    message: 'The rip of this track stopped early.',
                }),
            }),
        });
        expect(damaged.container.querySelectorAll('[data-testid="sv-notice"]').length).toBe(
            baseline,
        );
    });

    it('does not show raw matching failure text', () => {
        renderInspector({
            title: makeTitle({
                match_details: JSON.stringify({
                    error: 'matching_task_failed',
                    message: 'list index out of range',
                }),
            }),
        });
        expect(
            screen.queryByText((content) => content.includes('list index out of range')),
        ).not.toBeInTheDocument();
    });
});

describe('Inspector: manual multi-episode assignment (#830)', () => {
    const roster: RosterEpisode[] = [1, 2, 3, 4].map((n) => ({
        episode_code: `S01E0${n}`,
        episode_number: n,
        name: `Part ${n}`,
    }));
    const manual = () => screen.getByRole('combobox', { name: /manual episode/i });
    const alsoCovers = () => screen.getByRole('combobox', { name: /also covers/i });

    it('offers no "also covers" until an episode is picked', () => {
        renderInspector({ episodes: roster });
        expect(screen.queryByRole('combobox', { name: /also covers/i })).not.toBeInTheDocument();
    });

    it('shows a combined selection in both pickers instead of a blank', () => {
        renderInspector({ episodes: roster, selection: 'S01E01-E02' });
        expect(manual()).toHaveValue('S01E01');
        expect(alsoCovers()).toHaveValue('2');
    });

    it('extends a single pick into a canonical range', () => {
        const onAssign = vi.fn();
        renderInspector({ episodes: roster, selection: 'S01E01', onAssign });
        expect(alsoCovers()).toHaveValue('');
        fireEvent.change(alsoCovers(), { target: { value: '3' } });
        expect(onAssign).toHaveBeenCalledWith('S01E01-E03');
    });

    it('only offers later episodes, so a range can never run backwards', () => {
        renderInspector({ episodes: roster, selection: 'S01E02' });
        const values = Array.from(alsoCovers().querySelectorAll('option')).map((o) => o.value);
        expect(values).toEqual(['', '3', '4']);
    });

    it('narrows back to one episode', () => {
        const onAssign = vi.fn();
        renderInspector({ episodes: roster, selection: 'S01E01-E03', onAssign });
        fireEvent.change(alsoCovers(), { target: { value: '' } });
        expect(onAssign).toHaveBeenCalledWith('S01E01');
    });

    it('resets to a single episode when the first episode changes', () => {
        const onAssign = vi.fn();
        renderInspector({ episodes: roster, selection: 'S01E01-E02', onAssign });
        fireEvent.change(manual(), { target: { value: 'S01E03' } });
        expect(onAssign).toHaveBeenCalledWith('S01E03');
    });

    it('marks an episode another track already holds', () => {
        renderInspector({
            episodes: roster,
            selection: 'S01E01',
            holders: new Map([['S01E03', [2]]]),
        });
        expect(screen.getByRole('option', { name: /through E03.*#2/ })).toBeInTheDocument();
    });

    it('falls back to generated codes for the season when there is no roster', () => {
        const onAssign = vi.fn();
        renderInspector({ season: 2, selection: 'S02E05', onAssign });
        expect(screen.getByRole('option', { name: 'through S02E06' })).toBeInTheDocument();
        fireEvent.change(alsoCovers(), { target: { value: '6' } });
        expect(onAssign).toHaveBeenCalledWith('S02E05-E06');
    });

    it('shows a range ending past the roster as matched, not as one episode', () => {
        renderInspector({ episodes: roster, selection: 'S01E03-E06' });
        expect(manual()).toHaveValue('S01E03');
        expect(alsoCovers()).toHaveDisplayValue(/S01E03-E06 \(as matched\)/);
    });

    it('keeps a gapped matcher pick visible without rewriting it', () => {
        renderInspector({ episodes: roster, selection: 'S01E01E03' });
        expect(manual()).toHaveValue('S01E01');
        expect(alsoCovers()).toHaveDisplayValue(/S01E01E03/);
    });
});

describe('Inspector: variant label (#966)', () => {
    function renderVariant(props: {
        variant?: string;
        variants?: Record<number, string>;
        holders?: Map<string, number[]>;
        onVariantChange?: (label: string) => void;
        selection?: string;
    }) {
        return render(
            <Inspector
                title={makeTitle()}
                candidates={[]}
                suggestion={null}
                selection={props.selection ?? 'S01E01'}
                action={undefined}
                episodes={[]}
                season={1}
                coverage={{}}
                holders={props.holders ?? new Map([['S01E01', [1, 2]]])}
                titleIndexById={{ 1: 1, 2: 2 }}
                isRematching={false}
                aiEpisodeMatchingEnabled={false}
                aiProviderConfigured={false}
                llmFeedback={null}
                isLlmMatching={false}
                onAssign={vi.fn()}
                onAction={vi.fn()}
                onRematch={vi.fn()}
                onDeepRematch={vi.fn()}
                onTryLLMMatch={vi.fn()}
                onAcceptLLMSuggestion={vi.fn()}
                variant={props.variant}
                variants={props.variants ?? {}}
                onVariantChange={props.onVariantChange}
            />,
        );
    }

    it('flags two unlabelled copies of one episode as a conflict', () => {
        renderVariant({ onVariantChange: vi.fn() });
        expect(screen.getByText(/also claimed by #2/)).toBeInTheDocument();
        expect(screen.getByText(/give this one a variant label/)).toBeInTheDocument();
    });

    it('a different label on this title clears the conflict', () => {
        renderVariant({ variant: 'Commentary', variants: { 1: 'Commentary' }, onVariantChange: vi.fn() });
        expect(screen.queryByText(/also claimed by/)).not.toBeInTheDocument();
        expect(screen.getByText(/Filed as a separate version: “S01E01 - Commentary”/)).toBeInTheDocument();
    });

    it('the same label on both copies is still a conflict', () => {
        renderVariant({ variant: 'SE', variants: { 1: 'SE', 2: 'se' }, onVariantChange: vi.fn() });
        expect(screen.getByText(/also claimed by #2/)).toBeInTheDocument();
    });

    it('typing a label reports it', () => {
        const onVariantChange = vi.fn();
        renderVariant({ onVariantChange });
        fireEvent.change(screen.getByLabelText('Variant label'), { target: { value: 'pt1' } });
        expect(onVariantChange).toHaveBeenCalledWith('pt1');
    });

    it('has no variant field without a handler or an episode pick', () => {
        const { unmount } = renderVariant({});
        expect(screen.queryByLabelText('Variant label')).not.toBeInTheDocument();
        unmount();
        renderVariant({ onVariantChange: vi.fn(), selection: 'extra' });
        expect(screen.queryByLabelText('Variant label')).not.toBeInTheDocument();
    });
});
