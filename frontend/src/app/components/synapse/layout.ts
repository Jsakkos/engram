import type { CSSProperties } from "react";

/** Height of SvTopBar's sticky root. Sticky children below it must offset by this. */
export const SV_TOPBAR_HEIGHT = 76;

/** Modal/panel frame: design width `cap` on desktop, shrinks to the viewport minus a gutter on phones. */
export function fitViewport(cap: number, gutter = 24): CSSProperties {
  return {
    width: "100%",
    maxWidth: `min(calc(100vw - ${gutter}px), ${cap}px)`,
    maxHeight: `calc(100dvh - ${gutter}px)`,
    overflowY: "auto",
    boxSizing: "border-box",
  };
}
