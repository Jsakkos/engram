# Several versions of one episode or movie, filed with a variant tag (#966)

Status: proposal, awaiting maintainer sign-off. No production code yet. Open questions
investigated 2026-12-05 (section 10); revised the same day after the PR review (normalization,
validation matrix, movie version lifecycle, contribution race, phasing).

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

TV organize sites that must stay in sync (the table in the 09-23 spec):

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
| Disc layout (`disc_contribution_queue._derive_assignment`) | A TV title with a single-episode code is sent as `episode`. Rows are keyed by `title_index`; the server (`engram-fingerprint-server`, `DiscTitleRowSchema`) does not require episodes to be unique across a disc. | Low. "Title 12 on this disc is S19E01" is true for a special edition. See 10.7. |
| TheDiscDB export | `season`/`episode` plus `edition` per title. | Low. TheDiscDB already stores several titles on one episode (1.7). |

### 1.5 Multi-episode codes

`app/core/episode_codes.py` makes one track able to claim `S01E01-E03`. The variant belongs to
the FILE, so it composes cleanly: `Show - S01E01-E03 - Special Edition.mkv`. The roster
(`coverage.ts`) counts a combined track against every episode it claims; that rule stays, with
the slot key widened as below.

### 1.6 What media servers do with two versions of one episode

Researched 2026-12-05 from the servers' own docs (sources at the end of section 10).

| Server | Two files `S01E01.mkv` + `S01E01 - Extended.mkv` in one season folder | Documented version naming for episodes |
|--------|------|------|
| Jellyfin | **Merged as versions** (docs, and tested on 12.4.0, 10.6). The shows docs: "For episodes, multiple versions are recognized when they are in the same season folder and are identified as the same episode per the standard naming scheme"; the first version in the list plays by default. | `Series Name S01E01 - Extended.mkv` (also `- 1080p`, `- 720p`). |
| Emby | Merged; the text after the last ` - ` is shown in the version picker (up to 8 versions). | `Show - S01E01 - Original Broadcast.mkv`. |
| Plex | **Not documented.** The TV naming article says optional text after the code is a matching hint, and that text in brackets is ignored. "TV Show Editions" (announced July 9, 2026, PMS 1.43.3+) are show-level only (`{edition-...}` on the show folder), so they do not fit per-episode versions. | None for episodes. |
| Kodi | Not verified (wiki unreachable). | |

Hazards in Jellyfin's parser that a label must avoid: the 3D tokens (`3D`, `hsbs`, `fsbs`,
`htab`, `ftab`, `mvc`), the extras words (`trailer`, `sample`, suffixes `-extra`, `-other`,
`-short`, `-scene`, `-trailer`), and bare resolutions (`1080p`, `480i`), which it sorts as
resolutions. Brackets, parentheses and braces are scanned for provider ids (`[tvdbid-...]`).

Movies: Plex reads `{edition-X}` off the file. Jellyfin does not understand `{edition-...}`
(tested: two such files are two separate movies, 10.6); it groups movie versions named
`<folder name> - <label>.mkv`, which users get by setting `naming_movie_file_format` to
`{title} ({year}) - {edition}`.

Conclusion: for TV the tag is ` - {label}` after the episode code, never `{edition-...}`: it is
the one form two servers document as an episode version, and Plex at worst lists both files.

### 1.7 TheDiscDB already models this, and Engram already trips on it

A query of TheDiscDB's GraphQL (2026-12-05) for "Doctor Who" returns dozens of discs where two
or three titles carry the same `season`/`episode`, told apart only by the item title (rarely by
`description`). Examples:

| Release / disc | Episode | Titles |
|----------------|---------|--------|
| Peter Davison Season One, disc 1 | S19E01 | `Castrovalva (1)` / `Castrovalva (1) - Updated Effects` |
| Peter Davison Season One, disc 5 | S19E17 | `Black Orchid (1)` 24:59 / `Black Orchid (1) - Extended Version` 27:32 |
| Tom Baker Season One, disc 2 | S12E05 | `The Ark in Space (1) - Original Effects` / `... - Updated Effects` |
| Colin Baker Season Two, disc 3 | S23E09 | `The Trial of a Time Lord: Part 9` / `... - Special Edition` |
| Jon Pertwee Season Four, disc 4 | S10E15 | `Planet of the Daleks (1) - Broadcast Version` / `... - Updated Effects` |

