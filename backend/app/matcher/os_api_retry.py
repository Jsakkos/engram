"""Unified retry/backoff helper for opensubtitlescom calls.

The OpenSubtitles best-practices doc requires honoring the ``Retry-After``
response header on 429 responses. Unfortunately the installed library
(``opensubtitlescom``) wraps ``requests.HTTPError`` into a bare
``OpenSubtitlesException(str(http_err))`` in ``send_api`` and discards the
response object, so we cannot read the header in practice today.

This helper:

1. Honors ``Retry-After`` defensively via ``getattr(exc, "response", None)``,
   in case a future library version preserves the response (then we
   automatically benefit with no further changes).
2. Falls back to capped exponential backoff (5s, 10s, 20s, 40s by default)
   when the header is not available — which is the current real-world path.
3. Detects rate limiting via substring match on the exception (``"429" in
   str(exc)``), matching what the rest of the codebase does, so the warning
   log lines correctly identify rate limits vs. transient network errors.

All three OpenSubtitles call sites (``client.login``, ``client.search``,
``client.download_and_save``) route through this helper for consistent
behavior — before this helper, login used an inline loop in
``testing_service.py`` while search/download used a generic
``retry_with_backoff`` decorator in ``subtitle_provider.py`` with different
parameters.
"""

import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

import requests
from loguru import logger

_T = TypeVar("_T")

try:
    from opensubtitlescom.exceptions import OpenSubtitlesException
except ImportError:
    # Library not installed in this environment; define a stand-in so the
    # retry tuple still type-checks. The actual call sites guard against
    # ImportError at a higher level (see testing_service._get_os_client).
    class OpenSubtitlesException(Exception):  # type: ignore[no-redef]
        pass


# Catch only the failure modes that are actually retryable. Catching bare
# Exception would silently retry programming bugs (AttributeError,
# TypeError) inside the callable — those should surface immediately.
#
# Notable omissions:
#
# - ``OSError`` is the parent of ``FileNotFoundError`` and ``PermissionError``,
#   which ``client.download_and_save`` can raise when the staging directory
#   does not exist or is unwritable. Those are misconfiguration bugs, not
#   transient errors — retrying for ~35s and burning download quota only
#   delays the failure. Genuinely transient OS-level network failures
#   already come through as ``requests.ConnectionError`` (a subclass of
#   ``RequestException``).
# - ``TimeoutError`` is a subclass of ``OSError`` since Python 3.3 and was
#   therefore redundant with the dropped ``OSError`` entry; ``requests``
#   timeouts come through as ``requests.Timeout`` (a ``RequestException``).
_RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    OpenSubtitlesException,
    requests.RequestException,
)

# Cap any single sleep at 5 minutes. Protects against a misbehaving server
# (or a stray ``Retry-After: 999999``) hanging a long build run.
_RETRY_AFTER_CAP_SECONDS = 300.0


def os_download_temp_name() -> str:
    """Absolute, unique filename to pass as ``download_and_save(filename=...)``.

    Without it the library saves into ``downloads_dir``, which defaults to the
    working directory. In the Docker image that is ``/app``, owned by root
    while the app runs as uid 1000, so every download raised PermissionError
    (#653). An absolute name wins over ``downloads_dir`` because the library
    builds the path with ``Path.joinpath``. The library appends ``.srt``;
    callers move the returned path into the cache (or unlink it).
    """
    return str(Path(tempfile.gettempdir()) / f"engram-os-{uuid.uuid4().hex}")


