import { describe, expect, it } from 'vitest';
import { transformJobToDiscData, withoutIdentityReview } from './adapters';
import type { DiscTitle, Job, TitleState } from './index';

/** Minimal valid Job; override only the fields a test cares about. */
function makeJob(overrides: Partial<Job> = {}): Job {
  return {
    id: 1,
    drive_id: 'E:',
    volume_label: 'THE_OFFICE_S2D1',
    content_type: 'tv',
    state: 'review_needed',
    current_speed: '',
    eta_seconds: 0,
    progress_percent: 0,
    current_title: 0,
    total_titles: 0,
    error_message: null,
    detected_title: 'The Office',
    detected_season: 2,
    ...overrides,
  };
}

/** Minimal valid DiscTitle in a given state. */
function makeTitle(state: TitleState, id = 1, overrides: Partial<DiscTitle> = {}): DiscTitle {
  return {
    id,
    job_id: 1,
    title_index: id,
    duration_seconds: 1320,
    file_size_bytes: 0,
    chapter_count: 6,
    is_selected: true,
    output_filename: null,
    matched_episode: null,
    match_confidence: 0,
    state,
    ...overrides,
  };
}

/** Build a matched DiscTitle with an episode code. */
function makeMatchedTitle(episode: string, id = 1, extra = false): DiscTitle {
  return makeTitle('completed', id, { matched_episode: episode, is_extra: extra });
}

const TWO_CANDIDATES = JSON.stringify([
  { tmdb_id: 18409, name: 'The Office', year: '2005', popularity: 250 },
  { tmdb_id: 17730, name: 'The Office', year: '2001', popularity: 84 },
]);

describe('transformJobToDiscData — identityReview derivation', () => {
  it('is true when tmdb_id is null (analyst withheld the id) even with enumerated pending tracks', () => {
    const disc = transformJobToDiscData(
      makeJob({ tmdb_id: null, candidates_json: TWO_CANDIDATES }),
      [makeTitle('pending', 1), makeTitle('pending', 2)],
    );
    expect(disc.identityReview).toBe(true);
  });

  it('is false when identity is confirmed (tmdb_id set) and titles are in review', () => {
    const disc = transformJobToDiscData(
      makeJob({ tmdb_id: 18409, tmdb_name: 'The Office', tmdb_year: 2005 }),
      [makeTitle('review', 1)],
    );
    expect(disc.identityReview).toBe(false);
  });

  it('is true for a same-name collision with a best-guess id but no ripped titles (no-year twin)', () => {
    const disc = transformJobToDiscData(
      makeJob({ tmdb_id: 18409, candidates_json: TWO_CANDIDATES }),
      [makeTitle('pending', 1), makeTitle('queued', 2)],
    );
    expect(disc.identityReview).toBe(true);
  });

  it('is false for a same-name collision once a title has been matched (post-rip wrong-show keeps its button)', () => {
    const disc = transformJobToDiscData(
      makeJob({ tmdb_id: 18409, candidates_json: TWO_CANDIDATES }),
      [makeTitle('matched', 1)],
    );
    expect(disc.identityReview).toBe(false);
  });

  it('is false when the job is not in review_needed', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'matching', tmdb_id: null }),
      [makeTitle('matching', 1)],
    );
    expect(disc.identityReview).toBe(false);
  });

  it('passes tmdb identity fields through to DiscData', () => {
    const disc = transformJobToDiscData(
      makeJob({ tmdb_id: 18409, tmdb_name: 'The Office', tmdb_year: 2005 }),
      [],
    );
    expect(disc.tmdbId).toBe(18409);
    expect(disc.tmdbName).toBe('The Office');
    expect(disc.tmdbYear).toBe(2005);
  });
});

describe('transformJobToDiscData — promptKind derivation', () => {
  it("is 'name' for an unreadable label with no detected title", () => {
    const disc = transformJobToDiscData(
      makeJob({
        detected_title: undefined,
        review_reason: 'Disc label unreadable. Please enter the title to continue.',
      }),
      [],
    );
    expect(disc.promptKind).toBe('name');
  });

  it("is 'season' when the show is known but the season is not", () => {
    const disc = transformJobToDiscData(
      makeJob({ review_reason: 'Show identified — select a season to continue.' }),
      [],
    );
    expect(disc.promptKind).toBe('season');
  });

  it('is null when the job is not in review_needed', () => {
    const disc = transformJobToDiscData(
      makeJob({
        state: 'matching',
        detected_title: undefined,
        review_reason: 'Disc label unreadable. Please enter the title to continue.',
      }),
      [],
    );
    expect(disc.promptKind).toBeNull();
  });

  it('is null for a review job that needs no identify prompt', () => {
    const disc = transformJobToDiscData(
      makeJob({ review_reason: 'Low-confidence episode matches need review.' }),
      [],
    );
    expect(disc.promptKind).toBeNull();
  });

  it('surfaces a live identity prompt on a RIPPING job (walk-away Phase B)', () => {
    const disc = transformJobToDiscData(
      makeJob({
        state: 'ripping',
        identity_prompt_json: JSON.stringify({ kind: 'name', reason: 'Label unreadable.' }),
      }),
      [],
    );
    expect(disc.promptKind).toBe('name');
  });

  it("is 'reidentify' for a ripping same-name collision prompt", () => {
    const disc = transformJobToDiscData(
      makeJob({
        state: 'ripping',
        identity_prompt_json: JSON.stringify({
          kind: 'reidentify',
          reason: 'Multiple shows share this name.',
        }),
      }),
      [],
    );
    expect(disc.promptKind).toBe('reidentify');
  });

  it('is null for a ripping job whose prompt was cleared with ""', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'ripping', identity_prompt_json: '' }),
      [],
    );
    expect(disc.promptKind).toBeNull();
  });

  it('does not surface a leftover prompt outside ripping/review (e.g. matching)', () => {
    const disc = transformJobToDiscData(
      makeJob({
        state: 'matching',
        identity_prompt_json: JSON.stringify({ kind: 'season', reason: 'Pick one.' }),
      }),
      [],
    );
    expect(disc.promptKind).toBeNull();
  });
});