Movies are modelled the same way (`Kingdom of Heaven (Theatrical Cut)` and `(Director's Cut)`
both `MainMovie` on one disc), but so are language dubs (Blade Runner 2049's UHD lists five
`MainMovie` titles whose `description` is a language), and a few discs list the same playlist
twice under one name. So "two titles, one episode" in TheDiscDB is usually a version, not
always.

Consequence today: the audio matcher gives both versions the same episode (their dialogue is the
same; `try_discdb_assignment`, the low-confidence fallback, would too), `_detect_conflicts` deep
re-matches them, the tie cannot break, and the review page will not save until the reviewer
discards one or files it as an extra. Every owner of these sets hits that, not only those who
want both versions kept. `DiscDbTitleMapping.episode_title` already holds the text a label can
be prefilled from (`Castrovalva (1) - Updated Effects` gives `Updated Effects`).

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
- Reusing the column also makes the label the contributed TheDiscDB `edition` (7.7). That is
  the intended export (10.5); if TheDiscDB later asks for the label in another field, the
  exporter maps it there, and only then would a separate column be worth its cost (10.1).
- A changed label already clears a recorded conflict choice (`_apply_decision_fields`).
- Small fix needed either way: `apply_review` / `_apply_decision_fields` set the field only
  `if edition:`, so a label cannot be cleared. Treat an explicit empty string as "clear".
  Clearing is a label change like any other: it resets the recorded conflict choice (decision
  4 of the 09-23 spec) and goes through the contribution correction in 7.7, which
  re-contributes the title as its episode, so a title retracted while labelled is not lost
  to the fingerprint network once unlabelled.

Normalization (one helper, used by organizer and the slot key): strip braces, path separators
and the characters `sanitize_filename` drops; map `:` between digits to `x`
(`4:3` to `4x3`, `16:9` to `16x9`) instead of deleting it; collapse whitespace; trim trailing
`-`.

The label is normalized **once, server-side, when it is stored** (`_apply_decision_fields`, the
reassign path and `amend_title_assignment`), and the API returns the stored form. Everything
after that compares stored values, so the frontend needs no port of the normalizer and the
roster, the auto-escalation and the organizer cannot disagree about whether two labels are
the same (`Cut {A}` and `Cut A` normalize to one label and collide everywhere, not only in
the library). The slot key is `(normalized code, casefold(label))`. Case is kept for the
filename but never distinguishes two versions: Windows and macOS would treat
`... - Special Edition.mkv` and `... - special edition.mkv` as one file, Linux as two, so the
library check (`_existing_media`) compares the label part of a TV stem case-insensitively too
(section 6).

Validation, per `(job, episode code)`, enforced by the backend and mirrored by the Save gate:

| Titles on the episode | Allowed |
|-----------------------|---------|
| one, any label | yes (a lone labelled title is filed with its label) |
| several, at most one with an empty label, the rest with distinct labels | yes |
| several, two or more with an empty label | no: `duplicate`, as today |
| several, two with the same label after normalization and casefold | no: `duplicate` |
| a label refused by the section 6 guardrails | no, with the reason |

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

"Keep both as versions…" opens a mini form, one row per claiming title. Prefill, in order:
the suffix TheDiscDB gives each title (1.7: text after the base episode title, `Updated
Effects`, `Extended Version`, `Original Effects`); else empty. A title TheDiscDB lists with no
suffix is left unlabelled. Runtime is not used to guess a label (a wrong prefill is easy to
accept by mistake); the form shows each title's runtime and the difference (`+7:43`) as a hint
instead. The validation matrix in section 3 applies: at most one row empty, the rest distinct:

```
 Keep both versions of S01E01
   #02  44:58   Version [              ]   (left empty = the plain episode file)
   #07  52:41   Version [ Special Edition ]
                                        [ Cancel ]  [ Keep both ]
```

