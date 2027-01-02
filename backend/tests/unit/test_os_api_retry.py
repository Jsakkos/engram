"""Unit tests for the unified OpenSubtitles retry helper.

Validates the contract that all three OS API call sites
(login/search/download) depend on: Retry-After header honored when present,
capped exponential fallback when absent, max-attempts re-raises, and the
cap clamps a runaway header value.
"""

import json
from unittest.mock import Mock, patch

import pytest
import requests
from opensubtitlescom import OpenSubtitles
from opensubtitlescom.exceptions import OpenSubtitlesException

from app.matcher.os_api_retry import (
    _RETRY_AFTER_CAP_SECONDS,
    _parse_retry_after,
    is_non_retryable_client_error,
    os_api_call,
)


# All test exceptions inherit from OpenSubtitlesException so they match the
# narrowed _RETRYABLE_EXCEPTIONS tuple — the helper deliberately does NOT
# retry on bare Exception (would silently retry programming bugs in the
# wrapped callable). Tests exercise the real contract: the OS library wraps
# every request error in OpenSubtitlesException before raising.
class _FakeOSError(OpenSubtitlesException):
    pass


@pytest.mark.unit
class TestOsApiCall:
    """Behavioral contract for ``os_api_call``."""

    def test_returns_callable_result_on_first_success(self):
        """Happy path: no retry, just return what the callable returned."""
        callable_ = Mock(return_value="hello")
        result = os_api_call(callable_, "arg", kw="kw")
        assert result == "hello"
        callable_.assert_called_once_with("arg", kw="kw")

    def test_honors_retry_after_header_when_present(self):
        """When the exception carries a Retry-After header, sleep for that long
        (clamped) and skip the exponential schedule."""
        first_exc = _FakeOSError("429 rate limited")
        first_exc.response = Mock()
        first_exc.response.headers = {"Retry-After": "7"}

        callable_ = Mock(side_effect=[first_exc, "ok"])

        with patch("app.matcher.os_api_retry.time.sleep") as sleep:
            result = os_api_call(callable_, max_attempts=4, base_delay=5.0)

        assert result == "ok"
        # Server said wait 7s — we honored it instead of using base_delay=5.
        sleep.assert_called_once_with(7.0)

    def test_exponential_fallback_when_no_retry_after(self):
        """No Retry-After (the normal case with the current library) →
        capped exponential 5, 10, 20, ..."""
        callable_ = Mock(
            side_effect=[
                _FakeOSError("transient 1"),
                _FakeOSError("transient 2"),
                _FakeOSError("transient 3"),
                "ok",
            ]
        )
        with patch("app.matcher.os_api_retry.time.sleep") as sleep:
            result = os_api_call(callable_, max_attempts=4, base_delay=5.0)

        assert result == "ok"
        # 3 failures means 3 sleeps: 5s, 10s, 20s. The 4th attempt succeeds.
        assert [call.args[0] for call in sleep.call_args_list] == [5.0, 10.0, 20.0]

    def test_reraises_after_max_attempts(self):
        """After exhausting attempts the original exception bubbles up so
        callers (e.g., _get_os_client) can latch the failure state."""
        boom = _FakeOSError("persistent failure")
        callable_ = Mock(side_effect=boom)

        with patch("app.matcher.os_api_retry.time.sleep"):
            with pytest.raises(_FakeOSError, match="persistent failure"):
                os_api_call(callable_, max_attempts=3, base_delay=1.0)
        assert callable_.call_count == 3

    def test_retry_after_capped_at_300s(self):
        """A bogus header like ``Retry-After: 99999`` must not hang a build."""
        bad = _FakeOSError("429")
        bad.response = Mock()
        bad.response.headers = {"Retry-After": "99999"}

        callable_ = Mock(side_effect=[bad, "ok"])

        with patch("app.matcher.os_api_retry.time.sleep") as sleep:
            os_api_call(callable_, max_attempts=4, base_delay=5.0)

        sleep.assert_called_once_with(_RETRY_AFTER_CAP_SECONDS)

    def test_retry_after_nonnumeric_falls_back_to_exponential(self):
        """A garbage value in Retry-After must not crash; fall back to the
        exponential schedule."""
        bad = _FakeOSError("429")
        bad.response = Mock()
        bad.response.headers = {"Retry-After": "not-a-number"}

        callable_ = Mock(side_effect=[bad, "ok"])

        with patch("app.matcher.os_api_retry.time.sleep") as sleep:
            os_api_call(callable_, max_attempts=4, base_delay=5.0)

        sleep.assert_called_once_with(5.0)

    def test_no_response_attribute_skips_header_path(self):
        """Today's opensubtitlescom wraps exceptions without preserving the
        response — the helper must still work and use exponential backoff."""
        callable_ = Mock(side_effect=[_FakeOSError("bare exception"), "ok"])

        with patch("app.matcher.os_api_retry.time.sleep") as sleep:
            os_api_call(callable_, max_attempts=4, base_delay=5.0)

        sleep.assert_called_once_with(5.0)

    def test_non_retryable_exception_propagates_immediately(self):
        """A bug in the wrapped callable (TypeError, AttributeError, ...)
        must surface on the first attempt — not be silently retried. This
        is the whole point of narrowing the retry tuple."""
        callable_ = Mock(side_effect=TypeError("programming error"))

        with patch("app.matcher.os_api_retry.time.sleep") as sleep:
            with pytest.raises(TypeError, match="programming error"):
                os_api_call(callable_, max_attempts=4, base_delay=5.0)

        # No retries, no sleeps — the helper let the exception bubble out
        # of the first attempt.
        assert callable_.call_count == 1
        sleep.assert_not_called()

    def test_zero_max_attempts_raises_immediately(self):
        """Precondition check fires before the callable is even invoked.

        Catches caller bugs early instead of silently returning None.
        """
        callable_ = Mock()
        with pytest.raises(ValueError, match="max_attempts must be >= 1"):
            os_api_call(callable_, max_attempts=0)
        callable_.assert_not_called()

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
    def test_does_not_retry_permanent_4xx_client_errors(self, status):
        """HTTP 400/401/403/404/422 are permanent client/auth errors and must
        not burn 35s of exponential backoff on /login (#1006)."""
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps({"message": f"client error {status}"}).encode()
        resp.url = "https://api.opensubtitles.com/api/v1/login"

        client = OpenSubtitles("Engram v0", "key")
        with patch("opensubtitlescom.opensubtitles.requests.post", return_value=resp):
            try:
                client.login("user@example.com", "pw")
            except OpenSubtitlesException as exc:
                raised = exc
            else:
                raise AssertionError("library did not raise")

        assert is_non_retryable_client_error(raised)
        callable_ = Mock(side_effect=raised)
        with patch("app.matcher.os_api_retry.time.sleep") as sleep:
            with pytest.raises(OpenSubtitlesException):
                os_api_call(callable_, max_attempts=4, base_delay=5.0)
        assert callable_.call_count == 1
        sleep.assert_not_called()

    @pytest.mark.parametrize("status", [408, 429, 500, 502, 503])
    def test_still_retries_transient_errors(self, status):
        """Timeouts (408), rate limits (429) and server errors (5xx) stay retryable."""
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps({"message": "retry me"}).encode()
        resp.url = "https://api.opensubtitles.com/api/v1/login"

        client = OpenSubtitles("Engram v0", "key")
        with patch("opensubtitlescom.opensubtitles.requests.post", return_value=resp):
            try:
                client.login("user", "pw")
            except OpenSubtitlesException as exc:
                raised = exc
            else:
                raise AssertionError("library did not raise")

        assert not is_non_retryable_client_error(raised)
        callable_ = Mock(side_effect=[raised, "ok"])
        with patch("app.matcher.os_api_retry.time.sleep") as sleep:
            assert os_api_call(callable_, max_attempts=4, base_delay=5.0) == "ok"
        assert callable_.call_count == 2
        sleep.assert_called_once_with(5.0)


