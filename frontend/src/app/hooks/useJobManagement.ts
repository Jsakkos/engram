/**
 * Job management hook with WebSocket integration
 */

import { useState, useEffect, useCallback, useRef } from 'react';
import { toast } from 'sonner';
import { useWebSocket } from '../../hooks/useWebSocket';
import { ApiError, apiFetch, apiFetchVoid, seasonAnswerBody, skipRipTitle, unskipRipTitle } from '../../api/client';
import { recoveryErrorMessage, retryFromStaging } from '../../api/recoveryClient';
import type { Job, DiscTitle, SeasonAnswer, WebSocketMessage, UpdateStatus, UpdateStatusMessage, ParkedDisc, ParkedDiscsMessage, BackupProgressMessage, MoveProgress, MoveProgressMessage, EncodeProgress,EncodeProgressMessage, EncodeFailure, EncodingStatus, EncodeRetryRequest, EncodeRetryResponse, EncodeClass, EncodeOverrideStatus, EncodeDismissResponse } from '../../types';
import type { ArmedIdentity } from '../components/ArmedDriveCard';

// Trailing-debounce window for refetches triggered by a burst of unknown
// `job_update` messages, so we issue one fetch instead of N.
const UNKNOWN_JOB_REFETCH_DEBOUNCE_MS = 400;

// Title state ordering used when merging REST snapshots with WebSocket-derived
// state. WebSocket state (e.g. "ripping") is more current than a stale REST
// snapshot still reporting "pending". Every state a title can leave "pending"
// for needs a rank above it: an unranked "skipped" tied with "pending", so a
// refetch that started before a skip put the card back to SKIP.
const STATE_PRIORITY: Record<string, number> = {
    pending: 0,
    ripping: 1,
    skipped: 1,
    queued: 2,
    matching: 2,
    matched: 3,
    review: 3,
    completed: 4,
    failed: 4,
};

/**
 * Merge a REST titles snapshot over the titles already held, keeping a title's
 * WebSocket-derived state when it is further along than the snapshot's. The
 * snapshot may have been requested before the update that state came from.
 */
export function mergeRestTitles(existing: DiscTitle[], restTitles: DiscTitle[]): DiscTitle[] {
    return restTitles.map(restTitle => {
        const wsTitle = existing.find(t => t.id === restTitle.id);
        if (!wsTitle) return restTitle;
        const restPriority = STATE_PRIORITY[restTitle.state] ?? 0;
        const wsPriority = STATE_PRIORITY[wsTitle.state] ?? 0;
        // Keep whichever has the more advanced state
        if (wsPriority > restPriority) {
            return { ...restTitle, ...wsTitle };
        }
        return restTitle;
    });
}

// Title states that indicate a title has finished processing.
const TERMINAL_TITLE_STATES = ['matched', 'completed', 'review', 'failed'];

/**
 * Normalize an update-status payload into the UpdateStatus snapshot stored in
 * state. Shared by BOTH the WebSocket `update_status` handler and the REST seed
 * so the two channels can never disagree on a field again — the original bug was
 * that the WS push dropped `is_frozen`, so it silently defaulted to `false` and
 * hid the "Restart now" button on frozen builds.
 */
function toUpdateStatus(raw: Omit<UpdateStatusMessage, 'type'>): UpdateStatus {
    return {
        state: raw.state,
        current_version: raw.current_version,
        latest_version: raw.latest_version ?? null,
        release_notes: raw.release_notes ?? null,
        release_url: raw.release_url ?? null,
        current_release_notes: raw.current_release_notes ?? null,
        current_release_url: raw.current_release_url ?? null,
        download_progress: raw.download_progress ?? null,
        error: raw.error ?? null,
        last_update_error: raw.last_update_error ?? null,
        last_update_success_version: raw.last_update_success_version ?? null,
        is_frozen: raw.is_frozen ?? false,
    };
}

/** The server's reason from a rejected request, for a toast. */
function errorText(error: unknown): string {
    return error instanceof Error && error.message ? error.message : 'Please try again.';
}

