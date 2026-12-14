import React from "react";
import { motion } from "motion/react";
import { CheckCircle2, Clock, Database, Folder } from "lucide-react";
import { IcoDisc, IcoRetry } from "./icons";
import { StateIndicator } from "./StateIndicator";
import { TrackGrid } from "./TrackGrid";
import { usePosterImage } from "./DiscCard/hooks/usePosterImage";
import { MediaTypeBadge } from "./DiscCard/MediaTypeBadge";
import { DiscMetadata } from "./DiscCard/DiscMetadata";
import { ActionButtons } from "./DiscCard/ActionButtons";
import { MoveProgressPanel } from "./DiscCard/MoveProgressPanel";
import type { MoveProgress } from "../../types";
import { Bug } from "lucide-react";
import { isActivePipelineState } from "./discState";
import { useElapsedTime } from "../hooks/useElapsedTime";
import { sv, SvPanel, SvLabel, SvDiscInsert, SvProgressBar, type DiscInsertPhase } from "./synapse";
import { formatEta } from "../../utils/formatting";
import { useJobRecovery } from "../../api/recoveryClient";

export type MediaType = "movie" | "tv" | "unknown";
export type DiscState = "idle" | "scanning" | "review_needed" | "backing_up" | "ripping" | "matching" | "organizing" | "processing" | "completed" | "error";
export type TrackState = "pending" | "ripping" | "queued" | "matching" | "matched" | "review" | "failed" | "completed" | "skipped";

export interface MatchCandidate {
  episode: string;
  confidence: number;
  votes: number;
  targetVotes: number;
}

export interface Track {
  id: string;
  title: string;
  duration: string;
  state: TrackState;
  progress: number;

  matchCandidates?: MatchCandidate[];
  finalMatch?: string;
  finalMatchConfidence?: number;
  finalMatchVotes?: number;
  finalMatchTargetVotes?: number;

  outputFilename?: string;
  organizedFrom?: string;
  organizedTo?: string;
  isExtra?: boolean;

  videoResolution?: string;
  edition?: string;
  matchSource?: string;
  /** Which Engram matcher produced this result, when distinguishable:
   *  'chunk_vote' (ranked voting, has votes) | 'full_file' (whole-file fallback,
   *  no votes by construction). Undefined for DiscDB/AI/manual matches. */
  matchMethod?: "chunk_vote" | "full_file";

  fileSizeBytes?: number;
  expectedSizeBytes?: number;
  actualSizeBytes?: number;
  chapterCount?: number;

  errorMessage?: string;
  /** Set when the backend skipped this track before the rip for being too short
   *  to be an episode (extras policy "skip"); the backend's reason, verbatim.
   *  Only populated while the track is SKIPPED, so it clears on un-skip. */
  autoSkipReason?: string;
}

