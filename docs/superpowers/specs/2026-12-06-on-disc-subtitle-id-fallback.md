# SPEC-052 — On-disc subtitle dialogue as a no-reference identification fallback

Target: upstream `Jsakkos/engram`, base `main` = `d71887c` (v0.46.2). Branch
`feat/on-disc-subtitle-id-fallback`. This is a PR to upstream, NOT to the fork.

## 1. Goal and motivation

A TV disc whose reference subtitles cannot be downloaded currently parks in Review and
can never be identified automatically. Two things block it:

1. With `subtitle_status == "failed"` there is no labelled per-episode corpus, so the
   primary TF-IDF matcher (`EpisodeMatcher.identify_episode`) cannot run: its query is
   ASR dialogue and its references are downloaded SRTs. On-disc subtitles cannot replace
   the *corpus* — they are the very episode being identified — so they must never be
   written into `cache/data/<corpus>`.
2. The one identification path that needs no corpus — the AI/TMDB-synopsis fallback —
   is gated off for foreign/no-audio tracks *before* it is called
   (`matching_coordinator._match_after_subtitle_wait`, upstream lines ~1669-1683). A
   Spanish-only DVD like *Mary of Nazareth* (2012), which carries a genuine on-disc
   `spa` `dvd_subtitle` stream, is refused by that gate. The project's own design doc
   (`docs/superpowers/specs/2026-10-20-non-english-content-design.md:71`) lists bitmap
   OCR as a non-goal; this spec reverses that for the identification fallback only.

Goal: when references are unavailable, extract dialogue from the ripped file's embedded
subtitle track and feed that text to the existing AI/TMDB matcher as its transcript. The
result stays a **Review suggestion only** — never auto-organize. When extraction yields
nothing, behaviour is byte-for-byte the current path (language refusal or
`subtitle_download_failed`).

### Non-goals (do not do these)

- Do NOT change the primary TF-IDF matcher or `EpisodeMatcher.identify_episode`.
- Do NOT write extracted text into the subtitle cache / reference corpus
  (`cache/data/<corpus>`, `get_reference_files`, `_augment_with_downloaded_srts`). That
  would create self-references and poison every later match for the show.
- Do NOT auto-organize, auto-file, or raise `match_confidence` above 0.0. Suggestion only.
- Do NOT change `ai_is_configured` gating, provider adapters, or TMDB code.
- Do NOT make OCR mandatory. If `tesseract` / language data are unavailable the feature
  degrades to today's behaviour with a warning, not a crash.
- Do NOT touch the encode hook (`encode_hook.py`), which already passes `-map 0:s? -c:s copy`
  through. Extraction reads, it does not rewrite, the MKV.
- Do NOT alter `finalization_coordinator._no_reference_subtitles` logic. It keys on
  `subtitle_status`, which this feature does not change.
- Do NOT add a new config field. No new setting is needed; reuse existing
  `ai_episode_matching_enabled`.
- Do NOT change the frontend. `llm_suggestion` is already rendered by the Review UI.

## 2. Files that may change (exhaustive allowlist)

1. `backend/app/matcher/embedded_subtitles.py` — NEW; the extractor.
2. `backend/app/services/matching_coordinator.py` — wire extraction into the
   `subtitle_status == "failed"` branch and add an optional `transcript` parameter to
   `_llm_fallback_without_subtitles`.
3. `backend/app/core/curator.py` — add optional `transcript` keyword to
   `suggest_episode_via_llm` and forward it to `_maybe_add_llm_suggestion` under its
   existing `existing_transcript` name. (That helper already accepts it; no other edit.)
4. `backend/app/api/routes.py` — only `_run_llm_match_for_title` (upstream ~5116): use
   on-disc text instead of `transcribe_full` when the latter is short/empty and the file
   has embedded subtitles. Keep the current ASR path as first choice.
5. `Dockerfile` — add `tesseract-ocr` and `tesseract-ocr-spa` to the runtime apt block
   (lines 47-62). No Python dependency, no `uv.lock` change, no PyInstaller change.
6. `docs/superpowers/specs/2026-10-20-non-english-content-design.md` — one line: record
   that OCR is now used for no-reference identification, and only there.
7. `backend/tests/unit/test_embedded_subtitles.py` — NEW; hermetic extractor tests.
8. `backend/tests/unit/test_matching_coordinator.py` — add fallback-wiring tests; do not
   rewrite existing tests.
9. `backend/tests/unit/test_curator.py` — add one transcript-passthrough test.
10. `backend/tests/unit/test_llm_match_requests.py` — add one on-demand route test.

