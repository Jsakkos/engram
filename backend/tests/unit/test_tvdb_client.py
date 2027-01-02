"""TheTVDB v4 client (spec 2026-10-08). Parses recorded live payloads."""

import json
from pathlib import Path

import pytest
import requests

from app.matcher import tmdb_client, tvdb_client
from app.models.app_config import AppConfig

FIX = Path(__file__).parent.parent / "fixtures" / "tvdb"


def _jl_tvdb():
    return json.loads((FIX / "justice_league_s1_tvdb.json").read_text("utf-8"))


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    tvdb_client._token_state.token = None
    tvdb_client._token_state.key = None
    # Never touch the real ~/.engram cache.
    monkeypatch.setattr(tvdb_client.tmdb_persistent_cache, "get", lambda k: None)
    monkeypatch.setattr(tvdb_client.tmdb_persistent_cache, "put", lambda k, v, ttl: None)
    monkeypatch.delenv("TVDB_API_KEY", raising=False)
    yield
    tvdb_client._token_state.token = None
    tvdb_client._token_state.key = None


def test_resolve_api_key_prefers_config_then_env(monkeypatch):
    assert tvdb_client.resolve_api_key(AppConfig(tvdb_api_key="cfg")) == "cfg"
    monkeypatch.setenv("TVDB_API_KEY", "env")
    assert tvdb_client.resolve_api_key(AppConfig(tvdb_api_key="")) == "env"
    monkeypatch.delenv("TVDB_API_KEY")
    assert tvdb_client.resolve_api_key(AppConfig(tvdb_api_key="  ")) == ""


def test_fetch_season_roster_parses_justice_league(monkeypatch):
    fixture = _jl_tvdb()
    calls = []

    def fake_post(url, json, timeout):
        calls.append(("login", json["apikey"]))
        return _Resp(200, {"data": {"token": "tok"}})

    def fake_get(url, params, headers, timeout):
        calls.append(("get", params["page"]))
        assert headers["Authorization"] == "Bearer tok"
        return _Resp(200, fixture["response"])

    monkeypatch.setattr(tvdb_client.requests, "post", fake_post)
    monkeypatch.setattr(tvdb_client.requests, "get", fake_get)

    roster = tvdb_client.fetch_season_roster(fixture["tvdb_id"], 1, api_key="k")

    assert roster is not None
    assert len(roster) == 26
    assert roster[0]["episode_number"] == 1
    assert "secret origins" in roster[0]["name"].lower()
    assert roster[3]["episode_number"] == 4
    assert "blackest night" in roster[3]["name"].lower()
    assert set(roster[0]) >= {"episode_number", "name", "runtime", "overview", "air_date"}
    assert calls[0] == ("login", "k")


def test_relogin_once_on_401(monkeypatch):
    fixture = _jl_tvdb()
    logins = []
    gets = iter([_Resp(401, {}), _Resp(200, fixture["response"])])
    monkeypatch.setattr(
        tvdb_client.requests,
        "post",
        lambda url, json, timeout: logins.append(1) or _Resp(200, {"data": {"token": "t"}}),
    )
    monkeypatch.setattr(tvdb_client.requests, "get", lambda *a, **k: next(gets))

    roster = tvdb_client.fetch_season_roster(fixture["tvdb_id"], 1, api_key="k")

    assert roster is not None and len(roster) == 26
    assert len(logins) == 2


