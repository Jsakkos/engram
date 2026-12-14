import { renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { removeMatchMedia, restoreMatchMedia, stubViewport } from "../../test-utils/viewport";
import { PHONE_MAX, PHONE_QUERY, useIsPhone } from "./usePhoneLayout";

afterEach(() => restoreMatchMedia());

describe("useIsPhone", () => {
  it("uses one breakpoint just below Tailwind md", () => {
    expect(PHONE_MAX).toBe(767);
    expect(PHONE_QUERY).toBe("(max-width: 767px)");
  });

  it("is true at 375px and at the 767px edge", () => {
    stubViewport(375);
    expect(renderHook(() => useIsPhone()).result.current).toBe(true);
    stubViewport(767);
    expect(renderHook(() => useIsPhone()).result.current).toBe(true);
  });

  it("is false from 768px up", () => {
    stubViewport(768);
    expect(renderHook(() => useIsPhone()).result.current).toBe(false);
  });

  it("falls back to desktop when matchMedia is missing", () => {
    removeMatchMedia();
    expect(renderHook(() => useIsPhone()).result.current).toBe(false);
  });
});
