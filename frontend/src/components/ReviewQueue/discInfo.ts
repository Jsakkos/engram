import type { Job } from '../../types';

/** One key/value chip. `title` is the full value when `value` is shortened. */
export interface DiscInfoChip {
    key: string;
    label: string;
    value: string;
    title?: string;
}

/**
 * The tail of a path: its last `segments` parts, which for an import are the
 * folders that tell discs apart ("Season 2/Disc 3"). Handles both separators,
 * since a Windows backend sends backslashes.
 */
export function pathTail(path: string, segments = 2): string {
    const parts = path.split(/[\\/]+/).filter(Boolean);
    if (parts.length <= segments) return parts.join('/') || path;
    return `…/${parts.slice(-segments).join('/')}`;
}

/** The backend stores naive UTC; parse it as UTC, not local time. */
function formatCreated(raw: string): string | null {
    const iso = /Z$|[+-]\d{2}:?\d{2}$/.test(raw) ? raw : `${raw}Z`;
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return null;
    return d.toLocaleString(undefined, {
        year: 'numeric',
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
    });
}

/**
 * What tells this job's disc apart from its siblings (#977). Absent fields are
 * left out rather than shown as a dash, so a sparse job stays a short strip.
 */
export function discInfoChips(job: Job): DiscInfoChip[] {
    const chips: DiscInfoChip[] = [{ key: 'job', label: 'Job', value: `#${job.id}` }];

    if (job.volume_label) {
        chips.push({ key: 'label', label: 'Label', value: job.volume_label });
    }

    if (job.drive_id === 'import') {
        if (job.staging_path) {
            chips.push({
                key: 'source',
                label: 'Source',
                value: pathTail(job.staging_path),
                title: job.staging_path,
            });
        }
    } else if (job.drive_id) {
        chips.push({ key: 'drive', label: 'Drive', value: job.drive_id });
    }

    // disc_number defaults to 1 whenever the label carries no disc number, so
    // a "Disc 1" chip would claim evidence the job does not have.
    if (job.disc_number != null && job.disc_number > 1) {
        chips.push({ key: 'disc', label: 'Disc', value: String(job.disc_number) });
    }

    if (job.total_titles > 0) {
        chips.push({ key: 'titles', label: 'Titles', value: String(job.total_titles) });
    }

    if (job.discdb_disc_slug) {
        chips.push({ key: 'discdb', label: 'DiscDB', value: job.discdb_disc_slug });
    }

    if (job.created_at) {
        const created = formatCreated(job.created_at);
        if (created) chips.push({ key: 'created', label: 'Created', value: created });
    }

    return chips;
}