Anything else requires a spec amendment first. Do not touch `episode_identification.py`,
`encode_hook.py`, `subtitle_provider.py`, `finalization_coordinator.py`, `pyproject.toml`,
`uv.lock`, or any other test file.

## 3. Why these files (call-graph evidence)

- `matching_coordinator._match_after_subtitle_wait` (upstream ~1641) reads
  `job.subtitle_status`; the `"failed"` branch at ~1655-1705 calls
  `_plan_file_audio` (~579), sets `refused = plan.verdict in ("foreign", "no_audio")`,
  and skips `_llm_fallback_without_subtitles` when refused. That is the single gate that
  strands foreign-language discs. No other caller of the AI fallback exists.
- `_llm_fallback_without_subtitles` (~1501) calls
  `episode_curator.suggest_episode_via_llm(...)`; it is fully guarded and never raises.
- `curator.suggest_episode_via_llm` (~765) calls
  `_maybe_add_llm_suggestion` (~677), which already accepts `existing_transcript: str | None`
  and skips `transcribe_full` when it is set. So the new keyword is a two-line passthrough.
- `llm_episode_matcher.match_episode_via_llm` (105) requires a cleaned transcript of at
  least `MIN_TRANSCRIPT_CHARS = 500` (line 27) and TMDB season synopses; on-disc subtitle
  text is plain `str` and fits that contract unchanged.
- `routes._run_llm_match_for_title` (~5116) calls `_matcher.transcribe_full` unconditionally
  at ~5172 — the second hard-wired ASR call site.
- `SubtitleReader.read_srt_file` / `extract_subtitle_chunk` exist in
  `episode_identification.py` (2798/2808); `clean_text` is in `matcher/srt_utils.py:268`.
  Reuse them; do not duplicate parsing.

## 4. Interface contract — new module

`backend/app/matcher/embedded_subtitles.py`:

```python
@dataclass(frozen=True)
class EmbeddedDialogue:
    text: str            # cleaned, newline-joined dialogue; >= MIN_TRANSCRIPT_CHARS when accepted
    stream_index: int    # ffprobe stream index it came from
    codec_name: str      # e.g. "subrip", "dvd_subtitle", "hdmv_pgs_subtitle"
    language: str | None # ffprobe tags.language, normalized or None
    method: str          # "text" | "ocr"

def extract_on_disc_dialogue(
    video_path: Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    ffprobe_path: str = "ffprobe",
    min_chars: int = 500,
    max_chars: int = 20000,
    window_seconds: int = 300,
) -> EmbeddedDialogue | None: ...
```

Rules for `extract_on_disc_dialogue`:

1. Never raises. Wrap the whole body; log warnings at `logger.warning` with the sanitized
   filename only. Return `None` on any failure.
2. Probe subtitle streams with `ffprobe -v error -select_streams s -show_entries
   stream=index,codec_name:stream_tags=language -of json`, `timeout=30`, captured output.
3. Try **text** subtitle codecs first, in stream order: `subrip`, `srt`, `ass`, `ssa`,
   `mov_text`, `webvtt`, `text`. For each, call
   `ffmpeg -v error -nostdin -ss 0 -t <window_seconds> -i <video> -map 0:s:<index>
   -f srt -c:s srt pipe:1`, `timeout=120`, captured text. Parse with `SubtitleReader` or
   `clean_text`; accept the first candidate whose cleaned text has >= `min_chars` characters.
