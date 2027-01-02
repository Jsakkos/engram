import { useState, type CSSProperties } from 'react';
import { SvActionButton, SvPanel, sv } from '../../app/components/synapse';
import type { DiscTitle } from '../../types';
import { formatDuration, formatSize } from './utils';

interface Props {
    /** The held feature-length titles. */
    titles: DiscTitle[];
    disabled?: boolean;
    onPick: (titleId: number) => void;
}

const cell: CSSProperties = { fontFamily: sv.mono, fontSize: 11, color: sv.inkDim };

/**
 * Playlist list for a disc held before its rip (#1009): up to a few hundred titles
 * alike in length and size, so each is one row, told apart by playlist name and
 * clip order. Picking one rips it.
 */
export function PlaylistPicker({ titles, disabled, onPick }: Props) {
    const [filter, setFilter] = useState('');
    const needle = filter.trim().toLowerCase();
    const shown = titles.filter(
        (t) => !needle || [t.source_filename, t.segment_map].some((v) => v?.toLowerCase().includes(needle)),
    );
    return (
        <SvPanel pad={16}>
            <input
                type="text"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Filter by playlist, e.g. 00005"
                aria-label="Filter playlists"
                style={{
                    width: '100%',
                    padding: '7px 12px',
                    background: sv.bg0,
                    border: `1px solid ${sv.lineMid}`,
                    color: sv.ink,
                    fontFamily: sv.mono,
                    fontSize: 12,
                }}
            />
            <div style={{ ...cell, margin: '10px 0' }}>
                {shown.length} of {titles.length} playlists
            </div>
            <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
                {shown.map((t) => {
                    const name = t.source_filename || `Title ${t.title_index}`;
                    return (
                        <li
                            key={t.id}
                            data-testid="playlist-row"
                            style={{
                                display: 'flex',
                                alignItems: 'center',
                                gap: 16,
                                padding: '6px 0',
                                borderTop: `1px solid ${sv.line}`,
                            }}
                        >
                            <span style={{ ...cell, fontSize: 13, color: sv.cyanHi }}>{name}</span>
                            <span style={{ ...cell, whiteSpace: 'nowrap' }}>{formatDuration(t.duration_seconds)}</span>
                            <span style={{ ...cell, whiteSpace: 'nowrap' }}>{formatSize(t.file_size_bytes)}</span>
                            <span style={{ ...cell, flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>
                                {t.segment_map?.split(',').join(' ')}
                            </span>
                            <SvActionButton
                                tone="green"
                                size="sm"
                                disabled={disabled}
                                ariaLabel={`Rip ${name}`}
                                onClick={() => onPick(t.id)}
                            >
                                Rip this one
                            </SvActionButton>
                        </li>
                    );
                })}
            </ul>
        </SvPanel>
    );
}
