/**
 * Action buttons for the disc card (Cancel, Re-Identify, Review Needed, and
 * Retry from staging on a failed job).
 *
 * Synapse v2 vocabulary: monospace + uppercase labels, 1px tinted borders,
 * sharp 90° corners, sv-token glow on hover. All three buttons share a
 * common 30px height so they baseline-align with the StateIndicator pill
 * to the left.
 *
 * Visual hierarchy (intentional, not arbitrary):
 *   Cancel       — 30×30 square, icon-only, red    → quiet/destructive
 *   Re-Identify  — 30 tall, icon + 10px label, cyan → tertiary action
 *   Review       — 30 tall, icon + 11px label, yellow → primary callout
 *
 * Exception: when a disc needs review but hasn't ripped yet, the Review button
 * is suppressed (the review queue is empty), so Re-Identify ("Wrong title?")
 * becomes the only useful action — `emphasizeReIdentify` renders it filled to
 * promote it to the primary callout in that state.
 */

import { useState, useEffect, useRef, type CSSProperties, type ReactNode, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import { motion, AnimatePresence } from "motion/react";
import { IcoCancel, IcoError, IcoRetry, IcoPlay, IcoEject } from "../icons";
import type { DiscState } from "../DiscCard";
import { sv, SvPanel } from "../synapse";

interface ConfirmModalProps {
    titleId: string;
    title: string;
    body: string;
    confirmLabel: string;
    dismissLabel: string;
    confirmTone?: "red" | "cyan" | "amber";
    /** Stacking override for callers that open this above another modal (the Settings overlay sits at 1000). */
    zIndex?: number;
    onConfirm: () => void;
    onDismiss: () => void;
}

export function ConfirmModal({ titleId, title, body, confirmLabel, dismissLabel, confirmTone = "red", zIndex, onConfirm, onDismiss }: ConfirmModalProps) {
    const dismissRef = useRef<HTMLButtonElement>(null);

    useEffect(() => {
        const trigger = document.activeElement as HTMLElement | null;
        dismissRef.current?.focus();
        return () => trigger?.focus();
    }, []);

    useEffect(() => {
        const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onDismiss(); };
        document.addEventListener("keydown", onKey);
        return () => document.removeEventListener("keydown", onKey);
    }, [onDismiss]);

    const confirmColor =
        confirmTone === "red" ? sv.red : confirmTone === "amber" ? sv.amber : sv.cyan;
    const confirmBg =
        confirmTone === "red"
            ? "rgba(255,85,85,0.12)"
            : confirmTone === "amber"
              ? "rgba(252,211,77,0.12)"
              : "rgba(94,234,212,0.12)";

    return createPortal(
        <motion.div
            className="fixed inset-0 z-50 flex items-center justify-center p-4"
            style={zIndex === undefined ? undefined : { zIndex }}
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            role="dialog"
            aria-modal="true"
            aria-labelledby={titleId}
        >
            <div
                className="absolute inset-0"
                style={{ background: `${sv.bg0}d9`, backdropFilter: "blur(4px)" }}
                onClick={onDismiss}
            />
            <motion.div
                className="relative w-full max-w-xs"
                initial={{ opacity: 0, scale: 0.92, y: 16 }}
                animate={{ opacity: 1, scale: 1, y: 0 }}
                exit={{ opacity: 0, scale: 0.92, y: 16 }}
                transition={{ type: "spring", stiffness: 400, damping: 30 }}
            >
                <SvPanel glow pad={24} style={{ display: "flex", flexDirection: "column", gap: 16 }}>
                    <div id={titleId} style={{ fontFamily: sv.mono, fontSize: 13, fontWeight: 700, letterSpacing: "0.2em", color: confirmColor, textTransform: "uppercase" }}>
                        {title}
                    </div>
                    <div style={{ fontFamily: sv.mono, fontSize: 11, color: sv.inkDim, lineHeight: 1.6 }}>
                        {body}
                    </div>
                    <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
                        <button
                            ref={dismissRef}
                            onClick={onDismiss}
                            style={{ fontFamily: sv.mono, fontSize: 10, fontWeight: 700, letterSpacing: "0.2em", textTransform: "uppercase", padding: "8px 14px", background: sv.bg0, border: `1px solid ${sv.lineMid}`, color: sv.inkDim, cursor: "pointer" }}
                        >
                            {dismissLabel}
                        </button>
                        <button
                            onClick={onConfirm}
                            style={{ fontFamily: sv.mono, fontSize: 10, fontWeight: 700, letterSpacing: "0.2em", textTransform: "uppercase", padding: "8px 14px", background: confirmBg, border: `1px solid ${confirmColor}`, color: confirmColor, cursor: "pointer", boxShadow: `0 0 10px ${confirmColor}44` }}
                        >
                            {confirmLabel}
                        </button>
                    </div>
                </SvPanel>
            </motion.div>
        </motion.div>,
        document.body
    );
}

