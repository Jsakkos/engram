import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";
import { Menu, X } from "lucide-react";
import type { NavItem } from "../../navigation";
import { useMediaQuery } from "../../hooks/useMediaQuery";
import { IcoSettings, IcoLibrary, IcoDisc } from "../icons";
import { sv } from "./tokens";
import { SV_TOPBAR_HEIGHT } from "./layout";
import { SvMark } from "./SvMark";
import { Wordmark } from "./Wordmark";
import { SvBadge } from "./SvBadge";

interface Props {
  isConnected: boolean;
  /** App version, shown beneath the wordmark. */
  version: string;
  /** When provided, the version string becomes a button that opens the what's-new modal. */
  onVersionClick?: () => void;
  /** Render a [MOCK] tag next to the LIVE pill. */
  devMode?: boolean;
  navItems: NavItem[];
  onSettingsClick: () => void;
  onImportClick: () => void;
  onManualClick?: () => void;
}

/**
 * Top bar — fixed-height (76px) site header.
 * Layout: [Mark + wordmark + sub-line] [center nav] [LIVE pill + settings].
 *
 * Underline + glow on the active nav item is the recurring "you are here"
 * signal throughout the app.
 *
 * Below 768px (phones in portrait, #967) the center nav and the MANUAL /
 * IMPORT buttons do not fit beside the mark and controls, so they fold into
 * a menu button that opens a full-width drop-down sheet under the bar.
 */
