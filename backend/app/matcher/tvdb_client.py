"""TheTVDB v4 client: the secondary episode-numbering source (spec 2026-10-08).

Only what the episode namespace needs: log in with the project key and fetch a
season's episodes in TheTVDB's *official* order. ``fetch_season_roster`` degrades
to None ("no TVDB data"), so callers behave as they did before TVDB existed;
``load_season_roster`` raises ``TvdbLookupError`` for callers that must tell the
user why (#1005).

Licensing: Engram uses TheTVDB's free licensed tier, which requires a visible
attribution link wherever TVDB metadata is shown (see TvdbAttribution.tsx).
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Literal

import requests
from loguru import logger

from app.matcher import tmdb_persistent_cache

_BASE = "https://api4.thetvdb.com/v4"
_MAX_PAGES = 20  # a season never needs more; bounds a misbehaving `links.next`
_RETRIES = 2


@dataclass
class _TokenState:
    token: str | None = None
    key: str | None = None


_token_state = _TokenState()
_token_lock = threading.Lock()


def resolve_api_key(config) -> str:
    """The key to use: the config override, else the built-in TVDB_API_KEY env var."""
    override = (getattr(config, "tvdb_api_key", "") or "").strip()
    if override:
        return override
    return (os.environ.get("TVDB_API_KEY") or "").strip()


def _key_source(api_key: str) -> str:
    """Which key a log line is about, without ever naming the key itself."""
    builtin = (os.environ.get("TVDB_API_KEY") or "").strip()
    return "built-in key (TVDB_API_KEY)" if builtin and api_key == builtin else "key from Settings"


def _log_failure(series: int, season: int, error: Exception, api_key: str) -> None:
    logger.warning(
        f"TheTVDB roster fetch failed for {series} S{season}: {error} [{_key_source(api_key)}]"
    )


class _NonRetryable(Exception):
    """A failure retrying cannot fix (bad key, unknown series, malformed payload)."""

    def __init__(self, message: str, *, what: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.what = what
        self.status = status


TvdbFailure = Literal["no_key", "key_rejected", "no_show", "no_season", "refused", "unavailable"]


class TvdbLookupError(Exception):
    """Why TheTVDB gave no roster. The message is one sentence written for the user.

    Only ``unavailable`` is worth retrying later; the rest need a different key,
    show link or season.
    """

    def __init__(self, reason: TvdbFailure, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _explain(series: int, error: _NonRetryable, api_key: str) -> TvdbLookupError:
    """The user-facing form of a non-retryable failure (the log has TheTVDB's own text)."""
    if error.what == "login" and error.status == 401:
        return TvdbLookupError(
            "key_rejected", f"TheTVDB rejected the API key ({_key_source(api_key)})."
        )
    if error.what != "login" and error.status == 404:
        return TvdbLookupError("no_show", f"TheTVDB has no show with the linked id {series}.")
    if error.status is not None:
        return TvdbLookupError("refused", f"TheTVDB refused the request (HTTP {error.status}).")
    return TvdbLookupError("unavailable", "TheTVDB sent a reply Engram could not read.")


_REASON_MAX = 160


def _reason(resp) -> str:
    """TheTVDB's own error text (``{"message": ...}``), as one bounded line, or ""."""
    try:
        message = resp.json().get("message")
    except (AttributeError, TypeError, ValueError):
        return ""
    if not isinstance(message, str):
        return ""
    return " ".join(message.split())[:_REASON_MAX]


def _check(resp, what: str) -> None:
    """Raise _NonRetryable for a client error; let retryable statuses raise HTTPError.

    ``what`` names the call ("login" or "episodes request") so a 401 says whether
    TheTVDB refused the key or the token (#959), with TheTVDB's reason attached.
    """
    code = resp.status_code
    if 400 <= code < 500 and code not in (408, 429):
        reason = _reason(resp)
        raise _NonRetryable(
            f"{what} rejected: HTTP {code}" + (f" ({reason})" if reason else ""),
            what=what,
            status=code,
        )
    resp.raise_for_status()


def _login(api_key: str) -> str:
    resp = requests.post(f"{_BASE}/login", json={"apikey": api_key}, timeout=30)
    _check(resp, "login")
    try:
        token = resp.json()["data"]["token"]
    except (AttributeError, TypeError, KeyError, ValueError) as e:
        raise _NonRetryable(f"login response malformed: {e!r}") from e
    if not token:
        raise _NonRetryable("login response had no token")
    return token


def _token(api_key: str, *, force: bool = False) -> str:
    # Fast path without the lock: a cached token for this key is returned
    # directly, so matcher threads do not queue behind a slow (30 s timeout)
    # login. Key is read before token; a torn read during a key rotation can
    # at worst hand out a stale token, which _get turns into one 401 + re-login.
    if not force:
        key, token = _token_state.key, _token_state.token
        if token and key == api_key:
            return token
    with _token_lock:
        if force or not _token_state.token or _token_state.key != api_key:
            _token_state.token = _login(api_key)
            _token_state.key = api_key
        return _token_state.token


def _get(path: str, params: dict, api_key: str) -> dict:
    """Authenticated GET with one re-login on 401 (token expiry). Raises on failure."""
    resp = None
    for force in (False, True):
        token = _token(api_key, force=force)
        resp = requests.get(
            f"{_BASE}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        if resp.status_code != 401:
            break
    _check(resp, "episodes request")
    return resp.json()


def _parse_episodes(payload: dict, season: int) -> list[dict]:
    out = []
    for ep in payload["data"]["episodes"] or []:
        if ep.get("seasonNumber") != season or ep.get("number") is None:
            continue
        out.append(
            {
                "episode_number": int(ep["number"]),
                "name": ep.get("name") or "",
                "runtime": ep.get("runtime") or 0,
                "overview": ep.get("overview") or "",
                "air_date": ep.get("aired") or "",
            }
        )
    return out


def fetch_season_roster(tvdb_id, season: int, *, api_key: str) -> list[dict] | None:
    """``load_season_roster``, or None on any failure (already logged)."""
    try:
        return load_season_roster(tvdb_id, season, api_key=api_key)
    except TvdbLookupError:
        return None


def load_season_roster(tvdb_id, season: int, *, api_key: str) -> list[dict]:
    """Episodes of ``season`` in TheTVDB official order; never empty.

    Same dict shape as ``tmdb_client.fetch_season_episodes`` (plus ``air_date``)
    so callers can swap sources without branching on shape. Raises
    ``TvdbLookupError`` naming the cause when there is no roster.
    """
    if not api_key:
        raise TvdbLookupError("no_key", "No TheTVDB API key is set. Add one in Settings.")
    # int() rather than str.isdigit(): isdigit() accepts "²", which int() rejects.
    try:
        series = int(str(tvdb_id))
    except ValueError:
        series = -1
    if series < 0:
        logger.warning(f"Invalid TheTVDB series id: {tvdb_id!r}")
        raise TvdbLookupError("no_show", "The show's TheTVDB id is not valid.")
    cache_key = f"tvdb_roster:{series}:{season}"
    # The cache is an optimisation: a locked or corrupt cache DB must not turn
    # into "no TVDB data" (read) or discard a roster we already fetched (write).
    try:
        cached = tmdb_persistent_cache.get(cache_key)
    except Exception as e:  # noqa: BLE001 - see comment above
        logger.warning(f"TheTVDB roster cache read failed: {e}")
        cached = None
    if cached is not None:
        return cached

    for attempt in range(_RETRIES + 1):
        try:
            roster: list[dict] = []
            for page in range(_MAX_PAGES):
                payload = _get(
                    f"/series/{series}/episodes/official",
                    {"season": season, "page": page},
                    api_key,
                )
                try:
                    roster.extend(_parse_episodes(payload, season))
                    has_next = bool((payload.get("links") or {}).get("next"))
                except (AttributeError, TypeError, KeyError, ValueError) as e:
                    raise _NonRetryable(f"malformed episodes payload: {e!r}") from e
                if not has_next:
                    break
            roster.sort(key=lambda e: e["episode_number"])
            if roster:
                try:
                    tmdb_persistent_cache.put(
                        cache_key, roster, tmdb_persistent_cache.TTL_TVDB_ROSTER
                    )
                except Exception as e:  # noqa: BLE001 - see the cache-read comment
                    logger.warning(f"TheTVDB roster cache write failed: {e}")
                return roster
            # Not a failure to TheTVDB: an unknown season is HTTP 200 with no
            # episodes. Its season numbers need not be TMDB's: Shark Week runs
            # 1988, 1989... there and 1, 2... on TMDB (#1005).
            logger.info(f"TheTVDB lists no episodes for series {series} season {season}")
            raise TvdbLookupError(
                "no_season",
                f"TheTVDB lists no episodes for season {season} of this show. It may number "
                "the show's seasons differently from TMDB, for example by year.",
            )
        except _NonRetryable as e:
            _log_failure(series, season, e, api_key)
            raise _explain(series, e, api_key) from e
        except (requests.RequestException, ConnectionError, TimeoutError, ValueError) as e:
            if attempt == _RETRIES:
                _log_failure(series, season, e, api_key)
                break
            time.sleep(1.0 * (attempt + 1))
    raise TvdbLookupError(
        "unavailable", "TheTVDB could not be reached or is not responding. Try again later."
    )
