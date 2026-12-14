/**
 * Review-page Debug view plumbing (SPEC-052): capped REST/WS logs built only
 * from what the page already sees, and the redaction every rendered or copied
 * string goes through. Logs carry method/path/status/duration and a compact
 * WS summary — never request or response bodies — so a config response's
 * (already redacted) keys never reach them in the first place.
 */
import type { MoveProgress, WebSocketMessage } from '../../types';
import { elapsedSeconds, type ClientOperation } from './operationState';

export const REST_LOG_MAX = 20;
export const WS_LOG_MAX = 30;

export interface RestLogEntry {
    at: number;
    method: string;
    path: string;
    /** HTTP status, or null when the request died in transport. */
    status: number | null;
    durationMs: number;
}

export interface WsLogEntry {
    at: number;
    type: string;
    summary: string;
}

/** Append, keeping only the newest `max` entries. */
export function pushCapped<T>(list: T[], entry: T, max: number): T[] {
    const next = [...list, entry];
    return next.length > max ? next.slice(next.length - max) : next;
}

const SECRET_PATTERNS: RegExp[] = [
    // JWTs (the TMDB Read Access Token is one).
    /eyJ[\w-]+\.[\w-]+(?:\.[\w-]+)?/g,
    // MakeMKV registration keys.
    /\bT-[\w@-]{16,}/g,
    // key=value / key: value pairs for anything secret-named.
    /\b([\w-]*(?:api[_-]?key|token|secret|password|passwd|authorization)[\w-]*)(["']?\s*[=:]\s*)("[^"]*"|'[^']*'|[^\s&,;"']+)/gi,
    // Authorization header values.
    /\bBearer\s+[\w.~+/-]+=*/gi,
];

/** Replace anything that looks like a credential with `[redacted]`. */
export function redactSecrets(text: string): string {
    let out = text;
    out = out.replace(SECRET_PATTERNS[0], '[redacted]');
    out = out.replace(SECRET_PATTERNS[1], '[redacted]');
    out = out.replace(SECRET_PATTERNS[2], (_m, key: string, sep: string) => `${key}${sep}[redacted]`);
    out = out.replace(SECRET_PATTERNS[3], 'Bearer [redacted]');
    return out;
}

/** A URL's path, without its query string (which could carry a token). */
export function pathOnly(input: RequestInfo | URL): string {
    const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    const noQuery = raw.split('?')[0];
    return redactSecrets(noQuery.replace(/^https?:\/\/[^/]+/, ''));
}

function gb(bytes: number): string {
    return `${(bytes / 1e9).toFixed(2)} GB`;
}

/** One line per WS message: what changed, never the whole payload. */
export function summarizeWs(msg: WebSocketMessage): string {
    switch (msg.type) {
        case 'move_progress': {
            const pct = msg.total_bytes > 0 ? Math.round((msg.current_bytes / msg.total_bytes) * 100) : 0;
            return `${msg.source_name} ${gb(msg.current_bytes)}/${gb(msg.total_bytes)} ${pct}%${msg.speed ? ` ${msg.speed}` : ''}${msg.done ? ' done' : ''}`;
        }
        case 'operation_progress':
            return `${msg.status}/${msg.stage}${msg.message ? ` ${msg.message}` : ''}${msg.error ? ` error: ${msg.error}` : ''}`;
        case 'job_update':
            return msg.state ? `state=${msg.state}` : 'progress';
        case 'title_update':
            return `title ${msg.title_id} ${msg.state}${msg.matched_episode ? ` ${msg.matched_episode}` : ''}`;
        case 'subtitle_event':
            return `${msg.status} ${msg.downloaded}/${msg.total}`;
        case 'drive_event':
            return `${msg.drive_id} ${msg.event}`;
        default:
            return '';
    }
}

/** True for a WS message this review page cares about. */
export function isForJob(msg: WebSocketMessage, jobId: number): boolean {
    const id = (msg as { job_id?: unknown }).job_id;
    return id === undefined || id === jobId;
}

/** Looks like an HTML error page (a proxy's 502/504), never shown raw. */
export function looksLikeHtml(text: string): boolean {
    return /<\s*(html|head|body|center|h1|!doctype)\b/i.test(text);
}

/**
 * The text to show for a failed request: a gateway status or an HTML body
 * becomes a plain sentence, everything else is redacted and shown.
 */
export function readableError(message: string, status?: number | null): string {
    if (status === 502 || status === 503 || status === 504 || looksLikeHtml(message)) {
        const code = status ? ` (HTTP ${status})` : '';
        return `The gateway gave up waiting for the server${code}. The work may still be running — check the progress bar or the dashboard.`;
    }
    return redactSecrets(message);
}

export interface ReviewDebugSnapshot {
    jobId: number | null;
    jobState: string | null;
    decisionCount: number;
    operation: ClientOperation | null;
    move: MoveProgress | null;
    /** The move shown is the verified (finished) one. */
    moveDone: boolean;
    rest: RestLogEntry[];
    ws: WsLogEntry[];
}

/** Everything the panel shows, as redacted JSON for the Copy button. */
export function debugJson(snapshot: ReviewDebugSnapshot, now: number = Date.now()): string {
    const op = snapshot.operation;
    return redactSecrets(
        JSON.stringify(
            {
                captured_at: new Date(now).toISOString(),
                job_id: snapshot.jobId,
                job_state: snapshot.jobState,
                decision_count: snapshot.decisionCount,
                operation: op && {
                    operation_id: op.operationId,
                    status: op.status,
                    stage: op.stage,
                    message: op.message,
                    error: op.error,
                    legacy: op.legacy,
                    elapsed_s: elapsedSeconds(op, now),
                    last_update: new Date(op.updatedAt).toISOString(),
                },
                move: snapshot.move && { ...snapshot.move, done: snapshot.moveDone },
                rest: snapshot.rest,
                ws: snapshot.ws,
            },
            null,
            2,
        ),
    );
}