describe('transformJobToDiscData — subtitle enrichment for terminal states', () => {
  it('shows episode range for a completed TV job', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'tv' }),
      [
        makeMatchedTitle('S02E01', 1),
        makeMatchedTitle('S02E02', 2),
        makeMatchedTitle('S02E03', 3),
      ],
    );
    expect(disc.subtitle).toBe('TV · S02 E01–E03');
  });

  it('counts every episode of a combined track in the range', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'tv' }),
      [makeMatchedTitle('S02E01-E03', 1), makeMatchedTitle('S02E04', 2)],
    );
    // Read as its first episode only, the combined track left a false gap and the
    // summary added a "(2)" count. Every episode it claims fills the range.
    expect(disc.subtitle).toMatch(/^TV · S02 E01.E04$/);
  });

  it('includes multi-season range when a disc spans two seasons', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'tv' }),
      [
        makeMatchedTitle('S01E08', 1),
        makeMatchedTitle('S02E01', 2),
      ],
    );
    expect(disc.subtitle).toBe('TV · S01 E08 · S02 E01');
  });

  it('excludes extras from the episode range', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'tv' }),
      [
        makeMatchedTitle('S02E01', 1),
        makeMatchedTitle('S02E02', 2),
        makeMatchedTitle('S02E03', 3, /* extra */ true),
      ],
    );
    expect(disc.subtitle).toBe('TV · S02 E01–E02');
  });

  it('falls back to disc label when no matched_episode codes are available', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'tv' }),
      [makeTitle('completed', 1)],
    );
    expect(disc.subtitle).toBe('TV · THE_OFFICE_S2D1');
  });

  it('shows year for a completed movie job with tmdb_year', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'movie', tmdb_year: 2010 }),
      [],
    );
    expect(disc.subtitle).toBe('MOVIE · 2010');
  });

  it('falls back to disc label for a movie without tmdb_year', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'movie', tmdb_year: undefined }),
      [],
    );
    expect(disc.subtitle).toBe('MOVIE · THE_OFFICE_S2D1');
  });

  it('appends episode count only when a gap exists in the matched range', () => {
    // E01, E02, E03, E05 — E04 is missing (failed ASR)
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'tv' }),
      [
        makeMatchedTitle('S01E01', 1),
        makeMatchedTitle('S01E02', 2),
        makeMatchedTitle('S01E03', 3),
        makeMatchedTitle('S01E05', 5),
      ],
    );
    expect(disc.subtitle).toBe('TV · S01 E01–E05 (4)');
  });

  it('omits episode count when all episodes in the range are present', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'completed', content_type: 'tv' }),
      [
        makeMatchedTitle('S01E01', 1),
        makeMatchedTitle('S01E02', 2),
        makeMatchedTitle('S01E03', 3),
      ],
    );
    expect(disc.subtitle).toBe('TV · S01 E01–E03');
  });

  it('shows enriched subtitle during organizing state too', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'organizing', content_type: 'tv' }),
      [makeMatchedTitle('S01E01', 1), makeMatchedTitle('S01E02', 2)],
    );
    expect(disc.subtitle).toBe('TV · S01 E01–E02');
  });

  it('uses raw disc label subtitle for non-terminal states', () => {
    const disc = transformJobToDiscData(
      makeJob({ state: 'ripping', content_type: 'tv' }),
      [makeMatchedTitle('S02E01', 1)],
    );
    expect(disc.subtitle).toContain('THE_OFFICE_S2D1');
    expect(disc.subtitle).not.toContain('E01');
  });
});

