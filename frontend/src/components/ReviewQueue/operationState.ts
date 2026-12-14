import { useEffect, useState } from 'react';
import type { MoveProgress, OperationStage, OperationStatus } from '../../types';

/** The review page's view of one Process run (SPEC-052). */
export interface ClientOperation {
    /** Null until the backend answered (or for the legacy fallback). */
    operationId: string | null;
    status: OperationStatus;
    stage: OperationStage;
    message: string;
    error: string | null;
    /** `Date.now()` of the click. */
    startedAt: number;
    /** `Date.now()` of the last stage/status change seen. */
    updatedAt: number;
    decisionCount: number;
    /** Running the old blocking `/review/batch` + `/process-matched` sequence. */
    legacy: boolean;
    /**
     * No operation record to follow (backend restarted, or the legacy request
     * died in transport mid-move): poll the job's own state instead.
     */
    followJob: boolean;
}

export const STAGE_LABEL: Record<OperationStage, string> = {
    queued: 'Starting',
    submitting: 'Submitting selections',
    processing: 'Processing titles',
    organizing: 'Organizing files',
    finalizing: 'Verifying and finishing',
    done: 'Done',
};

/** The label for the operation's current stage, refined by live move bytes. */
export function stageLabel(op: ClientOperation, move: MoveProgress | null): string {
    if (op.status === 'failed') return 'Failed';
    if (op.status === 'succeeded') return 'Done';
    if (move) return 'Moving bytes';
    if (op.legacy) return `${STAGE_LABEL[op.stage]} (compatibility mode)`;
    return STAGE_LABEL[op.stage];
}

/** Whole seconds from the click to `now` (running) or to the last update (ended). */
export function elapsedSeconds(op: ClientOperation, now: number): number {
    const end = op.status === 'running' ? Math.max(now, op.startedAt) : op.updatedAt;
    return Math.max(0, Math.floor((end - op.startedAt) / 1000));
}

/** `Date.now()`, refreshed every second while `ticking`. */
export function useNow(ticking: boolean): number {
    const [now, setNow] = useState(() => Date.now());
    useEffect(() => {
        if (!ticking) return;
        const id = window.setInterval(() => setNow(Date.now()), 1000);
        return () => window.clearInterval(id);
    }, [ticking]);
    return now;
}