interface ActionButtonsProps {
    state: DiscState;
    isHovered: boolean;
    onCancel?: () => void;
    onReview?: () => void;
    onReIdentify?: () => void;
    onAdvance?: () => void;
    onEject?: () => void;
    /** Manual-import jobs hold no physical drive, so the backend rejects an
     *  eject for them. Rendering a button that always errors is worse than
     *  rendering none. */
    isImport?: boolean;
    /** Render the "Wrong title?" button filled — it's the primary action when
     *  the review queue is suppressed pre-rip. */
    emphasizeReIdentify?: boolean;
    /** Identity was user-asserted (armed or corrected) rather than detected —
     *  relabels the button "Edit ID" instead of "Wrong title?" so it reads as
     *  a routine edit, not a correction of a mistake. */
    manualIdentity?: boolean;
    /** Failed job whose staging folder still holds ripped files: re-run them
     *  through import as a new job (#713). Only passed when a retry is possible. */
    onRetryFromStaging?: () => void;
    /** Backend says the job has made no progress past the stall threshold (#718).
     *  Promotes Force advance from the overflow menu to a primary control. */
    looksStuck?: boolean;
    /** Seconds of inactivity, shown in the Force tooltip. */
    stalledForSeconds?: number | null;
    /** Review parked before the rip: nothing is staged yet, so the review
     *  button reads as the confirmation that starts the rip (#927). Not passed
     *  for movies: the movie review page has no Start rip button. */
    awaitingRip?: boolean;
}