/**
 * Fold a `backup_progress` message into the job list. Returns the SAME array
 * reference when no job matched, so React skips the re-render.
 *
 * `speed` and `eta` are coalesced rather than assigned: the backend always
 * sends both keys, but MakeMKV's backup reports a percentage and not a byte
 * rate, so they are usually null. A null must leave the card's existing
 * readout alone instead of blanking it.
 */
export function applyBackupProgress(jobs: Job[], data: Omit<BackupProgressMessage, 'type'>): Job[] {
    const idx = jobs.findIndex(j => j.id === data.job_id);
    if (idx === -1) return jobs;

    const pct = data.total_bytes > 0
        ? Math.min(100, Math.round((data.current_bytes / data.total_bytes) * 100))
        : 0;

    const next = [...jobs];
    next[idx] = {
        ...next[idx],
        progress_percent: pct,
        current_speed: data.speed ?? next[idx].current_speed,
        eta_seconds: data.eta ?? next[idx].eta_seconds,
    };
    return next;
}

/**
 * Fold a `move_progress` message into the in-flight move map (keyed by job
 * id). Returns a NEW map when anything changed, the same one otherwise.
 *
 * Bytes become a 0-100 percent. A null `speed`/`eta` is coalesced against the
 * existing entry (null means "not known for this sample", e.g. the first one).
 * On `done` the entry is removed: the move is verified and over; the
 * completion readout comes from `recordMoveCompleted`, not from this map.
 */
export function applyMoveProgress(
    moves: Map<number, MoveProgress>,
    data: Omit<MoveProgressMessage, 'type'>,
    now: number = Date.now(),
): Map<number, MoveProgress> {
    if (data.done) {
        if (!moves.has(data.job_id)) return moves;
        const next = new Map(moves);
        next.delete(data.job_id);
        return next;
    }
    const prev = moves.get(data.job_id);
    // A new title (TV sweeps move one title after another) starts fresh rather
    // than inheriting the previous title's speed/ETA.
    const sameTitle = prev !== undefined && prev.title_index === data.title_index
        && prev.source_name === data.source_name;
    const percent = data.total_bytes > 0
        ? Math.min(100, (data.current_bytes / data.total_bytes) * 100)
        : 0;
    const next = new Map(moves);
    next.set(data.job_id, {
        job_id: data.job_id,
        title_index: data.title_index,
        source_name: data.source_name,
        current_bytes: data.current_bytes,
        total_bytes: data.total_bytes,
        percent,
        speed: data.speed ?? (sameTitle ? prev?.speed ?? null : null),
        eta: data.eta ?? (sameTitle ? prev?.eta ?? null : null),
        updated_at: now,
    });
    return next;
}

/**
 * Remember a verified move (a `done` message) per job, for the
 * "✓ VERIFIED — N GB transferred" readout and for the review page's
 * "still working" grace window. Non-done messages return the same map.
 */
export function recordMoveCompleted(
    completed: Map<number, MoveProgress>,
    data: Omit<MoveProgressMessage, 'type'>,
    now: number = Date.now(),
): Map<number, MoveProgress> {
    if (!data.done) return completed;
    const next = new Map(completed);
    next.set(data.job_id, {
        job_id: data.job_id,
        title_index: data.title_index,
        source_name: data.source_name,
        current_bytes: data.total_bytes,
        total_bytes: data.total_bytes,
        percent: 100,
        speed: null,
        eta: null,
        updated_at: now,
    });
    return next;
}

/** States in which no organize move can still be running for a job. */
const MOVE_OVER_STATES = new Set(['completed', 'failed', 'review_needed']);

/**
 * Drop a job's in-flight move when a `job_update` says the organize is over.
 * A failed move sends no `done` (nothing was verified), so without this its
 * bar would freeze at the last sample. Same map when nothing changed.
 */
export function clearMoveOnStateChange(
    moves: Map<number, MoveProgress>,
    jobId: number,
    state: string | null | undefined,
): Map<number, MoveProgress> {
    if (!state || !MOVE_OVER_STATES.has(state) || !moves.has(jobId)) return moves;
    const next = new Map(moves);
    next.delete(jobId);
    return next;
}

/**
 * Fold an `encode_progress` message into the in-flight encode map (keyed by
 * file). Returns a NEW map when anything changed, the same one otherwise.
 *
 * An entry is removed on `percent >= 100` or `done` (the backend sends one
 * terminal message per file, success or failure). Null `percent`/`eta`/`speed`
 * are coalesced against the existing entry: null means "unknown this sample".
 */
