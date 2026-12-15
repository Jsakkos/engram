# Episode and movie variants (#966)

Date: 2026-12-14. Issues: #966 (feature), #975 (commentary / alternate-cut remainder), #973
(multi-part episodes; out of scope, but this work is its manual stopgap).

## Intent

A disc can hold two real versions of one thing: a Doctor Who special edition beside the
broadcast cut, a commentary cut of a Game of Thrones episode (#975), a 4:3 and a 16:9 copy
of a film. Engram assumes one title per episode and one feature per movie, so the review page
calls the second copy a conflict and the user has to throw one away. The user wants to keep
both, each filed with a version label in its name, so Plex/Jellyfin list them as versions of
one item.

## Goals

- The review page lets two or more TV titles share an episode when the user gives each extra
  copy its own **variant label**. Same episode + same label (blank counts as one label) is
  still a conflict.
- A labelled TV title is filed as `<normal episode stem> - <label>.<ext>`, e.g.
  `Doctor Who - S01E01 - Special Edition.mkv`.
- A movie review can file one or more extra **versions** of the feature beside the selected
  one, each with an edition label, using the existing movie edition tag
  (`Movie (2001) {edition-4x3}.mkv` under the default formats).
- **Default behaviour is byte-identical** for anyone who never labels a variant: no config
  field, no migration, no change to any name that has no label.

## Non-goals

- Automatic detection of commentary cuts or alternate versions (#975 option 1). The matcher
  still flags the pair as a collision; the user decides.
- Multi-part episode detection (#973). A user can label halves `pt1` / `pt2` by hand, which
  yields `Show - S06E01 - pt1.mkv`, the Plex stacking form; nothing detects or groups them.
- Movie versions for titles that are not ripped yet. "Keep as version" needs the file.
- A global variant template in Settings. The issue offered it as one option; a per-title
  label covers every case in the issue and needs no three-way config sync.

## Anti-goals

- Silently filing two titles to one path (the second overwriting or `(v2)`-ing the first)
  because a label made the review page stop complaining.
- Publishing a half-episode or a second copy to the shared networks as if it were the
  canonical episode/feature.

## Approaches considered

1. **Reuse `DiscTitle.edition` as the variant label (chosen).** The column exists on every
   title, review decisions already carry `edition` for every content type
   (`_apply_decision_fields`, `apply_review_batch`), a changed edition already clears a stale
   conflict choice, and the TheDiscDB export already writes `edition` per title. TV titles
   never carry an edition today, so "TV title with an edition" is an unambiguous variant
   marker and existing jobs are untouched. No migration.
2. New `variant_label` column. Same behaviour with a migration and a reconciler entry, and a
   second field that means the same thing as `edition` for movies. Rejected: more surface,
   no gain.
3. Settings-level variant template (`{variant}` placeholder in the episode format). Needs the
   config three-way sync and still needs a per-title value to fill it. Rejected for now; it
   can layer on top of approach 1 later.

## Design

### Naming (`organizer.organize_tv_episode`)

New keyword `variant: str | None`. When it sanitizes to a non-empty string the stem becomes
`f"{ep_stem} - {variant}"`. Sanitizing: `sanitize_filename`, braces removed, whitespace
collapsed. Blank/None leaves the name byte-identical. `TVOrganizer.organize` forwards it.

Conflict-per-slot (`_existing_media`) needs no change: the slot is the stem without its
container, so `S01E01 - Special Edition` and `S01E01` are different slots, and two titles with
the same label still collide (FILE_EXISTS -> review, today's safety net).

Every TV organize site passes `variant=title.edition`: the three in `finalization_coordinator`
(`check_job_completion`'s organize loop via its captured fields, `_finalize_tv_if_resolved`,
`process_matched_titles`) and the post-completion amend in `job_manager`.

### Review decisions

`_apply_decision_fields` gains one rule: for TV an explicit empty `edition` clears the label
(so a user can undo "keep as variant"). Movies keep today's "empty means unchanged".

### Roster coverage

`GET .../roster` (`routes.get_season_roster`) and the frontend `computeCoverage` /
`collidingCodes` bucket claimants by `(episode, label)`. An episode is `duplicate` only when
two titles share a bucket; otherwise every claimant is listed and the episode is `assigned`.

### Review page (TV)

- The Inspector gets a **Variant label** field (free text, datalist suggestions: Special
  Edition, Commentary, Extended, pt1, pt2) for the selected title.
- The conflict banner says the fix: pick a different episode, discard one, or give one a
  variant label.
- Saving sends `edition` for every title whose label is set or was cleared.

### Review page (movies)

- New endpoint `POST /api/jobs/{id}/review/keep-version` `{title_id, edition}` ->
  `FinalizationCoordinator.keep_movie_version`. Requires REVIEW_NEEDED, a movie job, a
  ripped title that is not the unselected leftover of a previous Select, and a non-empty
  edition. It files that one title through `organize_movie` with its edition, no extras swept
  (`move_extras=False`, `extra_files=[]`), the configured conflict default, and no
  "edition already in the title" suppression. On success the title is COMPLETED and marked
  `kept_version` in `match_details`; the job stays in review. FILE_EXISTS or any failure is a
  400 with the reason.
- The Select that finishes the job no longer deletes COMPLETED titles (the kept versions).
- The movie card shows a **Keep as version** button beside Select, enabled once an edition is
  typed.

### Shared networks

- **TheDiscDB export**: unchanged for TV (each copy exports as `Episode` with its `edition`).
  A kept movie version exports as `MainMovie` with its edition instead of untyped.
- **Disc-layout contribution** (`disc_contribution_queue._derive_assignment`): a TV title
  with a variant label, and a kept movie version, are sent as `discarded`. The network has no
  label field, so a second "episode 1" row would make every later reader of that disc see a
  collision, and a `pt1` half is not the episode. The unlabelled copy still contributes.
- **Per-track fingerprint contribution** runs at match time, before any label exists, and is
  left alone: a special edition or commentary cut carries that episode's audio, and the
  network already holds many fingerprints per episode. A `pt1`/`pt2` half contributes a
  partial fingerprint; accepted for the stopgap and noted for #973.

### `matched_episode` consumers

A variant keeps an ordinary `matched_episode`; no new parser is added, so
`test_matched_episode_consumers.py` is unaffected.

## Left to the builder

Exact UI copy and placement inside the existing Inspector / movie card, label length cap
(64 characters, trimmed), and test layout.
