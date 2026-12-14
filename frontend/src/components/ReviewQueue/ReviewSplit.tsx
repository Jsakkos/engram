import {
  useEffect,
  useId,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { SV_TOPBAR_HEIGHT } from "../../app/components/synapse/layout";
import { sv } from "../../app/components/synapse/tokens";
import { useIsPhone } from "../../app/hooks/usePhoneLayout";

export type ReviewPane = "titles" | "inspector";

const PANES: { id: ReviewPane; label: string }[] = [
  { id: "titles", label: "Titles" },
  { id: "inspector", label: "Inspector" },
];

/** Desktop grid: exactly the style ReviewQueue used before the phone layout. */
const SPLIT_STYLE: CSSProperties = {
  display: "grid",
  gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1.4fr)",
  gap: 18,
  alignItems: "start",
};

function tabStyle(active: boolean): CSSProperties {
  return {
    flex: 1,
    minHeight: 44,
    padding: "0 12px",
    background: "transparent",
    border: "none",
    borderBottom: `2px solid ${active ? sv.cyan : "transparent"}`,
    marginBottom: -1,
    color: active ? sv.cyan : "inherit",
    opacity: active ? 1 : 0.7,
    fontFamily: "inherit",
    fontSize: 12,
    letterSpacing: "0.14em",
    textTransform: "uppercase",
    cursor: "pointer",
  };
}

interface ReviewSplitProps {
  list: ReactNode;
  inspector: ReactNode;
  /** The selected title's id; when it changes on a phone, the inspector is shown. */
  selectionKey?: string | number | null;
}

export function ReviewSplit({ list, inspector, selectionKey = null }: ReviewSplitProps) {
  const isPhone = useIsPhone();
  const [pane, setPane] = useState<ReviewPane>("titles");
  const [seenKey, setSeenKey] = useState(selectionKey);
  const rootRef = useRef<HTMLDivElement>(null);
  const tabRefs = useRef<Record<ReviewPane, HTMLButtonElement | null>>({
    titles: null,
    inspector: null,
  });
  const baseId = useId();

  // Derive-from-props pattern (no setState in an effect). Only a move from one
  // title to another jumps: null -> id is ReviewQueue's auto-select on load.
  if (seenKey !== selectionKey) {
    setSeenKey(selectionKey);
    if (isPhone && seenKey != null && selectionKey != null) setPane("inspector");
  }

  useEffect(() => {
    if (isPhone && pane === "inspector") rootRef.current?.scrollIntoView?.({ block: "start" });
  }, [isPhone, pane]);

  if (!isPhone) {
    // No wrappers: list/inspector stay direct grid items so any sticky positioning keeps working.
    return (
      <div data-testid="review-split" data-layout="split" style={SPLIT_STYLE}>
        {list}
        {inspector}
      </div>
    );
  }

  const select = (next: ReviewPane, focus = false) => {
    setPane(next);
    if (focus) tabRefs.current[next]?.focus();
  };

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const i = PANES.findIndex((p) => p.id === pane);
    let next: number;
    if (e.key === "ArrowRight") next = (i + 1) % PANES.length;
    else if (e.key === "ArrowLeft") next = (i + PANES.length - 1) % PANES.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = PANES.length - 1;
    else return;
    e.preventDefault();
    select(PANES[next].id, true);
  };

  return (
    <div
      ref={rootRef}
      data-testid="review-split"
      data-layout="stacked"
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 12,
        minWidth: 0,
        scrollMarginTop: SV_TOPBAR_HEIGHT,
      }}
    >
      <div
        role="tablist"
        aria-label="Review panes"
        onKeyDown={onKeyDown}
        style={{ display: "flex", borderBottom: `1px solid ${sv.line}` }}
      >
        {PANES.map((p) => {
          const active = p.id === pane;
          return (
            <button
              key={p.id}
              ref={(el) => {
                tabRefs.current[p.id] = el;
              }}
              type="button"
              role="tab"
              id={`${baseId}-tab-${p.id}`}
              aria-selected={active}
              aria-controls={`${baseId}-panel-${p.id}`}
              tabIndex={active ? 0 : -1}
              data-testid={`review-tab-${p.id}`}
              onClick={() => select(p.id)}
              style={tabStyle(active)}
            >
              {p.label}
            </button>
          );
        })}
      </div>
      {PANES.map((p) => (
        <div
          key={p.id}
          role="tabpanel"
          id={`${baseId}-panel-${p.id}`}
          aria-labelledby={`${baseId}-tab-${p.id}`}
          hidden={p.id !== pane}
          data-testid={`review-pane-${p.id}`}
          style={{ minWidth: 0 }}
        >
          {p.id === "titles" ? list : inspector}
        </div>
      ))}
    </div>
  );
}