export interface DiscData {
  id: string;
  title: string;
  subtitle?: string;
  discLabel?: string;
  sourceType?: 'disc' | 'import' | 'staging';
  coverUrl: string;
  mediaType: MediaType;
  state: DiscState;
  progress: number;
  /** Percent complete (0-100) of the whole-disc backup that optionally runs
   *  between identification and extraction. Only supplied while the job is in
   *  the `backing_up` state; the backup panel is gated on it being defined. */
  backupProgress?: number;
  tracks?: Track[];
  currentSpeed?: string;
  etaSeconds?: number;
  subtitleStatus?: string;
  subtitleError?: string;
  startedAt?: string;
  needsReview?: boolean;
  reviewReason?: string;
  /** Which identify prompt this disc should surface, if any — 'name'
   *  (unreadable label), 'season' (show known, season unknown), or 'reidentify'
   *  (ambiguous same-name identity). Derived in the adapter from the live
   *  identity prompt (walk-away Phase B — surfaces while RIPPING too) or the
   *  review reason; drives the on-card / compact-row CTA (P13). Null when no
   *  prompt applies. */
  promptKind?: 'name' | 'season' | 'reidentify' | null;
  /** Review is about confirming the disc's IDENTITY (an ambiguous/unconfirmed
   *  show), not assigning episodes. Derived in the adapter from a null tmdb_id
   *  (or a same-name collision with no ripped titles). Drives the on-card hint
   *  banner + "Wrong title?" emphasis and suppresses the dead-end review-queue
   *  button. See transformJobToDiscData. */
  identityReview?: boolean;
  /** For a disc in review: has MakeMKV read it yet? REVIEW_NEEDED covers both
   *  a pre-rip pause (uncertain title, nothing staged, disc must stay in the
   *  drive) and a post-rip review, and the card must not let the first read
   *  like the second (#927). Undefined when it can't be told (no titles yet,
   *  an import, or not in review). See transformJobToDiscData. */
  ripPhase?: 'before_rip' | 'after_rip';
  /** Resolved TMDB identity (null/absent until confirmed). */
  tmdbId?: number | null;
  tmdbName?: string | null;
  tmdbYear?: number | null;
  /** Whether this disc's titles have been fetched yet (vs. genuinely empty).
   *  Guards the identity-review banner against the title-load race. */
  tracksLoaded?: boolean;
  conflictStatus?: string;
  /** Backend-set human-readable cause when classification ran WITHOUT TMDB
   *  (key absent or rejected). Shown verbatim on active jobs; it also covers
   *  the configured-but-invalid-key case the global flag can't see (#243). */
  tmdbDegradedReason?: string;
  /** Outcome of the optional whole-disc backup (pending / completed / failed /
   *  skipped), straight from the job row. */
  backupStatus?: string | null;
  /** Backend prose explaining a skipped or failed backup; rendered verbatim. */
  backupStatusReason?: string | null;
  /** Backend-computed: no progress past the stall threshold (#718). Drives
   *  whether Force advance is a primary control or lives in the overflow menu. */
  looksStuck?: boolean;
  /** Seconds since the job last made progress, when stuck. */
  stalledForSeconds?: number | null;
  /** True when at least one title on this disc has a rip-level failure (re-rippable). */
  hasDamagedTrack?: boolean;
  /** How this disc's identity was obtained, from the backend's
   *  classification_source. "manual" (asserted before the rip) and
   *  "manual_correction" (user overrode a guess) both render one chip;
   *  the distinction exists only for diagnostics. */
  identitySource?: string;
}

interface DiscCardProps {
  disc: DiscData;
  onCancel?: () => void;
  onSkipTrack?: (titleId: number) => void;
  onUnskipTrack?: (titleId: number) => void;
  onReview?: () => void;
  onReIdentify?: () => void;
  onAdvance?: () => void;
  onEject?: () => void;
  onReportBug?: () => void;
  onOpenSettings?: () => void;
  /** Open this disc's identify prompt (name / season) on demand. When set, the
   *  card renders a prominent CTA — the non-modal affordance that replaces the
   *  old auto-opening modal for review jobs that aren't the only active one (P13). */
  onIdentify?: () => void;
  /** Label for the identify CTA, e.g. "Name this disc" / "Select season". */
  identifyLabel?: string;
  /** Retry a failed job from its staging files (#713). The card shows the
   *  button only once the backend confirms staging still holds ripped files. */
  onRetryFromStaging?: () => void;
  /** In-flight organize move for this disc, from `move_progress`. A separate
   *  prop rather than a `DiscData` field: `DiscData` is rebuilt from the REST
   *  job list on every fetch, which would blank the bar mid-move. */
  moveProgress?: MoveProgress | null;
  /** The disc's last verified move, for the "✓ VERIFIED" line. */
  moveCompleted?: MoveProgress | null;
}

/**
 * Compact stat block — caret label above, big mono value below.
 * Used by the ripping/matching/organizing state stat grids.
 */
function SvStat({
  label,
  value,
  color = sv.cyanHi,
}: {
  label: string;
  value: string;
  color?: string;
}) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
      <SvLabel size={9}>{label}</SvLabel>
      <span
        className="sv-tnum"
        style={{
          fontFamily: sv.mono,
          fontSize: 16,
          fontWeight: 700,
          color,
          textShadow: `0 0 8px ${color}66`,
        }}
      >
        {value}
      </span>
    </div>
  );
}

/**
 * Animated mono-uppercase state caption (e.g. "› MATCHING EPISODES…").
 * The caption text pulses; `extra` renders as a non-pulsing sibling.
 */
function PulseCaption({
  color,
  children,
  extra,
}: {
  color: string;
  children: React.ReactNode;
  extra?: React.ReactNode;
}) {
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        fontFamily: sv.mono,
        fontSize: 12,
        color,
        letterSpacing: "0.2em",
        textTransform: "uppercase",
      }}
    >
      <motion.span
        animate={{ opacity: [0.4, 1, 0.4] }}
        transition={{ duration: 1.5, repeat: Infinity }}
      >
        {children}
      </motion.span>
      {extra}
    </div>
  );
}

