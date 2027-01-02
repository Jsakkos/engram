import type { CSSProperties } from 'react';
import { Trash2, SkipForward } from 'lucide-react';
import { IcoRetry } from '../../app/components/icons';
import { SvActionButton, SvBadge, SvLabel, SvNotice, SvPanel, sv } from '../../app/components/synapse';
import { FEATURES, EPISODE_CONFIG } from '../../config/constants';
import type { DiscTitle } from '../../types';
import { PlayerControls } from './PlayerControls';
import { displayEpisodeCode, episodeParts, formatEpisodeCode, isRealCode, parseEpisodeCode, variantKey, VARIANT_LABEL_MAX_LENGTH } from './coverage';
import type { Candidate, CoverageEntry } from './coverage';
import type { LLMSuggestion, RosterEpisode } from './types';
import type { LLMFeedback } from './llmFeedback';
import {
    confidenceColor,
    formatDuration,
    formatSize,
    generateEpisodeOptions,
    languageDisplayName,
    parseMatchDetails,
    titleDisplayName,
} from './utils';

const REVIEW_NOTICE_CODES = new Set([
    'references_unreadable',
    'multi_episode_detected',
    'numbering_divergent',
    'audio_language_unsupported',
    'discdb_disagreement',
]);

type TitleAction = 'episode' | 'extra' | 'discard' | 'skip';

const monoFaint: CSSProperties = { fontFamily: sv.mono, fontSize: 11, color: sv.inkDim };

function pct(value: number): string {
    return `${Math.round(value * 100)}%`;
}

/**
 * Focused decision panel for one title: the disc-aware suggestion, the ranked
 * candidates with their evidence (votes, coverage, score gap) and conflict/gap
 * tags, plus a manual override. Assigning here updates the parent selection;
 * the header Save/Process persists it.
 */
