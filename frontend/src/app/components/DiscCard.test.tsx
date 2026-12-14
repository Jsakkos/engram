import '@testing-library/jest-dom';
import { render, screen, fireEvent, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DiscCard, type DiscData, type Track } from './DiscCard';

/** Minimal valid review_needed disc; override only what a test cares about. */
function makeDisc(overrides: Partial<DiscData> = {}): DiscData {
  return {
    id: '1',
    title: 'Frasier',
    subtitle: 'TV • FRASIER_S1D2',
    discLabel: 'FRASIER_S1D2',
    coverUrl: '/api/jobs/1/poster',
    mediaType: 'tv',
    state: 'review_needed',
    progress: 0,
    needsReview: true,
    tracks: [],
    tracksLoaded: true,
    ...overrides,
  };
}

beforeEach(() => {
  // usePosterImage fetches a poster on mount — stub it so the test stays
  // hermetic (jsdom has no real network) and logs nothing.
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }));
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('DiscCard — review affordances', () => {
  it('identity review (no tracks): hides the review-queue button, keeps "Wrong title?", and shows the reason banner', () => {
    render(
      <DiscCard
        disc={makeDisc({
          identityReview: true,
          tracks: [],
          reviewReason:
            '"Frasier" has multiple same-name shows on TMDB and the disc label has no year to tell them apart.',
        })}
        // App passes onReview=undefined for an identity review.
        onReview={undefined}
        onReIdentify={vi.fn()}
      />,
    );

    // The dead-end review-queue button is gone (the StateIndicator badge with
    // the same words is a non-button span, so this asserts the action button).
    expect(
      screen.queryByRole('button', { name: /review needed — open review queue/i }),
    ).not.toBeInTheDocument();

    // The corrective action remains...
    expect(
      screen.getByRole('button', { name: /wrong title — re-identify disc/i }),
    ).toBeInTheDocument();

    // ...and the card explains the ambiguity, pointing the user at "Wrong title?".
    expect(screen.getByText(/multiple same-name shows on TMDB/i)).toBeInTheDocument();
    expect(
      screen.getByText(/use "wrong title\?" to pick the correct show/i),
    ).toBeInTheDocument();
  });

  it('identity review WITH enumerated (pending) tracks: still hides the button + shows the banner', () => {
    // The real ambiguous-disc case (e.g. The Office): titles are enumerated at
    // scan time, so the disc has tracks even before ripping. The old tracks===0
    // gate never fired here; identityReview must drive the declutter regardless.
    render(
      <DiscCard
        disc={makeDisc({
          identityReview: true,
          tracks: [
            { id: 't1', title: 'Title 0', duration: '22:14', state: 'pending', progress: 0 },
            { id: 't2', title: 'Title 1', duration: '21:58', state: 'pending', progress: 0 },
          ],
          reviewReason: '"The Office" has multiple same-name shows on TMDB. Pick the correct one.',
        })}
        onReview={undefined}
        onReIdentify={vi.fn()}
      />,
    );

    expect(
      screen.queryByRole('button', { name: /review needed — open review queue/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(/use "wrong title\?" to pick the correct show/i),
    ).toBeInTheDocument();
  });

  it('episode review (identity confirmed, has review tracks): shows the review-queue button and no banner', () => {
    render(
      <DiscCard
        disc={makeDisc({
          identityReview: false,
          reviewReason: undefined,
          tracks: [
            { id: 't1', title: 'Title 0', duration: '22:14', state: 'review', progress: 0 },
          ],
        })}
        onReview={vi.fn()}
        onReIdentify={vi.fn()}
      />,
    );

    expect(
      screen.getByRole('button', { name: /review needed — open review queue/i }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/use "wrong title\?" to pick the correct show/i),
    ).not.toBeInTheDocument();
  });

  it('titles not loaded yet: does not flash the identity-review banner (title-load race)', () => {
    // A post-rip review_needed job whose titles haven't been fetched yet can have
    // identityReview=true transiently (the adapter sees titles=[]). tracksLoaded=false
    // must suppress the banner so it doesn't flash on page load / WebSocket reconnect.
    render(
      <DiscCard
        disc={makeDisc({
          identityReview: true,
          tracks: [],
          tracksLoaded: false,
          reviewReason: 'some pending reason',
        })}
        onReview={undefined}
        onReIdentify={vi.fn()}
      />,
    );

    expect(
      screen.queryByText(/use "wrong title\?" to pick the correct show/i),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/some pending reason/i)).not.toBeInTheDocument();
  });
});

describe('DiscCard — identify CTA (P13 non-modal affordance)', () => {
  it('renders a labelled CTA that fires onIdentify when provided', () => {
    const onIdentify = vi.fn();
    render(
      <DiscCard
        disc={makeDisc({ identityReview: true, tracks: [] })}
        onIdentify={onIdentify}
        identifyLabel="Name this disc"
      />,
    );

    const cta = screen.getByTestId('disccard-identify-cta');
    expect(cta).toHaveTextContent(/name this disc/i);
    fireEvent.click(cta);
    expect(onIdentify).toHaveBeenCalledTimes(1);
  });

  it('renders no CTA when onIdentify is not provided', () => {
    render(<DiscCard disc={makeDisc({ identityReview: true, tracks: [] })} />);
    expect(screen.queryByTestId('disccard-identify-cta')).not.toBeInTheDocument();
  });
});

describe('DiscCard — TMDB degraded-mode alert (#243)', () => {
  it('renders the per-job degraded reason verbatim on an active job', () => {
    // The per-job reason (set by the backend when the key was absent/rejected at
    // classification time) must win over the global boolean: it also covers the
    // configured-but-invalid key case the global flag cannot see.
    render(
      <DiscCard
        disc={makeDisc({
          state: 'matching',
          needsReview: false,
          tmdbDegradedReason:
            'TMDB rejected the configured API key — classification ran in heuristic-only mode.',
        })}
        onReview={vi.fn()}
        onReIdentify={vi.fn()}
      />,
    );

    expect(screen.getByText(/TMDB rejected the configured API key/i)).toBeInTheDocument();
  });

  it('suppresses the generic not-configured warning — the global banner owns it', () => {
    // With no per-job reason, repeating "TMDB not configured" on every card
    // just duplicates the dashboard-level banner N times on one screen.
    render(
      <DiscCard
        disc={makeDisc({ state: 'matching', needsReview: false })}
        onReview={vi.fn()}
        onReIdentify={vi.fn()}
      />,
    );

    expect(screen.queryByText(/TMDB not configured/i)).not.toBeInTheDocument();
  });

  it('shows no degraded alert on completed jobs (keeps done cards clean)', () => {
    render(
      <DiscCard
        disc={makeDisc({
          state: 'completed',
          needsReview: false,
          tmdbDegradedReason: 'TMDB API key not configured — classification ran in heuristic-only mode.',
        })}
        onReview={vi.fn()}
        onReIdentify={vi.fn()}
      />,
    );

    expect(screen.queryByText(/heuristic-only/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/TMDB not configured/i)).not.toBeInTheDocument();
  });
});

describe('DiscCard — organizing', () => {
  it('TV multi-track: shows a count-based progress bar (N of M organized)', () => {
    render(
      <DiscCard
        disc={makeDisc({
          state: 'organizing',
          mediaType: 'tv',
          needsReview: false,
          tracks: [
            { id: 't0', title: 'S01E01', duration: '22:00', state: 'completed', progress: 100, organizedTo: '/tv/Show/S01E01.mkv' },
            { id: 't1', title: 'S01E02', duration: '22:00', state: 'completed', progress: 100, organizedTo: '/tv/Show/S01E02.mkv' },
            { id: 't2', title: 'S01E03', duration: '22:00', state: 'matched', progress: 100 },
            { id: 't3', title: 'S01E04', duration: '22:00', state: 'matched', progress: 100 },
          ],
        })}
        onReview={vi.fn()}
        onReIdentify={vi.fn()}
      />,
    );

    // 2 of 4 organized → a real 50% bar (not the indeterminate pulse).
    const bar = screen.getByTestId('sv-bar-progress');
    expect(bar).toHaveAttribute('data-value', '50');
  });

  it('single-file movie: shows an indeterminate pulse, not a 0/1 bar', () => {
    render(
      <DiscCard
        disc={makeDisc({
          state: 'organizing',
          mediaType: 'movie',
          title: 'Inception',
          needsReview: false,
          tracks: [
            { id: 't0', title: 'Main Feature', duration: '2:28:00', state: 'matched', progress: 100 },
          ],
        })}
        onReview={vi.fn()}
        onReIdentify={vi.fn()}
      />,
    );

    expect(screen.queryByTestId('sv-bar-progress')).not.toBeInTheDocument();
    expect(screen.getByText(/ORGANIZING TO LIBRARY/i)).toBeInTheDocument();
  });
});

describe('DiscCard — cancel confirmation', () => {
  it('clicking cancel opens the confirmation modal without firing onCancel', () => {
    const onCancel = vi.fn();
    const { container } = render(
      <DiscCard
        disc={makeDisc({ state: 'ripping' })}
        onCancel={onCancel}
      />,
    );

    // Hover the card to reveal the cancel button
    fireEvent.mouseEnter(container.firstChild as Element);
    fireEvent.click(screen.getByRole('button', { name: /cancel job/i }));

    expect(screen.getByText(/cancel rip\?/i)).toBeInTheDocument();
    expect(onCancel).not.toHaveBeenCalled();
  });

  it('confirming the modal fires onCancel; dismissing does not', () => {
    const onCancel = vi.fn();
    const { container } = render(
      <DiscCard
        disc={makeDisc({ state: 'ripping' })}
        onCancel={onCancel}
      />,
    );

    fireEvent.mouseEnter(container.firstChild as Element);
    fireEvent.click(screen.getByRole('button', { name: /cancel job/i }));
    fireEvent.click(screen.getByRole('button', { name: /keep ripping/i }));
    expect(onCancel).not.toHaveBeenCalled();

    // Reopen and confirm
    fireEvent.click(screen.getByRole('button', { name: /cancel job/i }));
    fireEvent.click(screen.getByRole('button', { name: /^cancel rip$/i }));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });
});

describe('DiscCard — manual identity provenance', () => {
  it('shows the MANUAL ID chip when identity was asserted before ripping', () => {
    render(<DiscCard disc={makeDisc({ identitySource: 'manual' })} />);
    expect(screen.getByText(/manual id/i)).toBeInTheDocument();
  });

  it('shows the chip for a corrected identity too', () => {
    render(<DiscCard disc={makeDisc({ identitySource: 'manual_correction' })} />);
    expect(screen.getByText(/manual id/i)).toBeInTheDocument();
  });

  it('shows no chip for an automatically identified disc', () => {
    render(<DiscCard disc={makeDisc({ identitySource: 'tmdb' })} />);
    expect(screen.queryByText(/manual id/i)).not.toBeInTheDocument();
  });

  it('labels the identity button "Edit ID" on a manual disc', () => {
    render(<DiscCard disc={makeDisc({ identitySource: 'manual' })} onReIdentify={vi.fn()} />);
    expect(screen.getByRole('button', { name: /edit id/i })).toBeInTheDocument();
  });

  it('labels it "Wrong title?" on an auto-identified disc', () => {
    render(<DiscCard disc={makeDisc({ identitySource: 'tmdb' })} onReIdentify={vi.fn()} />);
    expect(screen.getByRole('button', { name: /wrong title/i })).toBeInTheDocument();
  });
});

describe('DiscCard — media-type badge vs job state (#552)', () => {
  it('does not claim "ANALYZING" on a job that failed before classification', () => {
    render(
      <DiscCard
        disc={makeDisc({
          mediaType: 'unknown',
          state: 'error',
          needsReview: false,
          identityReview: false,
        })}
      />,
    );

    const badge = screen.getByTestId('sv-mediatype-unknown');
    expect(badge).not.toHaveTextContent('ANALYZING');
    expect(badge).toHaveTextContent('UNKNOWN');
  });

  it('does not claim "ANALYZING" on a completed job with no content type', () => {
    render(
      <DiscCard
        disc={makeDisc({ mediaType: 'unknown', state: 'completed', needsReview: false })}
      />,
    );

    expect(screen.getByTestId('sv-mediatype-unknown')).not.toHaveTextContent('ANALYZING');
  });

  it('still pulses "ANALYZING" while the disc is actually being scanned', () => {
    render(
      <DiscCard
        disc={makeDisc({ mediaType: 'unknown', state: 'scanning', needsReview: false })}
      />,
    );

    expect(screen.getByTestId('sv-mediatype-unknown')).toHaveTextContent('ANALYZING');
  });

  // backing_up is a mid-pipeline phase that is easy to omit from one list and
  // not another. Pin it so a future "consolidation" of ACTIVE_PIPELINE_STATES
  // and ActionButtons' narrower lists can't silently change this badge.
  it('still pulses "ANALYZING" while backing up the disc', () => {
    render(
      <DiscCard
        disc={makeDisc({ mediaType: 'unknown', state: 'backing_up', needsReview: false })}
      />,
    );

    expect(screen.getByTestId('sv-mediatype-unknown')).toHaveTextContent('ANALYZING');
  });
});

describe('Eject button', () => {
  it('renders while ripping', () => {
    render(<DiscCard disc={makeDisc({ state: 'ripping', needsReview: false })} onEject={vi.fn()} />);
    expect(screen.getByTestId('eject-button')).toBeInTheDocument();
  });

  it('renders while scanning, where a dirty disc most often fails', () => {
    render(<DiscCard disc={makeDisc({ state: 'scanning', needsReview: false })} onEject={vi.fn()} />);
    expect(screen.getByTestId('eject-button')).toBeInTheDocument();
  });

  it('is hidden once the drive is free', () => {
    render(<DiscCard disc={makeDisc({ state: 'matching', needsReview: false })} onEject={vi.fn()} />);
    expect(screen.queryByTestId('eject-button')).not.toBeInTheDocument();
  });

  it('is hidden for imported jobs, which hold no drive', () => {
    render(
      <DiscCard
        disc={makeDisc({ state: 'ripping', needsReview: false, sourceType: 'import' })}
        onEject={vi.fn()}
      />,
    );
    expect(screen.queryByTestId('eject-button')).not.toBeInTheDocument();
  });

  it('requires confirmation before ejecting', () => {
    const onEject = vi.fn();
    render(<DiscCard disc={makeDisc({ state: 'ripping', needsReview: false })} onEject={onEject} />);

    fireEvent.click(screen.getByTestId('eject-button'));
    expect(onEject).not.toHaveBeenCalled();

    // The modal explains the salvage, which is the non-obvious part.
    expect(screen.getByText(/the rest go to review/i)).toBeInTheDocument();

    // Scoped to the dialog: the trigger shares the "Eject disc" accessible
    // name, which is correct for a confirm flow but ambiguous to a bare query.
    const dialog = within(screen.getByRole('dialog'));
    fireEvent.click(dialog.getByRole('button', { name: 'Eject disc' }));
    expect(onEject).toHaveBeenCalledTimes(1);
  });

  it('dismisses without ejecting', () => {
    const onEject = vi.fn();
    render(<DiscCard disc={makeDisc({ state: 'ripping', needsReview: false })} onEject={onEject} />);

    fireEvent.click(screen.getByTestId('eject-button'));
    fireEvent.click(screen.getByRole('button', { name: 'Keep ripping' }));
    expect(onEject).not.toHaveBeenCalled();
  });
});

// A whole-disc backup can run for hours. If it fell off any of these lists the
// user would be stuck watching it with no way to stop, skip or eject.
describe('BACKING UP action affordances', () => {
  const backingUp = () => makeDisc({ state: 'backing_up', needsReview: false });

  it('offers Cancel', () => {
    render(<DiscCard disc={backingUp()} onCancel={vi.fn()} />);
    expect(screen.getByRole('button', { name: 'Cancel job' })).toBeInTheDocument();
  });

  it('offers Eject, because the disc is still in the drive', () => {
    render(<DiscCard disc={backingUp()} onEject={vi.fn()} />);
    expect(screen.getByTestId('eject-button')).toBeInTheDocument();
  });

  it('keeps Force-advance reachable, because the job is actively processing', () => {
    render(<DiscCard disc={backingUp()} onAdvance={vi.fn()} />);
    expect(screen.getByRole('button', { name: 'More actions' })).toBeInTheDocument();
  });

  it('renders the backup progress panel when a percentage is present', () => {
    render(<DiscCard disc={makeDisc({ state: 'backing_up', needsReview: false, backupProgress: 42 })} />);
    expect(screen.getByText(/BACKING UP DISC/)).toBeInTheDocument();
  });
});

describe('DiscCard: disc backup outcome', () => {
  it('warns with the backend reason when the backup was skipped', () => {
    render(<DiscCard disc={makeDisc({ backupStatus: 'skipped', backupStatusReason: 'no backup location is configured' })} />);
    expect(screen.getByTestId('sv-backup-warning')).toHaveTextContent(
      'Backup skipped: no backup location is configured',
    );
  });

  it('warns when the backup failed', () => {
    render(<DiscCard disc={makeDisc({ backupStatus: 'failed', backupStatusReason: 'not enough free space' })} />);
    expect(screen.getByTestId('sv-backup-warning')).toHaveTextContent(
      'Backup failed: not enough free space',
    );
  });

  it('stays quiet for a pending or completed backup', () => {
    const { rerender } = render(<DiscCard disc={makeDisc({ backupStatus: 'pending' })} />);
    expect(screen.queryByTestId('sv-backup-warning')).not.toBeInTheDocument();
    rerender(<DiscCard disc={makeDisc({ backupStatus: 'completed' })} />);
    expect(screen.queryByTestId('sv-backup-warning')).not.toBeInTheDocument();
  });
});

describe('DiscCard — ripping track counters (#717)', () => {
  function makeTrack(id: number, state: Track['state']): Track {
    return { id: String(id), title: `Title ${id}`, duration: '0:22:00', state, progress: 0 };
  }

  function makeRippingDisc(states: Track['state'][]): DiscData {
    return makeDisc({
      state: 'ripping',
      needsReview: false,
      progress: 93,
      tracks: states.map((state, i) => makeTrack(i + 1, state)),
    });
  }

  const statValue = (label: string) => screen.getByText(label).closest('div') as HTMLElement;

  it('shows separate RIPPED and MATCHED counters instead of a single TRACKS stat', () => {
    render(<DiscCard disc={makeRippingDisc(['queued', 'pending'])} />);

    expect(statValue('RIPPED')).toBeInTheDocument();
    expect(statValue('MATCHED')).toBeInTheDocument();
    expect(screen.queryByText('TRACKS')).not.toBeInTheDocument();
  });

  it('counts already ripped tracks as ripped even though none are matched yet (6/8 vs 0/8)', () => {
    render(
      <DiscCard
        disc={makeRippingDisc([
          'queued', 'queued', 'queued', 'queued', 'queued', 'queued', 'ripping', 'pending',
        ])}
      />,
    );

    expect(statValue('RIPPED')).toHaveTextContent('6/8');
    expect(statValue('MATCHED')).toHaveTextContent('0/8');
  });

  it('counts matched and completed tracks in both counters', () => {
    render(
      <DiscCard disc={makeRippingDisc(['matched', 'completed', 'matching', 'review', 'ripping', 'pending'])} />,
    );

    expect(statValue('RIPPED')).toHaveTextContent('4/6');
    expect(statValue('MATCHED')).toHaveTextContent('2/6');
  });

  it('excludes skipped tracks from the totals', () => {
    render(<DiscCard disc={makeRippingDisc(['queued', 'queued', 'skipped', 'skipped', 'pending'])} />);

    expect(statValue('RIPPED')).toHaveTextContent('2/3');
    expect(statValue('MATCHED')).toHaveTextContent('0/3');
  });

  it('does not count failed tracks as ripped', () => {
    render(<DiscCard disc={makeRippingDisc(['queued', 'failed', 'pending'])} />);

    expect(statValue('RIPPED')).toHaveTextContent('1/3');
  });

  // auto-fit collapses unused tracks, so the visible stats always fill the row
  // (no empty cell) on wide cards, and wrap into rows on phones (#967).
  it('lays the stat grid out with auto-fit so no empty cell is left', () => {
    const grid = (disc: DiscData) => {
      const { unmount } = render(<DiscCard disc={disc} />);
      const cols = (statValue('RIPPED').parentElement as HTMLElement).style.gridTemplateColumns;
      unmount();
      return cols;
    };
    const base = makeRippingDisc(['queued', 'ripping']);

    // min(110px, 100%): a single track can still shrink below 110px on a very narrow card.
    const autoFit = 'repeat(auto-fit, minmax(min(110px, 100%), 1fr))';
    expect(grid({ ...base, currentSpeed: undefined, etaSeconds: undefined })).toBe(autoFit);
    expect(grid({ ...base, currentSpeed: '10 MB/s', etaSeconds: undefined })).toBe(autoFit);
    expect(grid({ ...base, currentSpeed: '10 MB/s', etaSeconds: 60 })).toBe(autoFit);
  });

  it('keeps the matching-phase MATCHED counter unchanged', () => {
    render(
      <DiscCard
        disc={makeDisc({
          state: 'matching',
          needsReview: false,
          tracks: [makeTrack(1, 'matched'), makeTrack(2, 'matching'), makeTrack(3, 'queued')],
        })}
      />,
    );

    expect(statValue('MATCHED')).toHaveTextContent('1/3');
    expect(screen.queryByText('RIPPED')).not.toBeInTheDocument();
  });
});

describe('DiscCard: failed job recovery (#713)', () => {
  function stubRecovery(body: Record<string, unknown>) {
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) =>
        String(url).endsWith('/recovery')
          ? Promise.resolve({ ok: true, json: () => Promise.resolve(body) })
          : Promise.resolve({ ok: false }),
      ),
    );
  }

  const recoveryCalls = () =>
    vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith('/recovery')).length;

  const retryable = {
    job_id: 1, staging_path: 'C:/staging/X', staging_exists: true,
    file_count: 3, can_retry: true, reason: null,
  };

  it('offers Retry on a failed card whose staging still holds files, behind a confirm', async () => {
    stubRecovery(retryable);
    const onRetry = vi.fn();
    render(<DiscCard disc={makeDisc({ state: 'error', needsReview: false })} onRetryFromStaging={onRetry} />);

    fireEvent.click(await screen.findByTestId('retry-from-staging-button'));
    expect(onRetry).not.toHaveBeenCalled();
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Retry' }));
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it('hides Retry when the staging folder is gone', async () => {
    stubRecovery({ ...retryable, staging_exists: false, file_count: 0, can_retry: false, reason: 'gone' });
    render(<DiscCard disc={makeDisc({ state: 'error', needsReview: false })} onRetryFromStaging={vi.fn()} />);
    await vi.waitFor(() => expect(recoveryCalls()).toBe(1));
    expect(screen.queryByTestId('retry-from-staging-button')).not.toBeInTheDocument();
  });

  it('never asks for recovery on a job that did not fail', () => {
    stubRecovery(retryable);
    render(<DiscCard disc={makeDisc({ state: 'completed', needsReview: false })} onRetryFromStaging={vi.fn()} />);
    expect(recoveryCalls()).toBe(0);
    expect(screen.queryByTestId('retry-from-staging-button')).not.toBeInTheDocument();
  });
});

