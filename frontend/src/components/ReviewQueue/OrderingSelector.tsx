import { useState } from 'react';
import { sv } from '../../app/components/synapse';
import { TvdbAttribution } from './TvdbAttribution';
import type { OrderingOption } from './types';

/**
 * Per-show episode-ordering picker (#200). Only rendered when the show has a
 * divergent alternative ordering (DVD/digital/...) — i.e. the common
 * single-ordering case never sees it. Selecting an ordering persists it for the
 * whole show and reorganizes future rips; the canonical (aired) identity used
 * for matching, history, and the fingerprint network is unaffected.
 */
export function OrderingSelector({
    options,
    current,
    onChange,
    reselectable,
    onRetry,
}: {
    options: OrderingOption[];
    current: string;
    onChange: (ordering: string) => void | Promise<void>;
    /** An ordering that fires onChange even when it is already `current`. */
    reselectable?: string;
    /**
     * Re-picking the active ordering re-runs matching in it (#936): after a
     * failed cycle there is otherwise no way to retry short of switching to the
     * other ordering and back. Without it, re-picking does nothing.
     */
    onRetry?: () => void | Promise<void>;
}) {
    const [busy, setBusy] = useState(false);

    const handle = async (next: string) => {
        if (busy) return;
        const isRetry = next === current && next !== reselectable;
        if (isRetry && !onRetry) return;
        setBusy(true);
        try {
            if (isRetry) await onRetry!();
            else await onChange(next);
        } finally {
            setBusy(false);
        }
    };

    const activeDiverges = options.find((o) => o.ordering === current)?.diverges ?? false;

    return (
        <div
            style={{
                display: 'flex',
                alignItems: 'center',
                gap: 10,
                flexWrap: 'wrap',
                padding: '10px 12px',
                background: sv.bg0,
                border: `1px solid ${sv.lineMid}`,
            }}
        >
            <span
                style={{
                    fontFamily: sv.mono,
                    fontSize: 10,
                    letterSpacing: '0.14em',
                    textTransform: 'uppercase',
                    color: sv.inkDim,
                }}
            >
                Episode ordering
            </span>
            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                {options.map((opt) => {
                    const selected = opt.ordering === current;
                    return (
                        <button
                            key={opt.ordering}
                            type="button"
                            disabled={busy}
                            onClick={() => handle(opt.ordering)}
                            title={
                                selected && onRetry && opt.ordering !== reselectable
                                    ? `Re-run matching in ${opt.label}`
                                    : opt.diverges
                                      ? `${opt.label} renumbers some episodes on this disc`
                                      : opt.label
                            }
                            style={{
                                fontFamily: sv.mono,
                                fontSize: 11,
                                letterSpacing: '0.04em',
                                padding: '5px 10px',
                                cursor: busy ? 'wait' : 'pointer',
                                background: selected ? sv.cyan : 'transparent',
                                color: selected ? sv.bg0 : sv.inkDim,
                                border: `1px solid ${selected ? sv.cyan : sv.lineMid}`,
                                fontWeight: selected ? 700 : 400,
                            }}
                        >
                            {opt.label}
                            {opt.diverges && !selected ? ' •' : ''}
                        </button>
                    );
                })}
            </div>
            <span style={{ fontFamily: sv.sans, fontSize: 10, color: sv.inkDim }}>
                {current === 'tvdb'
                    ? 'Matching and files use TheTVDB numbering for this show.'
                    : activeDiverges
                      ? 'Files use this ordering; matching & history stay canonical.'
                      : 'Aired order: matches the canonical numbering.'}
            </span>
            {options.some((o) => o.ordering === 'tvdb') && <TvdbAttribution />}
        </div>
    );
}
