import { useEffect, useState } from 'react';
import { SvActionButton, sv } from '../../app/components/synapse';
import type { TitleFilm } from '../../api/client';
import type { DiscTitle } from '../../types';
import type { TmdbResult } from '../IdentityFields';
import { isFiledFilm, isHeldMovieExtra, isKeptMovieVersion, ownFilmLabel, parseMatchDetails } from './utils';

interface Props {
    title: DiscTitle;
    /** The job's own film, with its year. */
    jobFilm: string;
    disabled?: boolean;
    onChange: (film: TitleFilm | null) => void;
}

/** Search settles this long after the last keystroke, as in IdentityFields. */
const SEARCH_DELAY_MS = 400;

/**
 * Which film a title will be filed as, and the way to change it (#1012): a disc
 * can hold two films, while a job has one. Changing it files nothing.
 */
export function FilmLine({ title, jobFilm, disabled, onChange }: Props) {
    const [searching, setSearching] = useState(false);
    const own = ownFilmLabel(title);
    const settled = isFiledFilm(title) || isKeptMovieVersion(title);
    const extra = isHeldMovieExtra(title);
    const listed = parseMatchDetails(title).disc_films;
    const note = own
        ? listed?.includes(own) && 'from the disc name'
        : listed && !extra && 'this disc’s film';

    return (
        <div data-testid={`film-line-${title.id}`} style={{ marginTop: 14, borderTop: `1px solid ${sv.line}`, paddingTop: 12 }}>
            <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 12, fontFamily: sv.mono, fontSize: 11 }}>
                <span style={{ color: sv.inkDim, letterSpacing: '0.14em', textTransform: 'uppercase' }}>
                    {settled ? 'Filed as' : extra ? 'Extra of' : 'Files as'}
                </span>
                <span style={{ color: own ? sv.magenta : sv.ink, fontSize: 13 }}>{own ?? jobFilm}</span>
                {note && <span style={{ color: sv.inkDim }}>{note}</span>}
                {!settled && (
                    <span style={{ marginLeft: 'auto' }}>
                        {own ? (
                            <SvActionButton
                                tone="cyan"
                                size="sm"
                                disabled={disabled}
                                onClick={() => onChange(null)}
                                title={`File this title as ${jobFilm} after all`}
                            >
                                Same movie
                            </SvActionButton>
                        ) : (
                            <SvActionButton
                                tone="cyan"
                                size="sm"
                                disabled={disabled}
                                onClick={() => setSearching((open) => !open)}
                                title="This title is another film. Find it on TMDB."
                            >
                                {searching ? 'Cancel' : 'Different movie'}
                            </SvActionButton>
                        )}
                    </span>
                )}
            </div>
            {searching && !own && !settled && (
                <FilmSearch
                    titleIndex={title.title_index}
                    disabled={disabled}
                    onPick={(film) => {
                        setSearching(false);
                        onChange(film);
                    }}
                />
            )}
        </div>
    );
}

interface FilmSearchProps {
    titleIndex: number;
    disabled?: boolean;
    onPick: (film: TitleFilm) => void;
}

function FilmSearch({ titleIndex, disabled, onPick }: FilmSearchProps) {
    const [query, setQuery] = useState('');
    // Kept with the query it answers, so an old answer never shows under a new query.
    const [answer, setAnswer] = useState<{ query: string; films: TmdbResult[]; failed: boolean } | null>(null);
    const wanted = query.trim();

    useEffect(() => {
        if (!wanted) return;
        const abort = new AbortController();
        const timer = setTimeout(async () => {
            try {
                const resp = await fetch(`/api/tmdb/search?query=${encodeURIComponent(wanted)}`, {
                    signal: abort.signal,
                });
                if (!resp.ok) throw new Error(`TMDB search failed: ${resp.status}`);
                const results: TmdbResult[] = (await resp.json()).results ?? [];
                setAnswer({ query: wanted, films: results.filter((r) => r.type === 'movie'), failed: false });
            } catch (err) {
                if (abort.signal.aborted) return;
                console.error('Film search failed:', err);
                setAnswer({ query: wanted, films: [], failed: true });
            }
        }, SEARCH_DELAY_MS);
        return () => {
            clearTimeout(timer);
            abort.abort();
        };
    }, [wanted]);

    const current = wanted && answer?.query === wanted ? answer : null;
    return (
        <div style={{ marginTop: 12 }}>
            <input
                type="text"
                autoFocus
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search for the movie on TMDB..."
                aria-label={`Search TMDB for the film on title ${titleIndex}`}
                style={{
                    width: '100%',
                    background: sv.bg1,
                    border: `1px solid ${sv.lineMid}`,
                    color: sv.cyanHi,
                    fontFamily: sv.mono,
                    fontSize: 13,
                    padding: '8px 12px',
                }}
            />
            {current && current.films.length === 0 && (
                <p role="status" style={{ fontFamily: sv.mono, fontSize: 11, color: sv.inkDim, margin: '8px 0 0' }}>
                    {current.failed
                        ? 'TMDB search failed. Check the TMDB token in Settings, then try again.'
                        : 'No movie by that name on TMDB.'}
                </p>
            )}
            {current?.films.map((film) => (
                <button
                    key={film.tmdb_id}
                    type="button"
                    disabled={disabled}
                    onClick={() =>
                        onPick({ title: film.name, year: parseInt(film.year) || null, tmdb_id: film.tmdb_id })
                    }
                    style={{
                        display: 'flex',
                        gap: 12,
                        width: '100%',
                        padding: '8px 12px',
                        border: 'none',
                        borderBottom: `1px solid ${sv.line}`,
                        background: 'transparent',
                        color: sv.ink,
                        fontFamily: sv.mono,
                        fontSize: 12,
                        textAlign: 'left',
                        cursor: 'pointer',
                    }}
                >
                    <span>{film.name}</span>
                    <span style={{ color: sv.inkDim }}>{film.year}</span>
                    <span style={{ marginLeft: 'auto', color: sv.cyan }}>Use this film</span>
                </button>
            ))}
        </div>
    );
}
