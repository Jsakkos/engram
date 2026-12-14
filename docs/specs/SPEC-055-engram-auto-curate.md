# SPEC-055 — Engram auto-curates and publishes (boundary law reversed)

> Implemented across the `SPEC-056` commit series on `feat/review-copyright-loop-discard`
> (`a6493f2` … `70dea20`); this document keeps the plan's `SPEC-055` label. Where this doc and
> the code comments disagree, the code is authoritative and the comment is a typo.
>
> **Status 2026-12-11.** Publishing is implemented behind switches, `auto_curate` defaults off, and
> the two-module split still runs: Engram rips/encodes into staging, CT104 curates and files. The
> principal's ruling is that **Engram becomes the sole entity for the whole pipeline** — rip,
> identify, curate, encode, publish — and the curator is retired, not merely kept as a fallback.
> The cutover plan, the work that transfer still needs and the acceptance gates are below; none of
> it is done yet.

## The pipeline — the principal's definition (2026-12-11)

This is the workflow Engram must own end to end, in his words and order. Anything that is not
Engram acting at one of these eight points is a temporary arrangement, not the design.

1. Disc is inserted.
2. Engram detects the disc.
3. Checks whether there is enough space for the rip.
   **a.** If yes, start ripping.
   **b.** If not, first try to remove completed jobs still on the ripping drive. If there is still
   not enough space, stop, flag it and send a Discord message.
4. Start ripping the titles. The new feature — disc menu analysis — decides which titles are worth
   saving: the main feature plus the extras.
5. After ripping, ask for review; with no action from the principal, start automatically and check the
   low-confidence titles with deep-ID.
6. Start encoding according to the classifier.
7. **Spanish rule.** A title without any Spanish subtitle first translates from another language,
   English first. If there is no subtitle at all, transcribe the audio (as has been done before).
8. The encoded, classified media is moved into the Jellyfin library.

### Where Engram stands against each step

