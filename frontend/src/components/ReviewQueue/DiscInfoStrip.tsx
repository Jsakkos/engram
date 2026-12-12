import type { CSSProperties } from 'react';
import { sv } from '../../app/components/synapse';
import type { Job } from '../../types';
import { discInfoChips } from './discInfo';

const chipStyle: CSSProperties = {
    display: 'inline-flex',
    alignItems: 'baseline',
    gap: 6,
    padding: '3px 8px',
    border: `1px solid ${sv.line}`,
    background: sv.bg1,
    fontFamily: sv.mono,
    fontSize: 11,
    lineHeight: 1.4,
    maxWidth: '100%',
    minWidth: 0,
};

const keyStyle: CSSProperties = {
    color: sv.inkDim,
    fontSize: 9,
    letterSpacing: '0.18em',
    textTransform: 'uppercase',
    flexShrink: 0,
};

const valueStyle: CSSProperties = {
    color: sv.ink,
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
};

/**
 * Mono key/value chips naming the disc a review job came from (#977). Once a
 * title is detected the header no longer shows the volume label, so six
 * review jobs from one series all read the same; this strip is what tells
 * them apart, above all beside the season picker.
 */
export function DiscInfoStrip({ job, testid = 'disc-info-strip' }: { job: Job; testid?: string }) {
    const chips = discInfoChips(job);
    return (
        <div
            data-testid={testid}
            aria-label="Disc information"
            style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}
        >
            {chips.map((chip) => (
                <span
                    key={chip.key}
                    data-chip={chip.key}
                    style={chipStyle}
                    title={chip.title ?? `${chip.label}: ${chip.value}`}
                >
                    <span style={keyStyle}>{chip.label}</span>
                    <span className="sv-tnum" style={valueStyle}>
                        {chip.value}
                    </span>
                </span>
            ))}
        </div>
    );
}
