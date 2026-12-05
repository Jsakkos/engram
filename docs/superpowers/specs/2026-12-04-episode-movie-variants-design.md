# Several versions of one episode or movie, filed with a variant tag (#966)

Status: proposal, awaiting maintainer sign-off. No production code yet.

Request: #966 (relayed from Discord, reporter fox8091). Doctor Who Blu-ray sets carry an
original and a special-edition version of some episodes; some movie discs carry a 4:3 and a
16:9 version of the feature. Engram keeps one title per episode (and one feature per movie),
so only one version survives. The ask is to file several, each named with a variant tag, for
example `Doctor Who - S01E01 - Special Edition.mkv`, with nothing changing for users who never
set a variant.

## 1. What exists today

### 1.1 TV: a second title on a claimed episode is a conflict at three layers

| Layer | Where | Behavior |
|-------|-------|----------|
| Review page | `frontend/src/components/ReviewQueue/coverage.ts` (`collidingCodes`, `selectionCollides`, roster status `duplicate`), `Inspector.tsx` ("also claimed by #N" banner), `ReviewQueue.tsx` | Two selections sharing an episode turn the roster cell red, show the conflict banner, and **disable Save / Finish** (`hasConflicts`, "TWO TITLES SHARE AN EPISODE. RESOLVE BEFORE SAVING."). There is no way to submit two titles on one episode. |
| Auto-escalation | `finalization_coordinator._detect_conflicts` / `_maybe_escalate_conflicts` | Groups MATCHED (and re-matchable REVIEW) titles by normalized episode code; any group of 2+ is deep re-matched up the scan ladder, then handed to review. It runs on every `check_job_completion` re-entry. |
| Library | `organizer._existing_media` / `resolve_conflict` | The slot is the filename stem without container. A taken slot yields FILE_EXISTS (`ask`), or `overwrite` / `rename` (`Show - S01E01 (v2).mkv`) / `skip`. |

TV conflict policy is set by `docs/superpowers/specs/2026-09-23-tv-conflict-resolution.md`:
`conflict_resolution_default` never applies to TV (`_tv_conflict_strategy`); only an explicit
per-track `overwrite` / `rename` reaches the organizer, and that spec left "a TV conflict notice
in the review UI" out of scope. So today `rename` is reachable for TV only through the API.

TV organize sites that must stay in sync (memory note "TV organize paths must stay in sync",
and the table in the 09-23 spec):

| Site | Path |
|------|------|
| `FinalizationCoordinator.finalize_disc_job` | automatic end-of-disc organize |
| `FinalizationCoordinator._finalize_tv_if_resolved` | after the last review decision |
| `FinalizationCoordinator.process_matched_titles` | "organize matched" action |
| `JobManager.amend_title_assignment` | correcting a COMPLETED job (hard-codes `"ask"`) |

### 1.2 Movies: one feature, the rest deleted

- `DiscTitle.edition` already exists (free text, per title). The movie review page has an
  "Edition tag" input per title with suggestions (Theatrical, Extended, Director's Cut, Unrated,
  IMAX).
