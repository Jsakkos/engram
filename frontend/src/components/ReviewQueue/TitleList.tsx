import type { CSSProperties } from 'react';
import { IcoRetry } from '../../app/components/icons';
import { SvBadge, sv } from '../../app/components/synapse';
import type { DiscTitle } from '../../types';
import { displayEpisodeCode, episodeParts, selectionCollides } from './coverage';
import {
    confidenceColor,
    formatDuration,
    formatSize,
    parseMatchDetails,
    savedDiscardReason,
    titleDisplayName,
    type DiscardReason,
} from './utils';

const truncate: CSSProperties = {
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
};

/** What the user has currently chosen for a title (selection beats raw match). */
function assignmentLabel(
    selection: string | undefined,
    episodeName: (code: string) => string,
    discardReason?: DiscardReason,
): { text: string; color: string } {
    if (!selection) return { text: 'needs review', color: sv.yellow };
    if (selection === 'extra') return { text: 'extra', color: sv.cyan };
    if (selection === 'skip') {
        if (discardReason === 'copyright_loop') return { text: 'copyright loop', color: sv.inkFaint };
        if (discardReason === 'trailer') return { text: 'trailer', color: sv.inkFaint };
        if (discardReason === 'game_footage') return { text: 'game footage', color: sv.inkFaint };
        if (discardReason === 'play_all') return { text: 'play-all compilation', color: sv.inkFaint };
        return { text: 'discarded', color: sv.inkFaint };
    }
    // A combined track names its first episode and counts the rest — three full
    // episode titles would push the real information off the end of the row.
    const parts = episodeParts(selection);
    if (parts.length > 1) {
        const shown = displayEpisodeCode(selection);
        const first = episodeName(parts[0]);
        const rest = `+${parts.length - 1}`;
        return { text: first ? `${shown} · ${first} ${rest}` : shown, color: sv.cyan };
    }
    const name = episodeName(selection);
    return { text: name ? `${selection} · ${name}` : selection, color: sv.cyan };
}

/**
 * Compact, scannable list of the disc's titles. Selecting a row opens it in the
 * inspector. Each row shows the current assignment, confidence, and any
 * needs-review / conflict flags so the whole disc reads at a glance.
 */