export function applyEncodeProgress(
    encodes: Map<string, EncodeProgress>,
    data: Omit<EncodeProgressMessage, 'type'>,
): Map<string, EncodeProgress> {
    if (data.done || (data.percent ?? 0) >= 100) {
        if (!encodes.has(data.file)) return encodes;
        const next = new Map(encodes);
        next.delete(data.file);
        return next;
    }
    const prev = encodes.get(data.file);
    const next = new Map(encodes);
    next.set(data.file, {
        file: data.file,
        destination_folder: data.destination_folder,
        percent: data.percent ?? prev?.percent ?? 0,
        eta: data.eta ?? prev?.eta ?? null,
        speed: data.speed ?? prev?.speed ?? null,
        codec: data.codec ?? prev?.codec ?? null,
        // `encode_progress` does not carry the class; it comes from the REST
        // snapshot (or the optimistic retry row) and must survive every sample.
        codec_class: prev?.codec_class ?? null,
        forced: prev?.forced ?? false,
        started_at: prev?.started_at,
    });
    return next;
}

/**
 * Build the in-flight encode map from a `GET /api/encoding` snapshot
 * (`{active, failed}`). A bare array (the pre-retry payload) is still accepted
 * so a stale backend does not blank the panel.
 */
export function encodesFromSnapshot(
    snapshot: EncodingStatus | EncodeProgress[] | null | undefined,
): Map<string, EncodeProgress> {
    const rows = Array.isArray(snapshot) ? snapshot : snapshot?.active ?? [];
    const next = new Map<string, EncodeProgress>();
    for (const row of rows) {
        if ((row.percent ?? 0) >= 100) continue;
        next.set(row.file, { ...row, percent: row.percent ?? 0 });
    }
    return next;
}

/** The recently-failed encodes from a `GET /api/encoding` snapshot, newest first. */
export function failuresFromSnapshot(
    snapshot: EncodingStatus | EncodeProgress[] | null | undefined,
): EncodeFailure[] {
    if (!snapshot || Array.isArray(snapshot)) return [];
    return snapshot.failed ?? [];
}

/**
 * Optimistic state for a Retry click: the failed row leaves `failed` and shows
 * in `active` at 0% until the backend's own `encode_progress` takes over.
 * Pure, so it can be tested and rolled back.
 */
export function applyRetryOptimistic(
    encodes: Map<string, EncodeProgress>,
    failures: EncodeFailure[],
    failure: EncodeFailure,
    codecClass?: EncodeClass,
): { encodes: Map<string, EncodeProgress>; failures: EncodeFailure[] } {
    const nextEncodes = new Map(encodes);
    if (!nextEncodes.has(failure.file)) {
        nextEncodes.set(failure.file, {
            file: failure.file,
            destination_folder: failure.destination_folder,
            percent: 0,
            eta: null,
            speed: null,
            codec: null,
            // Auto: unknown until the classifier runs (the snapshot fills it in).
            codec_class: codecClass ?? null,
            forced: codecClass !== undefined,
            started_at: Date.now() / 1000,
        });
    }
    return {
        encodes: nextEncodes,
        failures: failures.filter((f) => f.source !== failure.source),
    };
}

