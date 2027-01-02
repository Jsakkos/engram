# Two different films on one disc (#1012)

Status: approved 2027-01-02 and built as described here.

## Problem

A `DiscJob` has one film (`tmdb_id`, `detected_title`, `tmdb_year`). Everything else on a movie disc
is a cut of that film or an extra. The reported disc holds *Atlantis: The Lost Empire* and
*Atlantis: Milo's Return*.

| Title | Length | Chapters | TMDB film | TMDB runtime |
|---|---|---|---|---|
| 18 | 95.7 min | 19 | The Lost Empire (10865) | 95 min |
| 15 | 80.4 min | 10 | Milo's Return (8965) | **70 min** |

MakeMKV's disc name gives both: `Atlantis: The Lost Empire, Atlantis: Milo's Return`.

## What happens today

Worse than the issue says. The pre-rip message is "please select correct version", but after the rip
`select_movie_main_feature` knows the film runs 95 minutes and drops every title more than 10 minutes
shorter. Run on these two lengths it returns feature 18, extra 15, **no review**. Then
`extras_policy` decides what happens to the second film:

* `skip` (the reporter's setting): never filed. With the default cleanup (`on_success`) its rip is
  deleted with staging.
* `keep` (the default): `The Lost Empire (2001)/Extras/Extra 1.mkv`.
* `ask`: an extra you can keep or discard, nothing else.

Under `skip`, a second film below the 80 minute feature floor is not even ripped. Many
direct-to-video sequels are that short.

So a review button alone does not fix the issue: the disc never reaches review. Detection has to hold
it. (This comes from reading and running the code. The bundle ends mid-rip, so the reporter's own end
state is not confirmed.)

Two more traps in the current review:

* Select deletes every other rip, including the second film.
* Keep as version files the second film under the first film's name, with an edition tag.

## Approaches

**A. Per-title film, chosen in review.** A title can carry its own film. Filing uses it.
Small, works for every disc that reaches review, and survives a restart.

**B. Detect from the disc name, hold, and pre-fill A.** Needed for the disc to reach review.

**C. Split the disc into two jobs.** Rejected. A job owns the drive, the staging folder, the backup,
the content hash and the cleanup. Two jobs on one rip would need shared ownership of all five: the
first to finish would delete the other's files, the disc would be contributed twice, and
`import_guard` blocks a path that another job in progress owns. It would give cleaner History rows
and notifications, which A gets with a few lines.

**Recommended: A and B together, always confirmed by a person.** No automatic filing: TMDB is 10
minutes wrong about the second film on the one disc we have, so runtimes cannot prove the match.

## Design

### Storage

Three nullable columns on `DiscTitle`: `film_title`, `film_year`, `film_tmdb_id`. `film_title` NULL
means "the job's film", so every existing row keeps its meaning. Columns, not a `match_details`
marker, because several paths overwrite `match_details`. One helper, `film_for(job, title)`, returns
title, year, id and whether the name is canonical; every movie organize call reads it, and a
call-site test enforces that, as for variants.

### Detection (at identify, before any title is skipped)

Pure logic in `app/core/double_feature.py`; the TMDB calls stay in the coordinator.

1. Stop unless the job is a movie with a TMDB id, TheDiscDB names no main movie, and the whole disc
   name is not itself the film's name (*Crouching Tiger, Hidden Dragon*).
2. Split the name on `, `, ` / `, ` + ` and ` & `. Every part must match a TMDB movie closely by name.
   The films must be distinct and one must be the job's. Otherwise stop, as today.
3. Candidate titles are the feature-length ones. If there are fewer than there are films, add the
   longest titles of 40 minutes or more.
4. Same number of titles and films: pair them in order of length. Here, 95.7 with 95 and 80.4 with
   70. If another pairing is nearly as good (within 10 minutes in total), pre-fill nothing.
5. Save the film on each title that is not the job's. Those titles are never skipped as extras.
6. After the rip, hold the disc: "This disc's name lists 2 films: ... Check each title, then file them."

Different counts, for example two cuts of film one plus film two: hold and name the films, no pre-fill.
A disc where only one of the candidates was ripped is held too.

### Review

Each card says which film it files as. **Different movie** opens the TMDB search used by Re-identify.
**Same movie** undoes it.

* `PUT /api/jobs/{id}/titles/{title_id}/film` sets the film and `DELETE` clears it. Neither moves a file.
* A card with its own film files alone with its own button. The job stays in review, as
  Keep as version does today.
* Select on the job's film files any other films first, then finishes the job as today. The button
  reads **File both films**. Titles that carry another film are never deleted.
* If a film is already in the library, that card shows the existing Replace / Keep both / Discard
  notice. Nothing after it is filed until it is answered.
* If the job's own film was discarded, filing the last other film finishes the job.

With `always_review` on, a ripped feature-length title that the runtime rule called an extra is held
even under `skip`, so **Different movie** can reach it on discs whose name says nothing.

### What it means elsewhere

| Area | Behaviour |
|---|---|
| Extras | Stay with the job's film. Nothing on the disc says whose they are. |
| Kept versions | Keep as version uses the title's own film. `is_kept_movie_version` is unchanged: a second film is not a version. |
| Conflicts | Two films are two folders, so they never collide. Two cuts of film two need an edition tag, as today. |
| History | One row per disc, `The Lost Empire + 1 more film`. The detail panel names the film per track. |
| Discord | `{{title}}` lists the films. `{{path}}` stays the job's film. |
| TheDiscDB export | The second film goes out without a title type. Calling it `MainMovie` under film one's id would publish it as a cut of film one. |
| Disc-layout network | The second film is sent as `discarded`, like a kept version. The payload has one id per disc. |
| Episode fingerprints | Not affected, TV only. |
| Re-identify | Changes the job's film only. If that is now also a title's film, the title's own is cleared. |
| Restart | The job waits in review and the columns are in the database. A film already filed stays filed. |
| Imports | The review action works. Detection does not: an import has no disc name. |

### Theatrical and extended cuts

Unchanged. Detection needs two different TMDB films in the disc name, which two cuts do not have. With
no film set on any title, every path reads the job's film as it does now. Regression tests cover both.

### Scrambled discs (#1039)

Detection runs before `_settle_movie_playlists`. Titles that carry a film are left out of its list, and
picking a playlist does not skip them. A disc with four or more scrambled orders, or more than 10
feature-length titles, is held before the rip exactly as now, with nothing pre-filled.

## Not covered

* Discs whose name lists one film and whose titles differ by more than 10 minutes, unless
  `always_review` is on. The TMDB collection could catch some, but a strict runtime match would have
  missed this very disc and a loose one would stop discs with long documentaries.
* Discs with no usable identity for the first film, which still ask for a name first.
* Giving an extra to the second film.

## Size

Medium: about 450 lines of code and 400 of tests, one migration, one PR with four commits.

1. Columns, `film_for`, and every organize call reading it.
2. The film endpoint, filing, conflicts, and Select's cleanup.
3. Detection, the hold, and the pre-rip skip exemption.
4. Review page, History, Discord, exports, docs and changelog.

It touches `ReviewQueue.tsx` and `finalization_coordinator.py`, as do #1032 and #1010. New UI goes in
its own component to keep that overlap small.
