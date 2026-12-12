import '@testing-library/jest-dom';
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { Job } from '../../types';
import { DiscInfoStrip } from './DiscInfoStrip';
import { discInfoChips, pathTail } from './discInfo';

const job = (extra: Partial<Job> = {}): Job => ({
    id: 42,
    drive_id: 'E:',
    volume_label: 'SHOW_S2D3',
    content_type: 'tv',
    state: 'review_needed',
    current_speed: '',
    eta_seconds: 0,
    progress_percent: 0,
    current_title: 0,
    total_titles: 7,
    error_message: null,
    ...extra,
});

const keys = (j: Job) => discInfoChips(j).map((c) => c.key);

describe('discInfoChips', () => {
    it('names the disc of a ripped job by its drive', () => {
        const chips = discInfoChips(
            job({ disc_number: 3, discdb_disc_slug: 'S02D03', created_at: '2026-12-01T10:00:00' }),
        );
        expect(chips.map((c) => [c.key, c.value]).slice(0, 6)).toEqual([
            ['job', '#42'],
            ['label', 'SHOW_S2D3'],
            ['drive', 'E:'],
            ['disc', '3'],
            ['titles', '7'],
            ['discdb', 'S02D03'],
        ]);
        expect(keys(job({ created_at: '2026-12-01T10:00:00' }))).toContain('created');
    });

    it('names an import by the tail of its folder, with the full path as the tooltip', () => {
        const source = discInfoChips(
            job({ drive_id: 'import', staging_path: 'D:\\Rips\\Show\\Season 2\\Disc 3' }),
        ).find((c) => c.key === 'source');
        expect(source).toMatchObject({ value: '…/Season 2/Disc 3', title: 'D:\\Rips\\Show\\Season 2\\Disc 3' });
        expect(keys(job({ drive_id: 'import' }))).not.toContain('drive');
    });

    it('leaves out what the job does not know', () => {
        // disc_number 1 is the column default, not evidence, so it is not shown.
        expect(
            keys(job({ volume_label: '', total_titles: 0, disc_number: 1, discdb_disc_slug: null })),
        ).toEqual(['job', 'drive']);
        expect(keys(job({ created_at: 'not a date' }))).not.toContain('created');
    });
});

describe('pathTail', () => {
    it('keeps short paths whole and shortens long ones from the left', () => {
        expect(pathTail('/a/b')).toBe('a/b');
        expect(pathTail('/media/rips/Show/Disc 1')).toBe('…/Show/Disc 1');
    });
});

describe('DiscInfoStrip', () => {
    it('renders one chip per known field', () => {
        render(<DiscInfoStrip job={job({ discdb_disc_slug: 'S02D03' })} />);
        const strip = screen.getByTestId('disc-info-strip');
        expect(strip.querySelectorAll('[data-chip]')).toHaveLength(5);
        expect(strip).toHaveTextContent('S02D03');
    });
});