Roster strip: a cell holding one unlabelled title plus labelled ones reads as `assigned` with a
small stacked marker (for example `E01 ×2`), not red. Red `duplicate` remains for two titles in
the same `(episode, label)` slot. TitleList shows the label as a chip after the episode code.

Bulk: a "Set version…" action on the title list's existing multi-select (checkboxes with
shift-range, `bulkSelectedIds` in `ReviewQueue.tsx`), for a run of special-edition titles. No
job-level field (10.8).

When TheDiscDB (or the disc network) says two titles share an episode and gives them distinct
suffixes, the review opens with those labels already filled in, so the Doctor Who case is
"check and press Finish". It is a prefill only: nothing is filed as a version without a person
confirming it, because TheDiscDB duplicates are sometimes language dubs or repeated playlists.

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

A held version reuses the held-extra state (`is_extra` stays false; a `keep_version` marker in
the title's review decision plays the role `kept_extras` plays), so there is no new
`JobState` or `TitleState`. Its lifecycle:

- **Undo** releases the hold; the title is back to an ordinary candidate.
- **Discard** on a held version releases the hold and deletes its rip, like Discard today.
- **Select** on a held version makes it the main title; the previous main title is not held
  unless the user holds it, so it is deleted like any unselected rip.
- **Select** on another title organizes the main title and every held version; held versions
  are never in `unselected_titles`, so nothing held is deleted.
- **`always_review`** (`_hold_movie_for_always_review`, #937) and **imports** both end in
  `_finalize_ripped_movie` and the same review page, so they follow the same rules; the only
  code change there is excluding held versions wherever the non-held rips are listed.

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
- An empty `{variant}` inside ` - {variant}` in a user format leaves a dangling ` - `. That is
  already handled: #972 and #974 made `_strip_empty_name_groups` drop a ` - ` left at the end
  or in the middle of a name.
- An empty `[{variant}]` leaves `[]`, which is **not** handled: the helper strips `()` and the
  `{..-}` / `[..-]` provider tags, and its `[...]` pattern needs a `-` before `]`. Stripping an
  empty `[]` (and `{}`) is new work in 7.1, with tests.
- `_existing_media` / `resolve_conflict`: the label is part of the stem, so a labelled file is
  its own slot, and two titles with the same label still get FILE_EXISTS. One change: for TV
  the stem comparison ignores case (section 3), so a library on Linux cannot hold two
  versions that differ only in case.
- The ordering projection (#200) and `{episode_title}` lookup are untouched: the label is
  appended after them. Jellyfin 12.4 merges versions with the label before or after an
  episode title (10.6), so the end of the stem is fine.
- Label guardrails (review-time validation, not silent rewriting): refuse a label that is a
  Jellyfin 3D token, an extras word (`trailer`, `sample`, `extra`, `other`, `short`, `scene`)
  or a bare resolution, with a message saying why; such a label would make the file an extra or
  a 3D version on Jellyfin (confirmed: `S01E08 - Trailer.mkv` became a trailer, 10.6).

Movies: unchanged renderer. Apply the shared label normalization (the `4:3` fix) and the
trailing ` - ` stripping in `format_movie_filename` (10.9).

## 7. Places that must change

Backend:

1. `app/core/organizer.py`: `variant` in `ALLOWED_EPISODE_PLACEHOLDERS`,
   `format_episode_filename`, `organize_tv_episode`, `tv_organizer`'s wrapper; stripping an
   empty `[]` / `{}` group (new; the ` - ` case landed in #972/#974), with tests; shared label
   normalization (also used by `format_movie_filename`); case-insensitive TV stem comparison
   in `_existing_media`.
2. The four TV organize sites (1.1 table) pass `variant=title.edition`.
   `amend_title_assignment`'s `NewTarget` gains an optional label in v1, so a user who
   mislabels a version (or files one as the plain episode) can fix it after the job completes.
   The amend path already moves the file and corrects contributions; the label only changes
   the target name and the slot it is checked against.
3. `finalization_coordinator._detect_conflicts` and `_normalize_episode_code` grouping: key by
   `(normalized code, normalized label)`, so labelled versions are never deep re-matched behind
   the reviewer's back on `check_job_completion` re-entry. The same key applies to every other
   place that groups titles by episode code: roster coverage (`get_season_roster` in `routes.py`,
   `coverage.ts` on the frontend). Any new or changed `matched_episode` reader must be
   classified in `tests/unit/test_matched_episode_consumers.py`, which fails until it is.
4. `_apply_decision_fields`: allow clearing the label with an explicit empty string (it
   ignores a falsy `edition` today; `JobManager`'s reassign path already treats `""` as a value).
5. Movie `apply_review` branch: a "keep as version" decision (held, like `kept_extras`),
   excluded from `unselected_titles`, organized after the main title with its edition; reject
   duplicate editions. The same exclusion in `_hold_movie_for_always_review` and the import path
   (`_finalize_ripped_movie`).
6. API: the review batch already carries `edition`; add the movie `keep_version` action to the
   per-title review request (`routes.py` review models).
7. Contributions:
   - Fingerprint: `_may_contribute_fingerprint` refuses a labelled title; setting a label in
     review calls `correct_title_contribution` with a non-episode target. That service
     already covers a row that uploaded (`upload_status == "success"`: it queues a
     `FingerprintRetraction`, then drops the row), so a version labelled after its upload is
     retracted, not left on the network as the plain episode. Clearing a label calls it with
     the episode target, which re-contributes. The unlabelled title keeps contributing.
   - Race: enqueue happens at match time and the uploader runs concurrently with the review
     request, so a row can be mid-upload when the label is set. Today the service deletes any
     row not yet marked `success` without a retraction; if the upload lands a moment later,
     the fingerprint stays on the network. Fix in the service, not per caller: queue a
     retraction for every row except one the uploader has never picked up (claim the row
     with a status update in the same transaction, so the uploader skips it), and rely on
     the server treating a retraction of an unknown fingerprint as a no-op. The same race
     affects today's reassignments, so the fix is worth having on its own.
   - Disc layout: unchanged. A labelled title is still sent as `episode` (10.7).
   - TheDiscDB export: unchanged: `season`/`episode` plus the label in `edition` (10.5).
8. Diagnostics: include the label in the per-track lines of `build_job_detail` so bundles show
   why two tracks share an episode.
9. TheDiscDB prefill: a helper that derives a label from `DiscDbTitleMapping.episode_title`
   for titles whose mapping shares `(season, episodes)` with another mapping on the disc (strip
   the shared base title and a leading ` - `), exposed on the review payload as a suggestion.
   Persisted mappings already carry `episode_title`, so no schema change.

Frontend:

10. `ReviewQueue/coverage.ts`: collision key `(code, label)`; roster status for a stacked
    episode; tests in `coverage.test.ts`.
11. `ReviewQueue.tsx`: per-title label state for TV (reuse `selectedEditions`), Save/Finish gate
    reads the new collision set; movie "Keep as version" action.
12. `Inspector.tsx`: Version field and "Keep both as versions…" form; `TitleList.tsx` label
    chip; `SeasonRosterStrip.tsx` stacked marker; `ReviewReasonNotice.tsx` TV FILE_EXISTS
    actions.
13. Settings: document `{variant}` in the episode-format help text and preview.

Docs: user docs on naming formats; the bot's docs pick it up through `BOT_DOCS_INCLUDE`.

Tests: organizer naming table above (byte-identical default is the key regression test);
`_detect_conflicts` with labels; movie keep-version organize and cleanup; contribution refusal
and retraction; `coverage.test.ts`; one E2E flow through the simulator with two titles on one
episode.

## 8. Out of scope

- Filing variants without a person (the matcher cannot tell an original from a special edition,
  and TheDiscDB duplicates are sometimes dubs or repeated playlists; TheDiscDB suffixes and a
  runtime gap only prefill the review). Auto-applying an exact-hash TheDiscDB label set is a
  possible follow-up once the prefill has been seen on real discs.
- Plex show-level TV editions (`{edition-...}` on the show folder): a different feature
  (a whole series in a second edition), and it would need a second show folder.
- Renaming files already in the library.

## 9. Recommendation

**Option C.** Per-title "Version" label set in review, stored in the existing
`DiscTitle.edition` column (no migration), filed as ` - {label}` after the episode code or
wherever the user's episode format puts `{variant}`. A labelled title is its own slot in the
roster, the auto-escalation and the library, so the plain episode keeps today's behavior.
When TheDiscDB names the versions, the review opens with the labels prefilled. Movies reuse the
edition tag as-is and gain "Keep as version" so more than one title survives the Select.
Labelled titles are kept out of the fingerprint network; the disc layout and TheDiscDB export
send them as the episode they are. Ship TV first (the reported case, and it unblocks every
Doctor Who owner, 1.7), movies second; both default to unchanged behavior.

Implementation phasing, so follow-up PRs can reference it:

1. Organizer: label normalization, `{variant}` placeholder, empty `[]` stripping,
   case-insensitive TV slot check (7.1). No behavior change without a label.
2. TV review: Version field, collision key, validation matrix, "Keep both" form, roster
   marker, TV FILE_EXISTS notice, amend with a label (7.2 to 7.4, 7.10 to 7.12).
3. Contributions: fingerprint refusal and the race-safe correction (7.7).
4. Movies: "Keep as version" and its lifecycle (7.5, 7.6).
5. TheDiscDB prefill and diagnostics (7.8, 7.9), once real discs have been seen.

## 10. Open questions: findings and recommendations

Investigated 2026-12-05. Each item ends with a recommendation. Item 6 was tested on Jellyfin;
item 5 is a question to TheDiscDB that does not block anything; item 9 came out of the test.

### 10.1 Reuse `edition`, or add a `variant` column?

Findings: `DiscTitle.edition` is written only by a person in review (`_apply_decision_fields`,
`JobManager`'s reassign path, `ReassignRequest.edition`). Nothing automatic writes it, and no TV
code reads it, so on TV jobs it is always empty today: reusing it changes no existing data. Its
readers already suit a version label: the dashboard track grid (`TrackGrid.tsx`) and the history
detail panel (`HistoryPage.tsx`) render it as a badge for any title, and the TheDiscDB export
sends it. A second column would need its own API field, adapter, two badges and an export field
for the same idea.

**Recommendation: reuse `edition`.** Call it "Version" in the TV UI and keep "Edition" for
movies. A separate column only pays off if one title needed a version label and an edition at
once, which no disc in the TheDiscDB sample does. This depends on 10.5: reuse means the label
is exported as `edition`, which is the recommendation there. If TheDiscDB asks for the label
elsewhere, the exporter maps it, and only an answer of "send the version as an extra" would
reopen this question.

### 10.2 Separator for TV

Findings (1.6): ` - Label` is the only form Jellyfin and Emby document as an episode version
(`S01E01 - Extended.mkv`, `S01E01 - Original Broadcast.mkv`). `[Label]` is ignored by Plex but
documented as a version by neither (Jellyfin 12.4 did merge it in the test, 10.6); `(Label)` is
documented by none, and Jellyfin scans brackets and parentheses for provider ids. ` - Label` is
also what TheDiscDB's titles use (`Castrovalva (1) - Updated Effects`).

**Recommendation: ` - Label`, appended, with the review-time guardrails in section 6.** Users
who prefer brackets can place `[{variant}]` in their episode format; the empty group is stripped
when there is no label.

### 10.3 Must one title stay unlabelled?

Findings: TheDiscDB shows both patterns. Some sets list `Castrovalva (1)` beside
`Castrovalva (1) - Updated Effects`; others label both (`- Original Effects` / `- Updated
Effects`, `- Broadcast Version` / `- Updated Effects`). In the Jellyfin test (10.6) the
unlabelled file was the default version; with both labelled, the alphabetically first was. A
server that does not merge versions shows both files either way.

**Recommendation: no requirement.** Allow all versions to be labelled; at most one may be
unlabelled, and the labels must be distinct (validation matrix, section 3).
The prefill follows TheDiscDB: a title it lists without a suffix stays unlabelled, so the plain
`S01E01.mkv` is the broadcast version whenever the disc data says so.

### 10.4 Keep `(v2)` for TV?

Findings: TV `rename` (`S01E01 (v2).mkv`) is reachable only through the API today; the 09-23
spec left TV conflict UI out of scope. No server documents `(v2)` as a version; Jellyfin scans
parentheses for ids, and Plex treats unbracketed text as a matching hint. `v2` also tells a
viewer nothing.

**Recommendation: do not expose `(v2)` in the TV UI.** "Keep both" always asks for a label. Keep
the API value for compatibility. (Movie `rename` is unchanged; it is the movie conflict default
and outside #966.)

### 10.5 TheDiscDB export

Findings (1.7): TheDiscDB's own data stores several titles on one episode as type `Episode`
with the same season and episode, told apart by the item title and occasionally `description`.
Engram's export row per title carries `season`, `episode`, `edition` and `extra_description`,
but no item-title field, so the label can only travel in `edition`. The maintainer's
understanding (2026-12-05) is that TheDiscDB's Engram import does not use `edition`.

**Recommendation: export both titles as the same episode with the label in `edition`** (no
exporter change), and ask TheDiscDB's maintainer to map it. Sending the labelled title as an
extra instead would contradict what TheDiscDB already records for these discs. If the import
ignores `edition`, the cost is that a contributed disc arrives with two unlabelled titles on one
episode, which a TheDiscDB editor can name; nothing is wrong, only less complete. This does not
block the Engram work. Draft question:

> Engram's disc export can now carry two titles assigned to the same episode (for example the
> broadcast and "Updated Effects" versions on the Doctor Who Blu-rays, which TheDiscDB already
> lists this way). Each title row has `season`, `episode` and an `edition` string holding the
> version name ("Updated Effects"). Does the Engram import accept two titles with the same
> season and episode, and could `edition` be stored as the item title suffix or `description`?
> If you would rather receive it in another field, which one?

### 10.6 Media-server verification

Plex: documents nothing about two files with one `SxxEyy`; its forum (2022) said editions were
movie-only, and the 2026 TV editions are show-level only. Worst case is benign: Plex lists both
files under the episode. No Plex server is available to test, so Plex stays documented as
"lists both, may merge" and does not drive the design.

**Jellyfin: tested 2026-12-05 on Jellyfin 12.4.0** (`jellyfin/jellyfin:latest`), in a
throwaway container with its own config and metadata fetchers off, deleted afterwards. The
grouping was read from the instance's database (`BaseItems.PrimaryVersionId` and each primary's
`LocalAlternateVersions`). The test files (18 clips, filename on screen, README) are generated
under the gitignored `artifacts/jellyfin-variant-test/`.

| Case | Files | Result |
|------|-------|--------|
| E01 | `S01E01` + `S01E01 - Updated Effects` | **Merged**; plain file is the primary (default) version. |
| E02 | `S01E02 - Pilot` + `S01E02 - Pilot - Extended` (label after an episode title) | **Merged**; plain is primary. |
| E03 | `S01E03 - Original Effects` + `S01E03 - Updated Effects` (no plain file) | **Merged**; `Original Effects` is primary (the alphabetically first). |
| E04 | `S01E04` + `S01E04 [Special Edition]` | **Merged**; plain is primary. |
| E05 | `S01E05 - Rose` + `S01E05 - Special Edition - Rose` (label before the title) | **Merged**. |
| E06-07 | `S01E06-E07` + `S01E06-E07 - Special Edition` | **Merged** (episode 6, range kept). |
| E08 | `S01E08` + `S01E08 - Trailer` | **Not a version**: the second file became a `Trailer` extra. |
| Movie | `Variant Movie (2001) - Widescreen` + `- Fullscreen` | **Merged** into one movie. |
| Movie | `Edition Movie (2002) {edition-Widescreen}` + `{edition-Fullscreen}` | **Two separate movies**, both titled "Edition Movie". |

Conclusions:

- The TV design works on Jellyfin as proposed: the label's position relative to an episode
  title does not matter, so the auto-append stays at the end of the stem (section 6).
- The unlabelled file is the default version, which supports 10.3's prefill rule.
- The extras-word guardrail is needed (section 6).
- **New finding, movies:** Engram's movie default (blank `naming_movie_file_format`, which
  appends `{edition-X}`) produces separate movies on Jellyfin. That already affects anyone who
  files two editions today, and it would affect #966's 4:3 / 16:9 case. See 10.9.

### 10.7 Disc-network schema

Findings: the server keys disc rows by `title_index`; nothing in `DiscTitleRowSchema`, the
canonical form or the digest requires episodes to be unique on a disc. An unknown field such as
`variant` would be stripped by the schema and left out of the digest, so it would be silently
dropped, not rejected. Sending a labelled title as `episode` is true ("title 12 on this disc is
S19E01"), and the next owner of that disc reaches the same review whether the second title comes
back as `episode` or is matched by audio: the prefill and label are what help them, and
TheDiscDB already provides the label text.

**Recommendation: no server change.** Send labelled titles as `episode` (reverting the earlier
draft's `discarded`, which would throw away a true assignment). Keep them out of the
fingerprint network, which stores one audio fingerprint per episode; an extended cut there
would raise poison-check conflicts against the broadcast cut. Revisit a `variant` field only if
the disc network becomes a source of labels for discs TheDiscDB lacks.

### 10.8 Job-level label

Findings: the review page already has bulk multi-select with shift-range
(`bulkSelectedIds`). The Doctor Who sets interleave plain and labelled titles on one disc
(Castrovalva: titles 11/12, 13/14, ...), so "one label for every title on this disc" is wrong
for the reported case, and TheDiscDB prefill covers it better.

**Recommendation: no job-level field.** Add "Set version…" to the existing bulk actions.

### Sources

- Jellyfin shows: https://jellyfin.org/docs/general/server/media/shows/
- Jellyfin movies: https://jellyfin.org/docs/general/server/media/movies/
- Jellyfin identifiers: https://jellyfin.org/docs/general/server/metadata/identifiers
- Jellyfin discussion: https://github.com/jellyfin/jellyfin/discussions/7900
- Jellyfin forum, Doctor Who alternate presentations:
  https://forum.jellyfin.org/t-doctor-who-1963-how-to-organize-alternate-episode-presentations
- Emby TV naming: https://emby.media/support/articles/TV-Naming.html
- Plex TV naming: https://support.plex.tv/articles/naming-and-organizing-your-tv-show-files/
- Plex forum, multiple versions of TV episodes: https://forums.plex.tv/t/multiple-versions-tv-episodes/824731
- Plex TV Show Editions announcement: https://forums.plex.tv/t/tv-show-editions-release/940424
- TheDiscDB GraphQL (`https://thediscdb.com/graphql/`), `mediaItems` titled "Doctor Who",
  "Kingdom of Heaven", "Blade Runner", queried 2026-12-05.
- `engram-fingerprint-server` `src/schemas.ts`, `src/disc_canonical_form.ts` at `ffe16b0`.

### 10.9 Movie edition naming on Jellyfin (from the test)

Findings: with the default (blank) movie filename format, an edition is appended as Plex's
`{edition-X}`. Jellyfin 12.4 does not read that tag, so two editions of one movie show as two
separate "Edition Movie" entries. ` - X` merges on Jellyfin, but Plex reads a plain ` - X` only
as part of the title, not as an edition.

That workaround is broken today: `format_movie_filename("{title} ({year}) - {edition}", ...)`
returns `Variant Movie (2001) -` for a movie with no edition (checked against the current code),
because `_strip_empty_name_groups` only removes empty `()`, `{..-}` and `[..-]` groups. The
trailing ` - ` fix section 6 needs for `{variant}` fixes this too.

**Recommendation:** do not change the default inside #966; it would rename files for Plex users.
Make the trailing ` - ` fix shared by the episode and movie formatters, then have the user docs
and the Settings help text say: Jellyfin users who keep several editions set the movie filename
format to `{title} ({year}) - {edition}`. A media-server preset (Plex / Jellyfin) for naming
formats is a reasonable separate issue.