// #718: Force advance is the manual counterpart of the stale-job watchdog. On a
// healthy job it is clutter next to Eject and Cancel, so it only graduates to a
// primary control once the backend says the job looks stuck.
describe('Force advance placement (#718)', () => {
  const ripping = (over: Partial<DiscData> = {}) =>
    makeDisc({ state: 'ripping', needsReview: false, ...over });
  const FORCE = { name: 'Force job to next step' };

  it('hides Force from the primary controls on a healthy job', () => {
    render(<DiscCard disc={ripping()} onAdvance={vi.fn()} />);
    expect(screen.queryByRole('button', { name: FORCE.name })).not.toBeInTheDocument();
  });

  it('still reaches Force through the overflow menu on a healthy job', () => {
    const onAdvance = vi.fn();
    render(<DiscCard disc={ripping()} onAdvance={onAdvance} />);

    fireEvent.click(screen.getByRole('button', { name: 'More actions' }));
    fireEvent.click(screen.getByRole('menuitem', { name: /Force advance/i }));
    fireEvent.click(screen.getByRole('button', { name: 'Force advance' })); // confirm dialog
    expect(onAdvance).toHaveBeenCalledTimes(1);
  });

  it('promotes Force to a primary control when the job looks stuck', () => {
    render(<DiscCard disc={ripping({ looksStuck: true, stalledForSeconds: 400 })} onAdvance={vi.fn()} />);
    expect(screen.getByRole('button', { name: FORCE.name })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'More actions' })).not.toBeInTheDocument();
  });

  it('puts the inactivity duration in the stuck Force tooltip', () => {
    render(<DiscCard disc={ripping({ looksStuck: true, stalledForSeconds: 400 })} onAdvance={vi.fn()} />);
    expect(screen.getByRole('button', { name: FORCE.name })).toHaveAttribute(
      'title',
      expect.stringContaining('6m 40s'),
    );
  });

  it('shows neither control without an advance handler or in a resting state', () => {
    render(<DiscCard disc={ripping()} />);
    expect(screen.queryByRole('button', { name: 'More actions' })).not.toBeInTheDocument();
  });
});