/** "6m 40s" / "45s" / "1h 5m": compact inactivity duration for tooltips. */
function formatStall(seconds: number): string {
    const s = Math.max(0, Math.floor(seconds));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ${s % 60}s`;
    return `${Math.floor(m / 60)}h ${m % 60}m`;
}

// States where Force-advance makes sense (job is actively processing).
// backing_up qualifies: the whole-disc copy is real work the user may want to
// step past.
const ACTIVE_STATES = ["scanning", "backing_up", "ripping", "matching", "organizing", "processing"];
// Cancel was historically shown only during rip-phase states; keep that scope so it
// doesn't surface during organizing, where cancelling could leave files partially moved.
// backing_up belongs here: a full-disc copy can run for hours and aborting it only
// abandons a scratch copy, never the library.
const CANCELABLE_STATES = ["scanning", "backing_up", "ripping", "processing"];
// Eject only makes sense while the drive physically holds the disc. Post-rip
// states (matching, organizing) run after auto-eject has already fired.
// backing_up reads the disc directly, so it is still loaded.
const EJECTABLE_STATES = ["scanning", "backing_up", "ripping"];

interface Tone {
    fg: string;        // foreground / icon / text
    fgHi: string;      // hover-state foreground
    border: string;    // resting border (rgba)
    borderHi: string;  // hover border (rgba)
    glow: string;      // resting box-shadow color
    glowHi: string;    // hover box-shadow color
    bgHi: string;      // hover background tint
}

const RED: Tone = {
    fg: sv.red,
    fgHi: "#ff8a8a",
    border: `${sv.red}55`,
    borderHi: sv.red,
    glow: `${sv.red}33`,
    glowHi: `${sv.red}66`,
    bgHi: "rgba(255, 85, 85, 0.10)",
};

const CYAN: Tone = {
    fg: sv.cyan,
    fgHi: sv.cyanHi,
    border: `${sv.cyan}55`,
    borderHi: sv.cyan,
    glow: `${sv.cyan}33`,
    glowHi: `${sv.cyan}66`,
    bgHi: "rgba(94, 234, 212, 0.10)",
};

const YELLOW: Tone = {
    fg: sv.yellow,
    fgHi: sv.yellow,
    border: `${sv.yellow}99`,
    borderHi: sv.yellow,
    glow: `${sv.yellow}55`,
    glowHi: `${sv.yellow}99`,
    bgHi: "rgba(253, 224, 71, 0.12)",
};

// Eject: the caution/interrupt register. Distinct from RED (Cancel destroys the
// job) and CYAN (routine). It shares a hue family with YELLOW, but the Review
// button only renders in review_needed and Eject only in scanning/ripping, so
// the two are never on screen together.
const AMBER: Tone = {
    fg: sv.amber,
    fgHi: "#fde9a8",
    border: `${sv.amber}66`,
    borderHi: sv.amber,
    glow: `${sv.amber}33`,
    glowHi: `${sv.amber}77`,
    bgHi: "rgba(252, 211, 77, 0.10)",
};

const BUTTON_HEIGHT = 30;

function baseStyle(tone: Tone, hovered: boolean): CSSProperties {
    return {
        height: BUTTON_HEIGHT,
        display: "inline-flex",
        alignItems: "center",
        gap: 6,
        background: hovered ? tone.bgHi : sv.bg0,
        border: `1px solid ${hovered ? tone.borderHi : tone.border}`,
        color: hovered ? tone.fgHi : tone.fg,
        boxShadow: `0 0 ${hovered ? 14 : 8}px ${hovered ? tone.glowHi : tone.glow}`,
        fontFamily: sv.mono,
        fontWeight: 700,
        textTransform: "uppercase",
        letterSpacing: "0.20em",
        // A fixed-height button must not break its label across lines (#967).
        whiteSpace: "nowrap",
        cursor: "pointer",
        transition: "background 120ms ease-out, border-color 120ms ease-out, color 120ms ease-out, box-shadow 120ms ease-out",
    };
}

interface ToneButtonProps {
    tone: Tone;
    onClick: (e: MouseEvent) => void;
    title?: string;
    ariaLabel: string;
    children: ReactNode;
    /** Horizontal padding in px. 0 means render as a square icon-only button. */
    paddingX?: number;
    testId?: string;
    /** Render the resting state as if hovered (filled bg, stronger border + glow)
     *  to promote this button to the primary action. */
    emphasis?: boolean;
}

function ToneButton({ tone, onClick, title, ariaLabel, children, paddingX = 0, testId, emphasis = false }: ToneButtonProps) {
    const [hovered, setHovered] = useState(false);
    const isSquare = paddingX === 0;
    return (
        <motion.button
            initial={{ opacity: 0, scale: 0.85 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.85 }}
            transition={{ duration: 0.15, ease: "easeOut" }}
            onClick={onClick}
            onMouseEnter={() => setHovered(true)}
            onMouseLeave={() => setHovered(false)}
            onFocus={() => setHovered(true)}
            onBlur={() => setHovered(false)}
            title={title}
            aria-label={ariaLabel}
            data-testid={testId}
            style={{
                ...baseStyle(tone, hovered || emphasis),
                paddingLeft: paddingX,
                paddingRight: paddingX,
                width: isSquare ? BUTTON_HEIGHT : undefined,
                justifyContent: isSquare ? "center" : "flex-start",
            }}
        >
            {children}
        </motion.button>
    );
}

/**
 * Overflow ("···") menu for rarely-needed actions. Keeps a control reachable
 * without giving it a slot on every healthy card.
 */
function OverflowMenu({ onForceAdvance }: { onForceAdvance: () => void }) {
    const [open, setOpen] = useState(false);
    const rootRef = useRef<HTMLDivElement>(null);

    useEffect(() => {
        if (!open) return;
        const onDown = (e: globalThis.MouseEvent) => {
            if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
        };
        const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
        document.addEventListener("mousedown", onDown);
        document.addEventListener("keydown", onKey);
        return () => {
            document.removeEventListener("mousedown", onDown);
            document.removeEventListener("keydown", onKey);
        };
    }, [open]);

    return (
        <div ref={rootRef} style={{ position: "relative" }}>
            <ToneButton
                tone={CYAN}
                onClick={(e) => { e.stopPropagation(); setOpen((o) => !o); }}
                title="More actions"
                ariaLabel="More actions"
                testId="overflow-button"
            >
                <span aria-hidden style={{ fontSize: 14, letterSpacing: 0, lineHeight: 1 }}>⋯</span>
            </ToneButton>
            {open && (
                <div
                    role="menu"
                    style={{
                        position: "absolute", right: 0, top: BUTTON_HEIGHT + 4, zIndex: 30, minWidth: 170,
                        background: sv.bg0, border: `1px solid ${sv.lineMid}`, boxShadow: `0 4px 18px ${sv.bg0}`,
                    }}
                >
                    <button
                        role="menuitem"
                        onClick={(e) => { e.stopPropagation(); setOpen(false); onForceAdvance(); }}
                        style={{
                            display: "flex", alignItems: "center", gap: 8, width: "100%", padding: "8px 12px",
                            background: "transparent", border: "none", color: sv.cyan, cursor: "pointer",
                            fontFamily: sv.mono, fontSize: 10, fontWeight: 700, letterSpacing: "0.2em", textTransform: "uppercase",
                        }}
                    >
                        <IcoPlay size={12} />
                        Force advance
                    </button>
                </div>
            )}
        </div>
    );
}

export function ActionButtons({ state, isHovered, onCancel, onReview, onReIdentify, onAdvance, onEject, isImport = false, emphasizeReIdentify = false, manualIdentity = false, onRetryFromStaging, looksStuck = false, stalledForSeconds, awaitingRip = false }: ActionButtonsProps) {
    const showCancel = !!onCancel && (isHovered || CANCELABLE_STATES.includes(state));
    const showReview = !!onReview && state === "review_needed";
    const reviewHint = awaitingRip
        ? "Nothing ripped yet: confirm the title and start the rip"
        : "Review needed — open review queue";
    const canAdvance = !!onAdvance && ACTIVE_STATES.includes(state);
    // Force is the manual counterpart of the stale-job watchdog: a primary control
    // only once the job looks stuck, otherwise tucked in the overflow menu (#718).
    const showAdvance = canAdvance && looksStuck;
    const showOverflow = canAdvance && !looksStuck;
    const showEject = !!onEject && EJECTABLE_STATES.includes(state) && !isImport;
    const showRetry = !!onRetryFromStaging && state === "error";
    const [showCancelModal, setShowCancelModal] = useState(false);
    const [showAdvanceModal, setShowAdvanceModal] = useState(false);
    const [showEjectModal, setShowEjectModal] = useState(false);
    const [showRetryModal, setShowRetryModal] = useState(false);

    const handleCancel = (e: MouseEvent) => {
        e.stopPropagation();
        setShowCancelModal(true);
    };

    const handleEject = (e: MouseEvent) => {
        e.stopPropagation();
        setShowEjectModal(true);
    };

    const handleAdvance = (e: MouseEvent) => {
        e.stopPropagation();
        setShowAdvanceModal(true);
    };

    return (
        <>
        <AnimatePresence>
            {showCancelModal && (
                <ConfirmModal
                    titleId="cancel-modal-title"
                    title="Cancel rip?"
                    body="Any files already ripped will be deleted from staging."
                    confirmLabel="Cancel rip"
                    dismissLabel="Keep ripping"
                    confirmTone="red"
                    onConfirm={() => { setShowCancelModal(false); onCancel!(); }}
                    onDismiss={() => setShowCancelModal(false)}
                />
            )}
            {showAdvanceModal && (
                <ConfirmModal
                    titleId="advance-modal-title"
                    title="Force advance?"
                    body={"Tracks still ripping or matching will be sent to review (or failed if no file was produced), and anything already matched will be organized."}
                    confirmLabel="Force advance"
                    dismissLabel="Keep going"
                    confirmTone="cyan"
                    onConfirm={() => { setShowAdvanceModal(false); onAdvance!(); }}
                    onDismiss={() => setShowAdvanceModal(false)}
                />
            )}
            {showEjectModal && (
                <ConfirmModal
                    titleId="eject-modal-title"
                    title="Eject disc?"
                    body="Ripping stops and the disc is released. Finished tracks keep processing; the rest go to review so you can re-rip them after cleaning the disc."
                    confirmLabel="Eject disc"
                    dismissLabel="Keep ripping"
                    confirmTone="amber"
                    onConfirm={() => { setShowEjectModal(false); onEject!(); }}
                    onDismiss={() => setShowEjectModal(false)}
                />
            )}
            {showRetryModal && (
                <ConfirmModal
                    titleId="retry-modal-title"
                    title="Retry from staging?"
                    body="The files this job already ripped run through import again as a new job, keeping its title and season. The disc is not needed, and this failed job stays in History."
                    confirmLabel="Retry"
                    dismissLabel="Not now"
                    confirmTone="cyan"
                    onConfirm={() => { setShowRetryModal(false); onRetryFromStaging!(); }}
                    onDismiss={() => setShowRetryModal(false)}
                />
            )}
        </AnimatePresence>
        <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "flex-end", alignItems: "center", gap: 8 }}>
            {showRetry && (
                <ToneButton
                    tone={CYAN}
                    onClick={(e) => { e.stopPropagation(); setShowRetryModal(true); }}
                    title="Retry this job from the files left in staging"
                    ariaLabel="Retry from staging"
                    paddingX={10}
                    testId="retry-from-staging-button"
                >
                    <IcoRetry size={12} />
                    <span style={{ fontSize: 10 }}>Retry</span>
                </ToneButton>
            )}

            {showCancel && (
                <ToneButton
                    tone={RED}
                    onClick={handleCancel}
                    title="Cancel job"
                    ariaLabel="Cancel job"
                    paddingX={0}
                >
                    <IcoCancel size={14} />
                </ToneButton>
            )}

            {showEject && (
                <ToneButton
                    tone={AMBER}
                    onClick={handleEject}
                    title="Eject the disc and keep the finished tracks"
                    ariaLabel="Eject disc"
                    paddingX={10}
                    testId="eject-button"
                >
                    <IcoEject size={12} />
                    <span style={{ fontSize: 10 }}>Eject</span>
                </ToneButton>
            )}

            {showAdvance && (
                <ToneButton
                    tone={CYAN}
                    onClick={handleAdvance}
                    title={
                        stalledForSeconds != null
                            ? `No progress for ${formatStall(stalledForSeconds)}. Force this job to its next step`
                            : "Force this job to its next step"
                    }
                    ariaLabel="Force job to next step"
                    paddingX={10}
                >
                    <IcoPlay size={12} />
                    <span style={{ fontSize: 10 }}>Force</span>
                </ToneButton>
            )}

            {showOverflow && <OverflowMenu onForceAdvance={() => setShowAdvanceModal(true)} />}

            {onReIdentify && (
                <ToneButton
                    tone={CYAN}
                    onClick={(e) => { e.stopPropagation(); onReIdentify(); }}
                    title={manualIdentity ? "Edit ID — this disc's identity was entered manually" : "Wrong title — re-identify disc"}
                    ariaLabel={manualIdentity ? "Edit ID — edit disc identity" : "Wrong title — re-identify disc"}
                    paddingX={10}
                    emphasis={emphasizeReIdentify}
                >
                    <IcoRetry size={12} />
                    <span style={{ fontSize: 10 }}>{manualIdentity ? "Edit ID" : "Wrong title?"}</span>
                </ToneButton>
            )}

            {showReview && (
                <ToneButton
                    tone={YELLOW}
                    onClick={onReview!}
                    title={reviewHint}
                    ariaLabel={reviewHint}
                    paddingX={12}
                >
                    {awaitingRip ? <IcoPlay size={14} /> : <IcoError size={14} />}
                    <span style={{ fontSize: 11 }}>{awaitingRip ? "Confirm & rip" : "Review needed"}</span>
                </ToneButton>
            )}

        </div>
        </>
    );
}