4. If no text stream qualifies, try **bitmap** codecs `dvd_subtitle`, `dvdsub`,
   `hdmv_pgs_subtitle`, `pgssub` in stream order, using OCR:
   - Skip this stage entirely when `shutil.which("tesseract")` is None. Log once.
   - Bound the work: `window_seconds` (default 300 s), cap the rendered frame count at
     400, `timeout=120` for each ffmpeg/tesseract call, and an overall soft deadline.
   - Render with ffmpeg to numbered PNGs in a `tempfile.TemporaryDirectory()` (NOT
     `~/.local/state`, NOT the media root): copy the subtitle stream to a small `.mks`,
     overlay onto a black canvas, `mpdecimate`, crop/scale, `negate`, `-fps_mode vfr`,
     output `fr_%04d.png`. Apply the proven recipe already recorded in the curator skill's
     `references/spanish-subtitles.md` §"Bitmap (VOBSUB/PGS) subtitles → text".
   - OCR each frame with `tesseract <frame> stdout -l <lang> --psm 6`, where `<lang>` is
     the stream's tagged language, else the file's audio language, else the caller's
     language hint (the show's match language); a stream whose language maps to no
     installed data is skipped rather than read with unrelated data. Keep non-blank
     unique results in frame order, dedupe consecutive duplicates, join with newlines.
   - Accept only if cleaned text has >= `min_chars`; truncate to `max_chars` on a cue
     boundary (never mid-line).
   - Delete the temp directory on every exit path (`TemporaryDirectory` context manager).
5. Interpretation: pick the stream by **codec capability and parsed content**, never by
   language tag or position alone. If several streams of one kind exist, take the first
   that yields enough dialogue. A stream that renders nothing is skipped.
6. Cross-imports: `from app.matcher.llm_episode_matcher import MIN_TRANSCRIPT_CHARS` is
   allowed; prefer passing `min_chars` from callers so the module has no heavy import.

## 5. Wiring changes (exact edits)

### 5.1 `matching_coordinator.py`

- Add module-level helper import lazily inside the failed branch:
  `from app.matcher.embedded_subtitles import extract_on_disc_dialogue`.
- `_llm_fallback_without_subtitles(..., transcript: str | None = None)` — new optional
  keyword at the END of the signature. When truthy, pass
  `existing_transcript=transcript` through to `suggest_episode_via_llm`. Update the
  docstring to say the dialogue may come from ASR or from an embedded subtitle track.
- In `_match_after_subtitle_wait`'s `subtitle_status == "failed"` branch, BEFORE the
  existing `_plan_file_audio` refusal:
  1. Call `extract_on_disc_dialogue` under `asyncio.to_thread`.
  2. If it returns dialogue with enough cleaned chars, call
     `_llm_fallback_without_subtitles(..., transcript=dialogue.text)` regardless of the
     audio plan verdict; set `refused = False`.
  3. Otherwise keep the current `_plan_file_audio` / `refused` logic unchanged.
  4. Keep the existing session block, `TitleState.REVIEW`, `match_confidence = 0.0`,
     `match_details` branches and `_check_job_completion` untouched.
  5. When on-disc dialogue was used, add `"transcript_source": "on_disc_subtitles"` and
     `"transcript_stream": <index>` to the enriched `match_details` dict (the dict is
     JSON-serialized as today).
- Do not change the `"downloading"`, `"partial"`, `"completed"` or unknown-status branches.

### 5.2 `curator.py`

- `suggest_episode_via_llm(self, *, file_path, series_name, season, transcript: str | None = None) -> dict | None`
  — forward `existing_transcript=transcript` to `_maybe_add_llm_suggestion`. Do not
  change `_maybe_add_llm_suggestion` itself.

### 5.3 `routes.py`

- In `_run_llm_match_for_title`, keep `transcribe_full` as the first choice. If the
  returned transcript is empty or shorter than `MIN_TRANSCRIPT_CHARS`, try
  `extract_on_disc_dialogue(file_path)` under `asyncio.to_thread` and use its `.text`
  when available. Log which source was used. Preserve all gates and the outcome shape.

## 6. Config wiring

No new fields. `Dockerfile` apt additions only:

```
        tesseract-ocr \
        tesseract-ocr-spa \
        tesseract-ocr-deu \
        tesseract-ocr-fra \
        tesseract-ocr-ita \
        tesseract-ocr-jpn \
        tesseract-ocr-por \
        tesseract-ocr-nld \
```

## 7. Correctness traps (these pass naive tests but corrupt state)

- **Self-reference poisoning**: extracted text must never be written to
  `cache/data/<corpus>` or passed as a reference. It is a query only, consumed by the
  LLM path. Add a test asserting no write under `cache/data`.
- **False auto-file**: the result must remain `REVIEW` with `match_confidence = 0.0`.
  Add a test asserting no ORGANIZED state transition.
- **Gate regression**: when extraction returns `None`, the old language refusal and
  `subtitle_download_failed` branches must be byte-identical in outcome. Test both.
- **OCR on a text stream**: never OCR when a text subtitle stream already qualifies.
- **Unbounded work**: no full-file `tesseract` or `-count_packets`; the frame cap,
  window and timeouts are mandatory. A test must assert the temp dir is removed.
- **No secrets in logs**: log only sanitized filenames, never config values or keys.
- **Cache-key collision**: none introduced — no model/client caching in this path; the
  transcript is passed per call. State this in the report.

## 8. Tests (hermetic; no network, no real disc)

1. `test_text_subtitle_stream_is_extracted_and_cleaned` — monkeypatch `subprocess.run`
   for ffprobe/ffmpeg; assert `EmbeddedDialogue.method == "text"` and cleaned text.
2. `test_bitmap_stream_uses_ocr_and_bounds_frames` — fake tesseract on PATH in a temp
   dir; assert `method == "ocr"`, frame count <= 400, temp dir gone afterwards.
3. `test_no_subtitle_stream_returns_none` — ffprobe returns no `s` streams.
4. `test_extractor_never_raises` — ffmpeg binary missing / nonzero exit / bad JSON all
   return `None`.
5. `test_short_dialogue_is_rejected` — cleaned text under `min_chars` returns `None`.
6. `test_no_cache_data_written` — patch the cache dir to a tmp_path; assert empty.
7. In `test_matching_coordinator.py`:
   `test_on_disc_dialogue_bypasses_foreign_audio_refusal`,
   `test_on_disc_dialogue_attaches_transcript_source`,
   `test_no_dialogue_keeps_language_refusal`,
   `test_no_dialogue_keeps_subtitle_download_failed`.
8. In `test_curator.py`: `test_suggest_episode_via_llm_uses_explicit_transcript`
   (assert `transcribe_full` NOT called).
9. In `test_llm_match_requests.py`: `test_llm_match_uses_on_disc_text_when_asr_short`.

Acceptance (orchestrator will run these itself):
```
cd /mnt/scratch/work/engram-upstream-pr/backend
env -u PYTHONPATH uv run pytest tests/unit/test_embedded_subtitles.py -q
env -u PYTHONPATH uv run pytest tests/unit/test_matching_coordinator.py tests/unit/test_curator.py tests/unit/test_llm_match_requests.py -q
env -u PYTHONPATH uv run pytest tests/unit/ -q
ruff check .
ruff format --check .
```
Expect ~32 pre-existing SQLAlchemy event-loop failures in the full unit suite (documented
in `pyproject.toml`); compare the failing-test-ID set against a stashed baseline, do not
add retries/markers/skips, and do not "fix" them. Quote your own run's summary line.

## 9. Open questions

Report anything in this spec you found factually wrong about the code — especially the
line numbers, which came from `main@d71887c` and may be approximate. Stop and report if a
change outside the allowlist appears genuinely necessary; do not widen scope silently.

## 10. Deliverable

Implement, run the tests, fix your own failures, then `git add` and `git commit` with a
`feat(matcher):` subject. Do NOT push, do NOT open a PR, do NOT create a tag. Set
`git config user.email '8040628+mliradelc@users.noreply.github.com'` and
`user.name 'Max'` in the repo before committing. In your final message state: what you
changed, the exact test commands and their summary lines, and anything in this spec that
was wrong.

## 11. Review revisions (2026-12-12)

Maintainer review of PR #979 asked for four changes; all are in this PR.

1. **Log injection (CodeQL).** `codec_name` and `method` come from ffprobe's output on
   the ripped file, so both pass through `sanitize_log_value` (`app/core/security.py`)
   in the `[MATCH]` log lines, as the rest of the codebase does for disc-derived values.
2. **Untagged stream, known but unmapped audio language — and no assumed default.**
   §4's language rule is now strict and language-agnostic: a stream tagged with a
   language is read only with that language; an untagged stream is read in the file's
   audio language when that is one of `_TESSERACT_LANGS`, else in `language_hint` (the
   language the show is matched in, which callers pass from
   `current_match_language()`), and is **skipped** when neither maps. The former
   Spanish default is gone: nothing is assumed about the language. Tests:
   `TestOcrLanguageMapping`, plus the hint/ordering cases in `TestOcrLanguageSelection`.
3. **Stream order follows the expected language.** A commentary or forced track can sit
   before the main dialogue, so streams in the expected language (audio language, else
   the hint) are tried first — for text and bitmap streams alike. Position and tag alone
   still never *accept* a stream; `_accept` decides, as before.
4. **ffmpeg resolution.** `extract_on_disc_dialogue` no longer relies on the bare names
   being on `PATH`. Callers pass the configured `ffmpeg_path` (auto-detected when unset)
   and take `ffprobe` from the same directory via `ffprobe_path_for`, falling back to the
   bare name when the sibling is absent. Without this the feature was dead on Windows and
   macOS installs that are not on `PATH`.
5. **Housekeeping.** This document moved from the repo root to
   `docs/superpowers/specs/`, `CHANGELOG.md` gained an `[Unreleased]` entry, and the
   Dockerfile now installs data for every language `_TESSERACT_LANGS` maps (`por` and
   `nld` were missing) with a note that the two lists move together.