describe('DiscCard: review before vs after the rip (#927)', () => {
  it('a pre-rip review says nothing is ripped and the disc must stay in the drive', () => {
    render(<DiscCard disc={makeDisc({ ripPhase: 'before_rip' })} onReview={vi.fn()} />);
    const status = screen.getByTestId('review-rip-status');
    expect(status).toHaveTextContent(/nothing ripped yet/i);
    expect(status).toHaveTextContent(/leave the disc in the drive/i);
    expect(screen.getByRole('button', { name: /confirm the title and start the rip/i })).toHaveTextContent(/confirm & rip/i);
    expect(
      screen.queryByRole('button', { name: /review needed — open review queue/i }),
    ).not.toBeInTheDocument();
  });

  it('a post-rip review says the disc was already ripped and keeps the review button', () => {
    render(<DiscCard disc={makeDisc({ ripPhase: 'after_rip' })} onReview={vi.fn()} />);
    expect(screen.getByTestId('review-rip-status')).toHaveTextContent(/already ripped/i);
    expect(
      screen.getByRole('button', { name: /review needed — open review queue/i }),
    ).toBeInTheDocument();
  });

  it('a pre-rip movie keeps the plain review label: its review page has no Start rip', () => {
    render(<DiscCard disc={makeDisc({ ripPhase: 'before_rip', mediaType: 'movie' })} onReview={vi.fn()} />);
    expect(screen.getByTestId('review-rip-status')).toHaveTextContent(/nothing ripped yet/i);
    expect(
      screen.getByRole('button', { name: /review needed — open review queue/i }),
    ).toBeInTheDocument();
  });

  it('shows no rip status when the phase is unknown', () => {
    render(<DiscCard disc={makeDisc()} onReview={vi.fn()} />);
    expect(screen.queryByTestId('review-rip-status')).not.toBeInTheDocument();
  });
});
