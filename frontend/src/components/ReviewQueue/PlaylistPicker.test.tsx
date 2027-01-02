import '@testing-library/jest-dom';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { DiscTitle } from '../../types';
import { PlaylistPicker } from './PlaylistPicker';

const row = (id: number, source_filename: string, segment_map: string) =>
    ({ id, title_index: id, duration_seconds: 6828, file_size_bytes: 36492023808, source_filename, segment_map }) as DiscTitle;

const TITLES = [
    row(1, '00005.mpls', '513,501,504,510,502'),
    row(2, '00010.mpls', '513,501,504,502,510'),
    row(3, '00016.mpls', '513,504,501,510,502'),
];

describe('PlaylistPicker (#1009)', () => {
    it('shows the clip order and rips the picked playlist', () => {
        const onPick = vi.fn();
        render(<PlaylistPicker titles={TITLES} onPick={onPick} />);
        expect(screen.getByText('513 501 504 502 510')).toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: 'Rip 00010.mpls' }));
        expect(onPick).toHaveBeenCalledExactlyOnceWith(2);
    });

    it('filters by playlist name', () => {
        render(<PlaylistPicker titles={TITLES} onPick={vi.fn()} />);
        fireEvent.change(screen.getByLabelText('Filter playlists'), { target: { value: ' 00016 ' } });
        expect(screen.getAllByTestId('playlist-row')).toHaveLength(1);
        expect(screen.getByText('1 of 3 playlists')).toBeInTheDocument();
    });
});