- `organize_movie` renders it through `format_movie_filename` as Plex's `{edition-X}`, and
  appends ` {edition-X}` to an inherited (blank) file format only when an edition exists, so
  a no-edition movie is byte-identical to its folder name (#576/#577). Braces and a trailing
  hyphen are stripped from the label.
- **Selecting a title is exclusive.** `apply_review`'s movie branch deletes every other rip that
  is not a held extra (`unselected_titles`, `UNSELECTED_BY_USER_REASON`), organizes the one
  title, and moves the job to COMPLETED. So two editions from one disc cannot both be kept,
  even though two different edition tags would never collide in the library.
- `sanitize_filename` drops `:` silently, so an edition typed as `4:3` files as `{edition-43}`.

Answer to "can the edition tag carry 4:3 / 16:9 as-is": **the naming can, the workflow cannot.**
Two files `Movie (2001) {edition-Fullscreen}.mkv` and `Movie (2001) {edition-Widescreen}.mkv`
already coexist in one folder and Plex lists them as editions. What is missing is a way to keep
more than one title from the review page, plus a guard for the `:` in `4:3`.

### 1.3 Plumbing that already carries a per-title label for TV

- The review batch request (`submitReviewBatch`, `decisions[].edition`) and
  `FinalizationCoordinator._apply_decision_fields` accept and store `edition` for any content
  type; a changed edition clears a recorded conflict choice (09-23 spec, decision 4).
- The TV review UI never sets it, and no TV organize site reads it.
- The TheDiscDB export (`discdb_exporter.py`) already sends `"edition": title.edition` per
  title.

### 1.4 Contribution paths

| Path | Today | Risk with variants |
|------|-------|--------------------|
| Fingerprint network (`MatchingCoordinator`, `_may_contribute_fingerprint`, `_contribution_season_episode`) | Enqueued at match time, before review. One row means "this audio IS episode X". Corrections go through `ContributionCorrectionService.correct_title_contribution` (retract, then re-contribute when the new target is an episode). | A re-cut with extra scenes or new audio published as S01E01 teaches the network a second, different "S01E01". |
| Disc layout (`disc_contribution_queue._derive_assignment`) | A TV title with a single-episode code is sent as `episode`. | Two titles on one disc both sent as S01E01: the next user of that disc gets two titles assigned to one episode by the network classifier and lands in the conflict path. |
| TheDiscDB export | `season`/`episode` plus `edition` per title. | Two titles with the same episode, told apart only by `edition`. Unknown whether TheDiscDB ingest accepts that (open question 5). |

### 1.5 Multi-episode codes

`app/core/episode_codes.py` makes one track able to claim `S01E01-E03`. The variant belongs to
the FILE, so it composes cleanly: `Show - S01E01-E03 - Special Edition.mkv`. The roster
(`coverage.ts`) counts a combined track against every episode it claims; that rule stays, with
the slot key widened as below.

### 1.6 What Plex and Jellyfin do with two versions of one episode

- **Plex, TV:** "TV Show Editions" (announced July 9, 2026, PMS 1.43.3 or later) are
  **show-level only**: the `{edition-...}` tag goes on the show folder, and the announcement
  states editions are not defined per season or per episode. So `{edition-...}` on an episode
  filename is not the right tool. Plex's long-standing behavior for two files with the same
  `SxxEyy` in one season folder is to list them as versions of one episode, ignoring trailing
  text after the episode code, so `Show - S01E01 - Special Edition.mkv` beside
  `Show - S01E01.mkv` shows one episode with two versions. **Verify on a current PMS before
  implementing** (open question 6).
- **Jellyfin, TV:** no merged versions for episodes (movies only). Both files are listed as
  separate entries of the same episode. Acceptable: both are visible and playable; the variant
  text tells them apart.
- **Movies:** Plex reads `{edition-X}` off the file. Jellyfin groups movie versions named
  `<folder name> - <label>.mkv` inside the movie folder; a user who wants that already has the
  `naming_movie_file_format` setting (`{title} ({year}) - {edition}`).

Conclusion: for TV the tag is plain text after the episode code (` - {variant}`), never
`{edition-...}`; for movies the existing `{edition}` rendering is kept.

## 2. Options

### Option A: per-title label set in review (reuse `DiscTitle.edition`)

The reviewer types a label ("Special Edition", "Original", "Widescreen") on a title. A labelled
title occupies its own slot `(episode, label)`, so it no longer collides with the unlabelled one.
The organizer appends ` - {label}` to the episode filename.

- Pro: matches the request literally; one decision per title, made by the person who watched
  it; no new column (the field, its API, its clearing rule and its DiscDB export exist).
- Pro: zero change for users who never type a label: filenames, conflicts and escalation
  behave as today.
- Con: free text per title; a 13-episode special-edition disc means typing the label 13 times
  (mitigated by "apply to all selected" and the datalist, see section 4).

### Option B: Settings-only template

A Settings field (for example `naming_variant_format`, default `{n}` or `Version {n}`) used when
the reviewer chooses "keep both" on a conflict, producing `Show - S01E01 - Version 2.mkv`. This
is close to today's `rename` strategy, which already yields `Show - S01E01 (v2).mkv`.

- Pro: almost free: expose TV `rename` as a "Keep both" button on the FILE_EXISTS and roster
  conflict, plus one AppConfig field.
- Con: the name carries no meaning ("v2" is not "Special Edition"); a new AppConfig field needs
  the three-way sync (AppConfig, ConfigUpdate/ConfigResponse, ConfigWizard).
- Con: does not solve the in-disc case on its own, because the review page still blocks Save
  on a duplicate; the block would have to learn "keep both" anyway.

### Option C (recommended): A, with the placement controlled by the existing episode format

Option A, plus a `{variant}` placeholder in `naming_episode_format`. When the user's format
contains `{variant}` it goes exactly there; when it does not and a title has a label,
` - {variant}` is appended (the same rule movies use for `{edition}` on an inherited format).
No new AppConfig field: the "template in Settings" part of the request is the existing episode
format. A "Keep both" action on a conflict asks for the label (prefilled, see below) rather than
writing `(v2)`.

## 3. Data model

**Reuse `DiscTitle.edition` as the single per-title version label for both content types.** One
concept ("this title is the <label> version"), one column, one API field. The UI says
"Version" on TV and keeps "Edition" on movies.

- No schema change, so no Alembic revision and no `init_db` reconciler work. (If the maintainer
  prefers a separate `variant` column, it is a nullable `str` on `DiscTitle`:
  `_add_missing_columns()` adds it for frozen builds, which skip Alembic, and an Alembic revision
  covers source installs. No backfill needed.)
- A changed label already clears a recorded conflict choice (`_apply_decision_fields`).
- Small fix needed either way: `apply_review` / `_apply_decision_fields` set the field only
  `if edition:`, so a label cannot be cleared. Treat an explicit empty string as "clear".

Normalization (one helper, used by organizer and the slot key): strip braces, path separators
and the characters `sanitize_filename` drops; map `:` between digits to `x`
(`4:3` to `4x3`, `16:9` to `16x9`) instead of deleting it; collapse whitespace; trim trailing
`-`. Compare case-insensitively for collisions.

## 4. UI sketch: TV review page

Inspector, beneath the episode picker of the selected title:

```
 TITLE #07  ·  52:41  ·  12.4 GB                         [ ▶ Play ] [ Playlist ]
 ┌─────────────────────────────────────────────────────────────────────────────┐
 │ Episode   [ S01E01 · Rose                                      ▾ ]          │
 │ Version   [ Special Edition                                   ]  (optional) │
 │           suggestions: Original · Special Edition · Extended · Remastered   │
 └─────────────────────────────────────────────────────────────────────────────┘
 ⚠ S01E01 also claimed by #02
   [ Deep re-match ]   [ Keep both as versions… ]
```

"Keep both as versions…" opens a two-row mini form, one row per claiming title, with the
longer title prefilled "Special Edition" only if its runtime exceeds the other by more than
5%, otherwise both empty; at least one of the two must get a label, and the two labels must
differ:

```
 Keep both versions of S01E01
   #02  44:58   Version [              ]   (left empty = the plain episode file)
   #07  52:41   Version [ Special Edition ]
                                        [ Cancel ]  [ Keep both ]
```

Roster strip: a cell holding one unlabelled title plus labelled ones reads as `assigned` with a
small stacked marker (for example `E01 ×2`), not red. Red `duplicate` remains for two titles in
the same `(episode, label)` slot. TitleList shows the label as a chip after the episode code.

Bulk: a multi-select "Set version for selected…" in the title list, for a whole
special-edition disc. Optionally a job-level "Version for every title on this disc" field in
the header that prefills each title; it is a convenience over the same per-title field.

Library conflict (FILE_EXISTS, the cross-disc case: the original was ripped from disc 1, the
special edition arrives on disc 5): the review reason notice offers
`Replace` / `Keep both as a version…` / `Discard`, the first and last mapping to today's
per-track `overwrite` and `skip`. This is the TV conflict notice the 09-23 spec deferred.

## 5. UI sketch: movie review page

Today each title row has `[Edition tag…] [Select] [Discard]`, and Select is exclusive. Add a
third action, `Keep as version`, which holds the title (like a held extra, #937) instead of
organizing:

```
 #00  1:58:12  31.2 GB  1080p    [ Widescreen  ]  [ Select ] [ Keep as version ] [ Discard ]
 #01  1:58:09  27.9 GB  1080p    [ Fullscreen  ]  held as version · Fullscreen     [ Undo ]
```

When `Select` organizes the main title, every held version is organized too with its own edition
and is excluded from `unselected_titles`. Rules: a held version requires a non-empty edition,
and all kept editions (main plus versions) must differ, or the second would collide with the
first. With no held versions, Select behaves exactly as today.

## 6. Organizer naming

TV, `organize_tv_episode(..., variant: str | None = None)`:

| Format | Label | Result |
|--------|-------|--------|
| default `{show} - S{season:02d}E{episode:02d}` | none | `Doctor Who - S01E01.mkv` (unchanged) |
| default | `Special Edition` | `Doctor Who - S01E01 - Special Edition.mkv` |
| default, combined track | `Special Edition` | `Doctor Who - S01E01-E02 - Special Edition.mkv` |
| `{show} - S{season:02d}E{episode:02d} - {episode_title}` | `Special Edition` | `Doctor Who - S01E01 - Rose - Special Edition.mkv` |
| `{show} - S{season:02d}E{episode:02d} [{variant}] - {episode_title}` | `Special Edition` | `Doctor Who - S01E01 [Special Edition] - Rose.mkv` |
| same | none | `Doctor Who - S01E01 - Rose.mkv` (empty `[]` group stripped) |

- `ALLOWED_EPISODE_PLACEHOLDERS` gains `variant`; `format_episode_filename` gains `variant=`.
- Auto-append ` - {variant}` only when the label is set and the format lacks `{variant}`, so a
  no-label file is byte-identical.
- An empty `{variant}` inside ` - {variant}` in a user format leaves a dangling ` - `;
  `_strip_empty_name_groups` must learn to drop a trailing ` - ` (it handles `()`, `{..-}`,
  `[..-]` today).
- `_existing_media` / `resolve_conflict` need no change: the label is part of the stem, so a
  labelled file is its own slot, and two titles with the same label still get FILE_EXISTS.
- The ordering projection (#200) and `{episode_title}` lookup are untouched: the label is
  appended after them.

Movies: unchanged renderer. Apply the shared label normalization (the `4:3` fix) in
`format_movie_filename`.

## 7. Places that must change

Backend:

1. `app/core/organizer.py`: `variant` in `ALLOWED_EPISODE_PLACEHOLDERS`,
   `format_episode_filename`, `organize_tv_episode`, `tv_organizer`'s wrapper; trailing
   ` - ` stripping; shared label normalization (also used by `format_movie_filename`).
2. The four TV organize sites (1.1 table) pass `variant=title.edition`.
   `amend_title_assignment`'s `NewTarget` gains an optional label so a completed job can be
   corrected into a version (could be phase 2).
3. `finalization_coordinator._detect_conflicts` and `_normalize_episode_code` grouping: key by
   `(normalized code, normalized label)`, so labelled versions are never deep re-matched behind
   the reviewer's back on `check_job_completion` re-entry.
4. `_apply_decision_fields`: allow clearing the label with an explicit empty string.
5. Movie `apply_review` branch: a "keep as version" decision (held, like `kept_extras`),
   excluded from `unselected_titles`, organized after the main title with its edition; reject
   duplicate editions. The same exclusion in `_hold_movie_for_always_review` and the import path
   (`_finalize_ripped_movie`).
6. API: the review batch already carries `edition`; add the movie `keep_version` action to the
   per-title review request (`routes.py` review models).
7. Contributions:
   - Fingerprint: `_may_contribute_fingerprint` refuses a labelled title; setting a label in
     review calls `correct_title_contribution` with a non-episode target, so a row enqueued at
     match time is retracted (or deleted before upload). The unlabelled title keeps
     contributing.
   - Disc layout: `_derive_assignment` sends a labelled title as `discarded` (v1), so the
     network never learns two titles for one episode.
   - TheDiscDB export: keep `season`/`episode`, send the label in `edition` (already wired),
     pending open question 5.
8. Diagnostics: include the label in the per-track lines of `build_job_detail` so bundles show
   why two tracks share an episode.

Frontend:

9. `ReviewQueue/coverage.ts`: collision key `(code, label)`; roster status for a stacked
   episode; tests in `coverage.test.ts`.
10. `ReviewQueue.tsx`: per-title label state for TV (reuse `selectedEditions`), Save/Finish gate
    reads the new collision set; movie "Keep as version" action.
11. `Inspector.tsx`: Version field and "Keep both as versions…" form; `TitleList.tsx` label
    chip; `SeasonRosterStrip.tsx` stacked marker; `ReviewReasonNotice.tsx` TV FILE_EXISTS
    actions.
12. Settings: document `{variant}` in the episode-format help text and preview.

Docs: user docs on naming formats; the bot's docs pick it up through `BOT_DOCS_INCLUDE`.

Tests: organizer naming table above (byte-identical default is the key regression test);
`_detect_conflicts` with labels; movie keep-version organize and cleanup; contribution refusal
and retraction; `coverage.test.ts`; one E2E flow through the simulator with two titles on one
episode.

## 8. Out of scope

- Detecting variants automatically (the matcher cannot tell an original from a special edition;
  a runtime gap is only used to prefill the label suggestion).
- Plex show-level TV editions (`{edition-...}` on the show folder): a different feature
  (a whole series in a second edition), and it would need a second show folder.
- Renaming files already in the library.

## 9. Recommendation

**Option C.** Per-title "Version" label set in review, stored in the existing
`DiscTitle.edition` column (no migration), filed as ` - {label}` after the episode code or
wherever the user's episode format puts `{variant}`. A labelled title is its own slot in the
roster, the auto-escalation and the library, so the plain episode keeps today's behavior. Movies
reuse the edition tag as-is, and gain "Keep as version" so more than one title survives the
Select. Labelled titles are never contributed to the fingerprint or disc networks as the episode.
Ship TV first (it is the reported case), movies second; both default to unchanged behavior.

## 10. Open questions for the maintainer

1. **Reuse `edition` or add a `variant` column?** Recommendation: reuse. A separate column
   only pays off if a TV title could ever need both a version label and a distinct edition.
2. **Separator for TV:** ` - Special Edition` (recommended, Plex-friendly) or
   ` [Special Edition]` / ` (Special Edition)`? The default matters for users who never edit
   the format.
3. **Must one title stay unlabelled?** Recommendation: no; allow `Original` + `Special Edition`
   with no plain file, as long as labels differ.
4. **Keep "Keep both" as `(v2)` too?** Today's `rename` strategy can still be offered for TV as
   a no-label fallback, or retired from the TV UI in favor of the labelled form.
5. **TheDiscDB export:** send both titles as the same episode with `edition` set, or send the
   labelled one as an extra? Needs a check against TheDiscDB's ingest (lfoust's examples) before
   implementing.
6. **Plex verification:** confirm on PMS 1.43.3+ that `Show - S01E01.mkv` and
   `Show - S01E01 - Special Edition.mkv` merge as versions rather than one hiding the other.
   Jellyfin is known to list both.
7. **Disc-network schema:** is it worth adding a `variant` assignment to the fingerprint server
   so a labelled title is shared instead of dropped as `discarded`? That is a server-repo change
   (`engram-fingerprint-server`) and could follow later.
8. **Job-level label:** include the header-level "version for every title on this disc" field
   in v1, or only multi-select?
