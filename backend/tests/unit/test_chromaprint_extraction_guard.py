"""The whole-file chromaprint is taken only when it will be used, and once per file (#976).

On a disc with duplicate titles the conflict ladder re-matches the same track several
times. Each pass that lands MATCHED used to re-extract the fingerprint, and a DTS-HD
track falls back to a full ffmpeg decode (about a minute) while holding a match slot.
"""

import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.matching_coordinator import _chromaprint_skip_reason

PSEUDONYM = "0b1a7c52-8d1e-4c0e-9f3b-2a6d5e4f7a10"


def _title(**overrides):
    base = {
        "matched_episode": "S01E05",
        "chromaprint_blob": None,
        "chromaprint_extracted_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _reason(title, file_path, **overrides):
    kwargs = {
        "pseudonym": PSEUDONYM,
        "contributions_enabled": True,
    }
    kwargs.update(overrides)
    return _chromaprint_skip_reason(title, file_path, **kwargs)


@pytest.fixture
def ripped(tmp_path):
    path = tmp_path / "B1_t00.mkv"
    path.write_bytes(b"x")
    return path


@pytest.mark.unit
class TestChromaprintSkipReason:
    def test_first_match_extracts(self, ripped):
        assert _reason(_title(), ripped) is None

    def test_existing_fingerprint_of_this_file_is_reused(self, ripped):
        later = datetime.now(UTC) + timedelta(seconds=5)
        title = _title(chromaprint_blob=b"fp", chromaprint_extracted_at=later)
        assert _reason(title, ripped) is not None

    def test_naive_timestamp_from_sqlite_is_read_as_utc(self, ripped):
        later = (datetime.now(UTC) + timedelta(seconds=5)).replace(tzinfo=None)
        title = _title(chromaprint_blob=b"fp", chromaprint_extracted_at=later)
        assert _reason(title, ripped) is not None

    def test_file_rewritten_after_extraction_is_fingerprinted_again(self, ripped):
        # A re-rip writes a new file under the same name: the stored fingerprint
        # describes the old bytes.
        earlier = datetime.now(UTC) - timedelta(hours=1)
        title = _title(chromaprint_blob=b"fp", chromaprint_extracted_at=earlier)
        now = time.time()
        os.utime(ripped, (now, now))
        assert _reason(title, ripped) is None

    def test_blob_without_timestamp_is_not_trusted(self, ripped):
        title = _title(chromaprint_blob=b"fp", chromaprint_extracted_at=None)
        assert _reason(title, ripped) is None

    def test_missing_file_does_not_raise(self, tmp_path):
        later = datetime.now(UTC) + timedelta(seconds=5)
        title = _title(chromaprint_blob=b"fp", chromaprint_extracted_at=later)
        assert _reason(title, tmp_path / "gone.mkv") is None

    def test_no_pseudonym_skips(self, ripped):
        assert _reason(_title(), ripped, pseudonym=None) is not None

    def test_contributions_disabled_skips(self, ripped):
        assert _reason(_title(), ripped, contributions_enabled=False) is not None

    def test_track_refused_for_contribution_is_still_fingerprinted(self, ripped):
        # A conjoined or half-hour-numbered match is not contributed as matched,
        # but a reviewer may correct it to one episode, and the re-contribution
        # (contribution_correction) needs this fingerprint.
        assert _reason(_title(matched_episode="S01E01-E02"), ripped) is None