export function TitleList({
    titles,
    selectedTitleId,
    selections,
    collisions,
    episodeName,
    onSelect,
    selectedIds,
    onToggleSelect,
    discardReasons,
}: {
    titles: DiscTitle[];
    selectedTitleId: number | null;
    selections: Record<number, string>;
    collisions: Set<string>;
    episodeName: (code: string) => string;
    onSelect: (titleId: number) => void;
    /** Ids checked for bulk actions (independent of which row is inspected). */
    selectedIds: Set<number>;
    /** Toggle a row's bulk-selection. `shiftKey` extends a contiguous range. */
    onToggleSelect: (titleId: number, shiftKey: boolean) => void;
    /**
     * Staged discard reasons (SPEC-054), authoritative when given: the page
     * seeds it from each title's saved match_details (`buildInitialSelections`)
     * and updates it live. Without it the list reads the saved reason itself.
     */
    discardReasons?: Record<number, DiscardReason>;
}) {
    return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {titles.map((title) => {
                const selection = selections[title.id];
                const discardReason = discardReasons
                    ? discardReasons[title.id]
                    : savedDiscardReason(title);
                const assignment = assignmentLabel(selection, episodeName, discardReason);
                const inConflict = selectionCollides(selection, collisions);
                const isActive = title.id === selectedTitleId;
                const needsReview = !selection;
                // Live, per-title in-flight signal driven by the WebSocket title
                // state (persists for the real match duration — unlike the parent's
                // ephemeral isRematching, which clears the instant the POST returns).
                const isMatching = title.state === 'matching';
                const detailsError = parseMatchDetails(title).error;
                const fileExists = detailsError === 'file_exists';
                // Flag a failed file move in the compact list too, so the user
                // does not have to click into every track to find it (#563).
                const organizeFailed = detailsError === 'organize_failed';
                const accent = inConflict ? sv.red : needsReview ? sv.yellow : sv.line;
                const checked = selectedIds.has(title.id);

                return (
                    <div
                        key={title.id}
                        style={{
                            display: 'flex',
                            alignItems: 'stretch',
                            gap: 8,
                            background: checked ? 'rgba(94,234,212,0.05)' : undefined,
                        }}
                    >
                        {/* Bulk-select checkbox — a sibling of the row button so
                            checking never opens the inspector. */}
                        <label
                            style={{
                                display: 'flex',
                                alignItems: 'center',
                                paddingLeft: 4,
                                paddingRight: 2,
                                cursor: 'pointer',
                            }}
                            title="Select for bulk actions"
                        >
                            <input
                                type="checkbox"
                                checked={checked}
                                onChange={() => {}}
                                onClick={(e) => {
                                    e.stopPropagation();
                                    onToggleSelect(title.id, e.shiftKey);
                                }}
                                style={{ width: 15, height: 15, accentColor: sv.cyan, cursor: 'pointer' }}
                                aria-label={`Select title ${title.title_index} for bulk actions`}
                            />
                        </label>
                    <button
                        type="button"
                        onClick={() => onSelect(title.id)}
                        aria-pressed={isActive}
                        aria-current={isActive ? 'true' : undefined}
                        data-title-row={title.id}
                        style={{
                            position: 'relative',
                            display: 'flex',
                            alignItems: 'center',
                            gap: 12,
                            flex: 1,
                            minWidth: 0,
                            textAlign: 'left',
                            padding: '12px 14px',
                            background: isActive ? 'rgba(94,234,212,0.06)' : sv.bg1,
                            border: `1px solid ${accent}${accent === sv.line ? '' : '66'}`,
                            color: sv.ink,
                            cursor: 'pointer',
                            boxShadow: isActive ? `0 0 0 1px ${sv.cyan}, 0 0 18px ${sv.cyan}28` : undefined,
                            transition: 'border-color 120ms, box-shadow 120ms, background 120ms',
                        }}
                    >
                        <SvBadge size="sm" tone={sv.inkDim} dot={false}>
                            #{title.title_index}
                        </SvBadge>
                        <div style={{ flex: 1, minWidth: 0 }}>
                            <div style={{ ...truncate, fontFamily: sv.mono, fontSize: 12.5, color: sv.cyanHi }}>
                                {titleDisplayName(title)}
                            </div>
                            <div style={{ fontFamily: sv.mono, fontSize: 10, color: sv.inkDim, marginTop: 3, letterSpacing: '0.06em' }}>
                                {formatDuration(title.duration_seconds)} · {formatSize(title.file_size_bytes)}
                            </div>
                        </div>
                        <div style={{ ...truncate, maxWidth: 200, textAlign: 'right', fontFamily: sv.mono, fontSize: 11, color: assignment.color }}>
                            {assignment.text}
                        </div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
                            {inConflict && (
                                <SvBadge size="sm" state="error" dot>
                                    conflict
                                </SvBadge>
                            )}
                            {fileExists && (
                                <SvBadge size="sm" state="warn" dot>
                                    file exists
                                </SvBadge>
                            )}
                            {organizeFailed && (
                                <SvBadge size="sm" state="warn" dot>
                                    save failed
                                </SvBadge>
                            )}
                            {isMatching ? (
                                <SvBadge size="sm" tone={sv.cyan}>
                                    <IcoRetry size={10} className="animate-spin" /> matching…
                                </SvBadge>
                            ) : (
                                <span
                                    style={{
                                        fontFamily: sv.display,
                                        fontSize: 14,
                                        fontWeight: 600,
                                        minWidth: 44,
                                        textAlign: 'right',
                                        color: title.match_confidence > 0 ? confidenceColor(title.match_confidence) : sv.inkFaint,
                                    }}
                                >
                                    {title.match_confidence > 0 ? `${Math.round(title.match_confidence * 100)}%` : '—'}
                                </span>
                            )}
                        </div>
                    </button>
                    </div>
                );
            })}
        </div>
    );
}
