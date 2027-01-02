# Descriptive names for extras (#1010)

Status: rule and default approved 2027-01-02.

## Why

Engram numbers every extra, which throws away a name when one exists. The request was to keep
"the names the disc provides". Measured first:

- **MakeMKV names: none were descriptive.** 164 distinct discs, 1,440 titles: 918 repeat the disc
  name, 337 are DVD menu codes (`B1`), 117 are `title_tNN`, 68 are disc name plus an authoring
  code (`EPL_0101`). The closest in the fixtures is `Glass-SF_ForcedTrailers_3_t13.mkv`.
- **TheDiscDB has them.** In a sample of 469 discs, 305 had named extras. Engram already stored the
  name (`discdb_mappings_json`, `episode_title`) and ignored it for anything but episodes.
- **Imports have them**, as the user's own file name.

## Approaches

1. Accept any MakeMKV name that is not `title_tNN`. Rejected: files extras as `Glass-SF_ES_1_VCOM`.
2. Score MakeMKV names for descriptiveness. Rejected: nothing in 1,440 titles to find, only
   false positives.
3. **Chosen:** TheDiscDB's name, else an import's own file name, else today's number.

## Design

- `app/core/extra_names.py` decides (`extra_name_for`), from the job and title alone. An empty
  `suggested_filename` on an `import` job is what marks a file as the user's own.
- Callers always pass the name; the organizer applies it only when `keep_extra_names` is on, so
  the setting is checked in one place.
- Clashes: movies get `Name (2)`; TV gets `Name (Disc D tNN)`, then the usual `FILE_EXISTS` hold.
- Names lose control and reserved characters, and are capped at 100 characters and 200 bytes.

## Not included

- A per-rip choice, renaming files already filed, and folders by type (`Trailers/`, `Interviews/`).
