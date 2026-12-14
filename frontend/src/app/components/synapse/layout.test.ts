import { describe, expect, it } from "vitest";
import { SV_TOPBAR_HEIGHT, fitViewport } from "./layout";

describe("layout helpers", () => {
  it("exposes the top bar height used for sticky offsets", () => {
    expect(SV_TOPBAR_HEIGHT).toBe(76);
  });

  it("caps a panel at its design width but never wider than the viewport", () => {
    expect(fitViewport(560)).toEqual({
      width: "100%",
      maxWidth: "min(calc(100vw - 24px), 560px)",
      maxHeight: "calc(100dvh - 24px)",
      overflowY: "auto",
      boxSizing: "border-box",
    });
  });
});