/**
 * Full-cover overlay anchored over the disc cover art — dark scrim with a
 * centered icon. Used by the active-state spinner and the completed checkmark.
 */
function CoverOverlay({ children }: { children: React.ReactNode }) {
  return (
    <div
      style={{
        position: "absolute",
        inset: 0,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: "rgba(0,0,0,0.35)",
      }}
    >
      {children}
    </div>
  );
}

const DiscCardComponent = React.forwardRef<HTMLDivElement, DiscCardProps>(
  ({ disc, onCancel, onSkipTrack, onUnskipTrack, onReview, onReIdentify, onAdvance, onEject, onReportBug, onOpenSettings, onIdentify, identifyLabel, onRetryFromStaging, moveProgress, moveCompleted }, ref) => {
    const [isHovered, setIsHovered] = React.useState(false);
    const recovery = useJobRecovery(disc.state === "error" && onRetryFromStaging ? disc.id : null);
    const posterUrl = usePosterImage(disc.id, disc.title);
    const isActive = !['completed', 'error', 'idle'].includes(disc.state);
    const elapsed = useElapsedTime(isActive ? disc.startedAt : undefined);
    const isRipping = disc.state === "ripping";

    const totalTrackCount = disc.tracks?.length ?? 0;
    const doneTrackCount =
      disc.tracks?.filter(t => ["matched", "completed"].includes(t.state)).length ?? 0;
    const failedTrackCount = disc.tracks?.filter(t => t.state === "failed").length ?? 0;
    // RIPPED excludes `failed`: a rip failure and a match failure share one state, so a
    // track that ripped and then failed matching is not counted (no rip-complete marker).
    const countedTracks = disc.tracks?.filter(t => t.state !== "skipped") ?? [];
    const countedTrackTotal = countedTracks.length;
    const rippedTrackCount = countedTracks.filter(
      t => !["pending", "ripping", "failed"].includes(t.state),
    ).length;
    const matchedTrackCount = countedTracks.filter(t =>
      ["matched", "completed"].includes(t.state),
    ).length;

    // A disc in review to confirm its IDENTITY (ambiguous/unconfirmed show) has
    // nothing to do in the episode review queue — the only useful action is
    // "Wrong title?" (re-identify). `identityReview` is derived in the adapter
    // (null tmdb_id, or a same-name collision with no ripped titles) so it fires
    // even though such discs DO have titles enumerated at scan time — the reason
    // the old tracks-count check never triggered. Drives the on-card hint banner
    // and the emphasis on the re-identify button. `tracksLoaded` gates out the
    // title-load race: titles resolve after the job list, so without this guard
    // the banner/emphasis could flash then vanish on first render / reconnect.
    const showIdentityReview = !!disc.identityReview && !!disc.tracksLoaded;

    // The identity came from the user, not detection — either armed before
    // insert ("manual") or corrected on a live card ("manual_correction").
    // Drives the MANUAL ID chip and the contextual identity-button label.
    const isManualIdentity =
      disc.identitySource === 'manual' || disc.identitySource === 'manual_correction';

    return (
      <motion.div
        ref={ref}
        layout
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        exit={{ opacity: 0, y: -20 }}
        onHoverStart={() => setIsHovered(true)}
        onHoverEnd={() => setIsHovered(false)}
        aria-label={`${disc.title} — ${disc.state}`}
        data-state={disc.state}
      >
        <SvPanel
          glow
          pad={20}
          accent={isRipping ? `${sv.magenta}66` : sv.lineMid}
          testid="sv-job-card"
          style={{
            background: `linear-gradient(180deg, ${sv.bg2}cc, ${sv.bg1}ee)`,
          }}
        >
          {/* Grid areas (theme.css, #967): poster beside header, rip info
              beside the poster on wide screens and spanning the full card
              width under a small poster on phones. */}
          <div className="sv-disc-card-layout">
            {/* Cover art — sharp 90° corners, holographic overlay on hover */}
            <motion.div
              whileHover={{ scale: 1.03 }}
              transition={{ type: "spring", stiffness: 300 }}
              className="sv-disc-card-poster"
              style={{
                position: "relative",
                flexShrink: 0,
                overflow: "hidden",
                border: `1px solid ${sv.lineMid}`,
                background: sv.bg1,
              }}
            >
              {posterUrl ? (
                <img
                  src={posterUrl}
                  alt={`Poster for ${disc.title}`}
                  style={{ width: "100%", height: "100%", objectFit: "cover" }}
                  onError={(e) => {
                    (e.target as HTMLImageElement).style.display = 'none';
                  }}
                />
              ) : (
                <div
                  style={{
                    width: "100%",
                    height: "100%",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    background: `linear-gradient(135deg, ${sv.bg3}, ${sv.bg0})`,
                  }}
                >
                  <IcoDisc size={48} color={`${sv.cyan}55`} />
                </div>
              )}

              {/* Subtle holographic overlay */}
              <motion.div
                style={{
                  position: "absolute",
                  inset: 0,
                  background: `linear-gradient(135deg, ${sv.cyan}22, transparent, ${sv.magenta}22)`,
                  pointerEvents: "none",
                }}
                animate={{ opacity: [0.3, 0.6, 0.3] }}
                transition={{ duration: 3, repeat: Infinity }}
              />

              {/* Active-state spinning disc overlay */}
              {isActivePipelineState(disc.state) && (
                <CoverOverlay>
                  <motion.div
                    animate={{ rotate: 360 }}
                    transition={{ duration: 2, repeat: Infinity, ease: "linear" }}
                  >
                    <IcoDisc
                      size={44}
                      color={isRipping ? sv.magenta : sv.cyan}
                      style={{ filter: `drop-shadow(0 0 8px ${isRipping ? sv.magenta : sv.cyan}cc)` }}
                    />
                  </motion.div>
                </CoverOverlay>
              )}

              {disc.state === "completed" && (
                <CoverOverlay>
                  <CheckCircle2
                    size={44}
                    color={sv.green}
                    style={{ filter: `drop-shadow(0 0 8px ${sv.green}cc)` }}
                  />
                </CoverOverlay>
              )}

              {/* Media type badge anchored top-left */}
              <div style={{ position: "absolute", top: 6, left: 6, zIndex: 2 }}>
                <MediaTypeBadge mediaType={disc.mediaType} state={disc.state} />
              </div>

              {/* Source badge — folder icon for watch-folder-imported jobs */}
              {disc.sourceType === 'import' && (
                <div
                  role="img"
                  aria-label="Imported from watch folder"
                  title="Imported from watch folder"
                  style={{
                    position: "absolute",
                    top: 6,
                    right: 6,
                    zIndex: 2,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    width: 24,
                    height: 24,
                    background: `${sv.bg2}cc`,
                    border: `1px solid ${sv.line}`,
                  }}
                >
                  <Folder size={13} color={sv.cyanHi} />
                </div>
              )}
            </motion.div>

            {/* Header: title, state pill and actions. Wraps so the actions
                drop under the title rather than squeezing it to nothing. */}
              <div
                className="sv-disc-card-header"
                style={{
                  display: "flex",
                  flexWrap: "wrap",
                  alignItems: "flex-start",
                  justifyContent: "space-between",
                  columnGap: 16,
                  rowGap: 8,
                }}
              >
                <DiscMetadata
                  title={disc.title}
                  subtitle={disc.subtitle}
                  discLabel={disc.discLabel}
                  backupStatus={disc.backupStatus}
                  backupStatusReason={disc.backupStatusReason}
                />
                <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8, marginLeft: "auto" }}>
                  {isManualIdentity && (
                    <span
                      data-testid="disccard-manual-badge"
                      title="Identity was entered by you, not detected"
                      style={{
                        fontFamily: sv.mono,
                        fontSize: 9,
                        fontWeight: 700,
                        letterSpacing: "0.2em",
                        color: sv.cyan,
                        border: `1px solid ${sv.cyan}66`,
                        background: `${sv.cyan}14`,
                        padding: "3px 6px",
                      }}
                    >
                      MANUAL ID
                    </span>
                  )}
                  {disc.hasDamagedTrack && (
                    <span
                      data-testid="disccard-damaged-badge"
                      title="One or more tracks failed to rip and may need re-ripping"
                      style={{
                        fontFamily: sv.mono,
                        fontSize: 10,
                        fontWeight: 700,
                        letterSpacing: "0.2em",
                        color: sv.magenta,
                        textShadow: `0 0 6px ${sv.magenta}66`,
                      }}
                    >
                      DAMAGED TRACK
                    </span>
                  )}
                  {failedTrackCount > 0 && (
                    <span
                      title="Some tracks failed during ripping"
                      style={{
                        fontFamily: sv.mono,
                        fontSize: 10,
                        fontWeight: 700,
                        letterSpacing: "0.2em",
                        color: sv.red,
                      }}
                    >
                      {failedTrackCount} FAILED
                    </span>
                  )}
                  {elapsed && (
                    <div
                      title="Elapsed time"
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: 4,
                        fontFamily: sv.mono,
                        fontSize: 11,
                        color: sv.inkDim,
                      }}
                    >
                      <Clock size={12} />
                      <span className="sv-tnum">{elapsed}</span>
                    </div>
                  )}
                  {!!onReportBug && (
                    <button
                      onClick={(e) => { e.stopPropagation(); onReportBug(); }}
                      title="Report a bug for this job"
                      aria-label="Report a bug for this job"
                      data-testid="disc-card-report-bug"
                      style={{
                        opacity: isHovered ? 1 : 0,
                        pointerEvents: isHovered ? "auto" : "none",
                        transition: "opacity 120ms ease-out",
                        width: 30,
                        height: 30,
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "center",
                        background: "transparent",
                        border: `1px solid ${isHovered ? sv.red : "transparent"}`,
                        color: sv.red,
                        cursor: "pointer",
                        flexShrink: 0,
                      }}
                    >
                      <Bug size={14} />
                    </button>
                  )}
                  <StateIndicator state={disc.state} />
                  <ActionButtons
                    state={disc.state}
                    isHovered={isHovered}
                    onCancel={onCancel}
                    onReview={onReview}
                    onReIdentify={onReIdentify}
                    onAdvance={onAdvance}
                    onEject={onEject}
                    isImport={disc.sourceType === 'import'}
                    emphasizeReIdentify={showIdentityReview}
                    manualIdentity={isManualIdentity}
                    onRetryFromStaging={recovery?.can_retry ? onRetryFromStaging : undefined}
                    looksStuck={disc.looksStuck}
                    stalledForSeconds={disc.stalledForSeconds}
                    awaitingRip={disc.ripPhase === 'before_rip' && disc.mediaType !== 'movie'}
                  />
                </div>
              </div>

            {/* Body: CTAs, progress, stats and tracks */}
            <div className="sv-disc-card-body">

              {/* Identify CTA — the non-modal affordance for a disc that needs a
                  name or season before it can proceed (P13). The prompt no longer
                  auto-opens over the dashboard when other jobs are active; this
                  persistent, prominent button is how the user opens it on demand
                  (and recovers after dismissing it). */}
              {onIdentify && (
                <motion.button
                  type="button"
                  onClick={onIdentify}
                  data-testid="disccard-identify-cta"
                  whileHover={{ scale: 1.01 }}
                  whileTap={{ scale: 0.99 }}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    gap: 8,
                    width: "100%",
                    marginBottom: 16,
                    padding: "12px 16px",
                    fontFamily: sv.mono,
                    fontSize: 12,
                    fontWeight: 700,
                    letterSpacing: "0.18em",
                    textTransform: "uppercase",
                    color: sv.cyanHi,
                    border: `1px solid ${sv.cyan}`,
                    background: `${sv.cyan}1f`,
                    boxShadow: `0 0 16px ${sv.cyan}4d, inset 0 0 8px ${sv.cyan}0d`,
                    cursor: "pointer",
                  }}
                >
                  <IcoDisc size={14} />
                  <span>{identifyLabel ?? "Identify disc"} →</span>
                </motion.button>
              )}

              {/* Ambiguous / unconfirmed identity — the episode review queue can't
                  help until the show is confirmed, so point the user at "Wrong
                  title?" instead and explain why (reuses the backend's
                  review_reason sentence). */}
              {showIdentityReview && (
                <div
                  role="alert"
                  style={{
                    display: "flex",
                    alignItems: "flex-start",
                    gap: 8,
                    marginBottom: 16,
                    padding: "10px 12px",
                    border: `1px solid ${sv.yellow}99`,
                    borderLeft: `3px solid ${sv.yellow}`,
                    background: `${sv.yellow}14`,
                    fontFamily: sv.mono,
                    fontSize: 12,
                    lineHeight: 1.45,
                    letterSpacing: "0.02em",
                    color: sv.yellow,
                  }}
                >
                  <span aria-hidden style={{ flexShrink: 0 }}>⚠</span>
                  <span>
                    {disc.reviewReason ||
                      "This disc's identity isn't confirmed yet."}{" "}
                    Use "Wrong title?" to pick the correct show.
                  </span>
                </div>
              )}

              {/* Has the disc been read yet? A review parked before the rip
                  looked identical to one with files staged, so a user removed
                  the disc thinking the rip was done (#927). */}
              {disc.state === 'review_needed' && disc.tracksLoaded && disc.ripPhase && (
                <div
                  data-testid="review-rip-status"
                  style={{
                    display: "flex",
                    alignItems: "flex-start",
                    gap: 8,
                    marginBottom: 16,
                    padding: "10px 12px",
                    border: `1px solid ${disc.ripPhase === 'before_rip' ? `${sv.cyan}99` : sv.line}`,
                    borderLeft: `3px solid ${disc.ripPhase === 'before_rip' ? sv.cyan : sv.inkDim}`,
                    background: disc.ripPhase === 'before_rip' ? `${sv.cyan}14` : "transparent",
                    fontFamily: sv.mono,
                    fontSize: 12,
                    lineHeight: 1.45,
                    letterSpacing: "0.02em",
                    color: disc.ripPhase === 'before_rip' ? sv.cyanHi : sv.inkDim,
                  }}
                >
                  <span aria-hidden style={{ flexShrink: 0 }}>
                    {disc.ripPhase === 'before_rip' ? "⏸" : "✓"}
                  </span>
                  <span>
                    {disc.ripPhase === 'before_rip'
                      ? "Nothing ripped yet. Leave the disc in the drive: the rip starts once you confirm the title."
                      : "Already ripped. The disc is no longer read unless you re-rip a track."}
                  </span>
                </div>
              )}

              {/* No reference subtitles — loud + actionable while the job is still
                  actionable. Hidden once completed (e.g. user assigned manually). */}
              {disc.subtitleStatus === 'failed' && disc.state !== 'completed' && (
                <div
                  role="alert"
                  style={{
                    display: "flex",
                    alignItems: "flex-start",
                    gap: 8,
                    marginBottom: 16,
                    padding: "10px 12px",
                    border: `1px solid ${sv.red}`,
                    borderLeft: `3px solid ${sv.red}`,
                    background: "rgba(255, 77, 79, 0.08)",
                    fontFamily: sv.mono,
                    fontSize: 12,
                    lineHeight: 1.45,
                    letterSpacing: "0.02em",
                    color: sv.red,
                  }}
                >
                  <span aria-hidden style={{ flexShrink: 0 }}>⚠</span>
                  <span>
                    {disc.subtitleError ||
                      "No subtitles found — episode matching can't run. Open to assign episodes manually."}
                  </span>
                </div>
              )}

              {/* TMDB degraded-mode warning — active jobs only, and only for a
                  per-job reason (covers a configured-but-REJECTED key, which the
                  global flag can't see, #243). The generic "not configured" case
                  is deliberately NOT repeated here: the dashboard-level banner
                  owns that message, and echoing it on every card stacked N+1
                  identical warnings on one screen. */}
              {isActive && disc.tmdbDegradedReason && (
                <div
                  role="alert"
                  style={{
                    display: "flex",
                    alignItems: "flex-start",
                    gap: 8,
                    marginBottom: 16,
                    padding: "10px 12px",
                    border: `1px solid ${sv.amber}`,
                    borderLeft: `3px solid ${sv.amber}`,
                    background: "rgba(252, 211, 77, 0.08)",
                    fontFamily: sv.mono,
                    fontSize: 12,
                    lineHeight: 1.45,
                    letterSpacing: "0.02em",
                    color: sv.amber,
                  }}
                >
                  <span aria-hidden style={{ flexShrink: 0 }}>⚠</span>
                  <span>
                    {disc.tmdbDegradedReason}{" "}
                    {onOpenSettings && (
                      <button
                        onClick={onOpenSettings}
                        style={{
                          fontFamily: "inherit",
                          fontSize: "inherit",
                          color: sv.amber,
                          textDecoration: "underline",
                          textUnderlineOffset: 2,
                          background: "none",
                          border: 0,
                          padding: 0,
                          cursor: "pointer",
                        }}
                      >
                        Configure token
                      </button>
                    )}
                  </span>
                </div>
              )}

              {/* Scanning / identifying — full disc-insert visualization */}
              {disc.state === "scanning" && (() => {
                // Map identifying-state job data to a phase. The backend doesn't
                // emit fine-grained phases yet, so we infer:
                //   - no detected_title → 'scan' (still reading structure)
                //   - has detected_title + known content_type → 'classify'
                const hasMatch = !!disc.title && disc.mediaType !== "unknown";
                const phase: DiscInsertPhase = hasMatch ? "classify" : "scan";
                const typeLabel =
                  disc.mediaType === "tv" ? "TV" : disc.mediaType === "movie" ? "MOVIE" : "UNKNOWN";
                const meta = [typeLabel, disc.discLabel].filter(Boolean).join(" · ");
                return (
                  <SvDiscInsert
                    phase={phase}
                    driveLabel={disc.discLabel ? `Drive · ${disc.discLabel}` : "Drive · scanning"}
                    driveMeta={disc.discLabel ?? "—"}
                    bestMatch={hasMatch ? disc.title : undefined}
                    bestMatchMeta={hasMatch ? meta : undefined}
                  />
                );
              })()}

              {/* Whole-disc backup (runs before extraction when enabled) */}
              {disc.state === "backing_up" && disc.backupProgress !== undefined && (
                <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      gap: 8,
                      fontFamily: sv.mono,
                      fontSize: 12,
                      color: sv.magenta,
                      letterSpacing: "0.2em",
                      textTransform: "uppercase",
                    }}
                  >
                    <Database size={14} />
                    <span>› BACKING UP DISC…</span>
                  </div>
                  <SvProgressBar progress={disc.backupProgress} color="magenta" label="DISC BACKUP" />
                </div>
              )}

              {/* Verified organize move (cross-device copy onto the library share).
                  Not gated on disc.state: the bytes are the signal, and the
                  review-triggered move can start before the ORGANIZING update lands.
                  The verified line shows only while the organize is current. */}
              <MoveProgressPanel
                move={moveProgress}
                completed={
                  disc.state === "organizing" || disc.state === "completed" ? moveCompleted : null
                }
              />

              {/* Ripping */}
              {disc.state === "ripping" && disc.tracks && (
                <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                  <SvProgressBar progress={disc.progress} color="cyan" label="OVERALL PROGRESS" />
                  <div
                    style={{
                      display: "grid",
                      // One row on wide cards; wraps into rows on phones (#967).
                      gridTemplateColumns: "repeat(auto-fit, minmax(min(110px, 100%), 1fr))",
                      gap: 16,
                    }}
                  >
                    {disc.currentSpeed && <SvStat label="SPEED" value={disc.currentSpeed} />}
                    {disc.etaSeconds !== undefined && (
                      <SvStat label="ETA" value={formatEta(disc.etaSeconds)} />
                    )}
                    <SvStat
                      label="RIPPED"
                      value={`${rippedTrackCount}/${countedTrackTotal}`}
                      color={sv.cyanHi}
                    />
                    <SvStat
                      label="MATCHED"
                      value={`${matchedTrackCount}/${countedTrackTotal}`}
                      color={sv.yellow}
                    />
                  </div>
                  <TrackGrid tracks={disc.tracks} onSkipTrack={onSkipTrack} onUnskipTrack={onUnskipTrack} />
                </div>
              )}

              {/* Matching */}
              {disc.state === "matching" && disc.tracks && (
                <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                  {disc.conflictStatus ? (
                    <div
                      data-testid="deep-rematch-banner"
                      style={{
                        display: "flex",
                        alignItems: "flex-start",
                        gap: 10,
                        padding: "10px 12px",
                        border: `1px solid ${sv.magenta}66`,
                        background: `${sv.magenta}10`,
                      }}
                    >
                      <motion.div
                        animate={{ rotate: 360 }}
                        transition={{ duration: 2, repeat: Infinity, ease: "linear" }}
                        style={{ flexShrink: 0, marginTop: 1 }}
                      >
                        <IcoRetry size={14} color={sv.magenta} />
                      </motion.div>
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div
                          style={{
                            fontFamily: sv.mono,
                            fontSize: 12,
                            fontWeight: 700,
                            color: sv.magenta,
                            letterSpacing: "0.08em",
                            textTransform: "uppercase",
                          }}
                        >
                          {disc.conflictStatus}
                        </div>
                        <div
                          style={{
                            fontFamily: sv.mono,
                            fontSize: 10,
                            color: sv.inkDim,
                            marginTop: 4,
                            letterSpacing: "0.02em",
                          }}
                        >
                          Auto-resolving without manual review — each pass scans more of the
                          track. This can take a few minutes per pass.
                        </div>
                      </div>
                    </div>
                  ) : (
                    <PulseCaption
                      color={sv.amber}
                      extra={
                        disc.subtitleStatus === 'downloading' ? (
                          <span style={{ color: sv.cyan, fontSize: 10 }}>
                            (downloading subtitles)
                          </span>
                        ) : undefined
                      }
                    >
                      › MATCHING EPISODES…
                    </PulseCaption>
                  )}
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
                      gap: 16,
                    }}
                  >
                    <SvStat
                      label="MATCHED"
                      value={`${doneTrackCount}/${totalTrackCount}`}
                      color={sv.green}
                    />
                    <SvStat
                      label={disc.conflictStatus ? "RE-MATCHING" : "IN PROGRESS"}
                      value={String(disc.tracks.filter(t => t.state === "matching").length)}
                      color={disc.conflictStatus ? sv.magenta : sv.amber}
                    />
                    <SvStat
                      label="PENDING"
                      value={String(disc.tracks.filter(t => t.state === "pending").length)}
                      color={sv.inkDim}
                    />
                  </div>
                  <TrackGrid tracks={disc.tracks} conflictStatus={disc.conflictStatus} onSkipTrack={onSkipTrack} onUnskipTrack={onUnskipTrack} />
                </div>
              )}

              {/* Organizing */}
              {disc.state === "organizing" && disc.tracks && (
                <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                  {/* TV / multi-track: a real count-based bar (Organizing N of M).
                      Single-file movie: an indeterminate pulse — a 0/1 bar would
                      be meaningless for one large file moving over the NAS. */}
                  {disc.mediaType === "tv" || disc.tracks.length > 1 ? (
                    <SvProgressBar
                      progress={
                        disc.tracks.length
                          ? (disc.tracks.filter(t => t.organizedTo).length / disc.tracks.length) * 100
                          : 0
                      }
                      color="purple"
                      label="ORGANIZING TO LIBRARY"
                    />
                  ) : (
                    <PulseCaption color={sv.purple}>
                      › ORGANIZING TO LIBRARY…
                    </PulseCaption>
                  )}
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                      gap: 16,
                    }}
                  >
                    <SvStat
                      label="ORGANIZED"
                      value={`${disc.tracks.filter(t => t.organizedTo).length}/${disc.tracks.length}`}
                      color={sv.green}
                    />
                    <SvStat
                      label="REMAINING"
                      value={String(disc.tracks.filter(t => !t.organizedTo).length)}
                      color={sv.purple}
                    />
                  </div>
                  <TrackGrid tracks={disc.tracks} onSkipTrack={onSkipTrack} onUnskipTrack={onUnskipTrack} />
                </div>
              )}

              {/* Legacy processing fallback */}
              {disc.state === "processing" && disc.tracks && (
                <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                  <PulseCaption color={sv.amber}>
                    › PROCESSING…
                  </PulseCaption>
                  <TrackGrid tracks={disc.tracks} onSkipTrack={onSkipTrack} onUnskipTrack={onUnskipTrack} />
                </div>
              )}

              {/* Completed */}
              {disc.state === "completed" && (
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    gap: 8,
                    fontFamily: sv.mono,
                    fontSize: 12,
                    letterSpacing: "0.2em",
                    color: sv.green,
                    textTransform: "uppercase",
                  }}
                >
                  <CheckCircle2 size={14} />
                  <span>› ARCHIVED TO LIBRARY</span>
                </div>
              )}
            </div>
          </div>
        </SvPanel>
      </motion.div>
    );
  });

DiscCardComponent.displayName = 'DiscCard';

export const DiscCard = React.memo(DiscCardComponent);
