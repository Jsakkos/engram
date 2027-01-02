# Review Queue

The Review Queue is Engram's Human-in-the-Loop interface. It appears when the system cannot confidently resolve disc content on its own and needs your input to proceed.

## When Review Is Needed

A job enters the `REVIEW_NEEDED` state when any of the following occur:

- **Low-confidence matches** -- the episode matching engine, which compares a transcript of the title's audio against reference subtitles, returned results below the auto-match threshold.
- **Ambiguous content type** -- the disc analysis could not confidently determine whether the disc is TV or movie content.
- **Multiple feature-length titles** -- a movie disc has more than one title that could be the main feature (e.g., Theatrical, Extended, and Director's Cut versions on the same disc).
- **Two films on one disc** -- a movie disc whose name lists more than one film, such as a double-feature Blu-ray.
- **No feature on the disc** -- a movie disc where even the longest title is far shorter than the movie's TMDB runtime, typically a bonus disc that identified as the film. Engram holds it rather than filing a featurette as the movie.
- **Unreadable disc label** -- the volume label is generic or unreadable, triggering a name prompt modal on the dashboard before the review queue.
- **Catalog-number label** -- the volume label looks like a publisher catalog code (e.g., `BBCDVD1550`, `FHED3456`) and TMDB/DiscDB lookups failed, triggering a name prompt.
- **File conflicts** -- an output file already exists in the library at the expected path.
- **TMDB classification override** -- the TMDB classifier disagrees with the heuristic classifier and the confidence gap is below the override threshold.

When a job needs review, a yellow **REVIEW** button appears on its card in the dashboard. Clicking it navigates to `/review/:jobId`.

## TV Review

The TV review interface is designed for resolving episode assignments on TV disc rips. It organizes titles into three sections:

### Auto-Matched Titles

Titles with match confidence above the auto-match threshold appear in the **AUTO-MATCHED** section with a green indicator. These are pre-filled with the best match but can still be adjusted.

### Needs Review Titles

Titles below the confidence threshold or without any match appear in the **NEEDS REVIEW** section with a yellow indicator. These require manual assignment.

### Processed Titles

Titles that have already been completed or failed appear in a dimmed **PROCESSED** section for reference.

### Episode Assignment

Each title row in the TV review shows:

- **Title index** -- the track number on the disc.
- **Filename** -- the output filename from the rip.
- **Duration and file size** -- for identifying the correct episode.
- **Confidence badge** -- color-coded by confidence level (green for high, yellow for medium, red for low).
- **Review reason tags** -- small badges explaining why review was triggered (e.g., "LOW CONFIDENCE", "FILE EXISTS").
- **Season selector** -- a compact numeric input (S01–S20) that controls which season's episodes appear in the dropdown. Defaults to the auto-detected season but can be changed per title.
- **Episode selector dropdown** -- lists the best match first (with confidence percentage), followed by alternative candidates, then a divider, and finally the full episode list for the selected season (e.g., S02E01 through S02E26).

You can expand each title row to see a **Competing Matches** table that shows:

| Column | Description |
|--------|-------------|
| Rank | 1st, 2nd, 3rd, etc. |
| Episode | Episode code (e.g., S01E03) |
| Score | Match confidence percentage |
| Votes | Number of matching segments |
| Assessment | BEST, POSSIBLE, or UNLIKELY |

Additional match statistics are displayed when available: total vote count, file coverage percentage, and score gap between the top two candidates.

### Title Actions

For each title, you can choose one of four actions:

- **Episode** (default) -- assign a specific episode code from the dropdown.
- **Extra** -- mark the title as extra/bonus content. It will be organized into the extras folder.
- **Discard** -- skip this title entirely; it will not be organized.
- **Skip** -- leave the title unresolved for now.

### Keeping two versions of one episode

Two titles on the same episode count as a conflict, and **SAVE ASSIGNMENTS** stays disabled
until it is resolved. When both are real versions you want to keep (a special edition beside
the broadcast cut, a commentary cut), give one of them a **Variant label** in the inspector
instead of reassigning or discarding it. The labelled title is filed beside the other as
`Show - S01E01 - Special Edition.mkv`, which Plex and Jellyfin list as a second version of the
episode. Two titles with the same label still conflict. Clearing the field takes the label off.

For an episode split into two files, label the halves `pt1` and `pt2`: they are filed as
`Show - S01E01 - pt1.mkv` and `Show - S01E01 - pt2.mkv`, Plex's naming for a multi-part
episode.

### Submitting TV Review

The header provides three action buttons:

- **START RIP** -- begins ripping without resolving any matches (useful if the disc has not been ripped yet).
- **SAVE ASSIGNMENTS** -- saves your episode selections without triggering organization. The count reflects how many titles you have assigned.
- **PROCESS MATCHED** -- saves all assignments and immediately triggers the organization pipeline for resolved titles. If any titles remain unresolved, the page refreshes to show the remaining items.

After all titles are resolved and processed, you are redirected back to the dashboard.

## Movie Review

When a movie disc has multiple feature-length titles (an "ambiguous movie"), the review interface switches to a movie-specific layout.

The header displays **SELECT MOVIE VERSION** with the detected title or volume label. A banner explains: "MULTIPLE FEATURE-LENGTH TITLES DETECTED. SELECT THE CORRECT VERSION TO KEEP."

Each title is displayed as a card showing:

- **Title index** -- track number on the disc.
- **Filename** -- the ripped file name.
- **Duration** -- runtime of the title.
- **File size** -- size of the MKV file.
- **Resolution** -- video resolution (e.g., 1080p, 4K).
- **Chapter count** -- number of chapters in the title.
- **Edition input** -- a text field with autocomplete suggestions for common editions:
    - Theatrical
    - Extended
    - Director's Cut
    - Unrated
    - IMAX

For each title, these buttons are available:

- **SELECT** -- keep this title and organize it to the library. The edition tag (if entered) is included in the output path.
- **KEEP AS VERSION** -- file this title beside the movie as another version of it, under the edition tag you typed (required), for example a 4:3 cut beside the 16:9 one. The job stays in review; the title is listed as filed, and you still SELECT the main version, which leaves the kept version in place.
- **DISCARD** -- skip this title.

Selecting or discarding a title immediately submits the review and returns you to the dashboard, where the job resumes its pipeline. Selecting a title deletes the other ripped versions; those are then no longer listed.

### Two films on one disc

When the disc's name lists two or more films, separated by a comma, `/`, `+` or `&`, and TMDB knows each of them, Engram rips them all and holds the disc under the heading **Two films on this disc**. It works out which title is which film from their lengths and the TMDB runtimes. When that is not clear it fills in nothing and leaves the choice to you.

Every card says which film it **FILES AS**:

- **DIFFERENT MOVIE** -- opens a TMDB search. Pick the film this title really is. This works on any movie disc in review, also when Engram did not notice the second film, and on a title held as an extra.
- **SAME MOVIE** -- undoes it: the title is the disc's own film again.
- **FILE BOTH FILMS** (or **FILE ALL FILMS**) -- takes the place of SELECT. Files the other films first, each in its own movie folder, then this title, and completes the job.
- **FILE ONLY THIS** -- files one of the other films and leaves the rest in review.

Changing the film moves no files. Extras stay with the disc's own film. If one of the films is already in your library, its card asks whether to replace it, keep both or discard the rip.

If a disc's name does not mention the second film and your extras policy is to skip extras, a shorter second film may be taken for an extra and not ripped into the library. Turn on **Review every disc before organizing** in Settings before inserting such a disc: feature-length titles are then held, so you can name them.

### Bonus discs: file everything as extras

Above the titles, **FILE ALL AS EXTRAS** files every title still listed (the ones you have not discarded) into the movie's `Extras/` folder and completes the job, without choosing a feature. Use it for a bonus disc that Engram identified as the movie itself. The movie's own file is never touched, and the new extras are numbered after any already in that folder (or named, with [Keep descriptive names for extras](../getting-started/configuration.md#names-of-extras) on), so a bonus disc adds to the extras from the movie disc instead of replacing them. The button asks for a second click to confirm.

## How Review Resumes the Pipeline

When you submit a review (TV or movie), the following happens:

1. Your selections are posted to `POST /api/jobs/:jobId/review` for each title.
2. For TV, the matched episode codes are stored on each `DiscTitle` record. For movies, the selected edition is saved.
3. The job state machine transitions from `REVIEW_NEEDED` back into the active pipeline -- either to `RIPPING` (if the disc has not been ripped yet) or to `ORGANIZING` (if ripping is already complete).
4. The Organizer picks up the resolved titles and moves them to the library using the appropriate naming convention:
    - **Movies**: `Movies/Name (Year)/Name (Year) - Edition.mkv`
    - **TV**: `TV/Show/Season XX/Show - SXXEXX.mkv` (a title with a variant label: `Show - SXXEXX - Label.mkv`)
5. The dashboard card updates in real time as organization proceeds, and the job moves to `COMPLETED` when finished.

## AI Suggestion Row

When [AI-Powered Episode Matching](llm-episode-matcher.md) is enabled and a title falls into review, you'll see a cyan **AI** badge with the suggested episode, the LLM's confidence, and a one-sentence rationale. Click **Accept AI suggestion** to confirm — this routes through the same reassignment path as manual confirmation and is recorded with `match_source = "ai_llm"`.

Even when the auto-fallback hasn't run, you can click **Try AI match** on any title in review to trigger the LLM matcher on demand.

## Error Handling

If the review submission fails (network error, backend unavailable), an error banner appears at the top of the review page with the specific error message. You can retry without losing your selections -- all state is maintained locally until a successful submission.

If subtitle downloads failed for the job, a warning banner is displayed:
"SUBTITLE DOWNLOAD FAILED. MANUAL FETCH MAY BE REQUIRED."
