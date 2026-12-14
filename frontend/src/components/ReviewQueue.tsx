import { useState, useEffect, useMemo, useRef, useCallback } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { motion } from 'motion/react';
import { Save, Package, Keyboard, Bug } from 'lucide-react';
import { IcoDisc, IcoPlay, IcoRetry, IcoError } from '../app/components/icons';
import type { CSSProperties, FocusEvent, ReactNode } from 'react';
import { Job, DiscTitle, type MoveProgress, type OperationProgressMessage, type OperationRecord, type OperationStatus, type SeasonAnswer } from '../types';
import { applyMoveProgress, recordMoveCompleted } from '../app/hooks/useJobManagement';
import { MoveProgressPanel } from '../app/components/DiscCard/MoveProgressPanel';
import { isTransportFailure, moveStillWorking, ReviewHttpError, STILL_WORKING_MESSAGE } from './ReviewQueue/moveGrace';
import { formatDuration, formatSize, titleDisplayName, buildInitialSelections, mergeEditedValues, parseMatchDetails, effectiveOrdering, orderingSelectorHeading, isHeldMovieExtra, movieExtrasOnlyTitles, movieReviewNotice, movieReviewTitles, applyTitleAction, buildReviewDecisions, savedDiscardReason, COPYRIGHT_LOOP_REASON, type DiscardReason, type MovieReviewNotice, type TitleAction } from './ReviewQueue/utils';
import { MovieExtrasOnlyAction } from './ReviewQueue/MovieExtrasOnlyAction';
import { EPISODE_CONFIG, MATCHING_CONFIG } from '../config/constants';
import { SvActionButton, SvAtmosphere, SvBadge, SvLabel, SvNotice, SvPageHeader, SvPanel, sv } from '../app/components/synapse';
import { useSeasonRoster } from '../hooks/useSeasonRoster';
import { useWebSocket } from '../hooks/useWebSocket';
import { assignmentsByCode, buildCandidates, collidingCodes, computeCoverage, normalizeEpisodeCode, selectionCollides, suggestGapCode } from './ReviewQueue/coverage';
import { SeasonRosterStrip } from './ReviewQueue/SeasonRosterStrip';
import { DiscInfoStrip } from './ReviewQueue/DiscInfoStrip';
import { OrderingSelector } from './ReviewQueue/OrderingSelector';
import { TvdbSuggestionNotice } from './ReviewQueue/TvdbSuggestionNotice';
import { TvdbAttribution } from './ReviewQueue/TvdbAttribution';
import { TitleList } from './ReviewQueue/TitleList';
import { Inspector } from './ReviewQueue/Inspector';
import { ReviewSplit } from './ReviewQueue/ReviewSplit';
import { llmErrorToFeedback, llmResultToFeedback, type LLMFeedback } from './ReviewQueue/llmFeedback';
import { ApiError, getProcessOperation, runLLMMatch, reassignEpisode, setShowOrdering, setEpisodeNamespace, dismissTvdbSuggestion, startProcess, submitReviewBatch, rematchTitle, reIdentifyJob, type ProcessStartResponse, type ReviewDecisionPayload } from '../api/client';
import { OperationStatusPanel } from './ReviewQueue/OperationStatusPanel';
import type { ClientOperation } from './ReviewQueue/operationState';
import { ReviewDebugPanel } from './ReviewQueue/ReviewDebugPanel';
import { isForJob, pathOnly, pushCapped, readableError, REST_LOG_MAX, summarizeWs, WS_LOG_MAX, type RestLogEntry, type WsLogEntry } from './ReviewQueue/debugLog';
import { IdentityGate } from './ReviewQueue/IdentityGate';
import { ShortcutsOverlay } from './ReviewQueue/ShortcutsOverlay';
import { useReviewShortcuts } from './ReviewQueue/useReviewShortcuts';
import type { ReviewShortcut } from './ReviewQueue/keymap';
import { isIdentityUnresolved } from './ReviewQueue/identity';
import { getRerippableStateFromTitle } from './ReviewQueue/rerip';
import { canStartRip, startRipErrorMessage } from './ReviewQueue/startRip';
import { DamagedTrackNotice } from './ReviewQueue/DamagedTrackNotice';
import { ReviewReasonNotice } from './ReviewQueue/ReviewReasonNotice';
import { MovieConflictNotice, type ConflictResolution } from './ReviewQueue/MovieConflictNotice';
import { PlayerControls } from './ReviewQueue/PlayerControls';
import { SubtitleUploadModal } from './ReviewQueue/SubtitleUploadModal';
import { isLocalProvider } from '../utils/localModels';

/** Heading notice of the movie review, by `movieReviewNotice`. */
const MOVIE_REVIEW_NOTICE_TEXT: Record<MovieReviewNotice, string> = {
    conflict: '› THIS MOVIE IS ALREADY IN THE LIBRARY. REPLACE IT, KEEP BOTH, OR DISCARD THIS RIP.',
    nothing_selectable:
        '› NO TITLE IS LEFT TO SELECT AS THE FEATURE. FILE THE REST AS EXTRAS, OR CANCEL THIS JOB FROM THE DASHBOARD.',
    held_extras:
        '› BONUS TRACKS FOUND. DISCARD ANY YOU DON’T WANT, THEN SELECT THE FEATURE. THE REST GO TO EXTRAS.',
    pick_version: '› MULTIPLE FEATURE-LENGTH TITLES DETECTED. SELECT THE CORRECT VERSION TO KEEP.',
};

/** Uppercase mono caption styling, reused for metadata rows. */
const monoLabelStyle: CSSProperties = {
    fontFamily: sv.mono,
    fontSize: 11,
    color: sv.inkDim,
};

/** Single-line clipping with ellipsis overflow. */
const truncateStyle: CSSProperties = {
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
};

/** Shared base for bare (borderless-chrome) inputs. */
const fieldBaseStyle: CSSProperties = {
    background: sv.bg0,
    border: `1px solid ${sv.lineMid}`,
    color: sv.ink,
    fontFamily: sv.mono,
    outline: 'none',
};

/** Highlight an input's border on focus. */
function applyFieldFocus(e: FocusEvent<HTMLElement>): void {
    e.currentTarget.style.borderColor = sv.cyan;
}

/** Restore an input's border on blur. */
function applyFieldBlur(e: FocusEvent<HTMLElement>): void {
    e.currentTarget.style.borderColor = sv.lineMid;
}

/**
 * Synapse text input — used for the Edition tag field on movie titles.
 */
function SvTextInput({
    value,
    onChange,
    placeholder,
    list,
    ariaLabel,
    style,
}: {
    value: string;
    onChange: (v: string) => void;
    placeholder?: string;
    list?: string;
    ariaLabel?: string;
    style?: CSSProperties;
}) {
    return (
        <input
            type="text"
            value={value}
            onChange={(e) => onChange(e.target.value)}
            placeholder={placeholder}
            list={list}
            aria-label={ariaLabel}
            style={{
                ...fieldBaseStyle,
                width: '100%',
                padding: '7px 12px',
                fontSize: 12,
                letterSpacing: '0.04em',
                transition: 'border-color 120ms, box-shadow 120ms',
                ...style,
            }}
            onFocus={(e) => {
                applyFieldFocus(e);
                e.currentTarget.style.boxShadow = `0 0 8px ${sv.cyan}33`;
            }}
            onBlur={(e) => {
                applyFieldBlur(e);
                e.currentTarget.style.boxShadow = 'none';
            }}
        />
    );
}

/**
 * Small uniform header-action button for the ReviewQueue. Inline-styled with
 * sv tokens so it matches the `SvPageHeader` chrome.
 */
function HeaderButton({
    color,
    onClick,
    disabled,
    icon,
    ariaKeyShortcuts,
    ariaLabel,
    ariaPressed,
    testId,
    children,
}: {
    color: string;
    onClick: () => void;
    disabled?: boolean;
    icon?: ReactNode;
    ariaKeyShortcuts?: string;
    ariaLabel?: string;
    ariaPressed?: boolean;
    testId?: string;
    children: ReactNode;
}) {
    const base: CSSProperties = {
        height: 32,
        display: 'inline-flex',
        alignItems: 'center',
        gap: 8,
        padding: '0 12px',
        background: sv.bg0,
        border: `1px solid ${color}55`,
        color,
        fontFamily: sv.mono,
        fontSize: 11,
        fontWeight: 700,
        letterSpacing: '0.20em',
        textTransform: 'uppercase',
        cursor: disabled ? 'not-allowed' : 'pointer',
        opacity: disabled ? 0.5 : 1,
        boxShadow: `0 0 8px ${color}33`,
        transition: 'border-color 120ms, box-shadow 120ms',
    };
    return (
        <button
            onClick={onClick}
            disabled={disabled}
            aria-keyshortcuts={ariaKeyShortcuts}
            aria-label={ariaLabel}
            aria-pressed={ariaPressed}
            data-testid={testId}
            style={base}
            onMouseEnter={(e) => {
                if (disabled) return;
                e.currentTarget.style.borderColor = color;
                e.currentTarget.style.boxShadow = `0 0 14px ${color}66`;
            }}
            onMouseLeave={(e) => {
                e.currentTarget.style.borderColor = `${color}55`;
                e.currentTarget.style.boxShadow = `0 0 8px ${color}33`;
            }}
        >
            {icon}
            <span>{children}</span>
        </button>
    );
}

/** FastAPI's `{"detail": "..."}` error body, when it is one. */
function detailOf(body: string): string | null {
    try {
        const detail = (JSON.parse(body) as { detail?: unknown }).detail;
        return typeof detail === 'string' ? detail : null;
    } catch {
        return null;
    }
}

/** The running operation a 409 from `POST /process` names. */
function operationIdOf(body: string): string | null {
    try {
        const id = (JSON.parse(body) as { operation_id?: unknown }).operation_id;
        return typeof id === 'string' ? id : null;
    } catch {
        return null;
    }
}

