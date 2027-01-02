import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { DiscTitle } from '../../types';
import { FilmLine } from './FilmLine';

const EMPIRE = 'Atlantis: The Lost Empire (2001)';
const MILO = { film_title: "Atlantis: Milo's Return", film_year: 2003, film_tmdb_id: 8965 };
const LISTED = JSON.stringify({ disc_films: [EMPIRE, "Atlantis: Milo's Return (2003)"] });

const title = (fields: Partial<DiscTitle> = {}) =>
    ({ id: 7, title_index: 15, state: 'matched', output_filename: 'x.mkv', ...fields }) as DiscTitle;

const line = () => screen.getByTestId('film-line-7').textContent;

function searchReturns(response: Partial<Response>) {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, ...response });
    vi.stubGlobal('fetch', fetchMock);
    return fetchMock;
}

describe('FilmLine (#1012)', () => {
    afterEach(() => vi.unstubAllGlobals());

    it('names the film a title files as', () => {
        const { rerender } = render(<FilmLine title={title()} jobFilm={EMPIRE} onChange={() => {}} />);
        expect(line()).toContain(`Files as${EMPIRE}`);
        rerender(
            <FilmLine title={title({ ...MILO, match_details: LISTED })} jobFilm={EMPIRE} onChange={() => {}} />,
        );
        expect(line()).toContain("Atlantis: Milo's Return (2003)from the disc name");
    });

    it('goes back to the same movie', async () => {
        const onChange = vi.fn();
        render(<FilmLine title={title(MILO)} jobFilm={EMPIRE} onChange={onChange} />);
        await userEvent.click(screen.getByRole('button', { name: 'Same movie' }));
        expect(onChange).toHaveBeenCalledWith(null);
    });

    it('offers only movies, and hands back the one picked', async () => {
        const fetchMock = searchReturns({
            json: async () => ({
                results: [
                    { tmdb_id: 1, name: 'Atlantis', type: 'tv', year: '2013' },
                    { tmdb_id: 8965, name: "Atlantis: Milo's Return", type: 'movie', year: '2003' },
                ],
            }),
        });
        const onChange = vi.fn();
        render(<FilmLine title={title()} jobFilm={EMPIRE} onChange={onChange} />);
        await userEvent.click(screen.getByRole('button', { name: 'Different movie' }));
        await userEvent.type(screen.getByRole('textbox'), 'milo & kida');
        await userEvent.click(await screen.findByRole('button', { name: /Milo's Return/ }));

        expect(fetchMock.mock.lastCall?.[0]).toBe('/api/tmdb/search?query=milo%20%26%20kida');
        expect(screen.queryByText('Atlantis')).toBeNull();
        expect(onChange).toHaveBeenCalledWith({ title: "Atlantis: Milo's Return", year: 2003, tmdb_id: 8965 });
        expect(screen.queryByRole('textbox')).toBeNull();
    });

    it('tells a failed search from an empty one', async () => {
        searchReturns({ json: async () => ({ results: [] }) });
        const { unmount } = render(<FilmLine title={title()} jobFilm={EMPIRE} onChange={() => {}} />);
        await userEvent.click(screen.getByRole('button', { name: 'Different movie' }));
        await userEvent.type(screen.getByRole('textbox'), 'zzz');
        expect((await screen.findByRole('status')).textContent).toContain('No movie by that name');
        unmount();

        vi.spyOn(console, 'error').mockImplementation(() => {});
        searchReturns({ ok: false, status: 400 });
        render(<FilmLine title={title()} jobFilm={EMPIRE} onChange={() => {}} />);
        await userEvent.click(screen.getByRole('button', { name: 'Different movie' }));
        await userEvent.type(screen.getByRole('textbox'), 'zzz');
        expect((await screen.findByRole('status')).textContent).toContain('search failed');
    });

    it('has nothing to change once the film is filed', () => {
        render(
            <FilmLine
                title={title({ ...MILO, state: 'completed', organized_to: '/movies/milo.mkv' })}
                jobFilm={EMPIRE}
                onChange={() => {}}
            />,
        );
        expect(line()).toContain("Filed asAtlantis: Milo's Return (2003)");
        expect(screen.queryByRole('button')).toBeNull();
    });
});