def _http_status_code(exc: BaseException) -> int | None:
    """HTTP status code from the wrapped ``HTTPError`` response, if present.

    Walks ``__cause__`` / ``__context__`` because ``opensubtitlescom`` wraps
    ``requests.HTTPError`` in ``OpenSubtitlesException(str(http_err))`` without
    copying ``.response`` onto the outer exception.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response = getattr(current, "response", None)
        status = getattr(response, "status_code", None)
        if isinstance(status, int):
            return status
        current = current.__cause__ or current.__context__
    return None


def is_non_retryable_client_error(exc: BaseException) -> bool:
    """True for permanent 4xx client/auth/quota errors (everything except 408 and 429).

    HTTP 400 (e.g. email passed as username on ``/login``), 401 (bad
    credentials), 403 (bad API key), 404, 406 (dead ``file_id`` or exhausted
    daily quota), and 422 will never succeed on retry. Retrying them wastes
    ~35s of exponential backoff and burns the strict 1 req/s ``/login`` rate
    limit (#1006). HTTP 408 (request timeout), 429 (rate limit), 5xx, and
    transport errors without an HTTP status remain retryable.
    """
    status = _http_status_code(exc)
    return status is not None and 400 <= status < 500 and status not in (408, 429)


def _api_error_message(exc: BaseException) -> str | None:
    """The ``message`` the OpenSubtitles API sent back with a failed request.

    The library raises ``OpenSubtitlesException(str(http_err))`` from inside its
    ``except HTTPError`` block, so the text only says "406 Client Error"; the
    server's JSON body is reachable through the implicit exception chain
    (``__context__``), whose ``HTTPError`` still holds the response.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response = getattr(current, "response", None)
        if response is not None:
            try:
                body = response.json()
            except (ValueError, AttributeError):
                body = None
            if isinstance(body, dict) and isinstance(body.get("message"), str):
                return body["message"]
        current = current.__cause__ or current.__context__
    return None


def is_invalid_file_id_error(exc: BaseException) -> bool:
    """True when the server refused one upload's ``file_id`` (#857).

    The search can list an upload whose file is no longer served; ``/download``
    then answers ``406 {"message":"Invalid file_id"}``. That is about one search
    result, so it is never worth retrying and must not abort the caller's loop.
    A spent daily quota is ALSO a 406, which is why this keys on the message.
    """
    message = _api_error_message(exc)
    return message is not None and "invalid file_id" in message.lower()


def _parse_retry_after(exc: Exception) -> float | None:
    """Extract Retry-After (seconds) from an exception's response, if present.

    Returns the clamped delay in seconds, or None if the exception does not
    carry a usable response/header (the common case with the current
    ``opensubtitlescom`` release — see module docstring).
    """
    response = getattr(exc, "response", None)
    if response is None or not hasattr(response, "headers"):
        return None
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return min(float(raw), _RETRY_AFTER_CAP_SECONDS)
    except (TypeError, ValueError):
        return None


def os_api_call(
    callable_: Callable[..., _T],
    *args,
    max_attempts: int = 4,
    base_delay: float = 5.0,
    **kwargs,
) -> _T:
    """Invoke an OpenSubtitles API method with consistent 429-aware backoff.

    .. warning::

       This function calls ``time.sleep`` (up to ``_RETRY_AFTER_CAP_SECONDS``,
       300s by default). Calling it directly from an ``async`` coroutine
       blocks the event loop for the entire backoff window. Async callers
       must wrap the call in ``asyncio.to_thread(os_api_call, ...)`` or
       ``loop.run_in_executor(None, ...)``. The current callers
       (``testing_service._get_os_client`` and
       ``subtitle_provider._search_with_retry``/``_download_with_retry``)
       are all reached via ``asyncio.to_thread`` in
       ``matching_coordinator``, so this is safe today.

    Args:
        callable_: An ``opensubtitlescom.OpenSubtitles`` bound method
            (e.g. ``client.login``, ``client.search``, ``client.download_and_save``).
        *args, **kwargs: Forwarded to ``callable_``.
        max_attempts: Total attempts including the first. Default 4.
        base_delay: Initial backoff in seconds for the exponential fallback.
            Doubles each subsequent attempt. Default 5.0.

    Returns:
        Whatever ``callable_`` returns on success.

    Raises:
        The original exception, after the final attempt has exhausted.
    """
    # Precondition check at function entry — surfaces a bad caller
    # (e.g., ``max_attempts=0``) immediately, before any argument-marshalling.
    if max_attempts < 1:
        raise ValueError(f"os_api_call: max_attempts must be >= 1, got {max_attempts}")

    # Structure: do (max_attempts - 1) retry-with-sleep attempts, then ONE
    # final attempt outside the loop. The final attempt either returns its
    # result or lets the exception bubble — neither requires a sentinel
    # return at the bottom, so static analyzers don't flag a mixed-returns
    # fall-through.
    delay = base_delay
    for attempt in range(max_attempts - 1):
        try:
            return callable_(*args, **kwargs)
        except _RETRYABLE_EXCEPTIONS as exc:
            if is_invalid_file_id_error(exc) or is_non_retryable_client_error(exc):
                # Permanent client/auth/upload error (4xx except 408/429):
                # retrying only adds latency and burns the /login rate limit.
                raise
            retry_after = _parse_retry_after(exc)
            sleep_for = retry_after if retry_after is not None else delay
            is_rate_limit = "429" in str(exc) or retry_after is not None
            source = "Retry-After" if retry_after is not None else "exponential"
            # CLAUDE.md normally requires ``exc_info=True`` inside except
            # blocks, but for expected 429 responses the rate-limit case is
            # fully described by the log message — adding a stack frame for
            # every retry makes long build logs unreadable. This is a
            # conscious, documented deviation; keep it.
            logger.warning(
                f"OS API attempt {attempt + 1}/{max_attempts} failed "
                f"({'rate limited' if is_rate_limit else exc}); "
                f"sleeping {sleep_for:.1f}s ({source})",
                exc_info=not is_rate_limit,
            )
            time.sleep(sleep_for)
            if retry_after is None:
                # Cap the exponential growth using the same ceiling the
                # Retry-After path uses, so both branches share a single
                # documented maximum. Current call sites (max_attempts <= 6)
                # never approach the cap, but a future caller with a larger
                # max_attempts shouldn't be able to schedule multi-hour
                # sleeps by accident.
                delay = min(delay * 2, _RETRY_AFTER_CAP_SECONDS)

    # Final attempt: succeed or raise. No sleep follows; no fall-through.
    return callable_(*args, **kwargs)
