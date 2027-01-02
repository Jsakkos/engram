# TheTVDB DVD order (#1005, part 3)

Status: proposal, nothing built. Needs a decision before implementation.

## The case

`SHARK_WEEK_20TH_ANNIVERSARY_D1` (4 titles) follows TheTVDB's DVD order. What the catalogues
list for the show, read from their public pages on 2027-01-01:

| Catalogue | Seasons |
|---|---|
| TMDB (15871) | 1 to 39, named by year (Season 20 is "2007"), plus specials |
| TheTVDB official (125051) | 1988 to 2026, plus specials |
| TheTVDB DVD | "Season 1" (14 episodes that aired 1998 to 2006) and "Season 2007" (6 episodes) |

Consequences:

- The existing switch to TheTVDB cannot work for this show. It asks TheTVDB for TMDB's season
  number, and no season from 1 to 39 exists there. The PR for #1005 makes the message say so.
- DVD "Season 1" spans nine broadcast years, so a DVD season is not a TMDB or official season
  under another number. Any mapping has to work across seasons.
- TheTVDB's DVD data is partial: 477 of the show's episodes have no DVD number, and
  "Season 1" lists two episodes as E11 and none as E12.

## What the API offers

The v4 API documents `GET /series/{id}/episodes/{season-type}` with `dvd` as a season type, on the
endpoint Engram already calls with `official`. Not verified with a live key: that the free tier
serves `dvd` for this show, and that an episode keeps its id across season types. TheTVDB data on
screen needs the attribution link we already show.

## Options

**A. Output projection (like TMDB's DVD groups, #200).** `matched_episode` stays TMDB. A crosswalk
pairs TheTVDB's DVD list with TMDB episodes of every season (title first, then air date plus
runtime, as `build_crosswalk` does within one season) and the organizer files under the DVD number.
Matching, references, history and contributions do not change. An episode that does not pair, or a
DVD number held twice, keeps its aired number and is listed in review.

**B. Its own namespace (`tvdb_dvd`).** Codes, rosters, references and filenames are all DVD-numbered.
Subtitle providers number by broadcast order, so every reference would have to be fetched under
its aired number and renamed through a cross-season crosswalk, into a third kind of reference folder.
Every `tvdb` check (about 15 sites) and every contribution boundary needs a decision. It can name
episodes TMDB lacks, which A cannot.

**C. A plus a DVD-grouped picker.** Review gains a "TheTVDB DVD" season list. Picking an entry
assigns the TMDB episode it pairs with, and A files it under the DVD number. Entries without a pair
are shown disabled.

## Recommendation: C, in two steps

Without references the matcher has nothing to do, so the reporter's need is to *find* the four
episodes in one list and *file* them under DVD numbers. That is C. B's extra cost goes into
DVD-numbered matching, which this disc cannot use anyway.

1. Projection (A): client season type, cross-season crosswalk, ordering option, organizer seam,
   tests. Medium: about 6 backend files.
2. Picker: roster endpoint parameter and the review season list. Small to medium. Needs a mockup.

B is large: roughly the original TheTVDB namespace work again, minus the client.

## Questions

1. Build C, only A, or leave DVD order out?
2. Should DVD order be offered only when TheTVDB lists DVD numbers for the disc's episodes?
   Proposed: yes, per show only, never as a global default.
3. Separately, should the existing TheTVDB switch pair seasons by air date, so shows numbered by year
   can use official order too? The crosswalk in step 1 would make this a small addition.