export function useJobManagement(devMode: boolean = false) {
    const [jobs, setJobs] = useState<Job[]>([]);
    const [titlesMap, setTitlesMap] = useState<Record<number, DiscTitle[]>>({});
    const [updateStatus, setUpdateStatus] = useState<import('../../types').UpdateStatus | null>(null);
    const [disclosure, setDisclosure] = useState<import('../../types').FingerprintDisclosureRequiredMessage | null>(null);
    // Discs detected before first-run setup completed — the backend parks them
    // instead of ripping into unconfirmed paths (P12). Drives the dashboard banner.
    const [parkedDiscs, setParkedDiscs] = useState<ParkedDisc[]>([]);
    // Drives armed with a user-asserted identity (manual disc metadata entry),
    // keyed by drive id — the next disc inserted there adopts the identity
    // instead of going through auto-classification. Populated/cleared by the
    // `drive_armed` broadcast (identity present = armed, null = disarmed or
    // consumed by an insert).
    const [armedDrives, setArmedDrives] = useState<Record<string, ArmedIdentity>>({});
    // Files the post-organize AV1/x265 hook is encoding, keyed by file name.
    // Seeded from GET /api/encoding (late-joining tab), then folded from
    // `encode_progress` messages.
    const [encodes, setEncodes] = useState<Map<string, EncodeProgress>>(() => new Map());
    // In-flight organize moves keyed by job id, from `move_progress`. Kept out
    // of `jobs` on purpose: the job list is rebuilt from REST on every fetch,
    // which would blank a 25-minute progress bar.
    const [moveProgress, setMoveProgress] = useState<Map<number, MoveProgress>>(() => new Map());
    // The last verified move per job (for the "✓ VERIFIED" readout).
    const [completedMoves, setCompletedMoves] = useState<Map<number, MoveProgress>>(() => new Map());
    // Files whose class this tab has fetched since their encode started. The
    // WS message does not carry the class, so each start triggers one snapshot.
    const encodeClassFetched = useRef(new Set<string>());
    // Recently-failed encodes (backend ring buffer, newest first); each row
    // offers Retry. REST-only: refreshed on seed, reconnect and every `done`.
    const [encodeFailures, setEncodeFailures] = useState<EncodeFailure[]>([]);

    // Use WebSocket URL that works with Vite proxy
    // When running on localhost:5173, connects to ws://localhost:5173/ws (proxied to backend)
    // In production, uses the same host as the frontend
    const wsUrl = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws`;

    // Stable ref to fetchJobsAndTitles so the listener/onOpen closures don't go stale
    const fetchRef = useRef<(() => Promise<void>) | undefined>(undefined);
    // Trailing-debounce timer for unknown-job refetches.
    const debouncedRefetchRef = useRef<number | null>(null);
    // Guards against the very first onOpen (initial connect) double-fetching,
    // since the mount effect already performs the initial load.
    const initialConnectRef = useRef(true);

    // Merge a job's REST titles snapshot with any newer WebSocket-derived state.
    const mergeTitles = useCallback((jobId: number, titlesData: DiscTitle[]) => {
        setTitlesMap(prev => {
            const existing = prev[jobId];
            if (!existing) {
                return { ...prev, [jobId]: titlesData };
            }
            return { ...prev, [jobId]: mergeRestTitles(existing, titlesData) };
        });
    }, []);

    const fetchJobsAndTitles = useCallback(async () => {
        try {
            const jobsData = await apiFetch<Job[]>('/api/jobs');
            setJobs(jobsData);

            // Fetch titles for all jobs in parallel; merge each as it resolves.
            const results = await Promise.allSettled(
                jobsData.map(async (job) => {
                    const titlesData = await apiFetch<DiscTitle[]>(`/api/jobs/${job.id}/titles`);
                    return { jobId: job.id, titlesData };
                }),
            );

            let failures = 0;
            for (const result of results) {
                if (result.status === 'fulfilled') {
                    mergeTitles(result.value.jobId, result.value.titlesData);
                } else {
                    failures += 1;
                    console.error('Failed to fetch job titles:', result.reason);
                }
            }
            if (failures > 0) {
                toast.error(
                    `Couldn't load tracks for ${failures} job${failures === 1 ? '' : 's'}. Some details may be missing.`,
                );
            }
        } catch (error) {
            // Top-level failure (job list itself) — surface it; leave state intact.
            console.error('Failed to fetch jobs:', error);
            toast.error('Failed to load jobs from the server. Retrying on the next update.');
        }
    }, [mergeTitles]);

    fetchRef.current = fetchJobsAndTitles;

    const scheduleUnknownJobRefetch = useCallback(() => {
        if (debouncedRefetchRef.current !== null) {
            window.clearTimeout(debouncedRefetchRef.current);
        }
        debouncedRefetchRef.current = window.setTimeout(() => {
            debouncedRefetchRef.current = null;
            fetchRef.current?.();
        }, UNKNOWN_JOB_REFETCH_DEBOUNCE_MS);
    }, []);

    // Seed the update banner from the authoritative REST status. The one-shot
    // startup check broadcasts over WebSocket, so a tab that connects *after* it
    // would otherwise never see the banner; this also pulls `is_frozen` from the
    // source of truth. A reconnect may follow an update+restart, so if the running
    // build no longer matches THIS bundle, hard-reload to pull the new UI (fires
    // once: `index.html` is `no-cache`, so the reloaded bundle's __APP_VERSION__
    // then matches).
    const syncUpdateStatus = useCallback(async () => {
        try {
            const status = await apiFetch<Omit<UpdateStatusMessage, 'type'>>('/api/updates/status');
            if (status.current_version && status.current_version !== __APP_VERSION__) {
                window.location.reload();
                return;
            }
            setUpdateStatus(toUpdateStatus(status));
        } catch {
            // Transient blip (e.g. during reconnect) — retry on the next sync.
        }
    }, []);

    // Seed the parked-disc banner from REST; live changes ride the
    // `parked_discs` WebSocket broadcast (full-list replace).
    const syncParkedDiscs = useCallback(async () => {
        try {
            const data = await apiFetch<{ discs: ParkedDisc[] }>('/api/parked-discs');
            setParkedDiscs(data.discs);
        } catch {
            // Non-critical — the banner just stays as-is until the next sync.
        }
    }, []);

    // Seed armed-drive cards from REST; live changes ride the `drive_armed`
    // broadcast (per-drive delta). Without this the ArmedDriveCard vanishes on a
    // page refresh / socket reconnect even though the backend is still armed.
    const syncArmedDrives = useCallback(async () => {
        try {
            const data = await apiFetch<{ armed: Record<string, ArmedIdentity> }>('/api/manual/armed');
            setArmedDrives(data.armed ?? {});
        } catch {
            // Non-critical — cards just stay as-is until the next sync.
        }
    }, []);

    // Seed in-flight encodes from REST: a tab opened mid-encode has no WS history.
    const syncEncodes = useCallback(async () => {
        try {
            const snapshot = await apiFetch<EncodingStatus | EncodeProgress[]>('/api/encoding');
            setEncodes(encodesFromSnapshot(snapshot));
            setEncodeFailures(failuresFromSnapshot(snapshot));
        } catch {
            // Non-critical — the panel fills in from the next encode_progress.
        }
    }, []);

    // Retry a failed encode, forcing `codecClass` (persisted as the file's pin
    // by the backend) or, for Auto, letting the classifier decide. Optimistically
    // moves the row to `active`; on a refusal, rolls back by resyncing from the
    // server (which knows the truth).
    const retryEncode = useCallback(async (failure: EncodeFailure, codecClass?: EncodeClass) => {
        setEncodes((prev) => applyRetryOptimistic(prev, [], failure, codecClass).encodes);
        setEncodeFailures((prev) => applyRetryOptimistic(new Map(), prev, failure).failures);
        try {
            if (codecClass === undefined) {
                // Auto must mean the classifier: a retry without a class still
                // honours a stored pin, so clear it first. 404 (no such file in
                // the domain) is left for the retry itself to report.
                try {
                    await apiFetchVoid(`/api/encoding/override?file=${encodeURIComponent(failure.source)}`, {
                        method: 'DELETE',
                    });
                } catch (error) {
                    if (!(error instanceof ApiError && error.status === 404)) throw error;
                }
            }
            const body: EncodeRetryRequest = codecClass === undefined
                ? { file: failure.source }
                : { file: failure.source, codec_class: codecClass };
            await apiFetch<EncodeRetryResponse>('/api/encoding/retry', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            toast.success(`Retrying encode of ${failure.file}`);
        } catch (error) {
            if (error instanceof ApiError && error.status === 409) {
                toast.warning(`Already encoding ${failure.file}`);
            } else {
                toast.error(`Could not retry ${failure.file}. ${errorText(error)}`);
            }
            await syncEncodes();
        }
    }, [syncEncodes]);

    // Clear a failed row from the panel (the backend's buffer is in-memory).
    const dismissEncodeFailure = useCallback(async (failure: EncodeFailure) => {
        setEncodeFailures((prev) => prev.filter((f) => f.source !== failure.source));
        try {
            await apiFetch<EncodeDismissResponse>('/api/encoding/dismiss', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ file: failure.source }),
            });
        } catch (error) {
            toast.error(`Could not dismiss ${failure.file}. ${errorText(error)}`);
            await syncEncodes();
        }
    }, [syncEncodes]);

    // The stored codec-class pin for one source (GET /api/encoding/override).
    const loadEncodeOverride = useCallback(async (source: string): Promise<EncodeOverrideStatus | null> => {
        try {
            return await apiFetch<EncodeOverrideStatus>(
                `/api/encoding/override?file=${encodeURIComponent(source)}`,
            );
        } catch {
            return null; // Non-critical: the selector falls back to Auto.
        }
    }, []);

    // Resync on (re)connect so the UI recovers from any drift while disconnected.
    const handleSocketOpen = useCallback(() => {
        if (initialConnectRef.current) {
            // The mount effect already performs the first load; skip it here.
            initialConnectRef.current = false;
            return;
        }
        if (import.meta.env.DEV) {
            console.log('🔌 WebSocket reconnected — resyncing jobs');
        }
        void syncUpdateStatus();
        void syncParkedDiscs();
        void syncArmedDrives();
        void syncEncodes();
        fetchRef.current?.();
    }, [syncUpdateStatus, syncParkedDiscs, syncArmedDrives, syncEncodes]);

    const { isConnected, addMessageListener } = useWebSocket(wsUrl, { onOpen: handleSocketOpen });

    // Clean up the debounce timer on unmount.
    useEffect(() => () => {
        if (debouncedRefetchRef.current !== null) {
            window.clearTimeout(debouncedRefetchRef.current);
        }
    }, []);

    // Initial data fetch
    useEffect(() => {
        if (!devMode) {
            fetchJobsAndTitles();
            void syncUpdateStatus();
            void syncParkedDiscs();
            void syncArmedDrives();
            void syncEncodes();
        }
    }, [devMode, fetchJobsAndTitles, syncUpdateStatus, syncParkedDiscs, syncArmedDrives, syncEncodes]);

    async function cancelJob(jobId: string) {
        try {
            await apiFetchVoid(`/api/jobs/${jobId}/cancel`, { method: 'POST' });
            // Job will update via WebSocket
        } catch (error) {
            console.error('Failed to cancel job:', error);
            toast.error('Failed to cancel the job. Please try again.');
        }
    }

    async function ejectJob(jobId: string) {
        try {
            const result = await apiFetch<{ ejected: boolean; action: string }>(
                `/api/jobs/${jobId}/eject`,
                { method: 'POST' },
            );
            if (!result.ejected) {
                // The rip was still stopped and the salvage still ran, so this
                // is a warning, not an error.
                toast.warning('Ripping stopped, but the drive would not open. Eject the disc manually.');
            } else if (result.action === 'job_cancelled') {
                toast.success('Disc ejected. The job was cancelled because nothing had been ripped yet.');
            } else {
                toast.success('Disc ejected. Finished tracks keep processing; the rest are in review.');
            }
            // Job and track states arrive via WebSocket.
        } catch (error) {
            console.error('Failed to eject disc:', error);
            toast.error('Failed to eject the disc. Please try again.');
        }
    }

    // A refused skip/un-skip means the card disagrees with the server (#754:
    // a Play All row the server had already set aside still showed SKIP). Say
    // why, then refetch so the card shows the server's state, not the stale one.
    async function skipTrack(jobId: string, titleId: number) {
        try {
            await skipRipTitle(Number(jobId), titleId);
            // Track state arrives via WebSocket.
        } catch (error) {
            console.error('Failed to skip track:', error);
            toast.error(`Could not skip that track. ${errorText(error)}`);
            void fetchJobsAndTitles();
        }
    }

    async function unskipTrack(jobId: string, titleId: number) {
        try {
            await unskipRipTitle(Number(jobId), titleId);
        } catch (error) {
            console.error('Failed to un-skip track:', error);
            toast.error(`Could not un-skip that track. ${errorText(error)}`);
            void fetchJobsAndTitles();
        }
    }

    async function advanceJob(jobId: string) {
        try {
            await apiFetchVoid(`/api/jobs/${jobId}/advance`, { method: 'POST' });
            toast.success('Forcing the job to its next step.');
            // Job will update via WebSocket
        } catch (error) {
            console.error('Failed to advance job:', error);
            toast.error('Failed to advance the job. Please try again.');
        }
    }

    async function retryJobFromStaging(jobId: string) {
        try {
            const { job_id } = await retryFromStaging(jobId);
            toast.success(`Retrying from staging as job #${job_id}.`);
            // The new job arrives via WebSocket (job_created).
        } catch (error) {
            console.error('Failed to retry job from staging:', error);
            toast.error(recoveryErrorMessage(error, 'Could not retry this job from staging.'));
        }
    }

    async function clearFinished() {
        try {
            // Both terminal states. DELETE /api/jobs/{id} already accepts COMPLETED
            // and FAILED; only this filter was narrower, which left failed jobs with
            // no dismissal affordance anywhere in the UI.
            // NOTE: raw Job state, so 'failed'. The 'error' rename happens in the
            // Disc adapter, which this hook does not use.
            const finishedJobs = jobs.filter(
                j => j.state === 'completed' || j.state === 'failed',
            );
            await Promise.all(
                finishedJobs.map(job =>
                    apiFetchVoid(`/api/jobs/${job.id}`, { method: 'DELETE' }),
                ),
            );
            // Refresh jobs
            await fetchJobsAndTitles();
        } catch (error) {
            console.error('Failed to clear finished jobs:', error);
            toast.error('Failed to clear finished jobs. Please try again.');
        }
    }

    async function setJobName(
        jobId: number,
        name: string,
        contentType: string,
        season?: number,
    ) {
        try {
            await apiFetchVoid(`/api/jobs/${jobId}/set-name`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name, content_type: contentType, season: season ?? null }),
            });
            // Job will update via WebSocket
        } catch (error) {
            console.error('Failed to set job name:', error);
            toast.error('Failed to save the disc name. Please try again.');
        }
    }

    async function reIdentifyJob(
        jobId: number,
        title: string,
        contentType: string,
        season?: SeasonAnswer,
        tmdbId?: number,
    ) {
        try {
            await apiFetchVoid(`/api/jobs/${jobId}/re-identify`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    title,
                    content_type: contentType,
                    ...seasonAnswerBody(season),
                    tmdb_id: tmdbId ?? null,
                }),
            });
            // Job will update via WebSocket
        } catch (error) {
            console.error('Failed to re-identify job:', error);
            toast.error('Failed to re-identify the disc. Please try again.');
        }
    }

    // Handle WebSocket messages via callback — processes EVERY message, no batching loss
    useEffect(() => {
        if (devMode) return;

        const unsubscribe = addMessageListener((message: WebSocketMessage) => {
            switch (message.type) {
                case 'job_update':
                    setJobs(prev => {
                        const exists = prev.some(j => j.id === message.job_id);
                        if (exists) {
                            return prev.map(job => {
                                if (job.id !== message.job_id) return job;
                                const merged = { ...job, ...message };
                                // A phase change is progress by definition; drop a stale stall
                                // flag until the backend's next tick says otherwise (#718).
                                if (message.state && message.state !== job.state && message.looks_stuck === undefined) {
                                    merged.looks_stuck = false;
                                    merged.stalled_for_seconds = null;
                                }
                                return merged;
                            });
                        }
                        // Unknown job — trigger a (debounced) fetch so a burst
                        // of unknown updates collapses into a single refetch.
                        scheduleUnknownJobRefetch();
                        return prev;
                    });
                    setMoveProgress(prev => clearMoveOnStateChange(prev, message.job_id, message.state));
                    break;

                case 'title_update':
                    setTitlesMap(prev => {
                        const existingTitles = prev[message.job_id];
                        const found = existingTitles?.some(t => t.id === message.title_id);
                        if (!found && import.meta.env.DEV) {
                            console.warn('⚠️ title_update for unknown title_id:', message.title_id,
                                'existing ids:', existingTitles?.map(t => t.id) ?? 'NO_TITLES_FOR_JOB');
                        }
                        const updated = {
                            ...prev,
                            [message.job_id]: existingTitles?.map(title =>
                                title.id === message.title_id
                                    ? {
                                        ...title,
                                        ...message,
                                        // Map WebSocket 'error' field to title's error_message
                                        error_message: message.error ?? title.error_message,
                                    }
                                    : title
                            ) || []
                        };

                        // Check if all titles are terminal but job might still be active
                        const updatedTitles = updated[message.job_id];
                        if (updatedTitles && updatedTitles.length > 0) {
                            const allDone = updatedTitles.every(t => TERMINAL_TITLE_STATES.includes(t.state));
                            if (allDone) {
                                // Schedule a refresh to catch missed job_update messages
                                setTimeout(() => fetchRef.current?.(), 3000);
                            }
                        }

                        return updated;
                    });
                    break;

                case 'titles_discovered':
                    setTitlesMap(prev => ({
                        ...prev,
                        [message.job_id]: (message.titles as DiscTitle[]).map(t => ({
                            ...t,
                            state: t.state || 'pending' as const,
                        })),
                    }));

                    // Update job with discovered metadata
                    setJobs(prev => prev.map(job =>
                        job.id === message.job_id
                            ? {
                                ...job,
                                content_type: message.content_type,
                                detected_title: message.detected_title,
                                detected_season: message.detected_season
                            }
                            : job
                    ));
                    break;

                case 'drive_event':
                    if (import.meta.env.DEV) {
                        console.log('🔵 Drive event received:', {
                            event: message.event,
                            drive_id: message.drive_id,
                            volume_label: message.volume_label
                        });
                    }
                    fetchRef.current?.();
                    break;

                case 'backup_progress':
                    setJobs(prev => applyBackupProgress(prev, message));
                    break;

                case 'move_progress':
                    setMoveProgress(prev => applyMoveProgress(prev, message));
                    if (message.done) setCompletedMoves(prev => recordMoveCompleted(prev, message));
                    break;

                case 'encode_progress':
                    // An encode started (or an Auto retry began): fetch the snapshot
                    // once for its class, which `encode_progress` does not carry.
                    if (message.done) {
                        encodeClassFetched.current.delete(message.file);
                    } else if (!encodeClassFetched.current.has(message.file)) {
                        encodeClassFetched.current.add(message.file);
                        void syncEncodes();
                    }
                    setEncodes(prev => applyEncodeProgress(prev, message));
                    // A finished encode may have failed; failures are REST-only,
                    // and the backend records one before sending `done`.
                    if (message.done) void syncEncodes();
                    break;

                case 'subtitle_event':
                    setJobs(prev => prev.map(job =>
                        job.id === message.job_id
                            ? {
                                ...job,
                                subtitle_status: message.status,
                                subtitles_downloaded: message.downloaded,
                                subtitles_total: message.total,
                                subtitles_failed: message.failed_count
                            }
                            : job
                    ));
                    break;

                case 'update_status': {
                    setUpdateStatus(toUpdateStatus(message as UpdateStatusMessage));
                    break;
                }

                case 'fingerprint_disclosure_required': {
                    const msg = message as import('../../types').FingerprintDisclosureRequiredMessage;
                    setDisclosure(msg);
                    break;
                }

                case 'parked_discs':
                    setParkedDiscs((message as ParkedDiscsMessage).discs);
                    break;

                case 'drive_armed': {
                    const driveId = message.drive_id;
                    const identity = message.identity;
                    setArmedDrives(prev => {
                        const next = { ...prev };
                        if (identity) next[driveId] = identity;
                        else delete next[driveId];
                        return next;
                    });
                    break;
                }

                default:
                    break;
            }
        });

        return unsubscribe;
    }, [addMessageListener, devMode, scheduleUnknownJobRefetch, syncEncodes]);

    return {
        jobs,
        titlesMap,
        isConnected,
        updateStatus,
        parkedDiscs,
        armedDrives,
        encodes,
        moveProgress,
        completedMoves,
        encodeFailures,
        retryEncode,
        dismissEncodeFailure,
        loadEncodeOverride,
        cancelJob,
        ejectJob,
        advanceJob,
        skipTrack,
        unskipTrack,
        retryJobFromStaging,
        clearFinished,
        setJobName,
        reIdentifyJob,
        disclosure,
        clearDisclosure: () => setDisclosure(null),
    };
}