export function Inspector({
    title,
    candidates,
    suggestion,
    selection,
    action,
    episodes,
    season,
    suggestionSeason = season,
    coverage,
    holders,
    titleIndexById,
    isRematching,
    aiEpisodeMatchingEnabled,
    aiProviderConfigured,
    llmFeedback,
    isLlmMatching,
    onAssign,
    onAction,
    onRematch,
    onDeepRematch,
    onTryLLMMatch,
    onAcceptLLMSuggestion,
    variant,
    variants = {},
    onVariantChange,
}: {
    title: DiscTitle;
    candidates: Candidate[];
    suggestion: { code: string; name: string } | null;
    selection: string | undefined;
    action: TitleAction | undefined;
    episodes: RosterEpisode[];
    /** Season the manual picker offers: the one being browsed, else detected, else 1 (#370). */
    season: number;
    /** Season an AI suggestion's episode number belongs to, when not `season` (#1005). */
    suggestionSeason?: number;
    coverage: Record<string, CoverageEntry>;
    /** Episode code → title ids claiming it (roster-independent collision source). */
    holders: Map<string, number[]>;
    titleIndexById: Record<number, number>;
    isRematching: boolean;
    aiEpisodeMatchingEnabled: boolean;
    aiProviderConfigured: boolean;
    llmFeedback: LLMFeedback | null;
    isLlmMatching: boolean;
    onAssign: (code: string) => void;
    onAction: (action: TitleAction) => void;
    onRematch: (titleId: number, source: string, deep?: boolean) => void;
    onDeepRematch: (episodeCode: string) => void;
    onTryLLMMatch: (titleId: number, force?: boolean) => void;
    onAcceptLLMSuggestion: (titleId: number, episodeNumber: number) => void;
    /** This title's variant label (#966): a second version of its episode. */
    variant?: string;
    /** Every title's variant label, so a labelled copy is not read as a conflict. */
    variants?: Record<number, string>;
    /** Absent hides the variant field (TV review only). */
    onVariantChange?: (label: string) => void;
}) {
    const details = parseMatchDetails(title);
    const fileExists = details.error === 'file_exists';
    // A failed file move (permissions, full disk, vanished staging) is NOT an
    // episode-assignment problem. Surface the real cause instead of leaving
    // the track looking like an ordinary unmatched one (#563).
    const organizeFailed = details.error === 'organize_failed';
    // Review reasons whose backend messages are written for the reviewer: a season
    // with too few usable reference subtitles, a track holding several
    // episodes, and an audio match the disc's TheDiscDB mapping contradicts.
    // Deliberately an allowlist: rip failures already have their own
    // DamagedTrackNotice above the inspector, and matching_task_failed carries raw
    // exception text that is not meant for display.
    const reviewNotice =
        details.message && REVIEW_NOTICE_CODES.has(details.error ?? '') ? details.message : null;
    // Keep the saved suggestion visible during a retry, but disable its Accept
    // button until the attempt finishes so an older result is not accepted mid-run.
    const llmSuggestion: LLMSuggestion | null = details.llm_suggestion ?? null;
    // A show matched in its own language says so; English is the unremarked default.
    const matchLanguage =
        details.match_language && details.match_language !== 'en'
            ? languageDisplayName(details.match_language)
            : null;
    // In-flight = the live WebSocket title state (durable, lasts the whole match)
    // OR the parent's optimistic isRematching (covers the gap before the first WS
    // message). The parent flag clears the instant the fire-and-forget POST returns,
    // so the title state is what keeps the spinner up while matching actually runs.
    const isMatching = title.state === 'matching' || isRematching;

    // The set of episode codes held by OTHER titles → conflict source. Derived
    // from live selections (not the roster) so collisions surface even when the
    // season roster is unavailable.
    // A title with a different variant label is another version of the episode,
    // filed beside this one, so it does not take the code from it (#966).
    const ownVariant = variantKey(variant);
    const takenByOther = (code: string): number[] =>
        (holders.get(code) ?? []).filter(
            (id) => id !== title.id && variantKey(variants[id]) === ownVariant,
        );

    // This title's current pick collides with another title's pick. A combined
    // track ("S01E01-E02-E03") is checked episode by episode: it collides if ANY
    // of the episodes it claims is also claimed elsewhere.
    const selectionIsCode = !!selection && isRealCode(selection);
    const selectionParts = selectionIsCode ? episodeParts(selection as string) : [];
    const contestedPart = selectionParts.find((code) => takenByOther(code).length > 0) ?? null;
    const conflictWith = [...new Set(selectionParts.flatMap((code) => takenByOther(code)))];
    const inConflict = conflictWith.length > 0;

    // Manual multi-episode assignment (#830). The Manual picker holds the first
    // episode and "Also covers" the last, so a hand-built range is contiguous
    // within one season by construction and never runs backwards. A gapped pick
    // can only come from the matcher; it is shown as matched, not rewritten.
    const picked = selectionIsCode ? parseEpisodeCode(selection as string) : null;
    const pickedFirst = picked ? picked.episodes[0] : null;
    const pickedIsRun = !!picked && picked.episodes.every((n, i) => n === picked.episodes[0] + i);
    // Later episodes the range can extend to: the roster when it describes the
    // picked season, else generated numbers (TMDB unavailable, or a pick in
    // another season than the roster's).
    const laterEpisodes: { number: number; label: string }[] = !picked
        ? []
        : picked.season === season && episodes.length > 0
          ? episodes
                .filter((ep) => ep.episode_number > (pickedFirst as number))
                .map((ep) => ({
                    number: ep.episode_number,
                    label: `through E${String(ep.episode_number).padStart(2, '0')}${ep.name ? ` · ${ep.name}` : ''}`,
                }))
          : generateEpisodeOptions(picked.season, EPISODE_CONFIG.DEFAULT_EPISODES_PER_SEASON)
                .map((code) => ({ number: parseEpisodeCode(code)?.episodes[0] ?? 0, label: `through ${code}` }))
                .filter((opt) => opt.number > (pickedFirst as number));
    // A run whose last episode is not offered (e.g. the matcher's range ends past
    // the roster) is shown as matched too: a controlled select with no matching
    // option would fall back to "only this episode" and misstate the pick.
    const pickedLast = picked ? picked.episodes[picked.episodes.length - 1] : null;
    const alsoCoversValue =
        !picked || picked.episodes.length === 1
            ? ''
            : pickedIsRun && laterEpisodes.some((opt) => opt.number === pickedLast)
              ? String(pickedLast)
              : 'as-matched';
    const assignThrough = (value: string) => {
        if (!picked || pickedFirst === null || value === 'as-matched') return;
        const last = value ? Number(value) : pickedFirst;
        const run = Array.from({ length: last - pickedFirst + 1 }, (_, i) => pickedFirst + i);
        onAssign(formatEpisodeCode(picked.season, run));
    };

    const stateBadge = fileExists ? (
        <SvBadge state="warn" dot>File exists</SvBadge>
    ) : organizeFailed ? (
        <SvBadge state="warn" dot>Save failed</SvBadge>
    ) : !selection ? (
        <SvBadge state="review" dot>Needs review</SvBadge>
    ) : selection === 'extra' ? (
        <SvBadge tone={sv.cyan}>Extra</SvBadge>
    ) : selection === 'skip' ? (
        <SvBadge tone={sv.inkFaint}>Discarded</SvBadge>
    ) : (
        <SvBadge state="matched" dot>Assigned</SvBadge>
    );

    return (
        <SvPanel pad={0} accent={`${sv.yellow}55`} style={{ position: 'sticky', top: 88 }}>
            {/* header */}
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, padding: '14px 16px', borderBottom: `1px solid ${sv.line}` }}>
                <div style={{ minWidth: 0 }}>
                    <div style={{ fontFamily: sv.display, fontSize: 15, color: sv.ink, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {titleDisplayName(title)}
                    </div>
                    <div style={{ ...monoFaint, marginTop: 3 }}>
                        {formatDuration(title.duration_seconds)} · {formatSize(title.file_size_bytes)}
                        {title.video_resolution ? ` · ${title.video_resolution}` : ''} · {title.chapter_count} chapters
                        {matchLanguage ? ` · matched in ${matchLanguage}` : ''}
                    </div>
                    <PlayerControls title={title} />
                </div>
                {stateBadge}
            </div>

            <div style={{ padding: 16 }}>
                {(fileExists || organizeFailed) && details.message && (
                    <div style={{ marginBottom: 14 }}>
                        <SvNotice tone="warn">
                            {organizeFailed ? `Could not move this file: ${details.message}` : details.message}
                        </SvNotice>
                    </div>
                )}
                {reviewNotice && (
                    <div style={{ marginBottom: 14 }}>
                        <SvNotice tone="warn">{reviewNotice}</SvNotice>
                    </div>
                )}
                {details.uncalibrated_language && (
                    <div style={{ marginBottom: 14 }}>
                        <SvNotice tone="info">
                            Matched in {languageDisplayName(details.uncalibrated_language)}. Matches
                            in Japanese, Chinese and Thai always come here for a check until real
                            discs show how far their confidence can be trusted.
                        </SvNotice>
                    </div>
                )}

                {/* Conflict → deep re-match all titles claiming this episode */}
                {inConflict && (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '12px 14px', marginBottom: 14, border: `1px solid ${sv.red}`, background: `${sv.red}12` }}>
                        <div style={{ flex: 1, minWidth: 0 }}>
                            <div style={{ fontFamily: sv.display, fontSize: 13, color: sv.red }}>
                                ⚠ {contestedPart ?? displayEpisodeCode(selection as string)} also claimed by {conflictWith.map((id) => `#${titleIndexById[id] ?? id}`).join(', ')}
                            </div>
                            <div style={{ ...monoFaint, marginTop: 2, fontSize: 10.5 }}>
                                Deep re-match re-runs every claiming title with denser sampling + stricter votes to break the tie.
                                {onVariantChange && ' If both are real versions (special edition, commentary cut), give this one a variant label below to keep both.'}
                            </div>
                        </div>
                        <SvActionButton
                            tone="magenta"
                            size="sm"
                            onClick={() => onDeepRematch((contestedPart ?? selection) as string)}
                            disabled={isMatching}
                        >
                            <IcoRetry size={11} className={isMatching ? 'animate-spin' : ''} />
                            {isMatching ? 'Re-matching…' : 'Deep re-match'}
                        </SvActionButton>
                    </div>
                )}

                {/* Variant label (#966): keep a second version of this episode */}
                {onVariantChange && selectionIsCode && (
                    <div style={{ marginBottom: 14 }}>
                        <SvLabel>Variant label</SvLabel>
                        <input
                            type="text"
                            aria-label="Variant label"
                            list="variant-suggestions"
                            value={variant ?? ''}
                            maxLength={VARIANT_LABEL_MAX_LENGTH}
                            placeholder="Blank for the normal copy"
                            onChange={(e) => onVariantChange(e.target.value)}
                            style={{
                                marginTop: 8,
                                width: '100%',
                                padding: '7px 10px',
                                background: sv.bg0,
                                border: `1px solid ${sv.lineMid}`,
                                color: sv.ink,
                                fontFamily: sv.mono,
                                fontSize: 12,
                            }}
                        />
                        <datalist id="variant-suggestions">
                            {['Special Edition', 'Extended', 'Commentary', 'Uncut', 'pt1', 'pt2'].map((v) => (
                                <option key={v} value={v} />
                            ))}
                        </datalist>
                        <div style={{ ...monoFaint, marginTop: 4, fontSize: 10.5 }}>
                            {ownVariant
                                ? `Filed as a separate version: “${displayEpisodeCode(selection as string)} - ${variant?.trim()}”.`
                                : 'Label a second copy of this episode to keep both, e.g. Special Edition, or pt1 / pt2 for halves.'}
                        </div>
                    </div>
                )}

                {/* disc-aware suggestion */}
                {suggestion && selection !== suggestion.code && (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '12px 14px', marginBottom: 14, border: `1px solid ${sv.yellow}`, background: `${sv.yellow}12` }}>
                        <div style={{ flex: 1, minWidth: 0 }}>
                            <div style={{ fontFamily: sv.display, fontSize: 13, color: sv.yellow }}>
                                ↳ Suggested: {suggestion.code}{suggestion.name ? ` — ${suggestion.name}` : ''}
                            </div>
                            <div style={{ ...monoFaint, marginTop: 2, fontSize: 10.5 }}>
                                Only unfilled gap left on this disc.
                            </div>
                        </div>
                        <SvActionButton tone="yellow" size="sm" onClick={() => onAssign(suggestion.code)}>
                            Accept
                        </SvActionButton>
                    </div>
                )}

                {/* LLM suggestion */}
                {llmSuggestion && (
                    <div style={{ marginBottom: 14 }}>
                        <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12, padding: '12px 14px', border: `1px solid ${sv.cyan}`, background: `${sv.cyan}0d` }}>
                            <div style={{ flex: 1, minWidth: 0 }}>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
                                    <span style={{ fontFamily: sv.mono, fontSize: 10, fontWeight: 700, letterSpacing: '0.16em', color: sv.cyan, background: `${sv.cyan}22`, padding: '1px 6px', border: `1px solid ${sv.cyan}55` }}>
                                        AI
                                    </span>
                                    <span style={{ fontFamily: sv.display, fontSize: 13, color: sv.cyan }}>
                                        Suggested: <strong>S{String(suggestionSeason).padStart(2, '0')}E{String(llmSuggestion.episode).padStart(2, '0')}</strong>
                                    </span>
                                    <span style={{ fontFamily: sv.mono, fontSize: 11, color: sv.inkDim }}>
                                        {Math.round(llmSuggestion.confidence * 100)}%
                                    </span>
                                </div>
                                <div style={{ fontFamily: sv.mono, fontSize: 10.5, color: sv.inkDim, lineHeight: 1.5 }}>
                                    {llmSuggestion.reasoning}
                                </div>
                                {llmSuggestion.model && (
                                    <div style={{ ...monoFaint, marginTop: 4, overflowWrap: 'anywhere' }}>
                                        Requested model: {llmSuggestion.model}
                                    </div>
                                )}
                            </div>
                            <SvActionButton
                                tone="cyan"
                                size="sm"
                                onClick={() => onAcceptLLMSuggestion(title.id, llmSuggestion.episode)}
                                disabled={isLlmMatching}
                            >
                                Accept AI suggestion
                            </SvActionButton>
                        </div>
                    </div>
                )}

                {/* Failed retries remain visible alongside the previous suggestion. */}
                {llmFeedback && (
                    <div style={{ marginBottom: 14 }}>
                        <SvNotice tone={llmFeedback.tone}>› {llmFeedback.text}</SvNotice>
                    </div>
                )}

                {/* ranked candidates */}
                <SvLabel>Ranked candidates</SvLabel>
                <div style={{ marginTop: 10, display: 'flex', flexDirection: 'column', gap: 8 }}>
                    {candidates.length === 0 && (
                        <div style={{ ...monoFaint, padding: '12px 0', textAlign: 'center' }}>
                            No match data — use manual assignment below.
                        </div>
                    )}
                    {candidates.map((cand, rank) => {
                        const others = takenByOther(cand.episodeCode);
                        const isGap = coverage[cand.episodeCode]?.status === 'missing';
                        const isSelected = selection === cand.episodeCode;
                        const barColor = confidenceColor(cand.score);
                        const accent = others.length
                            ? `${sv.red}88`
                            : isSelected
                              ? sv.cyan
                              : isGap
                                ? `${sv.yellow}88`
                                : sv.lineMid;
                        return (
                            <div
                                key={cand.episodeCode}
                                style={{
                                    border: `1px solid ${accent}`,
                                    background: others.length ? `${sv.red}0d` : isGap ? `${sv.yellow}0d` : sv.bg0,
                                    padding: '11px 13px',
                                }}
                            >
                                <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 10 }}>
                                    <div style={{ minWidth: 0 }}>
                                        <div style={{ fontFamily: sv.mono, fontSize: 13, fontWeight: 600, color: sv.ink }}>
                                            {rank < 3 && (
                                                <kbd
                                                    title={`Press ${rank + 1} to accept`}
                                                    style={{ marginRight: 8, padding: '0 5px', fontSize: 10, color: sv.inkDim, border: `1px solid ${sv.lineMid}` }}
                                                >
                                                    {rank + 1}
                                                </kbd>
                                            )}
                                            {cand.episodeCode}
                                            {cand.episodeName && (
                                                <span style={{ color: sv.inkDim, fontWeight: 400, fontSize: 11.5 }}> — {cand.episodeName}</span>
                                            )}
                                        </div>
                                    </div>
                                    <span style={{ fontFamily: sv.display, fontSize: 20, fontWeight: 600, lineHeight: 1, color: barColor }}>
                                        {pct(cand.score)}
                                    </span>
                                </div>

                                {/* tags */}
                                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 8 }}>
                                    {cand.isBest && <SvBadge size="sm" tone={sv.inkDim} dot={false}>top score</SvBadge>}
                                    {others.length > 0 && (
                                        <SvBadge size="sm" state="error" dot>
                                            conflict · #{titleIndexById[others[0]] ?? others[0]}
                                        </SvBadge>
                                    )}
                                    {isGap && others.length === 0 && (
                                        <SvBadge size="sm" tone={sv.yellow} dot>fills gap</SvBadge>
                                    )}
                                    {isSelected && others.length === 0 && (
                                        <SvBadge size="sm" tone={sv.cyan} dot>selected</SvBadge>
                                    )}
                                </div>

                                {/* score bar */}
                                <div style={{ height: 5, background: sv.bg3, marginTop: 9, position: 'relative', overflow: 'hidden' }}>
                                    <div style={{ position: 'absolute', inset: '0 auto 0 0', width: `${Math.round(cand.score * 100)}%`, background: barColor }} />
                                </div>

                                {/* evidence + assign */}
                                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, marginTop: 9 }}>
                                    <div style={{ ...monoFaint, fontSize: 10, display: 'flex', gap: 14, letterSpacing: '0.04em' }}>
                                        {cand.voteCount != null && (
                                            <span>
                                                <span style={{ color: sv.inkDim }}>{cand.voteCount}</span>
                                                {cand.targetVotes ? `/${cand.targetVotes}` : ''} votes
                                            </span>
                                        )}
                                        {cand.isBest && details.file_cov != null && (
                                            <span><span style={{ color: sv.inkDim }}>{pct(details.file_cov)}</span> coverage</span>
                                        )}
                                        {cand.isBest && details.score_gap != null && (
                                            <span>gap <span style={{ color: sv.inkDim }}>+{pct(details.score_gap)}</span></span>
                                        )}
                                    </div>
                                    <SvActionButton
                                        tone={isGap && others.length === 0 ? 'yellow' : 'neutral'}
                                        size="sm"
                                        onClick={() => onAssign(cand.episodeCode)}
                                    >
                                        {others.length > 0 ? 'Assign anyway' : isSelected ? 'Selected' : 'Assign'}
                                    </SvActionButton>
                                </div>
                            </div>
                        );
                    })}
                </div>

                {/* manual override */}
                <div style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 14, paddingTop: 14, borderTop: `1px dashed ${sv.lineMid}` }}>
                    {/* row 1: label + episode picker */}
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                        <span style={{ ...monoFaint, fontSize: 10, letterSpacing: '0.14em', textTransform: 'uppercase' }}>Manual</span>
                        <select
                            value={picked ? formatEpisodeCode(picked.season, [picked.episodes[0]]) : ''}
                            onChange={(e) => e.target.value && onAssign(e.target.value)}
                            aria-label={`Manual episode for title ${title.title_index}`}
                            aria-keyshortcuts="/"
                            data-review-picker
                            style={{
                                flex: 1,
                                background: sv.bg0,
                                border: `1px solid ${sv.lineMid}`,
                                color: sv.ink,
                                fontFamily: sv.mono,
                                fontSize: 12,
                                padding: '7px 9px',
                                outline: 'none',
                                cursor: 'pointer',
                            }}
                        >
                            <option value="">Pick episode…</option>
                            {/* A pick from another season than the one listed (#1005)
                                stays visible rather than reading as unassigned. */}
                            {picked && picked.season !== season && (
                                <option value={formatEpisodeCode(picked.season, [picked.episodes[0]])}>
                                    {formatEpisodeCode(picked.season, [picked.episodes[0]])}
                                </option>
                            )}
                            {episodes.length > 0
                                ? episodes.map((ep) => (
                                      <option key={ep.episode_code} value={ep.episode_code}>
                                          {`E${String(ep.episode_number).padStart(2, '0')}`}
                                          {ep.name ? ` — ${ep.name}` : ''}
                                      </option>
                                  ))
                                : generateEpisodeOptions(
                                      season,
                                      EPISODE_CONFIG.DEFAULT_EPISODES_PER_SEASON,
                                  ).map((code) => (
                                      <option key={code} value={code}>
                                          {code}
                                      </option>
                                  ))}
                        </select>
                    </div>
                    {/* row 1b: one track holding several consecutive episodes (#830) */}
                    {picked && (
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                            <span style={{ ...monoFaint, fontSize: 10, letterSpacing: '0.14em', textTransform: 'uppercase' }}>+ Also covers</span>
                            <select
                                value={alsoCoversValue}
                                onChange={(e) => assignThrough(e.target.value)}
                                aria-label={`Also covers, title ${title.title_index}`}
                                title="For a track that holds several consecutive episodes, like a cartoon's two segments"
                                style={{
                                    flex: 1,
                                    background: sv.bg0,
                                    border: `1px solid ${alsoCoversValue ? sv.cyan : sv.lineMid}`,
                                    color: alsoCoversValue ? sv.ink : sv.inkDim,
                                    fontFamily: sv.mono,
                                    fontSize: 12,
                                    padding: '7px 9px',
                                    outline: 'none',
                                    cursor: 'pointer',
                                }}
                            >
                                <option value="">only this episode</option>
                                {alsoCoversValue === 'as-matched' && (
                                    <option value="as-matched">{`${displayEpisodeCode(selection as string)} (as matched)`}</option>
                                )}
                                {laterEpisodes.map(({ number, label }) => {
                                    const others = takenByOther(formatEpisodeCode(picked.season, [number]));
                                    return (
                                        <option key={number} value={String(number)}>
                                            {others.length > 0
                                                ? `${label} · held by #${titleIndexById[others[0]] ?? others[0]}`
                                                : label}
                                        </option>
                                    );
                                })}
                            </select>
                        </div>
                    )}
                    {/* row 2: action buttons */}
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, justifyContent: 'flex-end' }}>
                        <SvActionButton
                            tone={action === 'extra' ? 'cyan' : 'neutral'}
                            size="sm"
                            onClick={() => onAction('extra')}
                            title="Keep as extra content"
                        >
                            Extra
                        </SvActionButton>
                        <SvActionButton
                            tone={action === 'discard' ? 'red' : 'neutral'}
                            size="sm"
                            onClick={() => onAction('discard')}
                            title="Discard this title"
                            ariaLabel="Discard"
                        >
                            <Trash2 size={11} />
                        </SvActionButton>
                        <SvActionButton
                            tone="neutral"
                            size="sm"
                            onClick={() => onAction('skip')}
                            title="Skip for now"
                            ariaLabel="Skip"
                        >
                            <SkipForward size={11} />
                        </SvActionButton>
                        {aiEpisodeMatchingEnabled && (
                            <SvActionButton
                                tone="cyan"
                                size="sm"
                                onClick={() => onTryLLMMatch(title.id, Boolean(llmSuggestion))}
                                disabled={isLlmMatching || !aiProviderConfigured}
                                title={
                                    aiProviderConfigured
                                        ? llmSuggestion
                                            ? 'Run again using the current AI settings'
                                            : 'Run AI episode matching'
                                        : 'AI is not set up. Choose a provider and add its key in Settings, then use Test Connection.'
                                }
                            >
                                {isLlmMatching ? (
                                    <>
                                        <IcoRetry size={11} className="animate-spin" /> Matching…
                                    </>
                                ) : (
                                    llmSuggestion ? 'Try AI again' : 'Try AI match'
                                )}
                            </SvActionButton>
                        )}
                        {/* Per-track deep re-match — re-run the matcher on just this title
                            at strict depth/votes (distinct from the conflict banner, which
                            re-matches every title claiming the contested episode). */}
                        <SvActionButton
                            tone="magenta"
                            size="sm"
                            onClick={() => onRematch(title.id, 'engram', true)}
                            disabled={isMatching}
                            title="Deep re-match this track (denser sampling + stricter votes)"
                            ariaLabel="Deep re-match this track"
                        >
                            <IcoRetry size={11} className={isMatching ? 'animate-spin' : ''} />
                            {isMatching ? 'Re-matching…' : 'Re-match'}
                        </SvActionButton>
                        {FEATURES.DISCDB_LOOKUP && title.discdb_match_details && title.match_details && (
                            <SvActionButton
                                tone="magenta"
                                size="sm"
                                onClick={() => onRematch(title.id, title.match_source === 'discdb' ? 'engram' : 'discdb')}
                                title="Toggle match source"
                                ariaLabel="Toggle match source"
                            >
                                <IcoRetry size={11} />
                            </SvActionButton>
                        )}
                    </div>
                </div>
            </div>
        </SvPanel>
    );
}
