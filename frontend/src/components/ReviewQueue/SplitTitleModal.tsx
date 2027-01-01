import { useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { createPortal } from 'react-dom';
import { SvActionButton, SvPanel, sv } from '../../app/components/synapse';
import { splitTitle } from '../../api/client';
import type { DiscTitle } from '../../types';
import { parseSplitChapters, splitRanges } from './splitChapters';

/** An episode already split from a longer title, by the name Engram gives it. */
const PART_NAME = /_part\d{2}\.mkv$/i;

/** Split a ripped title that holds several episodes at the chapters typed here. */
export function SplitTitleModal({
    jobId,
    title,
    disabled,
    onSplit,
}: {
    jobId: number;
    title: DiscTitle;
    disabled: boolean;
    onSplit: () => void;
}) {
    const [open, setOpen] = useState(false);
    const [text, setText] = useState('');
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const inputRef = useRef<HTMLInputElement>(null);

    const count = title.chapter_count;
    const file = title.output_filename;
    // A long title can also be matched as an extra, for its length.
    const waiting = title.state === 'review' || title.state === 'matched';
    if (count < 2 || !file || PART_NAME.test(file) || !waiting) return null;

    const parsed = parseSplitChapters(text, count);
    const startsAt = 'startsAt' in parsed ? parsed.startsAt : null;
    const problem = error ?? ('error' in parsed ? parsed.error : null);

    const close = () => {
        if (!busy) setOpen(false);
    };

    const handleSplit = async () => {
        if (!startsAt || busy) return;
        setBusy(true);
        setError(null);
        try {
            await splitTitle(jobId, title.id, startsAt);
            setOpen(false);
            onSplit();
        } catch (err) {
            setError(err instanceof Error ? err.message : 'Failed to split the title');
            inputRef.current?.focus();
        } finally {
            setBusy(false);
        }
    };

    const line = { fontFamily: sv.mono, fontSize: 11, lineHeight: 1.6, color: sv.inkDim };

    return (
        <>
            <SvActionButton
                tone="neutral"
                size="sm"
                onClick={() => {
                    setText('');
                    setError(null);
                    setOpen(true);
                }}
                disabled={disabled}
                title="Split a title that holds several episodes"
            >
                Split…
            </SvActionButton>

            {open && createPortal(
                <div
                    role="dialog"
                    tabIndex={-1}
                    aria-modal="true"
                    aria-labelledby="split-title-heading"
                    onKeyDown={(e: KeyboardEvent) => {
                        if (e.key === 'Escape') close();
                    }}
                    style={{
                        position: 'fixed',
                        inset: 0,
                        zIndex: 50,
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'center',
                        padding: 16,
                        background: `${sv.bg0}d9`,
                    }}
                >
                    <SvPanel glow pad={20} style={{ width: '100%', maxWidth: 480 }}>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                            <div
                                id="split-title-heading"
                                style={{
                                    fontFamily: sv.mono,
                                    fontSize: 13,
                                    fontWeight: 700,
                                    color: sv.cyanHi,
                                    letterSpacing: '0.1em',
                                    textTransform: 'uppercase',
                                }}
                            >
                                Split into episodes
                            </div>
                            <div style={line}>
                                Enter the chapter where each episode after the first starts. This title
                                has {count} chapters; a player such as VLC lists them.
                            </div>
                            <input
                                ref={inputRef}
                                type="text"
                                autoFocus
                                aria-label="Chapters where the next episodes start"
                                aria-describedby="split-title-result"
                                placeholder="5, 9, 13"
                                value={text}
                                readOnly={busy}
                                onKeyDown={(e) => {
                                    if (e.key === 'Enter') void handleSplit();
                                }}
                                onChange={(e) => {
                                    setText(e.target.value);
                                    setError(null);
                                }}
                                style={{
                                    padding: '7px 10px',
                                    background: sv.bg0,
                                    border: `1px solid ${sv.lineMid}`,
                                    color: sv.ink,
                                    fontFamily: sv.mono,
                                    fontSize: 12,
                                }}
                            />
                            <div
                                id="split-title-result"
                                role="status"
                                style={{ ...line, minHeight: 18, color: problem ? sv.red : sv.ink }}
                            >
                                {problem ||
                                    (startsAt &&
                                        `${startsAt.length + 1} episodes, chapters ${splitRanges(startsAt, count)}`)}
                            </div>
                            <div style={line}>
                                The episodes replace this title and wait in review. Nothing is
                                re-encoded. Choices on this page that are not saved are lost.
                            </div>
                            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
                                <SvActionButton tone="neutral" size="md" onClick={close} disabled={busy}>
                                    Cancel
                                </SvActionButton>
                                <SvActionButton
                                    tone="cyan"
                                    size="md"
                                    onClick={handleSplit}
                                    disabled={busy || !startsAt}
                                >
                                    {busy ? 'Checking…' : 'Split'}
                                </SvActionButton>
                            </div>
                        </div>
                    </SvPanel>
                </div>,
                document.body,
            )}
        </>
    );
}
