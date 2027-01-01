import { describe, expect, it } from 'vitest';
import { parseSplitChapters, splitRanges } from './splitChapters';

describe('parseSplitChapters', () => {
    it.each(['5, 9, 13', '5 9 13', ' 5,9;13, '])('reads %j', (text) => {
        expect(parseSplitChapters(text, 14)).toEqual({ startsAt: [5, 9, 13] });
    });

    it.each([
        ['1, 5', /starts at chapter 1/],
        ['0', /starts at chapter 1/],
        ['5, 15', /no chapter 15: this title has 14/],
        ['9, 5', /in order/],
        ['5, 5', /in order/],
        ['5, x', /"x" is not a chapter/],
        ['5-9', /"5-9" is not a chapter/],
        ['-5', /"-5" is not a chapter/],
        ['5.5', /"5.5" is not a chapter/],
    ])('refuses %j', (text, message) => {
        expect(parseSplitChapters(text, 14)).toEqual({ error: expect.stringMatching(message) });
    });

    it('takes the last chapter, and as many episodes as the backend', () => {
        const starts = (n: number) => Array.from({ length: n }, (_, i) => i + 2);
        expect(parseSplitChapters('14', 14)).toEqual({ startsAt: [14] });
        expect(parseSplitChapters(starts(98).join(), 200)).toEqual({ startsAt: starts(98) });
        expect(parseSplitChapters(starts(99).join(), 200)).toEqual({
            error: expect.stringMatching(/At most 99/),
        });
    });

    it('shows no message for an empty field', () => {
        expect(parseSplitChapters(' ', 14)).toEqual({ error: '' });
    });
});

it('lists the chapters each episode gets', () => {
    expect(splitRanges([5, 9, 14], 14)).toBe('1–4, 5–8, 9–13, 14');
});
