/** The most episodes one title can be split into, as the backend allows. */
const MAX_EPISODES = 99;

export type ParsedChapters = { startsAt: number[] } | { error: string };

/** Read the chapters typed for a split, such as "5, 9, 13", for a title with `count` chapters. */
export function parseSplitChapters(text: string, count: number): ParsedChapters {
    const words = text.split(/[\s,;]+/).filter(Boolean);
    if (words.length === 0) return { error: '' };
    const wrong = words.find((w) => !/^\d+$/.test(w));
    if (wrong !== undefined) return { error: `"${wrong}" is not a chapter number.` };
    const startsAt = words.map(Number);
    if (startsAt[0] < 2) return { error: 'Leave out the first episode: it starts at chapter 1.' };
    const last = startsAt.find((n) => n > count);
    if (last !== undefined) return { error: `There is no chapter ${last}: this title has ${count}.` };
    if (startsAt.some((n, i) => i > 0 && n <= startsAt[i - 1])) {
        return { error: 'Put the chapters in order, each one once.' };
    }
    if (startsAt.length >= MAX_EPISODES) return { error: `At most ${MAX_EPISODES} episodes.` };
    return { startsAt };
}

/** "1–4, 5–8, 9–12": the chapters each episode gets. */
export function splitRanges(startsAt: number[], count: number): string {
    return [1, ...startsAt]
        .map((first, i) => {
            const last = (startsAt[i] ?? count + 1) - 1;
            return first === last ? `${first}` : `${first}–${last}`;
        })
        .join(', ');
}