describe('transformJobToDiscData: auto-skipped short tracks', () => {
  const AUTO = JSON.stringify({
    reason: 'Short track (6m): under the 38m TMDB episode runtime',
    skipped: true,
    auto_skipped: true,
  });

  it('surfaces the backend reason on an auto-skipped track', () => {
    const disc = transformJobToDiscData(makeJob({ state: 'ripping' }), [
      makeTitle('skipped', 1, { match_details: AUTO }),
    ]);
    expect(disc.tracks?.[0].autoSkipReason).toBe(
      'Short track (6m): under the 38m TMDB episode runtime',
    );
  });

  it('leaves a manual skip unmarked', () => {
    const manual = JSON.stringify({ reason: 'Skipped by user', skipped: true });
    const disc = transformJobToDiscData(makeJob({ state: 'ripping' }), [
      makeTitle('skipped', 1, { match_details: manual }),
    ]);
    expect(disc.tracks?.[0].autoSkipReason).toBeUndefined();
  });

  it('clears once un-skipped, even though the stale match_details survives the WS merge', () => {
    const disc = transformJobToDiscData(makeJob({ state: 'ripping' }), [
      makeTitle('pending', 1, { match_details: AUTO }),
    ]);
    expect(disc.tracks?.[0].autoSkipReason).toBeUndefined();
  });

  it('does not mark a short track as a duplicate', () => {
    const disc = transformJobToDiscData(makeJob({ state: 'ripping' }), [
      makeTitle('skipped', 1, { match_details: AUTO }),
    ]);
    expect(disc.tracks?.[0].duplicateOf).toBeUndefined();
  });
});

describe('transformJobToDiscData: auto-skipped duplicate tracks', () => {
  const DUPLICATE = JSON.stringify({
    reason: 'Same video as title 1 (00802.mpls)',
    skipped: true,
    auto_skipped: true,
    duplicate_of: 1,
  });

  it('carries the reason and the title it repeats', () => {
    const disc = transformJobToDiscData(makeJob({ state: 'ripping' }), [
      makeTitle('skipped', 5, { match_details: DUPLICATE, source_filename: '00047.m2ts' }),
    ]);
    expect(disc.tracks?.[0].autoSkipReason).toBe('Same video as title 1 (00802.mpls)');
    expect(disc.tracks?.[0].duplicateOf).toBe(1);
    expect(disc.tracks?.[0].sourceFilename).toBe('00047.m2ts');
  });

  it('keeps title 0 as the duplicated title', () => {
    const ofZero = JSON.stringify({ skipped: true, auto_skipped: true, duplicate_of: 0 });
    const disc = transformJobToDiscData(makeJob({ state: 'ripping' }), [
      makeTitle('skipped', 5, { match_details: ofZero }),
    ]);
    expect(disc.tracks?.[0].duplicateOf).toBe(0);
    expect(disc.tracks?.[0].autoSkipReason).toBe('Same video as title 0');
  });

  it('clears once un-skipped', () => {
    const disc = transformJobToDiscData(makeJob({ state: 'ripping' }), [
      makeTitle('pending', 5, { match_details: DUPLICATE }),
    ]);
    expect(disc.tracks?.[0].autoSkipReason).toBeUndefined();
    expect(disc.tracks?.[0].duplicateOf).toBeUndefined();
  });
});

describe('withoutIdentityReview — heuristic-only mode', () => {
  const identityDisc = transformJobToDiscData(
    makeJob({ tmdb_id: null }),
    [makeTitle('pending', 1)],
  );

  it('clears identityReview so the card offers Review when TMDB is not configured', () => {
    expect(identityDisc.identityReview).toBe(true);
    const [relaxed] = withoutIdentityReview([identityDisc]);
    expect(relaxed.identityReview).toBe(false);
  });

  it('leaves discs untouched (same reference) when none carry identityReview', () => {
    const plain = { ...identityDisc, identityReview: false };
    const input = [plain];
    expect(withoutIdentityReview(input)[0]).toBe(plain);
  });
});

describe('transformJobToDiscData: rip phase of a review (#927)', () => {
  it('a review before any track is ripped is awaiting the rip', () => {
    const d = transformJobToDiscData(makeJob(), [makeTitle('pending', 1), makeTitle('skipped', 2)]);
    expect(d.ripPhase).toBe('before_rip');
  });

  it('a review with a ripped track is past the rip', () => {
    const d = transformJobToDiscData(makeJob(), [makeTitle('review', 1), makeTitle('pending', 2)]);
    expect(d.ripPhase).toBe('after_rip');
  });

  it('a completed backup released the drive, so it is past the rip', () => {
    const d = transformJobToDiscData(makeJob({ backup_status: 'completed' }), [makeTitle('pending', 1)]);
    expect(d.ripPhase).toBe('after_rip');
  });

  it('says nothing when it cannot tell: no titles, an import, or not in review', () => {
    expect(transformJobToDiscData(makeJob(), []).ripPhase).toBeUndefined();
    expect(
      transformJobToDiscData(makeJob({ drive_id: 'import' }), [makeTitle('pending', 1)]).ripPhase,
    ).toBeUndefined();
    expect(
      transformJobToDiscData(makeJob({ state: 'ripping' }), [makeTitle('pending', 1)]).ripPhase,
    ).toBeUndefined();
  });
});
