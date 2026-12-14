import { useState } from 'react';
import type { CSSProperties } from 'react';
import { sv } from '../../app/components/synapse';
import { debugJson, redactSecrets, type ReviewDebugSnapshot } from './debugLog';
import { elapsedSeconds, useNow } from './operationState';

const sectionTitle: CSSProperties = {
    fontFamily: sv.mono,
    fontSize: 10,
    fontWeight: 700,
    letterSpacing: '0.20em',
    textTransform: 'uppercase',
    color: sv.cyan,
    margin: '10px 0 4px',
};

const pre: CSSProperties = {
    fontFamily: sv.mono,
    fontSize: 11,
    lineHeight: 1.5,
    color: sv.inkDim,
    margin: 0,
    whiteSpace: 'pre-wrap',
    wordBreak: 'break-all',
};

function clock(ms: number | null | undefined): string {
    if (!ms) return '—';
    return new Date(ms).toISOString().slice(11, 23);
}

/**
 * The review page's under-the-hood view (SPEC-052): the Process operation,
 * the page's own recent REST calls and WS events, the live move, and the
 * job state. Plain text, capped, redacted; built only from what the page has.
 */
export function ReviewDebugPanel(snapshot: ReviewDebugSnapshot) {
    const [copied, setCopied] = useState<'idle' | 'ok' | 'failed'>('idle');
    const { operation: op, move, rest, ws } = snapshot;
    const now = useNow(op?.status === 'running');

    const copy = async () => {
        try {
            await navigator.clipboard.writeText(debugJson(snapshot));
            setCopied('ok');
        } catch {
            setCopied('failed');
        }
    };

    const opLines = op
        ? [
              `id       ${op.operationId ?? '(none yet)'}${op.legacy ? '  [legacy fallback]' : ''}`,
              `status   ${op.status}`,
              `stage    ${op.stage}`,
              `elapsed  ${elapsedSeconds(op, now)}s`,
              `updated  ${clock(op.updatedAt)}`,
              `message  ${op.message || '—'}`,
              `error    ${op.error ?? '—'}`,
          ].join('\n')
        : 'No process operation on this page yet.';

    const moveLines = move
        ? [
              `source   ${move.source_name}`,
              `title    #${move.title_index ?? '—'}`,
              `bytes    ${move.current_bytes} / ${move.total_bytes}`,
              `percent  ${move.percent.toFixed(1)}%`,
              `speed    ${move.speed ?? '—'}`,
              `eta      ${move.eta != null ? `${move.eta}s` : '—'}`,
              `done     ${snapshot.moveDone ? 'yes (verified)' : 'no'}`,
          ].join('\n')
        : 'No move in flight.';

    const restLines = rest.length
        ? rest
              .map((e) => `${clock(e.at)}  ${e.method.padEnd(6)} ${e.path}  ${e.status ?? 'ERR'}  ${e.durationMs}ms`)
              .join('\n')
        : 'No requests captured yet.';

    const wsLines = ws.length
        ? ws.map((e) => `${clock(e.at)}  ${e.type}${e.summary ? `  ${e.summary}` : ''}`).join('\n')
        : 'No events captured yet.';

    return (
        <div
            data-testid="review-debug-panel"
            style={{
                background: sv.bg0,
                border: `1px solid ${sv.lineMid}`,
                padding: '10px 14px',
                marginBottom: 16,
            }}
        >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                <span style={{ ...sectionTitle, margin: 0, color: sv.magenta }}>› Debug</span>
                <button
                    type="button"
                    onClick={copy}
                    data-testid="review-debug-copy"
                    style={{
                        background: 'transparent',
                        border: `1px solid ${sv.cyan}55`,
                        color: sv.cyan,
                        fontFamily: sv.mono,
                        fontSize: 10,
                        letterSpacing: '0.2em',
                        textTransform: 'uppercase',
                        padding: '4px 10px',
                        cursor: 'pointer',
                    }}
                >
                    {copied === 'ok' ? 'Copied' : copied === 'failed' ? 'Copy failed' : 'Copy JSON'}
                </button>
            </div>
            <div style={sectionTitle}>Job</div>
            <pre style={pre} data-testid="review-debug-job">
                {redactSecrets(`job      ${snapshot.jobId ?? '—'}\nstate    ${snapshot.jobState ?? '—'}\ndecisions ${snapshot.decisionCount}`)}
            </pre>
            <div style={sectionTitle}>Operation</div>
            <pre style={pre} data-testid="review-debug-operation">{redactSecrets(opLines)}</pre>
            <div style={sectionTitle}>Move</div>
            <pre style={pre} data-testid="review-debug-move">{redactSecrets(moveLines)}</pre>
            <div style={sectionTitle}>REST (last {rest.length})</div>
            <pre style={pre} data-testid="review-debug-rest">{redactSecrets(restLines)}</pre>
            <div style={sectionTitle}>WebSocket (last {ws.length})</div>
            <pre style={pre} data-testid="review-debug-ws">{redactSecrets(wsLines)}</pre>
        </div>
    );
}