| # | Step | Engram today (verified on `enc-01d`) | Gap |
|---|---|---|---|
| 1-2 | insert / detect | drive detection and job creation are upstream behaviour | none |
| 3a | capacity gate | `job_manager.rip_capacity_refusal` → `required_rip_bytes()`: refuses unless the disk clears `max(ENGRAM_MIN_RIP_FREE_BYTES, ceil(1.10 × selected sizes) + 1 GiB)` (`job_manager.py:138-144`) — a max with headroom, not a sum (SPEC-052) | none |
| 3b | reclaim, then refuse | reclaim exists only **after** a job finishes: `CleanupService.prune_verified_staging` prunes a job's staging once every file is verified on the NAS. Nothing reclaims at the refusal point | **W7** — on refusal, prune verified completed staging, re-measure and retry once; still short → stop + Discord with the numbers. The prune must stay behind the NAS-verification guard, or this deletes rips |
| 4 | title-worth analysis | heuristics + catalogue, not menu reading: `trash_classifier` (copyright loop ≤ 15 min with 0 audio; trailer ≤ 4 min and two agreeing signals), `auto_curate` feature pick (cut nearest TMDB runtime), LLM trailer verdict over the transcript, pre-rip SKIP of loops and catalogue trailers, extras that follow their feature on publish | **W9** — no disc menu/structure parser exists (BD-J/DVD navigation). Confirm whether "menu analysis" means reading the disc's menus or the current catalogue+transcript analysis is what he intends |
| 5 | review with timeout, deep-ID on low confidence | `auto_curate_review_timeout_minutes` (default 180, `app_config.py:187-189`) auto-resolves a held movie using the machine's already-selected feature. **TV reviews never time out**: the tick requires `MOVIE` + `MOVIE_ALWAYS_REVIEW_REASON` (`job_manager.py:2728-2767`) | **W8 (#20)** deep-ID by that name does not exist, but chromaprint, ASR matching and the LLM fallback do — the gap is the curator's ladder; **W12 (#30)** TV auto-resolve |
| 6 | encode per classifier | `codec_classifier` + post-organize encode hook, hardware AV1 on Intel | none |
| 7 | target-language rule (Spanish for this install) | **not in Engram.** ASR/Whisper exists for matching and trailer verdicts (`matcher/asr_*`, `transcription_prewarm`). Precise wording after the review: `.srt` files *are* written, but only into the matcher cache (downloads `subtitle_provider.py:441`, imports `manual_subtitle_import.py:209`); there is no **generated** subtitle, no sidecar beside published media, and no subtitle-text translation. The curator owns it today (its skill §5.7: on-disc Spanish wins, else translate, `es-419` sidecar, ASR transcript when no subtitle exists) | **W3 (#18)** — the biggest transfer: on-disc target language → else translate (English first) → else transcribe the audio → sidecar, all inside Engram. **Configurable target language, not a Spanish branch in the code** |
| 8 | publish to the library | `library_publisher`: marker-gated, `.partial` + size check + atomic replace (`:143-149`), no overwrite, nothing deleted, gated by `ENGRAM_LIBRARY_PUBLISH_MOVIES`/`_TV` alone. Two caveats the review found: the copy verifies **size only**, not the marker's sha256 (`encode_hook.py:886-897` has the verifier); and "no re-filing" is **movies-only** — `_already_in_library` returns False for TV by design (`:89-96`) | **W10 (#25)** Jellyfin config + targeted refresh; **W2 (#21)** hash verification in the publisher; **#28** TV identity enforcement |

Read the table as the honest state: steps 1, 2, 3a, 6 and 8 work; step 4 is covered by analysis
rather than menu reading; step 5 is half there; step 3b and step 7 are not there at all.

## Problem

The Engram → CT104 curator handoff has failed repeatedly and each failure is a full stop:

- The flat NAS encode directory (`ENGRAM_ENCODE_PUBLISH_DIR`) is keyed by basename, so extras
  from different discs collide and overwrite one another.
- Passthrough `.engram-av1.json` markers make the curator's `validate-plan` fail with a
  "file coverage mismatch".
- Movie jobs never called the encode hook, so every movie sat at `awaiting_encode`.
- A TV disc misclassified as `content_type: movie` opened no review gate and locked out every
  corrective endpoint.
- Collecting an encode was still a manual, per-file plan even when the handoff worked.

Patching the handoff piecemeal keeps the failure surface. This spec removes it for the
identified/curated path: Engram identifies, selects the feature and extras, drops trash, and
publishes finished encodes to Jellyfin itself.

## Decision — the boundary law is reversed

Old law (both `engram-ripper-ops` §1 and `disc-library-curator` §1), verbatim:

> "Anyways of who say what, only the encoded videos that where curated and identified can go to
> the jellyfin library. Engram only can rip, encode and left the media ready for the curator
> skill."

New law:

> "Engram curates and identifies; only files with an encode record are published, never
> overwriting."

The curator is **legacy / rollback only** until cutover is proven on two real discs. It must not
re-file files that already exist under the Jellyfin root. The staging handoff folders stay (audit
ledger rule R-3); nothing is deleted by this change.

## Switches

| Switch | Default | Meaning |
|--------|---------|---------|
| `auto_curate` (AppConfig / API) | `False` | Master opt-in for automatic feature/extras/trash decisions. Off = today's review-first behaviour. |
| `ENGRAM_LIBRARY_PUBLISH_MOVIES` | unset | Jellyfin movies root (e.g. `/media/movies`). Unset = publishing disabled. |
| `ENGRAM_LIBRARY_PUBLISH_TV` | unset | Jellyfin TV root (e.g. `/media/tv`). Unset = publishing disabled. |

`auto_curate` gates *decisions*; the two env vars gate *publishing*. **Correction (review
2026-12-11):** they are independent, and this paragraph used to claim otherwise. The publish path
checks the env vars alone — `finalization_coordinator.py:131` → `library_publisher.is_enabled()`,
which reads only `ENV_MOVIES`/`ENV_TV` — and `auto_curate` never appears in `library_publisher.py`.
Setting the two roots publishes even with `auto_curate` off, which is a legitimate mode
(*human-reviewed, then published*: the review-first workflow) and the one to run before the cutover.
Publishing a file with no encode marker remains impossible by construction (`library_publisher` reads
the marker first).

## Trash rules (`backend/app/core/trash_classifier.py`)

A title is trash only when every available signal agrees; otherwise it follows the normal
feature/extras path, where review still catches it. Catalogue text is DATA — matched against a
fixed pattern, never interpreted. The longest title on a disc is never trash.

- **Copyright loop** — 0 audio streams while a sibling title has audio, and `0 < duration ≤ 15 min`
  (`COPYRIGHT_LOOP_MAX_SECONDS = 15 * 60`). An anti-piracy warning loop.
- **Trailer** — `0 < duration ≤ 4 min` (`TRAILER_MAX_SECONDS = 4 * 60`) AND either TheDiscDB tags
  the title `Trailer`, or TheDiscDB tags it `Extra` *and* its catalogue name matches
  `\b(trailers?|teasers?|tv spots?|previews?|sneak peeks?)\b` (case-insensitive). A trailer needs
  two agreeing signals (duration + catalogue); a name alone is too weak.
- **Never trash**: the longest title; anything TheDiscDB types `MainMovie` or `Episode`; a lone
  title on a disc; a disc with no audio anywhere (that scan is blind, not a disc of silent loops).
- **Sink**: pre-rip loops and catalogue trailers are `SKIP`ped before the rip. Post-rip trailers
  (LLM verdict over the Whisper transcript) move to `<rip>/_discarded/`. Nothing is deleted. A
  discarded title is recorded under `discard_reason` (`copyright_loop` | `trailer`) and is never
  filed — not even as an extra. The allowlist is `trash_classifier.TRASH_CLASSES`, mirrored by
  `routes.DiscardReason` and pinned by `tests/unit/test_discard_reason_allowlist.py`.

## What the curator still owns — the transfer list

These three were "out of scope" while publishing was an experiment. Under the sole-entity ruling
they are **required work before CT104 can be decommissioned**, each with an exit criterion:

| Capability | Today | Exit criterion for Engram ownership |
|---|---|---|
| Spanish subtitle pass (use an on-disc `es` track, else translate) | curator | An accepted Spanish track on every published title, or a `no_spanish` ledger row with the reason; verified on one disc with an es track and one without |
| Supersede / upgrade of a legacy rip | curator | A re-rip of a title already in the library either replaces it under a recorded rule (resolution / codec / source) or is refused with the rule's name; verified on a deliberately inferior re-rip |
| TV `featurettes/` naming (`<series>/featurettes/<Title>.mkv`, S00 only for a catalogued season-0 special) | curator | Featurettes from a TV disc land under `featurettes/` (or the decided S00 form) with no manual move |

Until all three are green *and* the phases below pass, the curator keeps writing and Engram's
publish switches stay off.

## Rollback

Unset `ENGRAM_LIBRARY_PUBLISH_MOVIES` and `ENGRAM_LIBRARY_PUBLISH_TV`, and set `auto_curate=false`.
Engram reverts to organizing into its staging roots and the curator runs unchanged. The staging
copies are never deleted by publishing, so a rollback loses nothing. This is exactly the phase-0
state, so it stays available for the whole cutover: the safest rollback is the configuration that
is already proven.

## Cutover plan

Phases are gated: a phase starts only when the previous one's acceptance criteria hold on the real
library, not in tests. Staging roots and the R-3 audit folders stay for every phase; publishing
never deletes anything.

**Phase 0 — shadow (no writes).** Publish switches unset, curator writes as today. For two discs
(one movie, one TV), diff Engram's computed plan against what the curator actually filed: same
feature choice, same folder names, same extras policy. A difference is a bug in Engram, and this is
where it gets found — not in the library.

*Gate:* zero unexplained plan/file differences on both disc types.

**Phase 1 — first real publish.** `auto_curate=true`, both publish roots set, curator switched to
read-only (it must not file while Engram does). One movie disc and one TV disc, each with a title
already in the library, so the no-resubmission rule is exercised.

*Gate:* exactly one new title per disc; no existing file touched (`mtime` unchanged); marker
present on every published file; no `_discarded/` file filed; ledger rows complete.

**Phase 2 — steady state.** Ten discs, mixed, unattended.

*Gate:* zero manual interventions, zero duplicate titles (TMDB id and title+year), zero overwrites,
every published file traceable to a marker and a ledger row.

**Phase 3 — absorb the transfer list.** Spanish pass, supersede and featurettes naming, one PR
each, tests plus one real disc each. These are the items that currently force two modules to exist.

**Phase 4 — decommission.** The curator's writer role comes out of its configuration; CT104 keeps a
read-only audit role for 30 days (nothing but Engram writes into the library), then is retired.
Both operational skills and the recorded boundary law are updated in the same step, because a stale
"the curator is the only writer" note is how a second writer reappears.

## Acceptance criteria (the whole cutover)

- Every published file has an `.engram-av1.json` marker; publishing without a marker stays
  impossible (`library_publisher` reads the marker first).
- No overwrite, ever: destination exists → refused and logged. `.partial` + size check + atomic
  `os.replace` is already the mechanism; the test that counts is a real collision, not a unit test.
- **Integrity, not just size**: the publisher verifies the marker's `published.sha256` before copying
  (`encode_hook.py:886-897`). A same-size wrong-bytes file passes today's check, so a clobbered
  encode reaches the library under the right name; hash verification is part of this cutover (#21).
- No re-submission: movies by TMDB id or normalised title+year, with no bypass. TV is protected by
  exact path only today — series+season+episode identity is #28, and it is a precondition for
  treating episodes as covered by this criterion.
- Nothing is deleted: `_discarded/` titles and staging copies survive publishing.
- One writer: during phases 1-3 the curator's filing is provably off (its logs show no write).
- Ledger row per published file: source staging path, marker, destination, bytes, timestamp.

## Risks and open questions

- **Two writers during the overlap** is the failure mode that duplicates a whole library. The
  curator going read-only is a precondition of phase 1, not cleanup afterwards.
- **NAS permissions**: Engram runs as uid 1000 inside CT111 and must create the destination tree
  under the movie and TV roots; probe with a write before phase 1.
- **Partial publish** on a crash: `.partial` + size check + `os.replace` means a half file never
  appears under the final name — verify it with a deliberately interrupted copy.
- **Answered (principal, 2026-12-11):** a missing target-language track is published **and flagged**
  in the ledger, never blocking (#18). A legacy rip is replaced only on an explicit order, under a
  configurable ordered rule, with the old file archived to `_staging/superseded/<UTC>/` (#22). TV
  re-submission is refused by series+season+episode (#28).
- **Still open (principal):** is CT104 retired entirely, or does it keep a translation/audit role?
  Publish notifications per file or per disc?

## Work breakdown

| Item | Scope | Verification | Issue |
|---|---|---|---|
| W1 | publish hardening: collision proof, interrupted-copy proof, permission probe | real disc + injected collision | — |
| W2 | ledger: one row per published file, written by Engram | ledger vs library diff | #21 |
| W3 | target-language rule (configurable; `es-419` on this install): on-disc target → translate (English first) → transcribe the audio → sidecar | disc with the target track, disc with English only, disc with no usable subtitle, and the same build switched to another language | #18 |
| W4 | supersede / upgrade rule — needs the Jellyfin item, not just the file; archive the displaced original first, abort before the swap on API failure | deliberately inferior re-rip | #22 |
| W5 | TV `featurettes/` naming + targeted refresh | TV disc with extras | #23 |
| W6 | curator read-only switch + decommission runbook | phase 2 audit, then phase 4 | — |
| W7 | reclaim before refusing: prune verified completed staging, re-measure, retry once, then stop + Discord | a disc that only fits after the prune; a disc that fits after nothing | #19 |
| W8 | deep-ID on low-confidence titles — port the curator's capability into Engram or retire it deliberately | a deliberately mislabelled disc | #20 |
| W9 | title-worth analysis: confirm what "disc menu analysis" means (menu/structure reading vs the existing catalogue + transcript analysis) and close the difference | one movie disc and one TV disc with extras | in progress elsewhere |
| W10 | Jellyfin integration: server URL, API key, movies/series library paths, item lookup, targeted refresh, Overview write, delete-on-order. Traps: `is_safe_remote_url` rejects IP literals (`security.py:194-199`) so `jellyfin_url` needs the dashboard validator; movie lookup needs Jellyfin `ProviderIds`, not the `[tmdbid-N]` folder tag | connect + lookup + refresh against the real server | #25 |
| W11 | encode handoff keying: the flat publish dir is keyed by basename (`encode_hook.py:729`), so disc B clobbers disc A's encode and the size-only publisher then copies the wrong bytes under the right name | two discs with an identically named extra both survive | #29 |
| W12 | TV review auto-resolve: TV holds park forever (movie-only tick, `job_manager.py:2728-2767`) | clear-feature TV disc resolves on timeout; ambiguous disc stays held | #30 |

Each item is its own PR with tests, stacked on this branch until it merges to `main`. The items with
an issue number are filed on the fork repo as `enhancement` issues; they are converted into features
when picked up, so the issue is the intake and this table is the plan. W1 and W6 stay here as
verification and decommission work rather than feature requests, and W9 (pipeline step 4) is already
being built in a separate session.

**Review pass 2026-12-11** (independent reviewer over this spec, the code and both skills) produced
five corrections to the issue set (#18, #20, #21, #22, #23), one to #25, three previously unowned gaps
(W11, W12 and TV identity under W4) and the corrections above to this document. The one that matters
most for safety: publishing is gated by the env roots alone, not by `auto_curate`, so the cutover
documentation must never imply that `auto_curate` off makes the library safe from writes.

## Configuration surface (nothing hardcoded, per principal 2026-12-11)

The pipeline must be portable to another installation, so every value that is specific to this
household is a setting:

| Setting | Used by | Default |
|---|---|---|
| `target_subtitle_language` | W3 | `es-419` here, empty disables the rule |
| `target_subtitle_variants` | W3 | `es`, `es-ES`, `es-419`, `spa` |
| `subtitle_translation_source_preference` | W3 | `en`, then any |
| `subtitle_style_guidance` | W3 | Latin-American Spanish style, as data |
| `jellyfin_url`, `jellyfin_api_key` | W10, W4, W5 | unset; key stored as a secret like `tmdb_api_key` |
| `jellyfin_movies_library_path`, `jellyfin_tv_library_path` | W10, W4, W5 | unset; supersede the `ENGRAM_LIBRARY_PUBLISH_*` env vars as the source of truth |
| `jellyfin_movies_library_id`, `jellyfin_tv_library_id` | W10 | blank; resolved from the path |
| `jellyfin_scan_after_publish` | W10 | `true` |
| `supersede_policy`, `supersede_require_explicit_order` | W4 | ordered rule, explicit order required |
| `featurettes_naming`, `write_featurette_overviews` | W5 | `featurettes/` form, Overviews off |

The test for "configurable" is not that the field exists: it is that changing it changes behaviour on
the same build. W3 carries that as an acceptance criterion (same build, different language), and W4/W5
carry it for the library paths and the API credentials.

## AI ownership and supervision (principal, 2026-12-11)

**Engram makes every AI call itself.** The AI configuration lives in Engram's `AppConfig` —
`ai_provider`, `ai_api_key`, `ai_model`, `ai_local_base_url`, `ai_custom_base_url`,
`ai_identification_enabled`, `ai_episode_matching_enabled` (`backend/app/models/app_config.py:224-248`)
— and Engram's own client issues the request (`core/ai_client.py`, consumed by
`matcher/llm_episode_matcher.py`, `services/identification_coordinator.py`,
`services/matching_coordinator.py`, `services/trash_sweeper.py`). Nothing proxies an AI call through
Hermes, and no second copy of the key exists for pipeline use. This is already true in the code; it is
written down here so no future work item reintroduces a middleman.

**Hermes supervises.** Its role is to audit finished jobs against the artefacts and file an issue when
the result is unsatisfactory — one issue per defect class, with the job id, both artefacts and what
would prove a fix. No silent repairs: the artefact is evidence, the issue is the remedy.

| Audit check | Passing evidence |
|---|---|
| identity | title, year, season/episode and TMDB id match the disc |
| integrity | published bytes match the marker's `published.sha256` (#21) — the publisher checks size only today |
| language | target-language sidecar present and non-empty, or a recorded reason (#18) |
| completeness | feature plus held extras present, nothing from `_discarded/`, no duplicate title or episode |
| placement | configured naming; TV extras under `<series>/featurettes/` (#23) |
| stalls | no job parked past its window in review, `awaiting_encode` or `encoding` (#30 for TV holds) |
| encoder | class recorded equals class produced; no zero-byte or oversized output |

Supervision is read-only by design: it may gather evidence and report, and may repeat operational
recovery the principal has standing permission for (restart the container, clear a wedged encode,
re-run a job) — but it never edits library content to make a result look right.
