import { useMediaQuery } from "./useMediaQuery";

/** Widest viewport (CSS px) that gets the phone layout. Tailwind's `md:` starts at 768. */
export const PHONE_MAX = 767;
export const PHONE_QUERY = `(max-width: ${PHONE_MAX}px)`;

/** True on phone-width viewports. Desktop (false) where matchMedia is missing (jsdom). */
export function useIsPhone(): boolean {
  return useMediaQuery(PHONE_QUERY, false);
}