def test_failure_returns_none_never_raises(monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(tvdb_client.requests, "post", boom)
    monkeypatch.setattr(tvdb_client.time, "sleep", lambda s: None)
    assert tvdb_client.fetch_season_roster(76290, 1, api_key="k") is None


def _install(monkeypatch, *, login=None, gets=None):
    """Stub the network. Returns (log, sleeps); log records ('login'|'get', ...)."""
    log, sleeps = [], []
    gets = iter(gets or [])

    def fake_post(url, json, timeout):
        log.append(("login",))
        return login if login is not None else _Resp(200, {"data": {"token": "t"}})

    def fake_get(url, params, headers, timeout):
        log.append(("get", params["page"]))
        return next(gets)

    monkeypatch.setattr(tvdb_client.requests, "post", fake_post)
    monkeypatch.setattr(tvdb_client.requests, "get", fake_get)
    monkeypatch.setattr(tvdb_client.time, "sleep", lambda s: sleeps.append(s))
    return log, sleeps


def test_404_is_not_retried(monkeypatch):
    log, sleeps = _install(monkeypatch, gets=[_Resp(404, {})] * 5)
    assert tvdb_client.fetch_season_roster(1, 1, api_key="k") is None
    assert sleeps == []
    assert [e[0] for e in log].count("get") == 1


def test_login_401_is_not_retried(monkeypatch):
    log, sleeps = _install(monkeypatch, login=_Resp(401, {}))
    assert tvdb_client.fetch_season_roster(1, 1, api_key="bad") is None
    assert sleeps == []
    assert log == [("login",)]


@pytest.mark.parametrize(
    "payload",
    [
        {"data": "oops"},
        ["x"],
        {"data": {"episodes": 5}},
        {"data": {"episodes": ["x"]}},
        {"data": {"episodes": [{"seasonNumber": 1, "number": "abc"}]}},
    ],
)
def test_malformed_payload_is_not_retried(monkeypatch, payload):
    log, sleeps = _install(monkeypatch, gets=[_Resp(200, payload)] * 5)
    assert tvdb_client.fetch_season_roster(1, 1, api_key="k") is None
    assert sleeps == []
    assert [e[0] for e in log].count("get") == 1


def test_login_without_token_issues_no_get(monkeypatch):
    log, sleeps = _install(monkeypatch, login=_Resp(200, {"data": {}}))
    assert tvdb_client.fetch_season_roster(1, 1, api_key="k") is None
    assert sleeps == []
    assert [e[0] for e in log] == ["login"]


def test_second_401_after_relogin_is_not_retried(monkeypatch):
    log, sleeps = _install(monkeypatch, gets=[_Resp(401, {})] * 5)
    assert tvdb_client.fetch_season_roster(1, 1, api_key="k") is None
    assert sleeps == []
    assert [e[0] for e in log].count("get") == 2


def test_pagination_combines_and_sorts(monkeypatch):
    fixture = _jl_tvdb()
    eps = fixture["response"]["data"]["episodes"]
    first = {"data": {"episodes": eps[13:]}, "links": {"next": "more"}}
    second = {"data": {"episodes": eps[:13]}, "links": {"next": None}}
    log, _ = _install(monkeypatch, gets=[_Resp(200, first), _Resp(200, second)])
    roster = tvdb_client.fetch_season_roster(1, 1, api_key="k")
    assert [e["episode_number"] for e in roster] == list(range(1, 27))
    assert [e for e in log if e[0] == "get"] == [("get", 0), ("get", 1)]


def test_season_filter_drops_other_seasons(monkeypatch):
    payload = {
        "data": {
            "episodes": [
                {"seasonNumber": 1, "number": 1, "name": "a"},
                {"seasonNumber": 2, "number": 1, "name": "b"},
            ]
        }
    }
    _install(monkeypatch, gets=[_Resp(200, payload)])
    roster = tvdb_client.fetch_season_roster(1, 1, api_key="k")
    assert [e["name"] for e in roster] == ["a"]


def test_persistent_cache_hit_skips_network(monkeypatch):
    cached = [{"episode_number": 1, "name": "x"}]
    monkeypatch.setattr(tvdb_client.tmdb_persistent_cache, "get", lambda k: cached)
    monkeypatch.setattr(tvdb_client.requests, "post", lambda *a, **k: pytest.fail("network used"))
    assert tvdb_client.fetch_season_roster(1, 1, api_key="k") == cached


def test_503_then_200_retries_once(monkeypatch):
    fixture = _jl_tvdb()
    _, sleeps = _install(monkeypatch, gets=[_Resp(503, {}), _Resp(200, fixture["response"])])
    roster = tvdb_client.fetch_season_roster(fixture["tvdb_id"], 1, api_key="k")
    assert roster is not None and len(roster) == 26
    assert len(sleeps) == 1


def test_no_key_returns_none_without_network(monkeypatch):
    monkeypatch.setattr(tvdb_client.requests, "post", lambda *a, **k: pytest.fail("network used"))
    assert tvdb_client.fetch_season_roster(76290, 1, api_key="") is None


@pytest.mark.parametrize("bad_id", ["1/../x", "²", "-5", None])
def test_invalid_series_id_rejected(monkeypatch, bad_id):
    monkeypatch.setattr(tvdb_client.requests, "post", lambda *a, **k: pytest.fail("network used"))
    assert tvdb_client.fetch_season_roster(bad_id, 1, api_key="k") is None


def test_cache_read_failure_falls_through_to_network(monkeypatch):
    import sqlite3

    def locked(key):
        raise sqlite3.OperationalError("database is locked")

    fixture = _jl_tvdb()
    _install(monkeypatch, gets=[_Resp(200, fixture["response"])])
    monkeypatch.setattr(tvdb_client.tmdb_persistent_cache, "get", locked)
    roster = tvdb_client.fetch_season_roster(fixture["tvdb_id"], 1, api_key="k")
    assert roster is not None and len(roster) == 26


def test_cache_write_failure_keeps_the_fetched_roster(monkeypatch):
    import sqlite3

    def broken(key, value, ttl):
        raise sqlite3.DatabaseError("disk image is malformed")

    fixture = _jl_tvdb()
    _install(monkeypatch, gets=[_Resp(200, fixture["response"])])
    monkeypatch.setattr(tvdb_client.tmdb_persistent_cache, "put", broken)
    roster = tvdb_client.fetch_season_roster(fixture["tvdb_id"], 1, api_key="k")
    assert roster is not None and len(roster) == 26


def test_fetch_tvdb_id_from_external_ids(monkeypatch):
    monkeypatch.setattr(tmdb_client.tmdb_persistent_cache, "get", lambda k: None)
    monkeypatch.setattr(tmdb_client.tmdb_persistent_cache, "put", lambda k, v, ttl: None)
    seen = {}

    def fake_get_json(url, api_key, query_params=None):
        seen["url"] = url
        return {"id": 1618, "tvdb_id": 76290}

    monkeypatch.setattr(tmdb_client, "_tmdb_get_json", fake_get_json)
    assert tmdb_client.fetch_tvdb_id("1618", "tok") == 76290
    assert seen["url"].endswith("/tv/1618/external_ids")


def test_fetch_tvdb_id_none_when_absent_or_bad_id(monkeypatch):
    monkeypatch.setattr(tmdb_client.tmdb_persistent_cache, "get", lambda k: None)
    monkeypatch.setattr(tmdb_client.tmdb_persistent_cache, "put", lambda k, v, ttl: None)
    monkeypatch.setattr(tmdb_client, "_tmdb_get_json", lambda *a, **k: {"tvdb_id": None})
    assert tmdb_client.fetch_tvdb_id("1618", "tok") is None
    assert tmdb_client.fetch_tvdb_id("16/18", "tok") is None
    assert tmdb_client.fetch_tvdb_id("1618", "") is None


def test_fetch_tvdb_id_non_numeric_tvdb_id_is_none(monkeypatch):
    monkeypatch.setattr(tmdb_client.tmdb_persistent_cache, "get", lambda k: None)
    monkeypatch.setattr(tmdb_client.tmdb_persistent_cache, "put", lambda k, v, ttl: None)
    monkeypatch.setattr(tmdb_client, "_tmdb_get_json", lambda *a, **k: {"tvdb_id": "abc"})
    assert tmdb_client.fetch_tvdb_id("1618", "tok") is None


def test_fetch_season_episodes_includes_air_date(monkeypatch):
    payload = json.loads((FIX / "justice_league_s1_tmdb.json").read_text("utf-8"))
    monkeypatch.setattr(tmdb_client, "_tmdb_get_json", lambda *a, **k: payload)
    eps = tmdb_client.fetch_season_episodes("1618", 1, "tok")
    assert len(eps) == 24
    assert eps[0]["air_date"]


def test_cached_token_is_returned_without_the_lock(monkeypatch):
    """A warm token for the same key must not wait on a login in progress."""
    tvdb_client._token_state.key, tvdb_client._token_state.token = "k", "warm"
    monkeypatch.setattr(tvdb_client, "_login", lambda key: pytest.fail("logged in again"))
    assert tvdb_client._token_lock.acquire(blocking=False)
    try:
        assert tvdb_client._token("k") == "warm"
    finally:
        tvdb_client._token_lock.release()


# #959: "HTTP 401" alone could not say whether TheTVDB refused the key at login
# or refused the token on the data request, nor which key was in use.
def _capture_warnings(monkeypatch):
    warnings = []
    monkeypatch.setattr(tvdb_client.logger, "warning", lambda msg: warnings.append(msg))
    return warnings


def test_login_rejection_names_login_tvdb_reason_and_key_source(monkeypatch):
    warnings = _capture_warnings(monkeypatch)
    _install(
        monkeypatch,
        login=_Resp(401, {"status": "failure", "message": "InvalidAPIKey: apikey invalid"}),
    )
    assert tvdb_client.fetch_season_roster(82046, 1, api_key="secret-key") is None
    assert len(warnings) == 1
    msg = warnings[0]
    assert "82046 S1" in msg
    assert "login" in msg
    assert "HTTP 401" in msg
    assert "InvalidAPIKey: apikey invalid" in msg
    assert "key from Settings" in msg
    assert "secret-key" not in msg


def test_login_rejection_identifies_the_built_in_key(monkeypatch):
    monkeypatch.setenv("TVDB_API_KEY", "shipped-key")
    warnings = _capture_warnings(monkeypatch)
    _install(monkeypatch, login=_Resp(401, {"message": "InvalidAPIKey: apikey invalid"}))
    assert tvdb_client.fetch_season_roster(82046, 1, api_key="shipped-key") is None
    assert "built-in key" in warnings[0]
    assert "shipped-key" not in warnings[0]


def test_data_401_after_relogin_names_the_episodes_request(monkeypatch):
    warnings = _capture_warnings(monkeypatch)
    _install(monkeypatch, gets=[_Resp(401, {"message": "Unauthorized"})] * 5)
    assert tvdb_client.fetch_season_roster(82046, 1, api_key="k") is None
    msg = warnings[0]
    assert "episodes request" in msg and "HTTP 401" in msg and "Unauthorized" in msg
    assert "login" not in msg


def test_rejection_reason_is_one_bounded_line(monkeypatch):
    warnings = _capture_warnings(monkeypatch)
    _install(monkeypatch, login=_Resp(401, {"message": "bad\nforged line" + "x" * 500}))
    assert tvdb_client.fetch_season_roster(1, 1, api_key="k") is None
    assert "\n" not in warnings[0]
    assert len(warnings[0]) < 400


def test_rejection_without_json_body_still_reports_status(monkeypatch):
    class _NoJson(_Resp):
        def json(self):
            raise ValueError("not json")

    warnings = _capture_warnings(monkeypatch)
    _install(monkeypatch, login=_NoJson(401, None))
    assert tvdb_client.fetch_season_roster(1, 1, api_key="k") is None
    assert "login" in warnings[0] and "HTTP 401" in warnings[0]


def test_network_failure_log_names_the_key_source_too(monkeypatch):
    warnings = _capture_warnings(monkeypatch)

    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(tvdb_client.requests, "post", boom)
    monkeypatch.setattr(tvdb_client.time, "sleep", lambda s: None)
    assert tvdb_client.fetch_season_roster(82046, 1, api_key="secret-key") is None
    assert "down" in warnings[0] and "key from Settings" in warnings[0]
    assert "secret-key" not in warnings[0]


# #1005: every failure used to come back as None, so the numbering switch could
# only say "unavailable". load_season_roster says which failure it was.
def _failure(monkeypatch, *, api_key="k", **install):
    _install(monkeypatch, **install)
    with pytest.raises(tvdb_client.TvdbLookupError) as caught:
        tvdb_client.load_season_roster(82046, 1, api_key=api_key)
    return caught.value


def test_load_names_a_missing_key():
    with pytest.raises(tvdb_client.TvdbLookupError) as caught:
        tvdb_client.load_season_roster(82046, 1, api_key="")
    assert caught.value.reason == "no_key"


def test_load_names_a_rejected_key_and_its_source_but_not_the_key(monkeypatch):
    rejected = _Resp(401, {"message": "InvalidAPIKey: apikey invalid"})
    error = _failure(monkeypatch, api_key="secret-key", login=rejected)
    assert error.reason == "key_rejected"
    assert "key from Settings" in str(error) and "secret-key" not in str(error)

    monkeypatch.setenv("TVDB_API_KEY", "shipped-key")
    assert "built-in key" in str(_failure(monkeypatch, api_key="shipped-key", login=rejected))


def test_load_names_an_outage(monkeypatch):
    assert _failure(monkeypatch, gets=[_Resp(503, {})] * 5).reason == "unavailable"


def test_load_does_not_blame_the_key_for_a_refused_episodes_request(monkeypatch):
    error = _failure(monkeypatch, gets=[_Resp(401, {})] * 5)
    assert error.reason == "refused" and "HTTP 401" in str(error)


def test_load_names_a_series_thetvdb_does_not_have(monkeypatch):
    error = _failure(monkeypatch, gets=[_Resp(404, {})] * 5)
    assert error.reason == "no_show" and "82046" in str(error)


def test_load_names_a_season_thetvdb_does_not_have(monkeypatch):
    """TheTVDB answers 200 with no episodes: not an outage, and not retried."""
    error = _failure(monkeypatch, gets=[_Resp(200, {"data": {"episodes": []}})])
    assert error.reason == "no_season" and "season 1" in str(error)


def test_load_tvdb_id_tells_a_failed_lookup_from_a_missing_link(monkeypatch):
    monkeypatch.setattr(tmdb_client.tmdb_persistent_cache, "get", lambda k: None)
    monkeypatch.setattr(tmdb_client, "_tmdb_get_json", lambda *a, **k: {"tvdb_id": None})
    assert tmdb_client.load_tvdb_id("1618", "tok") is None
    monkeypatch.setattr(tmdb_client, "_tmdb_get_json", lambda *a, **k: None)
    with pytest.raises(tmdb_client.TvdbIdLookupError):
        tmdb_client.load_tvdb_id("1618", "tok")
    assert tmdb_client.fetch_tvdb_id("1618", "tok") is None
