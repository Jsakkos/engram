// Test-only matchMedia stub that answers (min|max)-width queries for a given viewport width.
const original = Object.getOwnPropertyDescriptor(window, "matchMedia");
const noop = () => undefined;

function evaluate(query: string, width: number): boolean {
  const parts = query
    .split(/\band\b/)
    .map((s) => s.trim())
    .filter(Boolean);
  return parts.every((part) => {
    const m = /\((min|max)-width:\s*(\d+(?:\.\d+)?)px\)/.exec(part);
    if (!m) return false;
    const px = Number(m[2]);
    return m[1] === "min" ? width >= px : width <= px;
  });
}

export function stubViewport(width: number): void {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (query: string) =>
      ({
        matches: evaluate(query, width),
        media: query,
        onchange: null,
        addEventListener: noop,
        removeEventListener: noop,
        addListener: noop,
        removeListener: noop,
        dispatchEvent: () => false,
      }) as unknown as MediaQueryList,
  });
}

export function removeMatchMedia(): void {
  delete (window as { matchMedia?: unknown }).matchMedia;
}

export function restoreMatchMedia(): void {
  if (original) Object.defineProperty(window, "matchMedia", original);
  else removeMatchMedia();
}