function ReviewQueue() {
    const { jobId } = useParams<{ jobId: string }>();
    const currentJobIdRef = useRef(jobId);
    const jobFetchVersionRef = useRef(0);
    useEffect(() => {
        currentJobIdRef.current = jobId;
        return () => { currentJobIdRef.current = undefined; };
    }, [jobId]);
    const navigate = useNavigate();
    const [job, setJob] = useState<Job | null>(null);
    const [titles, setTitles] = useState<DiscTitle[]>([]);
    const [isLoading, setIsLoading] = useState(true);
    const [isSaving, setIsSaving] = useState(false);
    const [isProcessing, setIsProcessing] = useState(false);
    const [isRematching, setIsRematching] = useState(false);
    const [error, setError] = useState<string | null>(null);
    // A save whose request failed in transport while its organize move is
    // still running server-side (see ReviewQueue/moveGrace.ts).
    const [stillWorking, setStillWorking] = useState<string | null>(null);
    // This job's organize move, from `move_progress` (the save blocks on it).
    const [move, setMove] = useState<MoveProgress | null>(null);
    const [verifiedMove, setVerifiedMove] = useState<MoveProgress | null>(null);
    // Read from the save handlers' catch blocks, which close over stale state.
    const moveRef = useRef<{ active: MoveProgress | null; completedAt: number | null }>({
        active: null,
        completedAt: null,
    });

    // Non-blocking Process (SPEC-052): the operation the status panel follows.
    const [operation, setOperation] = useState<ClientOperation | null>(null);
    const operationRef = useRef<ClientOperation | null>(null);
    operationRef.current = operation;
    // Guards the terminal handling, which both the WS event and the poll reach.
    const terminalHandledRef = useRef<string | null>(null);
    // The WS listener is registered once per job; it reaches the current
    // render's handler through this ref.
    const operationEventRef = useRef<(msg: OperationProgressMessage) => void>(() => {});
    const patchOperation = useCallback((patch: Partial<ClientOperation>) => {
        setOperation((prev) => (prev ? { ...prev, ...patch, updatedAt: Date.now() } : prev));
    }, []);

    // Debug view (SPEC-052): off by default; the logs are captured always (in
    // refs, so capturing does not re-render the page) and shown when it opens.
    const [debugOpen, setDebugOpen] = useState(false);
    const debugOpenRef = useRef(false);
    debugOpenRef.current = debugOpen;
    const restLogRef = useRef<RestLogEntry[]>([]);
    const wsLogRef = useRef<WsLogEntry[]>([]);
    const [, setDebugTick] = useState(0);
    const bumpDebug = useCallback(() => {
        if (debugOpenRef.current) setDebugTick((t) => t + 1);
    }, []);

    /** `fetch`, recording method/path/status/duration (never bodies) for the Debug view. */
    const trackedFetch = useCallback(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
        const started = performance.now();
        const method = (init?.method ?? 'GET').toUpperCase();
        const record = (status: number | null) => {
            restLogRef.current = pushCapped(
                restLogRef.current,
                { at: Date.now(), method, path: pathOnly(input), status, durationMs: Math.round(performance.now() - started) },
                REST_LOG_MAX,
            );
            bumpDebug();
        };
        try {
            const res = await fetch(input, init);
            record(res.status);
            return res;
        } catch (e) {
            record(null);
            throw e;
        }
    }, [bumpDebug]);

    /**
     * Route a failed save: a transport failure during a live (or just-verified)
     * move is the proxy giving up, not the save failing, so it gets the
     * "still working" notice instead of an error. Everything else is an error,
     * never a proxy's raw HTML page. Returns true for the "still working" case.
     */
    const reportSaveFailure = (err: unknown, fallback: string): boolean => {
        if (
            isTransportFailure(err)
            && moveStillWorking(moveRef.current.active, moveRef.current.completedAt)
        ) {
            setStillWorking(STILL_WORKING_MESSAGE);
            return true;
        }
        const status = (err as { status?: unknown } | null)?.status;
        setError(readableError(err instanceof Error ? err.message : fallback, typeof status === 'number' ? status : null));
        return false;
    };

    // Per-title state
    const [selectedEpisodes, setSelectedEpisodes] = useState<Record<number, string>>({});
    const [selectedEditions, setSelectedEditions] = useState<Record<number, string>>({});
    const [titleActions, setTitleActions] = useState<Record<number, TitleAction>>({});
    // Why a staged "skip" was discarded (SPEC-054); seeded from the saved
    // match_details so a reload still shows a copyright loop as one.
    const [discardReasons, setDiscardReasons] = useState<Record<number, DiscardReason>>({});
    const editedReviewIdsRef = useRef(new Set<number>());
    const [selectedTitleId, setSelectedTitleId] = useState<number | null>(null);
    const [rematchNotice, setRematchNotice] = useState<string | null>(null);
    const [llmFeedback, setLlmFeedback] = useState<Record<number, LLMFeedback | null>>({});
    // Changing the selected title does not finish its request. Track each pending
    // title so returning to it cannot re-enable its controls while inference runs.
    const [llmMatchingIds, setLlmMatchingIds] = useState<Set<number>>(() => new Set());
    const [orderingError, setOrderingError] = useState<string | null>(null);
    const [aiEpisodeMatchingEnabled, setAiEpisodeMatchingEnabled] = useState(false);
    const [aiProviderConfigured, setAiProviderConfigured] = useState(false);
    // null until /api/config answers; treated as configured so the identity
    // step is never skipped on a slow or failed config fetch.
    const [tmdbConfigured, setTmdbConfigured] = useState<boolean | null>(null);
    const [identifyError, setIdentifyError] = useState<string | null>(null);
    const [showShortcuts, setShowShortcuts] = useState(false);
    // Set when a shortcut moved the selection, so focus follows it to the row
    // (a click already has focus where it needs to be).
    const focusRowRef = useRef(false);

    // The show is not established, so episode assignment would target a roster
    // nobody has chosen (#715). Held in a ref too so the websocket listener
    // below, registered once per job, sees the live value.
    const identityGated = !!job && isIdentityUnresolved(job, titles, { tmdbConfigured: tmdbConfigured ?? true });
    const identityGatedRef = useRef(identityGated);
    identityGatedRef.current = identityGated;
    const refreshJobRef = useRef<() => Promise<void>>(async () => {});

    // Bulk multiselect — ids checked for bulk actions (independent of the
    // single inspected title). `lastBulkClickRef` anchors shift-click ranges.
    const [bulkSelectedIds, setBulkSelectedIds] = useState<Set<number>>(new Set());
    const lastBulkClickRef = useRef<number | null>(null);

    // Review-page season picker (#370): backstop for jobs that reached review
    // with the season still unknown (the modal's "All Seasons" path, legacy jobs).
    const [seasonOverride, setSeasonOverride] = useState<number | null>(null);

    const { roster, error: rosterError, episodeName, reload: reloadRoster } = useSeasonRoster(
        jobId,
        seasonOverride,
    );

    // Persist a per-show ordering choice (#200), then refetch the roster so the
    // projection/divergence reflect it. Ordering is a show property, so it is
    // stored by tmdb_id rather than threaded through the review-batch decision.
    //
    // TheTVDB is not a projection: moving onto or off it changes the job's
    // episode namespace, which re-downloads references and re-matches (the
    // job leaves review for MATCHING), so those moves go through the job
    // endpoint and then hand off to the dashboard like "re-match all" does.
    const switchNamespace = async (namespace: 'tmdb' | 'tvdb') => {
        if (!job) return;
        await setEpisodeNamespace(job.id, namespace);
        navigate('/');
    };

    // Re-picking the active ordering (#936): re-download references and
    // re-match in the numbering the job already uses, then hand off to the
    // dashboard like any other re-match. The backend treats a same-namespace
    // request as a retry and leaves the numbering and show preference alone.
    const handleOrderingRetry = async () => {
        if (!job) return;
        setOrderingError(null);
        try {
            await switchNamespace(job.episode_namespace ?? 'tmdb');
        } catch (e) {
            console.error('Failed to retry matching', e);
            setOrderingError(e instanceof Error ? e.message : 'Could not restart matching. Please try again.');
        }
    };

    const handleOrderingChange = async (ordering: string) => {
        if (!roster?.show_id) return;
        setOrderingError(null);
        const namespaceMove = ordering === 'tvdb' || roster.episode_source === 'tvdb';
        try {
            if (ordering === 'tvdb') {
                await switchNamespace('tvdb');
                return;
            }
            if (roster.episode_source === 'tvdb') {
                // Namespace first: if TheTVDB-to-TMDB is refused (job left
                // review), the show preference must not have moved either.
                if (!job) return;
                await setEpisodeNamespace(job.id, 'tmdb');
                // The switch already reset the show preference to the global
                // default, which is what "aired" means. Only a DVD pick needs a
                // follow-up write, and its failure is non-fatal: re-matching has
                // started, so the page must still hand off.
                if (ordering !== 'aired') {
                    try {
                        await setShowOrdering(roster.show_id, ordering);
                    } catch (e) {
                        console.error('Failed to set show ordering after namespace switch', e);
                    }
                }
                navigate('/');
                return;
            }
            await setShowOrdering(roster.show_id, ordering);
            reloadRoster();
        } catch (e) {
            console.error('Failed to set show ordering', e);
            setOrderingError(
                namespaceMove && e instanceof Error
                    ? e.message
                    : 'Could not save the ordering preference: the selection was not applied. Please try again.',
            );
        }
    };

    useEffect(() => {
        fetchJobDetails();
    // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [jobId]);

    // Live title updates. The page holds a local `titles` snapshot fetched on
    // mount, so without this a background (advisory) re-match's progress never
    // reaches the UI: the in-flight indicator would stick on 'matching' forever
    // and a file-exists conflict raised during finalize would stay invisible.
    // Merge title_update messages for THIS job into `titles` — state/match fields
    // only, never the user's in-progress episode selections.
    const wsUrl = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws`;
    const { addMessageListener } = useWebSocket(wsUrl);

    useEffect(() => {
        const numericJobId = jobId ? parseInt(jobId) : null;
        if (numericJobId === null || Number.isNaN(numericJobId)) return;
        return addMessageListener((msg) => {
            if (msg.type !== ('ping' as string) && isForJob(msg, numericJobId)) {
                wsLogRef.current = pushCapped(
                    wsLogRef.current,
                    { at: Date.now(), type: msg.type, summary: summarizeWs(msg) },
                    WS_LOG_MAX,
                );
                bumpDebug();
            }
            if (msg.type === 'operation_progress') {
                if (msg.job_id === numericJobId) operationEventRef.current(msg);
                return;
            }
            // Re-identify runs in the background. While the identity step is up
            // there are no in-progress picks to lose, so reload the whole job
            // when it changes and the gate lifts without leaving the page.
            if (msg.type === 'move_progress' && msg.job_id === numericJobId) {
                if (msg.done) {
                    const verified = recordMoveCompleted(new Map(), msg).get(numericJobId) ?? null;
                    moveRef.current = { active: null, completedAt: Date.now() };
                    setMove(null);
                    setVerifiedMove(verified);
                } else {
                    const next = applyMoveProgress(
                        moveRef.current.active ? new Map([[numericJobId, moveRef.current.active]]) : new Map(),
                        msg,
                    ).get(numericJobId) ?? null;
                    moveRef.current = { ...moveRef.current, active: next };
                    setMove(next);
                }
                return;
            }
            if (msg.type === 'job_update' && msg.job_id === numericJobId && msg.state
                && ['completed', 'failed', 'review_needed'].includes(msg.state) && moveRef.current.active) {
                // A failed move sends no `done`; the state change ends it instead.
                moveRef.current = { ...moveRef.current, active: null };
                setMove(null);
            }
            if (msg.type === 'job_update' && msg.job_id === numericJobId && identityGatedRef.current) {
                void refreshJobRef.current();
                return;
            }
            if (msg.type !== 'title_update' || msg.job_id !== numericJobId) return;
            setTitles((prev) =>
                prev.map((t) =>
                    t.id === msg.title_id
                        ? {
                              ...t,
                              state: msg.state,
                              matched_episode: msg.matched_episode ?? t.matched_episode,
                              match_confidence: msg.match_confidence ?? t.match_confidence,
                              match_stage: msg.match_stage ?? t.match_stage,
                              match_progress: msg.match_progress ?? t.match_progress,
                              match_details: msg.match_details ?? t.match_details,
                              error_message: msg.error ?? t.error_message,
                          }
                        : t,
                ),
            );
        });
    }, [jobId, addMessageListener, bumpDebug]);

    // Fetch config once on mount to know whether AI matching is usable.
    // Local providers do not require a key, matching the backend's ai_is_configured.
    useEffect(() => {
        trackedFetch('/api/config')
            .then((r) => r.ok ? r.json() : null)
            .then((data) => {
                if (data) {
                    setTmdbConfigured(data.tmdb_configured ?? !!data.tmdb_api_key);
                    setAiEpisodeMatchingEnabled(!!data.ai_episode_matching_enabled);
                    // "***" is the redacted stand-in for a stored hosted-provider key.
                    setAiProviderConfigured(
                        isLocalProvider(data.ai_provider ?? '') || data.ai_api_key === '***',
                    );
                }
            })
            .catch(() => {/* non-critical */});
    }, [trackedFetch]);

    const fetchJobDetails = async ({ preserveEdits = false } = {}) => {
        if (!jobId || currentJobIdRef.current !== jobId) return;
        const version = ++jobFetchVersionRef.current;
        const isCurrent = () => currentJobIdRef.current === jobId && jobFetchVersionRef.current === version;
        try {
            const [jobResponse, titlesResponse] = await Promise.all([
                trackedFetch(`/api/jobs/${jobId}`),
                trackedFetch(`/api/jobs/${jobId}/titles`),
            ]);

            const [jobData, titlesData] = await Promise.all([
                jobResponse.ok ? jobResponse.json() : null,
                titlesResponse.ok ? titlesResponse.json() : null,
            ]);
            // A long AI call or a slow fetch may finish after navigation. Its
            // old job must never replace the review page that is now visible.
            if (!isCurrent()) return;
            if (jobData) setJob(jobData);

            if (titlesData) {
                setTitles(titlesData);

                // Pre-fill selections from existing match results. A deferred
                // extra (matched_episode === "extra") pre-fills as the "extra"
                // action so it shows selected as an extra and is reassignable.
                const { episodes, actions, reasons } = buildInitialSelections(titlesData);
                // Unsaved choices belong to this show and season, not a new
                // identity that another request may have selected in the meantime.
                const keepEdits = preserveEdits && !!job && !!jobData && job.id === jobData.id &&
                    (['content_type', 'detected_title', 'detected_season', 'tmdb_id', 'episode_namespace'] as const)
                        .every((field) => job[field] === jobData[field]);
                const editedIds = keepEdits
                    ? new Set<number>(titlesData.filter((title: DiscTitle) => editedReviewIdsRef.current.has(title.id)).map((title: DiscTitle) => title.id))
                    : new Set<number>();
                setSelectedEpisodes((current) => mergeEditedValues(episodes, current, editedIds));
                setTitleActions((current) => mergeEditedValues(actions, current, editedIds));
                setDiscardReasons((current) => mergeEditedValues(reasons, current, editedIds));
                if (!keepEdits) editedReviewIdsRef.current.clear();
            }
        } catch (err) {
            if (!isCurrent()) return;
            console.error('Failed to fetch job:', err);
            setError('Failed to load job details');
        } finally {
            if (isCurrent()) setIsLoading(false);
        }
    };

    // Default the inspector to the first title that needs attention.
    useEffect(() => {
        if (selectedTitleId !== null) return;
        const active = titles.filter((t) => t.state !== 'completed' && t.state !== 'failed');
        if (active.length === 0) return;
        const firstReview = active.find(
            (t) => !t.matched_episode || t.match_confidence < MATCHING_CONFIG.AUTO_MATCH_THRESHOLD,
        );
        // Functional, so a j/k pressed before this passive effect flushes is not
        // overwritten by the stale `null` this closure saw.
        setSelectedTitleId((current) => current ?? (firstReview ?? active[0]).id);
    }, [titles, selectedTitleId]);

    const handleEpisodeChange = (titleId: number, episodeCode: string) => {
        editedReviewIdsRef.current.add(titleId);
        setSelectedEpisodes(prev => ({ ...prev, [titleId]: normalizeEpisodeCode(episodeCode) }));
        setTitleActions(prev => ({ ...prev, [titleId]: 'episode' }));
        setDiscardReasons(prev => {
            if (!(titleId in prev)) return prev;
            const next = { ...prev };
            delete next[titleId];
            return next;
        });
    };

    const handleEditionChange = (titleId: number, edition: string) => {
        setSelectedEditions(prev => ({ ...prev, [titleId]: edition }));
    };

    const handleTitleAction = (titleId: number, action: TitleAction) => {
        editedReviewIdsRef.current.add(titleId);
        setTitleActions(prev => ({ ...prev, [titleId]: action }));
        // Extra / Discard / Copyright loop / Skip staging lives in one pure
        // helper (applyTitleAction) so the reason can never drift from the pick.
        setSelectedEpisodes(prev => applyTitleAction({ episodes: prev, reasons: {} }, titleId, action).episodes);
        setDiscardReasons(prev => applyTitleAction({ episodes: {}, reasons: prev }, titleId, action).reasons);
    };

    // --- API Handlers ---

    const handleRematch = async (
        titleId: number,
        sourcePreference: string = 'engram',
        deep: boolean = false,
    ) => {
        if (!jobId) return;
        setIsRematching(true);
        setError(null);
        try {
            await rematchTitle(parseInt(jobId), titleId, sourcePreference, deep);
            await fetchJobDetails();
        } catch (err) {
            console.error('Failed to re-match:', err);
            setError(err instanceof Error ? err.message : 'Failed to re-match');
        } finally {
            setIsRematching(false);
        }
    };

    const handleRematchAll = async () => {
        setIsRematching(true);
        setError(null);
        try {
            const response = await trackedFetch(`/api/jobs/${jobId}/rematch`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ source_preference: 'engram' }),
            });
            if (!response.ok) {
                const text = await response.text();
                throw new Error(`Failed to re-match all: ${text}`);
            }
            // The job moves to MATCHING; the dashboard's live view shows progress.
            navigate('/');
        } catch (err) {
            console.error('Failed to re-match all:', err);
            setError(err instanceof Error ? err.message : 'Failed to re-match all');
        } finally {
            setIsRematching(false);
        }
    };

    // Deep re-match every title claiming a contested episode (denser sampling +
    // stricter votes) so a collision can resolve either way.
    const handleRematchConflict = async (episodeCode: string) => {
        setIsRematching(true);
        setError(null);
        setRematchNotice(null);
        try {
            const response = await trackedFetch(`/api/jobs/${jobId}/rematch-conflict`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ episode_code: episodeCode }),
            });
            if (!response.ok) {
                const text = await response.text();
                throw new Error(`Deep re-match failed: ${text}`);
            }
            const data = await response.json();
            const skipped: Array<{ title_id: number }> = data.skipped || [];
            if (skipped.length > 0) {
                const labels = skipped
                    .map((s) => {
                        const t = titles.find((x) => x.id === s.title_id);
                        return `#${t ? t.title_index : s.title_id}`;
                    })
                    .join(', ');
                setRematchNotice(
                    `Re-matched ${data.title_ids?.length ?? 0} title(s); skipped ${labels} (already organized or file not in staging).`,
                );
            }
            await fetchJobDetails();
        } catch (err) {
            console.error('Failed to deep re-match conflict:', err);
            setError(err instanceof Error ? err.message : 'Failed to deep re-match');
        } finally {
            setIsRematching(false);
        }
    };

    // Run the LLM matcher for a single title, then refresh so the persisted
    // llm_suggestion surfaces in the Inspector. Outcomes arrive two ways: a 200
    // with a discriminating `reason` (mapped by llmResultToFeedback), or a
    // thrown ApiError for the 503 retryable failures and 500. Pending + feedback
    // are keyed by title id so they follow the selected title.
    const handleTryLLMMatch = async (titleId: number, force = false) => {
        if (!jobId) return;
        setError(null);
        // No detected season (#935): the AI matches within one season, so it
        // needs the picker's choice, which the backend then saves on the job.
        // Without one, say so here rather than send a request that cannot run.
        const pickedSeason = job?.detected_season == null ? seasonOverride : null;
        if (job?.detected_season == null && pickedSeason == null) {
            setLlmFeedback((prev) => ({
                ...prev,
                [titleId]: llmResultToFeedback({ suggestion: null, reason: 'no_season' }),
            }));
            return;
        }
        setLlmFeedback((prev) => ({ ...prev, [titleId]: null }));
        setLlmMatchingIds((current) => new Set(current).add(titleId));
        try {
            const result = await runLLMMatch(parseInt(jobId), titleId, {
                force,
                ...(pickedSeason != null ? { season: pickedSeason } : {}),
            });
            if (currentJobIdRef.current !== jobId) return;
            if (result.reason === 'context_changed') {
                setSeasonOverride(null);
                reloadRoster();
            }
            await fetchJobDetails({ preserveEdits: result.reason !== 'context_changed' });
            if (currentJobIdRef.current !== jobId) return;
            const feedback = llmResultToFeedback(result);
            if (feedback) {
                setLlmFeedback((prev) => ({ ...prev, [titleId]: feedback }));
            }
        } catch (err) {
            if (currentJobIdRef.current !== jobId) return;
            console.error('LLM match failed', err);
            setLlmFeedback((prev) => ({ ...prev, [titleId]: llmErrorToFeedback(err) }));
        } finally {
            setLlmMatchingIds((current) => {
                const remaining = new Set(current);
                remaining.delete(titleId);
                return remaining;
            });
        }
    };

    // Accept an LLM suggestion: reassign the episode tagged as 'ai_llm' source,
    // then refresh the title list so the Inspector reflects the new assignment.
    const handleAcceptLLMSuggestion = async (titleId: number, episodeNumber: number) => {
        if (!jobId) return;
        const seasonStr = String(effectiveSeason).padStart(2, '0');
        const epStr = String(episodeNumber).padStart(2, '0');
        const code = `S${seasonStr}E${epStr}`;
        setError(null);
        try {
            await reassignEpisode(parseInt(jobId), titleId, code, undefined, 'ai_llm');
            handleEpisodeChange(titleId, code);
            await fetchJobDetails();
        } catch (err) {
            console.error('Accept LLM suggestion failed', err);
            setError(err instanceof Error ? err.message : 'Failed to accept AI suggestion');
        }
    };

    // Commit every pending episode selection in one atomic batch request.
    // Throws on failure so callers can abort their follow-up step. A single
    // finalize pass keeps many extras from colliding on FILE_EXISTS.
    const buildDecisions = (): ReviewDecisionPayload[] =>
        buildReviewDecisions(selectedEpisodes, selectedEditions, discardReasons);

    const submitPendingSelections = async () => {
        if (!jobId) return;
        const decisions = buildDecisions();
        if (decisions.length === 0) return;
        await submitReviewBatch(parseInt(jobId), decisions, trackedFetch);
    };

    const handleSaveAll = async () => {
        setIsSaving(true);
        setError(null);
        setStillWorking(null);
        try {
            await submitPendingSelections();
            navigate('/');
        } catch (err) {
            console.error('Failed to save reviews:', err);
            reportSaveFailure(err, 'Failed to save reviews');
        } finally {
            setIsSaving(false);
        }
    };

    refreshJobRef.current = fetchJobDetails;

    const handleIdentify = async (
        title: string,
        contentType: 'tv' | 'movie',
        season?: SeasonAnswer,
        tmdbId?: number,
    ) => {
        if (!jobId) return;
        setIdentifyError(null);
        try {
            await reIdentifyJob(parseInt(jobId), title, contentType, season, tmdbId);
            await fetchJobDetails();
        } catch (err) {
            console.error('Failed to identify disc:', err);
            setIdentifyError(err instanceof Error ? err.message : 'Failed to identify the disc. Please try again.');
        }
    };

    // Re-fetch the job to inspect the state a preceding /review may have left it in.
    const fetchCurrentJob = async (): Promise<Job | null> => {
        try {
            const res = await trackedFetch(`/api/jobs/${jobId}`);
            if (!res.ok) return null;
            return (await res.json()) as Job;
        } catch (e) {
            console.warn('[handleProcessMatched] job re-fetch failed:', e);
            return null;
        }
    };

    /**
     * The operation ended: stay with the error on failure; on success go home,
     * unless the job is back in review (conflicts, titles left), in which case
     * refresh and stay so the rest can be decided.
     */
    const finishOperation = async (key: string, status: OperationStatus, opError: string | null) => {
        if (terminalHandledRef.current === key) return;
        terminalHandledRef.current = key;
        if (status === 'failed') {
            setError(readableError(opError || 'Processing failed'));
            setIsProcessing(false);
            await fetchJobDetails({ preserveEdits: true });
            return;
        }
        const current = await fetchCurrentJob();
        if (current?.state === 'failed') {
            const msg = current.error_message
                ? `Job failed during organization: ${current.error_message}`
                : 'Job failed during organization.';
            patchOperation({ status: 'failed', stage: 'done', error: msg });
            setError(readableError(msg));
            setIsProcessing(false);
            return;
        }
        if (current?.state === 'review_needed') {
            setIsProcessing(false);
            await fetchJobDetails();
            return;
        }
        navigate('/');
    };

    /** Fold a backend operation record (GET) into the panel. */
    const applyOperationRecord = (rec: OperationRecord) => {
        if (rec.status === 'unknown' || rec.stage === 'unknown') {
            // The backend restarted and forgot it: follow the job's state instead.
            patchOperation({ followJob: true, message: 'Operation record unavailable; following the job state' });
            return;
        }
        patchOperation({
            operationId: rec.operation_id,
            status: rec.status,
            stage: rec.stage,
            message: rec.message,
            error: rec.error,
        });
        if (rec.status !== 'running' && rec.operation_id) {
            void finishOperation(rec.operation_id, rec.status, rec.error);
        }
    };

    operationEventRef.current = (msg: OperationProgressMessage) => {
        const op = operationRef.current;
        // Ours, or the answer to a POST still in flight (no id yet).
        if (!op || op.legacy || (op.operationId !== null && op.operationId !== msg.operation_id)) return;
        patchOperation({
            operationId: msg.operation_id,
            status: msg.status,
            stage: msg.stage,
            message: msg.message,
            error: msg.error,
        });
        if (msg.status !== 'running') void finishOperation(msg.operation_id, msg.status, msg.error);
    };

    // Poll about once a second as a backstop for a missed WS event; stop on a
    // terminal state. With no record to follow (backend restart, or the legacy
    // request dying in transport mid-move) follow the job's own state.
    useEffect(() => {
        if (!jobId || !operation || operation.status !== 'running') return;
        if (!operation.followJob && !operation.operationId) return;
        const id = parseInt(jobId);
        const opId = operation.operationId;
        const followJob = operation.followJob;
        let cancelled = false;
        const tick = async () => {
            if (!followJob && opId) {
                const rec = await getProcessOperation(id, opId, trackedFetch).catch(() => null);
                if (!cancelled && rec) applyOperationRecord(rec);
                return;
            }
            const current = await fetchCurrentJob();
            if (cancelled || !current) return;
            const key = opId ?? 'job';
            if (current.state === 'completed') {
                patchOperation({ status: 'succeeded', stage: 'done', message: 'Job completed' });
                void finishOperation(key, 'succeeded', null);
            } else if (current.state === 'failed') {
                const msg = current.error_message || 'Job failed';
                patchOperation({ status: 'failed', stage: 'done', error: msg });
                void finishOperation(key, 'failed', msg);
            } else if (
                current.state === 'review_needed'
                && !moveStillWorking(moveRef.current.active, moveRef.current.completedAt)
            ) {
                // Back in review with no move in flight: nothing is running.
                patchOperation({ status: 'succeeded', stage: 'done', message: 'Job is awaiting review' });
                void finishOperation(key, 'succeeded', null);
            }
        };
        const handle = window.setInterval(() => void tick(), 1000);
        return () => {
            cancelled = true;
            window.clearInterval(handle);
        };
    // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [jobId, operation?.operationId, operation?.status, operation?.followJob]);

    /**
     * The pre-SPEC-052 sequence, for a backend without `POST /process`: submit
     * the selections, then `/process-matched`, both blocking for the organize.
     */
    const runLegacyProcess = async () => {
        patchOperation({ legacy: true, operationId: null, stage: 'submitting', message: 'Submitting selections' });
        try {
            // Submit pending selections first. Resolving the last unresolved title
            // makes the backend finalize the job inline, so it may already be
            // organizing/completed/failed by the time process-matched runs.
            await submitPendingSelections();
            patchOperation({ stage: 'organizing', message: 'Processing matched titles' });
            // Then process any remaining matched titles.
            const response = await trackedFetch(`/api/jobs/${jobId}/process-matched`, { method: 'POST' });
            if (!response.ok) {
                const text = await response.text();
                // A preceding /review may have already finalized the job (older
                // backends returned 400 here). Decide based on the job's real state.
                if (response.status === 400) {
                    const current = await fetchCurrentJob();
                    if (current?.state === 'completed' || current?.state === 'organizing') {
                        navigate('/');
                        return;
                    }
                    if (current?.state === 'failed') {
                        // The inline finalize organized but the move failed — surface
                        // why instead of the cryptic "not awaiting review" text.
                        const msg = current.error_message
                            ? `Job failed during organization: ${current.error_message}`
                            : 'Job failed during organization.';
                        patchOperation({ status: 'failed', stage: 'done', error: msg });
                        setError(readableError(msg));
                        setIsProcessing(false);
                        return;
                    }
                }
                throw new ReviewHttpError(response.status, `Processing failed: ${text}`);
            }
            const result = await response.json();
            // Navigate home once nothing remains to resolve. Every success response
            // (processed / already_finalized / organizing) reports unresolved: 0 when
            // the job has left review, so this single check covers them all — and if a
            // response ever reports unresolved > 0, we stay and refresh rather than
            // silently skipping the remaining titles.
            if (result.unresolved === 0) {
                navigate('/');
            } else {
                patchOperation({ status: 'succeeded', stage: 'done', message: 'Processed; some titles still need review' });
                setIsProcessing(false);
                await fetchJobDetails();
            }
        } catch (err) {
            console.error('Failed to process matched:', err);
            if (reportSaveFailure(err, 'Failed to process')) {
                // The proxy gave up mid-move; the backend carries on. Keep the bar
                // up and follow the job's state until it settles.
                patchOperation({ stage: 'organizing', message: STILL_WORKING_MESSAGE, followJob: true });
                return;
            }
            const status = (err as { status?: unknown } | null)?.status;
            patchOperation({
                status: 'failed',
                stage: 'done',
                error: readableError(
                    err instanceof Error ? err.message : 'Failed to process',
                    typeof status === 'number' ? status : null,
                ),
            });
            setIsProcessing(false);
        }
    };

    const handleProcessMatched = async () => {
        if (!jobId) return;
        const id = parseInt(jobId);
        const decisions = buildDecisions();
        setIsProcessing(true);
        setError(null);
        setStillWorking(null);
        terminalHandledRef.current = null;
        const now = Date.now();
        // Shown at once, before the server has answered.
        setOperation({
            operationId: null,
            status: 'running',
            stage: 'queued',
            message: 'Sending to the server',
            error: null,
            startedAt: now,
            updatedAt: now,
            decisionCount: decisions.length,
            legacy: false,
            followJob: false,
        });

        let started: ProcessStartResponse;
        try {
            started = await startProcess(id, decisions, trackedFetch);
        } catch (err) {
            if (err instanceof ApiError && err.status === 409) {
                // Already running (another tab, a double click): follow that one.
                const existing = operationIdOf(err.body);
                if (existing) {
                    patchOperation({ operationId: existing, message: 'Already running; following it' });
                    return;
                }
            }
            const missing = err instanceof ApiError && (err.status === 404 || err.status === 405);
            if (missing || isTransportFailure(err)) {
                if (!missing) {
                    // The request may have reached the backend before dying: if an
                    // operation is running, follow it rather than start a second organize.
                    const rec = await getProcessOperation(id, null, trackedFetch).catch(() => null);
                    if (rec && rec.operation_id && rec.status === 'running') {
                        applyOperationRecord(rec);
                        return;
                    }
                }
                await runLegacyProcess();
                return;
            }
            console.error('Failed to start processing:', err);
            const msg = err instanceof ApiError
                ? readableError(detailOf(err.body) ?? err.message, err.status)
                : readableError(err instanceof Error ? err.message : 'Failed to process');
            patchOperation({ status: 'failed', stage: 'done', error: msg });
            setError(msg);
            setIsProcessing(false);
            return;
        }

        if (started.status === 'running') {
            patchOperation({ operationId: started.operation_id, message: 'Accepted by the server' });
            return;
        }
        // Already finished (the job was completed/organizing at the click).
        patchOperation({
            operationId: started.operation_id,
            status: started.status,
            stage: 'done',
            message: started.message ?? '',
            error: started.error ?? null,
        });
        await finishOperation(started.operation_id, started.status, started.error ?? null);
    };

    const handleStartRip = async () => {
        setError(null);
        try {
            const response = await trackedFetch(`/api/jobs/${jobId}/start`, { method: 'POST' });
            if (!response.ok) {
                const text = await response.text();
                throw new Error(startRipErrorMessage(text));
            }
            navigate('/');
        } catch (err) {
            console.error('Failed to start rip:', err);
            setError(err instanceof Error ? err.message : 'Failed to start ripping');
        }
    };

    // A disc with no feature on it (#813): file every kept title under the
    // movie's Extras/ and finish the job.
    const handleFileAsExtras = async () => {
        setIsSaving(true);
        setError(null);
        setStillWorking(null);
        try {
            const response = await trackedFetch(`/api/jobs/${jobId}/review/file-as-extras`, { method: 'POST' });
            if (!response.ok) {
                const text = await response.text();
                throw new ReviewHttpError(response.status, `Filing as extras failed: ${response.status} ${text}`);
            }
            navigate('/');
        } catch (err) {
            console.error('Failed to file movie as extras:', err);
            reportSaveFailure(err, 'Failed to file as extras');
            await fetchJobDetails();
        } finally {
            setIsSaving(false);
        }
    };

    const handleSaveMovie = async (
        titleId: number,
        matchAction: 'save' | 'skip',
        conflictResolution?: ConflictResolution,
        discardReason?: DiscardReason,
    ) => {
        setIsSaving(true);
        setError(null);
        setStillWorking(null);
        try {
            const response = await trackedFetch(`/api/jobs/${jobId}/review`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    title_id: titleId,
                    episode_code: matchAction === 'skip' ? 'skip' : undefined,
                    edition: matchAction === 'save' ? (selectedEditions[titleId] || null) : undefined,
                    conflict_resolution: conflictResolution,
                    // A movie discard always goes alone through /review, never
                    // in a batch beside the feature (SPEC-054, SPEC-050).
                    discard_reason: matchAction === 'skip' ? discardReason : undefined,
                }),
            });
            if (!response.ok) {
                const text = await response.text();
                throw new ReviewHttpError(response.status, `Review failed: ${response.status} ${text}`);
            }
            // The organize runs inside the request, so the job's state is already
            // settled. If it landed back in review (a library conflict, #685),
            // stay and show why instead of leaving the reviewer on the dashboard
            // with nothing but another "needs review" notification. A discard
            // that leaves the job in review (one extra of several, #773, or one
            // of several cuts) stays too, so the rest can be decided.
            const current = await fetchCurrentJob();
            if (current?.state === 'review_needed') {
                await fetchJobDetails();
                return;
            }
            navigate('/');
        } catch (err) {
            console.error('Failed to save movie review:', err);
            reportSaveFailure(err, 'Failed to save review');
        } finally {
            setIsSaving(false);
        }
    };

    // Manual/LLM episode codes use: the detected season, else the picker
    // choice, else 1 (legacy fallback).
    const effectiveSeason = job?.detected_season ?? seasonOverride ?? 1;

    // --- Derived disc-level coverage (live, from current selections) ---
    const rosterEpisodes = useMemo(() => roster?.episodes ?? [], [roster]);
    // Episodes with no reference subtitle (no precomputed vector, no downloaded
    // SRT) — the silent gap that leaves the matcher nothing to identify against.
    const missingRefCodes = useMemo(
        () => rosterEpisodes.filter((e) => e.has_reference === false).map((e) => e.episode_code),
        [rosterEpisodes],
    );
    const titleIndexById = useMemo(
        () => Object.fromEntries(titles.map((t) => [t.id, t.title_index])) as Record<number, number>,
        [titles],
    );
    const coverage = useMemo(
        () => computeCoverage(selectedEpisodes, rosterEpisodes),
        [selectedEpisodes, rosterEpisodes],
    );
    const holders = useMemo(() => assignmentsByCode(selectedEpisodes), [selectedEpisodes]);
    const collisions = useMemo(() => collidingCodes(selectedEpisodes), [selectedEpisodes]);
    const hasConflicts = collisions.size > 0;

    const activeTitles = titles.filter((t) => t.state !== 'completed' && t.state !== 'failed');
    const completedTitles = titles.filter((t) => t.state === 'completed' || t.state === 'failed');
    const selectedTitle =
        activeTitles.find((t) => t.id === selectedTitleId) ?? activeTitles[0] ?? null;

    const candidates = selectedTitle ? buildCandidates(selectedTitle, episodeName) : [];

    // --- Bulk multiselect helpers ---
    const bulkCount = bulkSelectedIds.size;
    const allActiveSelected =
        activeTitles.length > 0 && activeTitles.every((t) => bulkSelectedIds.has(t.id));

    const clearBulkSelection = () => {
        setBulkSelectedIds(new Set());
        lastBulkClickRef.current = null;
    };

    // Toggle one row; shift-click selects the contiguous range from the last
    // clicked row (matching common list-selection UIs).
    const handleBulkToggle = (titleId: number, shiftKey: boolean) => {
        const ids = activeTitles.map((t) => t.id);
        if (shiftKey && lastBulkClickRef.current !== null) {
            const a = ids.indexOf(lastBulkClickRef.current);
            const b = ids.indexOf(titleId);
            if (a !== -1 && b !== -1) {
                const [lo, hi] = a < b ? [a, b] : [b, a];
                setBulkSelectedIds((prev) => {
                    const next = new Set(prev);
                    for (const id of ids.slice(lo, hi + 1)) next.add(id);
                    return next;
                });
                lastBulkClickRef.current = titleId;
                return;
            }
        }
        setBulkSelectedIds((prev) => {
            const next = new Set(prev);
            if (next.has(titleId)) next.delete(titleId);
            else next.add(titleId);
            return next;
        });
        lastBulkClickRef.current = titleId;
    };

    const toggleSelectAll = () => {
        if (allActiveSelected) clearBulkSelection();
        else setBulkSelectedIds(new Set(activeTitles.map((t) => t.id)));
    };

    // Stage one decision for every checked row, reusing the single-title path
    // so coverage/collision indicators update live, then clear the selection.
    const applyBulkAction = (action: TitleAction) => {
        bulkSelectedIds.forEach((id) => handleTitleAction(id, action));
        clearBulkSelection();
    };

    // Re-match only the checked titles, looping the existing per-title endpoint
    // and refreshing once at the end.
    const handleBulkRematch = async () => {
        if (!jobId) return;
        const ids = Array.from(bulkSelectedIds);
        if (ids.length === 0) return;
        setIsRematching(true);
        setError(null);
        try {
            for (const id of ids) {
                await rematchTitle(parseInt(jobId), id, 'engram', false);
            }
            clearBulkSelection();
            await fetchJobDetails();
        } catch (err) {
            console.error('Failed to bulk re-match:', err);
            setError(err instanceof Error ? err.message : 'Failed to re-match selected');
        } finally {
            setIsRematching(false);
        }
    };

    // Suggest the disc's remaining gap for the selected title when it is
    // unassigned or its current pick collides with another title. Memoized so
    // the extra computeCoverage pass inside suggestGapCode only runs when the
    // inputs actually change, not on every render.
    const { inspectorSuggestion, suggestedForSelected } = useMemo<{
        inspectorSuggestion: { code: string; name: string } | null;
        suggestedForSelected: string | null;
    }>(() => {
        if (!selectedTitle) return { inspectorSuggestion: null, suggestedForSelected: null };
        const currentSel = selectedEpisodes[selectedTitle.id];
        const needsHelp = !currentSel || selectionCollides(currentSel, collisions);
        if (!needsHelp) return { inspectorSuggestion: null, suggestedForSelected: null };
        const others = { ...selectedEpisodes };
        delete others[selectedTitle.id];
        const gap = suggestGapCode(others, rosterEpisodes);
        if (!gap) return { inspectorSuggestion: null, suggestedForSelected: null };
        return { inspectorSuggestion: { code: gap, name: episodeName(gap) }, suggestedForSelected: gap };
    }, [selectedTitle, selectedEpisodes, collisions, rosterEpisodes, episodeName]);

    const assignedCount = Object.keys(selectedEpisodes).length;

    // --- Keyboard shortcuts (#716) ---
    // Registered before the early returns below so hook order is stable; only
    // live on the TV inspector layout, and not behind the identity step.
    useReviewShortcuts(!!job && job.content_type !== 'movie' && !identityGated, (shortcut: ReviewShortcut) => {
        // A save/process is committing the current picks; don't stage new ones under it.
        const busy = isSaving || isProcessing;
        switch (shortcut.type) {
            case 'help':
                setShowShortcuts((open) => !open);
                return;
            case 'move': {
                if (activeTitles.length === 0) return;
                const at = activeTitles.findIndex((t) => t.id === selectedTitle?.id);
                const next = Math.min(activeTitles.length - 1, Math.max(0, (at < 0 ? 0 : at) + shortcut.delta));
                focusRowRef.current = true;
                setSelectedTitleId(activeTitles[next].id);
                return;
            }
            case 'accept': {
                const pick = candidates[shortcut.rank - 1];
                if (!busy && selectedTitle && pick) handleEpisodeChange(selectedTitle.id, pick.episodeCode);
                return;
            }
            case 'extra':
                if (!busy && selectedTitle) handleTitleAction(selectedTitle.id, 'extra');
                return;
            case 'skip':
                if (!busy && selectedTitle) handleTitleAction(selectedTitle.id, 'skip');
                return;
            case 'copyright':
                if (!busy && selectedTitle) handleTitleAction(selectedTitle.id, 'copyright');
                return;
            case 'focusPicker':
                document.querySelector<HTMLElement>('[data-review-picker]')?.focus();
                return;
        }
    });

    useEffect(() => {
        if (!focusRowRef.current || selectedTitleId === null) return;
        focusRowRef.current = false;
        document.querySelector<HTMLElement>(`[data-title-row="${selectedTitleId}"]`)?.focus();
    }, [selectedTitleId]);

    // --- Render ---

    if (isLoading) {
        return (
            <SvAtmosphere>
                <div style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 16 }}>
                    <motion.div animate={{ rotate: 360 }} transition={{ duration: 2, repeat: Infinity, ease: 'linear' }}>
                        <IcoDisc size={48} color={sv.cyan} style={{ filter: `drop-shadow(0 0 10px ${sv.cyan}cc)` }} />
                    </motion.div>
                    <span style={{ fontFamily: sv.mono, fontSize: 12, letterSpacing: '0.20em', textTransform: 'uppercase', color: sv.cyan }}>
                        › LOADING JOB DATA…
                    </span>
                </div>
            </SvAtmosphere>
        );
    }

    if (!job) {
        return (
            <SvAtmosphere>
                <div style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 24 }}>
                    <h2 style={{ fontFamily: sv.display, fontSize: 28, fontWeight: 700, letterSpacing: '0.10em', color: sv.red, textTransform: 'uppercase', textShadow: `0 0 12px ${sv.red}55`, margin: 0 }}>
                        JOB NOT FOUND
                    </h2>
                    <button
                        onClick={() => navigate('/')}
                        style={{
                            padding: '10px 18px',
                            background: 'transparent',
                            border: `1px solid ${sv.cyan}88`,
                            color: sv.cyan,
                            fontFamily: sv.mono,
                            fontSize: 11,
                            fontWeight: 700,
                            letterSpacing: '0.20em',
                            textTransform: 'uppercase',
                            cursor: 'pointer',
                        }}
                    >
                        RETURN TO DASHBOARD
                    </button>
                </div>
            </SvAtmosphere>
        );
    }

    // Debug view (SPEC-052): a header toggle and an inline panel under the
    // progress bar, in both layouts.
    const debugToggle = (
        <HeaderButton
            color={debugOpen ? sv.magenta : sv.inkDim}
            onClick={() => setDebugOpen((open) => !open)}
            icon={<Bug size={12} />}
            ariaLabel={debugOpen ? 'Hide debug view' : 'Show debug view'}
            ariaPressed={debugOpen}
            testId="review-debug-toggle"
        >
            Debug
        </HeaderButton>
    );
    const debugPanel = debugOpen ? (
        <ReviewDebugPanel
            jobId={job.id}
            jobState={job.state}
            decisionCount={assignedCount}
            operation={operation}
            move={move ?? verifiedMove}
            moveDone={!move && !!verifiedMove}
            rest={restLogRef.current}
            ws={wsLogRef.current}
        />
    ) : null;

    // ==================== MOVIE REVIEW ====================
    if (job.content_type === 'movie') {
        return (
            <SvAtmosphere>
                <SvPageHeader
                    title="Select movie version"
                    subtitle={`› ${job.detected_title || job.volume_label}`}
                    onBack={() => navigate('/')}
                    maxWidth={sv.reviewMovieMaxWidth}
                    right={debugToggle}
                />

                {/* Content — w-full so the max-width cap engages inside
                    SvAtmosphere's flex column (mx-auto alone shrink-wraps).
                    Caps at sv.reviewMovieMaxWidth (same token as the header). */}
                <div
                    className="w-full mx-auto px-6 py-8 relative z-0"
                    style={{ maxWidth: sv.reviewMovieMaxWidth }}
                >
                    <div style={{ marginBottom: 16 }}>
                        <DiscInfoStrip job={job} />
                    </div>
                    {error && <SvNotice tone="error">› ERROR: {error}</SvNotice>}
                    {stillWorking && <SvNotice tone="info" testid="review-still-working">› {stillWorking}</SvNotice>}
                    <OperationStatusPanel operation={operation} move={move} />
                    <MoveProgressPanel move={move} completed={verifiedMove} />
                    {debugPanel}
                    <SvNotice tone="warn">
                        {(() => {
                            const notice = movieReviewNotice(titles);
                            // The backend's reason says why it asked for a pick,
                            // e.g. that no title is long enough to be the movie
                            // (#813); the generic text is the fallback.
                            return notice === 'pick_version' && job.review_reason
                                ? `› ${job.review_reason.toUpperCase()}`
                                : MOVIE_REVIEW_NOTICE_TEXT[notice];
                        })()}
                    </SvNotice>
                    {movieExtrasOnlyTitles(titles).length > 0 && (
                        <MovieExtrasOnlyAction
                            count={movieExtrasOnlyTitles(titles).length}
                            movieName={job.detected_title || job.volume_label}
                            disabled={isSaving}
                            onConfirm={handleFileAsExtras}
                        />
                    )}

                    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
                        {movieReviewTitles(titles).map(title => (
                            <motion.div
                                key={title.id}
                                initial={{ opacity: 0, y: 10 }}
                                animate={{ opacity: 1, y: 0 }}
                            >
                                <SvPanel pad={20}>
                                    {(() => {
                                        const rerip = getRerippableStateFromTitle(title.match_details);
                                        return rerip.isRerippable ? (
                                            <DamagedTrackNotice jobId={parseInt(jobId!)} titleId={title.id} state={rerip} />
                                        ) : null;
                                    })()}
                                    {(() => {
                                        const details = parseMatchDetails(title);
                                        return title.state === 'review' && details.error === 'file_exists' ? (
                                            <MovieConflictNotice
                                                message={details.message || 'A file with this name already exists in the library.'}
                                                disabled={isSaving}
                                                onResolve={(r) => handleSaveMovie(title.id, 'save', r)}
                                            />
                                        ) : null;
                                    })()}
                                    <div style={{ display: 'flex', alignItems: 'center', gap: 24 }}>
                                        {/* Title info */}
                                        <div style={{ flex: 1, minWidth: 0 }}>
                                            <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 8 }}>
                                                <SvBadge size="sm" tone={sv.inkDim} dot={false}>
                                                    #{title.title_index}
                                                </SvBadge>
                                                <span
                                                    style={{
                                                        ...truncateStyle,
                                                        fontFamily: sv.mono,
                                                        fontSize: 13,
                                                        color: sv.cyanHi,
                                                    }}
                                                >
                                                    {titleDisplayName(title)}
                                                </span>
                                                {isHeldMovieExtra(title) && (
                                                    <SvBadge size="sm" tone={sv.magenta} dot={false}>
                                                        Extra · kept unless discarded
                                                    </SvBadge>
                                                )}
                                            </div>
                                            <div
                                                style={{
                                                    ...monoLabelStyle,
                                                    display: 'flex',
                                                    alignItems: 'center',
                                                    gap: 24,
                                                }}
                                            >
                                                <span>{formatDuration(title.duration_seconds)}</span>
                                                <span>{formatSize(title.file_size_bytes)}</span>
                                                <SvBadge size="sm" tone={sv.cyan} dot={false}>
                                                    {title.video_resolution || 'Unknown'}
                                                </SvBadge>
                                                <span>{title.chapter_count} chapters</span>
                                            </div>
                                            {/* Telling cuts apart (theatrical vs extended) usually
                                                means watching them, so the same external-player
                                                handoff the TV inspector has. */}
                                            <PlayerControls title={title} />
                                        </div>

                                        {/* Edition input + Select: the feature's. A held
                                            extra is only kept or discarded (#773). */}
                                        {!isHeldMovieExtra(title) && (
                                            <div style={{ width: 192, maxWidth: '100%' }}>
                                                <SvTextInput
                                                    value={selectedEditions[title.id] || ''}
                                                    onChange={(v) => handleEditionChange(title.id, v)}
                                                    placeholder="Edition tag…"
                                                    list="edition-suggestions"
                                                    ariaLabel={`Edition tag for title ${title.title_index}`}
                                                />
                                            </div>
                                        )}

                                        {/* Actions */}
                                        <div style={{ display: 'flex', gap: 8 }}>
                                            {!isHeldMovieExtra(title) && (
                                                <SvActionButton
                                                    tone="green"
                                                    onClick={() => handleSaveMovie(title.id, 'save')}
                                                    disabled={isSaving}
                                                >
                                                    Select
                                                </SvActionButton>
                                            )}
                                            <SvActionButton
                                                tone="red"
                                                onClick={() => handleSaveMovie(title.id, 'skip')}
                                                disabled={isSaving}
                                            >
                                                Discard
                                            </SvActionButton>
                                            <SvActionButton
                                                tone="red"
                                                onClick={() => handleSaveMovie(title.id, 'skip', undefined, COPYRIGHT_LOOP_REASON)}
                                                disabled={isSaving}
                                                title="Discard as a copyright warning loop"
                                            >
                                                Copyright loop
                                            </SvActionButton>
                                        </div>
                                    </div>
                                </SvPanel>
                            </motion.div>
                        ))}
                    </div>

                    <datalist id="edition-suggestions">
                        <option value="Theatrical" />
                        <option value="Extended" />
                        <option value="Director's Cut" />
                        <option value="Unrated" />
                        <option value="IMAX" />
                    </datalist>
                </div>
            </SvAtmosphere>
        );
    }

    // ==================== TV REVIEW (inspector layout) ====================
    const subtitleText = `› ${job.detected_title || job.volume_label}${job.detected_season ? ` / SEASON ${job.detected_season}` : ''}`;
    return (
        <SvAtmosphere>
            <SvPageHeader
                title="Review titles"
                subtitle={subtitleText}
                onBack={() => navigate('/')}
                maxWidth={sv.layoutMaxWidth}
                right={identityGated ? debugToggle : (
                    <>
                        {debugToggle}
                        <HeaderButton
                            color={sv.inkDim}
                            onClick={() => setShowShortcuts(true)}
                            icon={<Keyboard size={12} />}
                            ariaKeyShortcuts="?"
                        >
                            Keyboard shortcuts (?)
                        </HeaderButton>
                        {canStartRip(job, titles) && (
                            <HeaderButton
                                color={sv.cyan}
                                onClick={handleStartRip}
                                disabled={isSaving || isProcessing}
                                icon={<IcoPlay size={12} />}
                            >
                                Start rip
                            </HeaderButton>
                        )}
                        {assignedCount > 0 && (
                            <HeaderButton
                                color={sv.yellow}
                                onClick={handleSaveAll}
                                disabled={isSaving || isProcessing || hasConflicts}
                                icon={<Save size={12} />}
                            >
                                {isSaving ? 'Saving…' : `Save ${assignedCount}`}
                            </HeaderButton>
                        )}
                        {assignedCount > 0 && (
                            <HeaderButton
                                color={sv.green}
                                onClick={handleProcessMatched}
                                disabled={isSaving || isProcessing || hasConflicts}
                                icon={<Package size={12} />}
                            >
                                {isProcessing ? 'Processing…' : `Process ${assignedCount}`}
                            </HeaderButton>
                        )}
                        <HeaderButton
                            color={sv.magenta}
                            onClick={handleRematchAll}
                            disabled={isSaving || isProcessing || isRematching}
                            icon={<IcoRetry size={12} className={isRematching ? 'animate-spin' : ''} />}
                        >
                            {isRematching ? 'Re-matching…' : 'Re-match all'}
                        </HeaderButton>
                    </>
                )}
            />

            {/* Content — w-full so the max-width cap engages inside
                SvAtmosphere's flex column (mx-auto alone shrink-wraps).
                Shares sv.layoutMaxWidth (1600) with the header above. */}
            <div className="w-full max-w-[1600px] mx-auto px-6 py-8 relative z-0 pb-24">
                {/* Which disc this is (#977): once a title is detected the header
                    no longer shows the volume label, so sibling discs look alike.
                    When the season picker is up it carries the strip instead. */}
                {(identityGated || job.detected_season != null) && (
                    <div style={{ marginBottom: 16 }}>
                        <DiscInfoStrip job={job} />
                    </div>
                )}
                {error && <SvNotice tone="error">› ERROR: {error}</SvNotice>}
                {stillWorking && <SvNotice tone="info" testid="review-still-working">› {stillWorking}</SvNotice>}
                <OperationStatusPanel operation={operation} move={move} />
                <MoveProgressPanel move={move} completed={verifiedMove} />
                {debugPanel}
                {/* Subtitle failure and any other job error are independent now that
                    subtitle detail lives on its own field — both can surface. */}
                {job.subtitle_status === 'failed' && (
                    <SvNotice tone="error">
                        › {job.subtitle_error_message ||
                            "NO REFERENCE SUBTITLES FOUND — EPISODE MATCHING CAN'T RUN. ASSIGN EPISODES MANUALLY BELOW."}
                    </SvNotice>
                )}
                {job.error_message && <SvNotice tone="warn">› {job.error_message}</SvNotice>}
                <ReviewReasonNotice reason={job.review_reason} />
                {/* Nothing staged yet: say so, or the review reads like one
                    over finished files and the disc gets removed (#927). */}
                {titles.length > 0 && canStartRip(job, titles) && (
                    <SvNotice tone="info" testid="pre-rip-notice">
                        › NOTHING RIPPED YET. LEAVE THE DISC IN THE DRIVE, CONFIRM THE TITLE, THEN PRESS START RIP.
                    </SvNotice>
                )}
                {hasConflicts && (
                    <SvNotice tone="warn">
                        › {collisions.size} EPISODE CONFLICT{collisions.size > 1 ? 'S' : ''} — TWO TITLES SHARE AN EPISODE. RESOLVE BEFORE SAVING.
                    </SvNotice>
                )}
                {rosterError && (
                    <SvNotice tone="warn">
                        › SEASON ROSTER UNAVAILABLE — RELOAD TO RETRY.
                    </SvNotice>
                )}
                {rematchNotice && <SvNotice tone="warn">› {rematchNotice}</SvNotice>}
                {orderingError && <SvNotice tone="warn">› {orderingError}</SvNotice>}

                {/* Identity step (#715): until the show is established there is no
                    roster to assign against, so lead with identifying the disc and
                    withhold the episode tools. */}
                {identityGated && (
                    <IdentityGate
                        job={job}
                        trackCount={titles.length}
                        error={identifyError}
                        onIdentify={handleIdentify}
                    />
                )}
                {!identityGated && (<>
                {/* Season picker (#370) — only when the job's season is unknown. */}
                {job.detected_season == null && (
                    <div style={{ marginBottom: 24 }}>
                        <div style={{ marginBottom: 12 }}>
                            <SvLabel>
                                Season &#8212; not detected for this job; pick one to load its episode list
                            </SvLabel>
                        </div>
                        <SvPanel pad={14} testid="season-picker-panel">
                            {/* The disc's identity sits beside the choice it
                                informs: picking a season blind is #977. */}
                            <div style={{ marginBottom: 12 }}>
                                <DiscInfoStrip job={job} testid="season-picker-disc-info" />
                            </div>
                            <select
                                value={seasonOverride ?? ''}
                                onChange={(e) =>
                                    setSeasonOverride(e.target.value ? parseInt(e.target.value) : null)
                                }
                                aria-label="Season"
                                style={{
                                    background: sv.bg0,
                                    border: `1px solid ${sv.lineMid}`,
                                    color: sv.ink,
                                    fontFamily: sv.mono,
                                    fontSize: 12,
                                    padding: '7px 9px',
                                    outline: 'none',
                                    cursor: 'pointer',
                                    minWidth: 'min(220px, 100%)',
                                }}
                            >
                                <option value="">Pick season&#8230;</option>
                                {Array.from(
                                    { length: roster?.season_count ?? EPISODE_CONFIG.FALLBACK_SEASON_COUNT },
                                    (_, i) => i + 1,
                                ).map(
                                    (s) => (
                                        <option key={s} value={s}>
                                            {`Season ${String(s).padStart(2, '0')}`}
                                        </option>
                                    ),
                                )}
                            </select>
                        </SvPanel>
                    </div>
                )}

                {roster?.tvdb_suggestion && roster.show_id && (
                    <TvdbSuggestionNotice
                        suggestion={roster.tvdb_suggestion}
                        onSwitch={() => switchNamespace('tvdb')}
                        onDismiss={async () => {
                            await dismissTvdbSuggestion(roster.show_id as number);
                            reloadRoster();
                        }}
                    />
                )}
                {roster?.namespace_note && <SvNotice tone="warn">› {roster.namespace_note}</SvNotice>}

                {/* Episode ordering (#200): shown when an ordering renumbers this disc,
                    or when TheTVDB is offered for a disc in review (#862). */}
                {roster && roster.ordering_options && orderingSelectorHeading(roster) && (
                    <div style={{ marginBottom: 24 }}>
                        <div style={{ marginBottom: 12 }}>
                            <SvLabel>{orderingSelectorHeading(roster)}</SvLabel>
                        </div>
                        <OrderingSelector
                            options={roster.ordering_options}
                            current={effectiveOrdering(roster)}
                            onChange={handleOrderingChange}
                            onRetry={handleOrderingRetry}
                            reselectable={
                                roster.current_ordering === 'tvdb' && roster.episode_source !== 'tvdb'
                                    ? 'aired'
                                    : undefined
                            }
                        />
                    </div>
                )}

                {/* Season roster */}
                {roster?.available && rosterEpisodes.length > 0 && (
                    <div style={{ marginBottom: 24 }}>
                        <div style={{ marginBottom: 12, display: 'flex', alignItems: 'center', gap: 10 }}>
                            <SvLabel>Season roster — coverage across this disc</SvLabel>
                            {roster.episode_source === 'tvdb' && <TvdbAttribution />}
                        </div>
                        {missingRefCodes.length > 0 && (
                            <div
                                style={{
                                    marginBottom: 10,
                                    display: 'flex',
                                    alignItems: 'center',
                                    justifyContent: 'space-between',
                                    gap: 7,
                                    fontFamily: sv.mono,
                                    fontSize: 11,
                                    lineHeight: 1.4,
                                    color: sv.red,
                                }}
                            >
                                <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                                    <IcoError size={13} color={sv.red} title="No reference subtitle" />
                                    <span>
                                        {missingRefCodes.length === 1
                                            ? `${missingRefCodes[0]} has no reference subtitle — matching can't auto-identify it; assign manually.`
                                            : `${missingRefCodes.length} episodes have no reference subtitle (${missingRefCodes.join(', ')}) — matching can't auto-identify them; assign manually.`}
                                    </span>
                                </div>
                                {jobId && (
                                    <SubtitleUploadModal jobId={Number(jobId)} onImported={reloadRoster} />
                                )}
                            </div>
                        )}
                        <SvPanel pad={14}>
                            <SeasonRosterStrip
                                episodes={rosterEpisodes}
                                coverage={coverage}
                                suggestedCode={suggestedForSelected}
                                titleIndexById={titleIndexById}
                            />
                        </SvPanel>
                    </div>
                )}

                {/* List + inspector — the Inspector is the page's main
                    workspace, so it takes the larger share of the row. */}
                <ReviewSplit
                    selectionKey={selectedTitleId}
                    list={<>
                    {/* Left: title list */}
                    <div>
                        <div style={{ marginBottom: 12, display: 'flex', alignItems: 'center', gap: 10 }}>
                            <input
                                type="checkbox"
                                checked={allActiveSelected}
                                ref={(el) => {
                                    if (el) el.indeterminate = bulkCount > 0 && !allActiveSelected;
                                }}
                                onChange={toggleSelectAll}
                                disabled={activeTitles.length === 0}
                                style={{ width: 15, height: 15, accentColor: sv.cyan, cursor: 'pointer' }}
                                aria-label="Select all titles"
                                title="Select all titles"
                            />
                            <SvLabel>Titles [{activeTitles.length}] — check rows for bulk actions</SvLabel>
                        </div>

                        {/* Inline bulk-action bar — appears above the list while a
                            selection is active. Staged actions update coverage live;
                            commit with the header Save. */}
                        {bulkCount > 0 && (
                            <div
                                style={{
                                    display: 'flex',
                                    alignItems: 'center',
                                    flexWrap: 'wrap',
                                    gap: 8,
                                    padding: '10px 12px',
                                    marginBottom: 10,
                                    border: `1px solid ${sv.lineHi}`,
                                    background: 'rgba(94,234,212,0.06)',
                                    boxShadow: `0 0 18px ${sv.cyan}1a`,
                                }}
                            >
                                <span
                                    style={{
                                        fontFamily: sv.mono,
                                        fontSize: 11,
                                        letterSpacing: '0.1em',
                                        textTransform: 'uppercase',
                                        color: sv.cyanHi,
                                    }}
                                >
                                    {bulkCount} selected
                                </span>
                                <span style={{ width: 1, height: 18, background: sv.line }} />
                                <SvActionButton tone="cyan" size="sm" onClick={() => applyBulkAction('extra')} title="Mark all selected as extras">
                                    Mark as Extra
                                </SvActionButton>
                                <SvActionButton tone="red" size="sm" onClick={() => applyBulkAction('discard')} title="Discard all selected">
                                    Discard
                                </SvActionButton>
                                <SvActionButton tone="neutral" size="sm" onClick={() => applyBulkAction('skip')} title="Clear decisions — leave selected unresolved">
                                    Skip
                                </SvActionButton>
                                <SvActionButton
                                    tone="magenta"
                                    size="sm"
                                    onClick={handleBulkRematch}
                                    disabled={isRematching}
                                    title="Re-run matching for selected titles"
                                >
                                    {isRematching ? 'Re-matching…' : 'Re-Match'}
                                </SvActionButton>
                                <span style={{ width: 1, height: 18, background: sv.line }} />
                                <SvActionButton tone="neutral" size="sm" onClick={clearBulkSelection} title="Clear selection">
                                    Clear
                                </SvActionButton>
                            </div>
                        )}

                        <TitleList
                            titles={activeTitles}
                            selectedTitleId={selectedTitle?.id ?? null}
                            selections={selectedEpisodes}
                            collisions={collisions}
                            episodeName={episodeName}
                            onSelect={setSelectedTitleId}
                            selectedIds={bulkSelectedIds}
                            onToggleSelect={handleBulkToggle}
                            discardReasons={discardReasons}
                        />

                        {completedTitles.length > 0 && (
                            <div style={{ marginTop: 24 }}>
                                <div style={{ marginBottom: 12 }}>
                                    <SvLabel>Processed [{completedTitles.length}]</SvLabel>
                                </div>
                                <div style={{ display: 'flex', flexDirection: 'column', gap: 8, opacity: 0.55 }}>
                                    {completedTitles.map(title => (
                                        <div
                                            key={title.id}
                                            style={{
                                                ...monoLabelStyle,
                                                display: 'flex',
                                                alignItems: 'center',
                                                gap: 16,
                                                padding: '12px 14px',
                                                background: sv.bg1,
                                                border: `1px solid ${sv.line}`,
                                            }}
                                        >
                                            <SvBadge size="sm" tone={sv.inkFaint} dot={false}>#{title.title_index}</SvBadge>
                                            <span style={{ ...truncateStyle, flex: 1 }}>
                                                {titleDisplayName(title)}
                                            </span>
                                            <span>
                                                {savedDiscardReason(title) === COPYRIGHT_LOOP_REASON
                                                    ? 'copyright loop'
                                                    : title.matched_episode || '—'}
                                            </span>
                                            <SvBadge
                                                size="sm"
                                                state={title.state === 'completed' ? 'complete' : 'error'}
                                                dot={false}
                                            >
                                                {title.state.toUpperCase()}
                                            </SvBadge>
                                        </div>
                                    ))}
                                </div>
                            </div>
                        )}
                    </div>
                    </>}
                    inspector={<>
                    {/* Right: inspector */}
                    <div>
                        <div style={{ marginBottom: 12 }}>
                            <SvLabel>Inspector{selectedTitle ? ` — title #${selectedTitle.title_index}` : ''}</SvLabel>
                        </div>
                        {selectedTitle ? (
                            <>
                            {(() => {
                                const rerip = getRerippableStateFromTitle(selectedTitle.match_details);
                                return rerip.isRerippable ? (
                                    <DamagedTrackNotice jobId={parseInt(jobId!)} titleId={selectedTitle.id} state={rerip} />
                                ) : null;
                            })()}
                            <Inspector
                                title={selectedTitle}
                                candidates={candidates}
                                suggestion={inspectorSuggestion}
                                selection={selectedEpisodes[selectedTitle.id]}
                                action={titleActions[selectedTitle.id]}
                                episodes={rosterEpisodes}
                                season={effectiveSeason}
                                coverage={coverage}
                                holders={holders}
                                titleIndexById={titleIndexById}
                                isRematching={isRematching}
                                aiEpisodeMatchingEnabled={aiEpisodeMatchingEnabled}
                                aiProviderConfigured={aiProviderConfigured}
                                llmFeedback={llmFeedback[selectedTitle.id] ?? null}
                                isLlmMatching={llmMatchingIds.has(selectedTitle.id)}
                                onAssign={(code) => handleEpisodeChange(selectedTitle.id, code)}
                                onAction={(a) => handleTitleAction(selectedTitle.id, a)}
                                onRematch={handleRematch}
                                onDeepRematch={handleRematchConflict}
                                onTryLLMMatch={handleTryLLMMatch}
                                onAcceptLLMSuggestion={handleAcceptLLMSuggestion}
                            />
                            </>
                        ) : (
                            <SvPanel pad={24}>
                                <div style={{ ...monoLabelStyle, textAlign: 'center' }}>
                                    No titles awaiting review.
                                </div>
                            </SvPanel>
                        )}
                    </div>
                    </>}
                />
                </>)}
            </div>
            {showShortcuts && <ShortcutsOverlay onClose={() => setShowShortcuts(false)} />}
        </SvAtmosphere>
    );
}

export default ReviewQueue;
