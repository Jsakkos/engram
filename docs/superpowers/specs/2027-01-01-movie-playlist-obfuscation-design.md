# Movie playlist obfuscation (#1009)

Status: approved 2027-01-01 with approach A, and implemented. See "As built" for what differs.

## Problem

Some movie Blu-rays list the feature about 200 times with its clips in a different order each
time. One order is the film. Engram sees "193 feature-length titles", marks the movie ambiguous,
and rips all of them (193 x 36.5 GB, about 7 TB).

## Evidence (the two bundles on the issue)

| | Ender's Game | Now You See Me 2 |
|---|---|---|
| Titles | 216 | 234 |
| Feature-length playlists, same length, size and chapters | 192 | 226 |
| Segment maps readable | all 216 (job log) | 28 of 226 (scan.log is capped) |
| Distinct clip orders among those | **192 of 192** | **28 of 28** |
| Distinct clip sets among those | 1 | 1 |
| Exact duplicates MakeMKV already dropped | 10 (`MSG:3309`) | not visible (truncated) |

Ender's Game also has one odd feature-length title (00449, 60 s longer, one extra clip, 13
chapters), so 193 in all. We cannot tell what it is.

* Same length, size and chapters is no evidence of equality here. Every copy differs.
* The TV duplicate rule (`find_duplicate_titles`) compares clip *sets* and would keep one arbitrary
  scrambled copy. It must not be reused for movies.
* Nothing in the title data singles out the real order. Clip numbers are not sequential in any of
  them (at most 2 consecutive pairs out of 14).
* **MakeMKV has a signal, and it was off.** Both the disc's menu program and MakeMKV's playlist
  detection need Java. The Ender's Game rip log has `MSG:3345 "This disc requires Java runtime
  (JRE), but none was found. Certain functions will fail"`. With Java, MakeMKV logs `MSG:3344` and
  tags its pick `TINFO:<n>,49,0,"FPL_MainFeature"`. The decoys stay listed. Engram reads none of
  these, and its Docker image has no Java.
* **The tag is useful, not proven.** Another project saw it pick the right John Wick playlist with
  Java and no tag without. MakeMKV's forum FAQ (2021) says it is often wrong, other reports are
  mixed, and a mid-2021 release improved it. We have not seen it on either of these discs.

Sources: makemkv.com/bdjava, forum.makemkv.com t=16715, t=24388, t=14330,
automatic-ripping-machine issue 697.

## Design

1. **Detect.** A movie is obfuscated when 4 or more feature-length titles use the same clips
   (same multiset) in different orders. Two or three never trigger it, so a genuine re-ordered cut
   does not. Real cuts use different clips. Pure function in `analyst.py`.
2. **Read the signal.** Parse TINFO 49 (exact value; other comments exist) onto `TitleInfo`, and
   note `MSG:3345`.
3. **Tagged:** rip only the tagged title, skip the decoys with a reason, then act on the tag
   (see Approaches).
4. **Not tagged:** hold before ripping, disc still in the drive. The reason says how many scrambled
   copies there are and, after `MSG:3345`, to install Java and re-insert the disc.
   TheDiscDB's `MainMovie` still wins over all of this, as today.
5. **Make the hold usable.** Select on a movie title that was never ripped does nothing today
   (`apply_review` needs `output_filename`). It will rip that one title through `start_ripping`,
   which honours the backup setting.
6. **Review page.** Same page. For an obfuscated disc the cards become compact rows with the
   playlist name and clip order, and a filter box. `source_filename` and `segment_map` are added to
   the title response.
7. **Safety cap.** More than 10 feature-length candidates of any kind also hold before ripping, for
   decoys that are not pure permutations. A 4-film disc still rips as today.
8. **Java in Docker.** Add `default-jre-headless` to the image. Document Java for other installs.
9. **True duplicates (part 1).** MakeMKV already drops identical playlists, so this changes nothing
   on these two discs. Add only a narrow movie rule: same clips in the same order, same length and
   same bytes (the #975 playlist plus bare clip pair).

Unchanged: discs with 2 or 3 feature-length cuts, TV discs, imports.
Not in scope: #1012. The detector looks only at permutations of one film, so two different films
are never "obfuscated", and item 5 is needed there too.

## Approaches for a tagged disc

* **A. Rip the tagged title, then hold for a quick check (recommended).** Still walk-away for the
  slow part. A wrong tag costs one rip and never reaches the library.
* **B. Rip the tagged title and file it.** Fully automatic. A wrong tag files a scrambled film that
  looks perfect (right length, size, chapters) until someone watches it.
* **C. Always hold before ripping.** Safest, loses walk-away even when MakeMKV knows the answer.

## As built

* The rules live in `app/core/playlist_obfuscation.py`, not `analyst.py`.
* `IdentificationCoordinator._settle_movie_playlists` runs before every path that can start a rip
  (identify, a name answer, a re-identify). `start_ripping` refuses a held disc.
* Picking a playlist also rips the disc's short titles, as the extras policy says. Only the other
  feature-length titles are skipped.
* A wrong MakeMKV pick is handled by discarding it and re-inserting the disc, not by a "show the
  other 191" list on the old job as the mockup had it. Re-inserting a disc always starts a new job,
  which would have ripped the same pick again in parallel. The new job sees the discarded pick and
  holds with the full list.
* A scrambled disc is always classified as a movie, even with enough featurettes to look like TV.

## Cannot be verified here

No obfuscated disc is available, so the tag on real hardware, the Java version that works, and the
image size increase are unverified. The reporter can check the first two.