@pytest.mark.unit
class TestParseRetryAfter:
    """Direct tests for the header parser, since it has its own failure modes."""

    def test_returns_none_when_no_response(self):
        assert _parse_retry_after(RuntimeError("bare")) is None

    def test_returns_none_when_header_missing(self):
        exc = RuntimeError("429")
        exc.response = Mock()
        exc.response.headers = {}
        assert _parse_retry_after(exc) is None

    def test_clamps_to_cap(self):
        exc = RuntimeError("429")
        exc.response = Mock()
        exc.response.headers = {"Retry-After": "1000000"}
        assert _parse_retry_after(exc) == _RETRY_AFTER_CAP_SECONDS

    def test_parses_float_seconds(self):
        exc = RuntimeError("429")
        exc.response = Mock()
        exc.response.headers = {"Retry-After": "12.5"}
        assert _parse_retry_after(exc) == 12.5


@pytest.mark.unit
class TestOsDownloadTempName:
    """Issue #653: ``download_and_save`` without ``filename`` writes into the
    working directory (the library defaults ``downloads_dir`` to "."). In the
    Docker image that is ``/app``, root-owned while the app runs as uid 1000,
    so every OpenSubtitles download died with PermissionError."""

    def test_name_is_absolute_and_inside_system_temp_dir(self):
        import tempfile
        from pathlib import Path

        from app.matcher.os_api_retry import os_download_temp_name

        name = Path(os_download_temp_name())
        assert name.is_absolute()
        assert name.parent == Path(tempfile.gettempdir())

    def test_names_are_unique_per_call(self):
        from app.matcher.os_api_retry import os_download_temp_name

        assert os_download_temp_name() != os_download_temp_name()

    def test_real_client_saves_into_temp_dir_not_cwd(self, tmp_path, monkeypatch):
        """Pin the library behaviour the fix relies on: an absolute filename
        overrides ``downloads_dir='.'`` (pathlib joinpath discards the base)."""
        import os
        from pathlib import Path

        from opensubtitlescom import OpenSubtitles

        from app.matcher.os_api_retry import os_download_temp_name

        cwd = tmp_path / "app"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        client = OpenSubtitles("Engram test", "key")
        monkeypatch.setattr(
            client, "download", lambda *a, **k: b"1\n00:00:01,000 --> 00:00:02,000\nhi\n"
        )

        saved = Path(client.download_and_save("12345", filename=os_download_temp_name()))
        try:
            assert saved.exists()
            assert os.listdir(cwd) == []
        finally:
            saved.unlink(missing_ok=True)
