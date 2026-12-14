import { motion } from 'motion/react';
import { SvProgressBar, sv } from '../../app/components/synapse';
import type { MoveProgress } from '../../types';
import { redactSecrets } from './debugLog';
import { elapsedSeconds, stageLabel, useNow, type ClientOperation } from './operationState';

/** A bar for "working, total unknown": a segment sweeping across the track. */
function IndeterminateBar() {
    return (
        <div
            data-testid="operation-progress-indeterminate"
            role="progressbar"
            aria-busy="true"
            aria-label="Processing, progress unknown"
            style={{
                position: 'relative',
                height: 12,
                background: sv.bg2,
                border: `1px solid ${sv.green}44`,
                overflow: 'hidden',
            }}
        >
            <motion.div
                style={{
                    position: 'absolute',
                    top: 0,
                    bottom: 0,
                    width: '30%',
                    background: `linear-gradient(90deg, transparent, ${sv.green}, transparent)`,
                    boxShadow: `0 0 10px ${sv.green}aa`,
                }}
                animate={{ left: ['-30%', '100%'] }}
                transition={{ duration: 1.4, repeat: Infinity, ease: 'linear' }}
            />
        </div>
    );
}

/**
 * Process status: shown the moment Process is clicked and kept up until the
 * operation ends. Stage label, elapsed seconds, and a bar that is
 * indeterminate until `move_progress` reports a byte total, then real.
 * `MoveProgressPanel` below it keeps the GB / speed / ETA detail.
 */
export function OperationStatusPanel({
    operation,
    move,
}: {
    operation: ClientOperation | null;
    move: MoveProgress | null;
}) {
    const running = !!operation && operation.status === 'running';
    const now = useNow(running);
    if (!operation) return null;
    const elapsed = elapsedSeconds(operation, now);
    const failed = operation.status === 'failed';
    const color = failed ? sv.red : sv.green;
    const knownTotal = !!move && move.total_bytes > 0;
    return (
        <div
            data-testid="operation-status"
            data-status={operation.status}
            data-stage={operation.stage}
            role="status"
            aria-live="polite"
            style={{ display: 'flex', flexDirection: 'column', gap: 8, marginBottom: 12 }}
        >
            <div
                style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 12,
                    fontFamily: sv.mono,
                    fontSize: 12,
                    letterSpacing: '0.2em',
                    textTransform: 'uppercase',
                    color,
                }}
            >
                <span data-testid="operation-stage">› PROCESS · {stageLabel(operation, move)}</span>
                <span data-testid="operation-elapsed" className="sv-tnum" style={{ color: sv.inkDim }}>
                    {elapsed}s
                </span>
            </div>
            {running && (knownTotal ? (
                <SvProgressBar progress={move!.percent} color="green" label="PROCESS" />
            ) : (
                <IndeterminateBar />
            ))}
            {operation.message && !failed && (
                <span style={{ fontFamily: sv.mono, fontSize: 11, color: sv.inkDim }}>
                    {redactSecrets(operation.message)}
                </span>
            )}
            {failed && operation.error && (
                <span data-testid="operation-error" style={{ fontFamily: sv.mono, fontSize: 12, color: sv.red }}>
                    {redactSecrets(operation.error)}
                </span>
            )}
        </div>
    );
}