export function SvTopBar({
  isConnected,
  version,
  onVersionClick,
  devMode = false,
  navItems,
  onSettingsClick,
  onImportClick,
  onManualClick,
}: Props) {
  const location = useLocation();
  const [menuOpen, setMenuOpen] = useState(false);
  const headerRef = useRef<HTMLElement>(null);
  const menuBtnRef = useRef<HTMLButtonElement>(null);
  // Defaults to false where matchMedia is missing (jsdom) so tests keep the menu.
  const isWide = useMediaQuery("(min-width: 768px)", false);
  const visibleItems = navItems.filter((it) => it.show !== false);

  // Close the mobile menu on navigation, Escape, or a tap outside the header.
  useEffect(() => {
    setMenuOpen(false);
  }, [location.pathname]);
  // Growing past md (rotating to landscape) hides the sheet; drop the state
  // too, or it would reappear when the window narrows again.
  useEffect(() => {
    if (isWide) setMenuOpen(false);
  }, [isWide]);
  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setMenuOpen(false);
        menuBtnRef.current?.focus();
      }
    };
    const onPointer = (e: PointerEvent) => {
      if (headerRef.current && !headerRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onPointer);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onPointer);
    };
  }, [menuOpen]);

  const isActive = (item: NavItem) => {
    const matchPath = item.activeWhen ?? item.to;
    return matchPath === "/"
      ? location.pathname === "/"
      : location.pathname.startsWith(matchPath);
  };

  const root: CSSProperties = {
    height: SV_TOPBAR_HEIGHT,
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: 12,
    borderBottom: `1px solid ${sv.line}`,
    background: "linear-gradient(180deg, rgba(18,24,39,0.7), transparent)",
    backdropFilter: "blur(8px)",
    WebkitBackdropFilter: "blur(8px)",
    position: "sticky",
    top: 0,
    zIndex: 20,
  };

  return (
    <header
      ref={headerRef}
      style={root}
      data-testid="sv-topbar"
      className="px-4 min-[1100px]:px-7"
    >
      {/* Left: Mark + wordmark */}
      <div style={{ display: "flex", alignItems: "center", gap: 16, flexShrink: 0 }}>
        <SvMark size={38} />
        {/* Below 900px the wordmark yields to the mark so the nav + controls fit. */}
        <div
          style={{ flexDirection: "column", gap: 2 }}
          className="hidden min-[900px]:flex"
        >
          <Wordmark
            size={22}
            color={sv.cyanHi}
            letterSpacing="0.18em"
            style={{ textShadow: `0 0 12px ${sv.cyan}55` }}
          />
          <span
            style={{
              fontFamily: sv.mono,
              fontSize: 9,
              fontWeight: 400,
              letterSpacing: "0.24em",
              color: sv.inkFaint,
              textTransform: "uppercase",
              whiteSpace: "nowrap",
            }}
          >
            <span style={{ color: sv.cyan }}>›</span>
            <span className="hidden min-[1100px]:inline"> MEMORY · ARCHIVAL ·</span>{" "}
            {onVersionClick ? (
              <button
                type="button"
                onClick={onVersionClick}
                title="What's new in this version"
                aria-label="What's new in this version"
                data-testid="sv-topbar-version"
                style={{
                  font: "inherit",
                  letterSpacing: "inherit",
                  textTransform: "uppercase",
                  color: "inherit",
                  background: "transparent",
                  border: "none",
                  padding: 0,
                  cursor: "pointer",
                }}
              >
                v{version}
              </button>
            ) : (
              <>v{version}</>
            )}
          </span>
        </div>
      </div>

      {/* Center: nav */}
      {/* `display` lives in the class, not the style: an inline display
          would override `hidden` and the nav would never fold away. */}
      <nav
        style={{ alignItems: "center", gap: 4, minWidth: 0 }}
        className="hidden md:flex"
        data-testid="sv-topnav"
      >
        {visibleItems.map((item) => (
          <NavTab key={item.label} item={item} active={isActive(item)} />
        ))}
      </nav>

      {/* Right: LIVE pill + settings */}
      <div style={{ display: "flex", alignItems: "center", flexShrink: 0 }} className="gap-2 min-[1100px]:gap-3">
        {/* `contents` keeps the parent's gap between these buttons on wide
            screens; below md they move into the mobile menu instead. */}
        <div className="hidden md:contents">
        <button
          onClick={onManualClick}
          aria-label="Manual disc identity"
          title="Enter disc metadata manually for the next disc"
          data-testid="sv-manual-btn"
          style={{
            display: "flex",
            alignItems: "center",
            gap: 8,
            background: "transparent",
            border: `1px solid ${sv.magenta}`,
            color: sv.magenta,
            fontFamily: sv.mono,
            fontSize: 11,
            fontWeight: 700,
            letterSpacing: "0.16em",
            padding: "7px 12px",
            cursor: "pointer",
            transition: "all 0.18s",
          }}
          onMouseEnter={(e) => {
            e.currentTarget.style.background = `${sv.magenta}1f`;
          }}
          onMouseLeave={(e) => {
            e.currentTarget.style.background = "transparent";
          }}
        >
          <IcoDisc size={14} />
          <span className="hidden min-[1100px]:inline">MANUAL</span>
        </button>
        <button
          onClick={onImportClick}
          aria-label="Import media"
          title="Import media"
          data-testid="sv-import-btn"
          style={{
            display: "flex",
            alignItems: "center",
            gap: 8,
            background: "transparent",
            border: `1px solid ${sv.cyan}`,
            color: sv.cyan,
            fontFamily: sv.mono,
            fontSize: 11,
            fontWeight: 700,
            letterSpacing: "0.16em",
            padding: "7px 12px",
            cursor: "pointer",
            transition: "all 0.18s",
          }}
          onMouseEnter={(e) => {
            e.currentTarget.style.background = `${sv.cyan}1f`;
          }}
          onMouseLeave={(e) => {
            e.currentTarget.style.background = "transparent";
          }}
        >
          <IcoLibrary size={14} />
          <span className="hidden min-[1100px]:inline">IMPORT</span>
        </button>
        </div>
        <SvBadge state={isConnected ? "live" : "queued"} dot>
          {isConnected ? "LIVE" : "OFFLINE"}
        </SvBadge>
        {devMode && (
          <span
            style={{
              fontFamily: sv.mono,
              fontSize: 10,
              fontWeight: 700,
              letterSpacing: "0.2em",
              color: sv.yellow,
            }}
            data-testid="sv-mock-tag"
          >
            [MOCK]
          </span>
        )}
        <div style={{ width: 1, height: 24, background: sv.line }} className="hidden min-[1100px]:block" />
        <button
          onClick={onSettingsClick}
          aria-label="Settings"
          title="Settings"
          data-testid="sv-settings-btn"
          style={{
            background: "transparent",
            border: `1px solid ${sv.line}`,
            color: sv.inkDim,
            padding: "8px 10px",
            cursor: "pointer",
            display: "flex",
            alignItems: "center",
            transition: "all 0.18s",
          }}
          onMouseEnter={(e) => {
            e.currentTarget.style.borderColor = sv.lineHi;
            e.currentTarget.style.color = sv.cyan;
          }}
          onMouseLeave={(e) => {
            e.currentTarget.style.borderColor = sv.line;
            e.currentTarget.style.color = sv.inkDim;
          }}
        >
          <IcoSettings size={14} />
        </button>
        <button
          type="button"
          ref={menuBtnRef}
          onClick={() => setMenuOpen((o) => !o)}
          aria-label={menuOpen ? "Close menu" : "Open menu"}
          aria-expanded={menuOpen}
          aria-controls={menuOpen ? "sv-mobile-menu" : undefined}
          data-testid="sv-menu-btn"
          className="flex md:hidden"
          style={{
            background: menuOpen ? "rgba(94,234,212,0.10)" : "transparent",
            border: `1px solid ${menuOpen ? sv.lineHi : sv.line}`,
            color: menuOpen ? sv.cyanHi : sv.inkDim,
            padding: "7px 9px",
            cursor: "pointer",
            // 44px touch target; display stays on the className so md:hidden still hides it.
            minWidth: 44,
            minHeight: 44,
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          {menuOpen ? <X size={16} /> : <Menu size={16} />}
        </button>
      </div>

      {menuOpen && (
        <div
          id="sv-mobile-menu"
          data-testid="sv-mobile-menu"
          className="md:hidden"
          style={{
            position: "absolute",
            top: "100%",
            left: 0,
            right: 0,
            background: sv.bg0,
            borderBottom: `1px solid ${sv.lineMid}`,
            boxShadow: "0 12px 24px rgba(0,0,0,0.5)",
            display: "flex",
            flexDirection: "column",
            padding: "6px 16px 14px",
          }}
        >
          <nav aria-label="Main" style={{ display: "flex", flexDirection: "column" }}>
            {visibleItems.map((item) => (
              <NavTab
                key={item.label}
                item={item}
                active={isActive(item)}
                variant="menu"
                onNavigate={() => setMenuOpen(false)}
              />
            ))}
          </nav>
          <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
            <MenuAction
              label="MANUAL"
              color={sv.magenta}
              icon={<IcoDisc size={14} />}
              testid="sv-menu-manual"
              onClick={() => {
                setMenuOpen(false);
                onManualClick?.();
              }}
            />
            <MenuAction
              label="IMPORT"
              color={sv.cyan}
              icon={<IcoLibrary size={14} />}
              testid="sv-menu-import"
              onClick={() => {
                setMenuOpen(false);
                onImportClick();
              }}
            />
          </div>
        </div>
      )}
    </header>
  );
}

function MenuAction({
  label,
  color,
  icon,
  testid,
  onClick,
}: {
  label: string;
  color: string;
  icon: ReactNode;
  testid: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      data-testid={testid}
      style={{
        flex: 1,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        gap: 8,
        background: "transparent",
        border: `1px solid ${color}`,
        color,
        fontFamily: sv.mono,
        fontSize: 11,
        fontWeight: 700,
        letterSpacing: "0.16em",
        padding: "10px 12px",
        minHeight: 44,
        cursor: "pointer",
      }}
    >
      {icon}
      <span>{label}</span>
    </button>
  );
}

function NavTab({
  item,
  active,
  variant = "bar",
  onNavigate,
}: {
  item: NavItem;
  active: boolean;
  /** Called on click; the menu closes even when the link is the current page. */
  onNavigate?: () => void;
  /** `menu` = full-width row in the mobile drop-down, active marked by a left rule. */
  variant?: "bar" | "menu";
}) {
  const inMenu = variant === "menu";
  const wrap: CSSProperties = {
    position: "relative",
    fontFamily: sv.mono,
    fontSize: 11,
    fontWeight: 600,
    letterSpacing: "0.20em",
    textTransform: "uppercase",
    color: active ? sv.cyanHi : sv.inkDim,
    textDecoration: "none",
    transition: "color 0.18s",
    display: "inline-flex",
    alignItems: "center",
    gap: 8,
    whiteSpace: "nowrap",
  };
  if (inMenu) {
    wrap.padding = "12px 12px";
    wrap.minHeight = 44;
    wrap.borderBottom = `1px solid ${sv.line}`;
    wrap.background = active ? "rgba(94,234,212,0.06)" : "transparent";
  }
  const tabPad = inMenu ? undefined : "px-2 py-3 min-[1100px]:px-[18px]";
  const underline: CSSProperties = inMenu
    ? {
        position: "absolute",
        left: 0,
        top: 8,
        bottom: 8,
        width: 2,
        background: sv.cyan,
        boxShadow: `0 0 8px ${sv.cyan}88`,
        opacity: active ? 1 : 0,
      }
    : {
        position: "absolute",
        left: 12,
        right: 12,
        bottom: 0,
        height: 2,
        background: sv.cyan,
        boxShadow: `0 0 8px ${sv.cyan}88`,
        transition: "opacity 0.18s",
        opacity: active ? 1 : 0,
      };

  const content = (
    <>
      <span>{item.label}</span>
      {item.badge != null && item.badge > 0 && (
        <span
          style={{
            fontFamily: sv.mono,
            fontSize: 10,
            fontWeight: 700,
            color: sv.bg0,
            background: sv.yellow,
            padding: "1px 6px",
            letterSpacing: "0.05em",
          }}
        >
          {item.badge}
        </span>
      )}
      <span style={underline} />
    </>
  );

  if (item.disabled) {
    // Disabled-link pattern: aria-disabled is only announced when the element
    // has a semantic role, and the title tooltip is mouse-only — so carry the
    // role explicitly and fold the reason into the accessible name.
    return (
      <span
        role="link"
        aria-disabled="true"
        aria-label={
          item.disabledHint ? `${item.label} — ${item.disabledHint}` : item.label
        }
        className={tabPad}
        style={{ ...wrap, color: sv.inkFaint, cursor: "default" }}
        data-testid={`sv-${inMenu ? "menu" : "nav"}-${item.label.toLowerCase()}`}
        data-active="false"
        title={item.disabledHint}
      >
        {content}
      </span>
    );
  }

  return (
    <Link
      to={item.to}
      onClick={onNavigate}
      className={tabPad}
      style={wrap}
      data-testid={`sv-${inMenu ? "menu" : "nav"}-${item.label.toLowerCase()}`}
      data-active={active ? "true" : "false"}
    >
      {content}
    </Link>
  );
}
