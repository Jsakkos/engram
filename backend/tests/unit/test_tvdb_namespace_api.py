"""Episode-namespace API (spec 2026-10-08)."""

import json
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.routes import get_session
from app.main import app
from app.models.disc_job import ContentType, DiscJob, JobState
from app.models.show_ordering import ShowOrderingPreference
from tests.unit.conftest import _unit_session_factory

_DIVERGENCE = {"season": 1, "tmdb": 24, "tvdb": 26}


@pytest.fixture
async def client():
    async def override():
        async with _unit_session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _job(**kw) -> int:
    fields = dict(
        drive_id="E:",
        volume_label="JL",
        content_type=ContentType.TV,
        tmdb_id=1618,
        detected_title="Justice League",
        detected_season=1,
        state=JobState.REVIEW_NEEDED,
    )
    fields.update(kw)
    async with _unit_session_factory() as s:
        job = DiscJob(**fields)
        s.add(job)
        await s.commit()
        return job.id


async def _show_pref(**kw) -> None:
    async with _unit_session_factory() as s:
        s.add(ShowOrderingPreference(tmdb_id=1618, **kw))
        await s.commit()


@pytest.fixture
def roster_stubs(monkeypatch):
    """Keep the roster offline: a fixed season list, no ordering groups, no cache scan."""
    episodes = [{"episode_number": 1, "name": "Secret Origins", "runtime": 72}]
    state = {"episodes": episodes, "namespaces": []}

    def fake_season_episodes(show, season, key):
        from app.core.episode_namespace import current_namespace

        state["namespaces"].append(current_namespace())
        return state["episodes"]

    monkeypatch.setattr("app.core.episode_namespace.season_episodes", fake_season_episodes)
    monkeypatch.setattr(
        "app.core.episode_ordering.build_ordering_options",
        lambda *a, **k: {
            "available": False,
            "diverges": False,
            "current": a[-1] if a else "aired",
            "options": [
                {
                    "ordering": "aired",
                    "label": "Aired Order",
                    "tmdb_type": 1,
                    "diverges": False,
                    "projection": {},
                }
            ],
        },
    )
    monkeypatch.setattr("app.api.routes.reference_coverage", lambda *a, **k: {})
    return state


@pytest.mark.unit
class TestSwitchEndpoint:
    async def test_switch_to_tvdb_redownloads_and_rematches(self, client, monkeypatch):
        job_id = await _job(tvdb_divergence_json=json.dumps(_DIVERGENCE))
        calls = []

        async def fake_switch(jid, namespace):
            calls.append(("switch", namespace))

        async def fake_restart(jid, show, season, tmdb_id=None):
            calls.append(("restart", show, season, tmdb_id))

        async def fake_rerun(jid, source_preference=None):
            calls.append(("rerun",))

        monkeypatch.setattr(
            "app.services.episode_namespace_service.switch_job_namespace", fake_switch
        )
        from app.services.job_manager import job_manager

        monkeypatch.setattr(job_manager._matching, "restart_subtitle_download", fake_restart)
        monkeypatch.setattr(
            job_manager, "forget_episode_runtimes", lambda jid: calls.append(("forget",))
        )
        monkeypatch.setattr(job_manager, "rerun_matching", fake_rerun)

        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )

        assert resp.status_code == 200
        assert resp.json() == {"job_id": job_id, "episode_namespace": "tvdb"}
        assert calls == [
            ("switch", "tvdb"),
            ("forget",),
            ("restart", "Justice League", 1, 1618),
            ("rerun",),
        ]

    async def test_seasonless_switch_restarts_the_all_seasons_download(self, client, monkeypatch):
        """#886: a job with no season re-downloads every season, never one season."""
        job_id = await _job(detected_season=None, tvdb_divergence_json=json.dumps(_DIVERGENCE))
        calls = []

        async def fake_seasons(tmdb_id):
            calls.append(("seasons", tmdb_id))
            return [1, 2]

        async def fake_switch(jid, namespace, seasons=None):
            calls.append(("switch", namespace, seasons))

        async def fake_cancel(jid):
            calls.append(("cancel", jid))

        async def must_not_restart_one_season(*a, **k):
            raise AssertionError("a seasonless job must not restart a single-season download")

        def fake_all_seasons(jid, show, seasons, tmdb_id=None):
            calls.append(("all_seasons", show, seasons, tmdb_id))

        async def fake_rerun(jid, source_preference=None):
            calls.append(("rerun",))

        from app.services import episode_namespace_service as svc
        from app.services.job_manager import job_manager

        monkeypatch.setattr(svc, "all_season_numbers", fake_seasons)
        monkeypatch.setattr(svc, "switch_job_namespace", fake_switch)
        monkeypatch.setattr(job_manager._matching, "cancel_subtitle_download", fake_cancel)
        monkeypatch.setattr(
            job_manager._matching, "restart_subtitle_download", must_not_restart_one_season
        )
        monkeypatch.setattr(
            job_manager._matching, "start_subtitle_download_all_seasons", fake_all_seasons
        )
        monkeypatch.setattr(job_manager, "forget_episode_runtimes", lambda jid: None)
        monkeypatch.setattr(job_manager, "rerun_matching", fake_rerun)

        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )

        assert resp.status_code == 200, resp.text
        # One season lookup, before the switch, shared by the crosswalk and the
        # restart: the two cannot disagree, and a failed lookup changes nothing.
        assert calls == [
            ("seasons", 1618),
            ("switch", "tvdb", [1, 2]),
            ("cancel", job_id),
            ("all_seasons", "Justice League", [1, 2], 1618),
            ("rerun",),
        ]

    async def test_seasonless_switch_without_a_season_list_changes_nothing(
        self, client, monkeypatch
    ):
        from app.services import episode_namespace_service as svc
        from app.services.job_manager import job_manager

        job_id = await _job(detected_season=None)

        async def no_seasons(tmdb_id):
            return []

        async def must_not_run(*a, **k):
            raise AssertionError("nothing may run when the seasons are unknown")

        monkeypatch.setattr(svc, "all_season_numbers", no_seasons)
        monkeypatch.setattr(svc, "switch_job_namespace", must_not_run)
        monkeypatch.setattr(job_manager._matching, "cancel_subtitle_download", must_not_run)
        monkeypatch.setattr(job_manager, "rerun_matching", must_not_run)

        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )
        assert resp.status_code == 503
        assert "seasons" in resp.json()["detail"]

    @pytest.mark.parametrize(("temporary", "status"), [(True, 503), (False, 409)])
    async def test_tvdb_refusal_reports_its_reason_and_nothing_runs(
        self, client, monkeypatch, temporary, status
    ):
        from app.services import episode_namespace_service as svc
        from app.services.job_manager import job_manager

        job_id = await _job()

        async def unavailable(jid, namespace):
            raise svc.TvdbUnavailableError("TheTVDB has no season 20.", temporary=temporary)

        async def must_not_run(*a, **k):
            raise AssertionError("re-match must not run when the switch failed")

        monkeypatch.setattr(svc, "switch_job_namespace", unavailable)
        monkeypatch.setattr(job_manager, "rerun_matching", must_not_run)
        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )
        assert resp.status_code == status
        assert resp.json()["detail"] == "TheTVDB has no season 20. Numbering was not changed."

    @pytest.mark.parametrize("namespace", ["tmdb", "tvdb"])
    async def test_reselecting_the_current_namespace_retries_matching(
        self, client, monkeypatch, namespace
    ):
        """#936: picking the numbering the job already uses re-runs the download and
        the match (a retry after a failed cycle) without touching the numbering or
        the show's preference."""
        from app.services import episode_namespace_service as svc
        from app.services.job_manager import job_manager

        job_id = await _job(episode_namespace=namespace, episode_crosswalk_json='{"kept": 1}')
        calls = []

        async def must_not_switch(*args, **kwargs):
            raise AssertionError("a retry must not re-run the numbering switch")

        async def fake_restart(jid, show, season, tmdb_id=None):
            calls.append(("restart", show, season, tmdb_id))

        async def fake_rerun(jid, source_preference=None):
            calls.append(("rerun",))

        monkeypatch.setattr(svc, "switch_job_namespace", must_not_switch)
        monkeypatch.setattr(job_manager._matching, "restart_subtitle_download", fake_restart)
        monkeypatch.setattr(
            job_manager, "forget_episode_runtimes", lambda jid: calls.append(("forget",))
        )
        monkeypatch.setattr(job_manager, "rerun_matching", fake_rerun)

        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": namespace}
        )

        assert resp.status_code == 200
        assert resp.json() == {"job_id": job_id, "episode_namespace": namespace}
        assert calls == [("forget",), ("restart", "Justice League", 1, 1618), ("rerun",)]
        async with _unit_session_factory() as s:
            job = await s.get(DiscJob, job_id)
            assert job.episode_namespace == namespace
            assert job.episode_crosswalk_json == '{"kept": 1}'
            assert await s.get(ShowOrderingPreference, 1618) is None

    async def test_unknown_namespace_is_422(self, client):
        job_id = await _job()
        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "imdb"}
        )
        assert resp.status_code == 422

    async def test_unknown_job_is_404(self, client):
        resp = await client.post("/api/jobs/99999/episode-namespace", json={"namespace": "tvdb"})
        assert resp.status_code == 404

    @pytest.mark.parametrize("state", [s for s in JobState if s != JobState.REVIEW_NEEDED])
    async def test_refused_outside_review(self, client, monkeypatch, state):
        from app.services import episode_namespace_service as svc

        job_id = await _job(state=state)

        async def must_not_switch(jid, namespace):
            raise AssertionError("switch must only run in review")

        monkeypatch.setattr(svc, "switch_job_namespace", must_not_switch)
        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )
        assert resp.status_code == 409
        assert resp.json()["detail"] == (
            "Episode numbering can only be changed while the disc is in review."
        )

    async def test_real_service_persists_namespace_crosswalk_and_preference(
        self, client, monkeypatch
    ):
        from app.services import episode_namespace_service as svc
        from app.services.job_manager import job_manager

        tmdb_eps = [{"episode_number": 1, "name": "Secret Origins"}] + [
            {"episode_number": i, "name": f"Ep {i}"} for i in range(2, 25)
        ]
        tvdb_eps = [{"episode_number": i, "name": f"Secret Origins ({i})"} for i in (1, 2, 3)] + [
            {"episode_number": i, "name": f"Ep {i - 2}"} for i in range(4, 27)
        ]

        async def fake_rosters(tmdb_id, season, config, tvdb_id):
            return 76320, tmdb_eps, tvdb_eps

        async def noop(*a, **k):
            return None

        monkeypatch.setattr(svc, "_rosters", fake_rosters)
        monkeypatch.setattr(job_manager._matching, "restart_subtitle_download", noop)
        monkeypatch.setattr(job_manager, "forget_episode_runtimes", lambda jid: None)
        monkeypatch.setattr(job_manager, "rerun_matching", noop)

        job_id = await _job(tvdb_divergence_json=json.dumps(_DIVERGENCE))
        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )
        assert resp.status_code == 200

        async with _unit_session_factory() as s:
            job = await s.get(DiscJob, job_id)
            pref = await s.get(ShowOrderingPreference, 1618)
        assert job.episode_namespace == "tvdb"
        assert json.loads(job.episode_crosswalk_json)["S01E04"] == "S01E02"
        assert job.tvdb_divergence_json is None
        assert pref.ordering == "tvdb"
        assert pref.tvdb_id == 76320

    async def test_review_finished_during_the_fetch_is_refused(self, client, monkeypatch):
        """The route's review check runs before the TheTVDB round trips; the
        service re-checks at the write so a review finished meanwhile wins."""
        from sqlalchemy import update

        from app.services import episode_namespace_service as svc
        from app.services.job_manager import job_manager

        job_id = await _job()
        rerun = []

        async def rosters_while_review_finishes(tmdb_id, season, config, tvdb_id):
            async with _unit_session_factory() as s:
                await s.execute(
                    update(DiscJob).where(DiscJob.id == job_id).values(state=JobState.ORGANIZING)
                )
                await s.commit()
            return 76320, [{"episode_number": 1, "name": "A"}], [{"episode_number": 1, "name": "A"}]

        async def record(*a, **k):
            rerun.append(a)

        monkeypatch.setattr(svc, "_rosters", rosters_while_review_finishes)
        monkeypatch.setattr(job_manager, "rerun_matching", record)

        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )

        assert resp.status_code == 409
        assert "in review" in resp.json()["detail"]
        assert rerun == []
        async with _unit_session_factory() as s:
            job = await s.get(DiscJob, job_id)
            pref = await s.get(ShowOrderingPreference, 1618)
        assert job.episode_namespace == "tmdb"
        assert pref is None

    async def test_second_switch_while_one_runs_is_refused(self, client, monkeypatch):
        from app.api import routes

        job_id = await _job()
        monkeypatch.setattr(routes, "_namespace_switches_in_flight", {job_id})

        resp = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )

        assert resp.status_code == 409
        assert "already being changed" in resp.json()["detail"]

    async def test_in_flight_guard_is_released_after_success_and_failure(self, client, monkeypatch):
        from app.api import routes
        from app.services import episode_namespace_service as svc
        from app.services.job_manager import job_manager

        async def noop(*a, **k):
            return None

        async def unavailable(jid, namespace):
            raise svc.TvdbUnavailableError("down", temporary=True)

        monkeypatch.setattr(svc, "switch_job_namespace", noop)
        monkeypatch.setattr(job_manager._matching, "restart_subtitle_download", noop)
        monkeypatch.setattr(job_manager, "forget_episode_runtimes", lambda jid: None)
        monkeypatch.setattr(job_manager, "rerun_matching", noop)
        job_id = await _job()

        ok = await client.post(f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"})
        assert ok.status_code == 200
        assert job_id not in routes._namespace_switches_in_flight

        monkeypatch.setattr(svc, "switch_job_namespace", unavailable)
        down = await client.post(
            f"/api/jobs/{job_id}/episode-namespace", json={"namespace": "tvdb"}
        )
        assert down.status_code == 503
        assert job_id not in routes._namespace_switches_in_flight


@pytest.mark.unit
async def test_llm_match_runs_under_the_job_namespace(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.api import routes
    from app.core.curator import curator
    from app.core.episode_namespace import current_namespace

    seen = []

    async def fake_match(**kwargs):
        seen.append(current_namespace())
        return None

    cfg = SimpleNamespace(
        ai_episode_matching_enabled=True,
        ai_provider="anthropic",
        ai_api_key="k",
        ai_model="",
        ai_local_base_url="",
        tmdb_api_key="t",
    )
    matcher = MagicMock()
    matcher.transcribe_full.return_value = "some transcript"
    monkeypatch.setattr("app.services.config_service.get_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr("app.core.ai_client.ai_is_configured", lambda *a: True)
    monkeypatch.setattr(curator, "_ensure_initialized", lambda *a, **k: True)
    monkeypatch.setattr(curator, "_matcher", matcher)
    monkeypatch.setattr("app.matcher.tmdb_client.fetch_show_id", lambda name: 1618)
    monkeypatch.setattr("app.services.ripping_helpers.find_staging_file", lambda j, t: tmp_path)
    monkeypatch.setattr("app.matcher.llm_episode_matcher.match_episode_via_llm", fake_match)

    job = DiscJob(
        drive_id="E:",
        volume_label="JL",
        detected_title="Justice League",
        detected_season=1,
        episode_namespace="tvdb",
    )
    outcome = await routes._run_llm_match_for_title(title=SimpleNamespace(id=1), job=job)
    assert outcome.reason == "no_match"
    assert seen == ["tvdb"]


@pytest.mark.unit
async def test_dismiss_endpoint(client):
    resp = await client.post("/api/shows/1618/tvdb-suggestion/dismiss")
    assert resp.status_code == 200
    get = await client.get("/api/shows/1618/ordering")
    assert get.json()["tvdb_suggestion_dismissed"] is True
    assert get.json()["source"] == "default"


@pytest.mark.unit
class TestRosterNamespace:
    async def test_tmdb_job_reports_source_and_suggestion(self, client, roster_stubs):
        job_id = await _job(tvdb_divergence_json=json.dumps(_DIVERGENCE))
        resp = await client.get(f"/api/jobs/{job_id}/season-roster")
        body = resp.json()
        assert body["available"] is True
        assert body["episode_source"] == "tmdb"
        assert body["tvdb_suggestion"] == _DIVERGENCE
        # Divergence known: TheTVDB is offered beside the TMDB orderings.
        assert [o["ordering"] for o in body["ordering_options"]] == ["aired", "tvdb"]
        assert body["current_ordering"] == "aired"
        assert roster_stubs["namespaces"] == ["tmdb"]

    async def test_seasonless_job_gets_the_suggestion_after_its_download(
        self, client, roster_stubs, monkeypatch
    ):
        """#876: the all-seasons download runs the same decision, so the review
        page of a job without a season suggests TheTVDB like a single-season one."""
        from app.models.app_config import AppConfig
        from app.services import episode_namespace_service as svc
        from app.services.matching_coordinator import MatchingCoordinator

        tmdb = [{"episode_number": i, "name": f"Ep {i}"} for i in range(1, 25)]
        tvdb = [{"episode_number": i, "name": f"Ep {i}"} for i in range(1, 27)]
        same = [{"episode_number": i, "name": f"Two {i}"} for i in range(1, 14)]

        async def fake_config():
            return AppConfig(tmdb_api_key="tok", tvdb_api_key="k")

        async def _noop(*a, **k):
            return None

        monkeypatch.setattr("app.services.config_service.get_config", fake_config)
        monkeypatch.setattr(svc.tmdb_client, "load_tvdb_id", lambda show, key: 76290)
        monkeypatch.setattr(
            svc.tmdb_client, "fetch_season_episodes", lambda s, n, k: {1: tmdb, 2: same}[n]
        )
        monkeypatch.setattr(
            svc.tvdb_client, "load_season_roster", lambda t, n, api_key: {1: tvdb, 2: same}[n]
        )
        monkeypatch.setattr(
            "app.matcher.testing_service.download_subtitles",
            lambda show, season, **kw: {"episodes": [], "show_name": show},
        )
        monkeypatch.setattr(
            "app.services.matching_coordinator.ws_manager.broadcast_subtitle_event", _noop
        )
        monkeypatch.setattr("app.api.routes.get_number_of_seasons", lambda show: 2)

        job_id = await _job(detected_season=None)
        coord = MatchingCoordinator(MagicMock(), MagicMock())
        await coord.download_subtitles_all_seasons(job_id, "Justice League", [1, 2], tmdb_id=1618)

        body = (await client.get(f"/api/jobs/{job_id}/season-roster?season=1")).json()
        assert body["available"] is True
        assert body["tvdb_suggestion"] == _DIVERGENCE
        assert "tvdb" in [o["ordering"] for o in body["ordering_options"]]

    async def test_dismissed_suggestion_is_not_offered(self, client, roster_stubs):
        await _show_pref(tvdb_suggestion_dismissed=True)
        job_id = await _job(tvdb_divergence_json=json.dumps(_DIVERGENCE))
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        assert body["tvdb_suggestion"] is None

    async def test_plain_tmdb_job_has_no_tvdb_option(self, client, roster_stubs, monkeypatch):
        """No TheTVDB key at all: nothing to offer."""
        monkeypatch.delenv("TVDB_API_KEY", raising=False)
        job_id = await _job()
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        assert body["episode_source"] == "tmdb"
        assert body["tvdb_suggestion"] is None
        assert [o["ordering"] for o in body["ordering_options"]] == ["aired"]

    async def test_configured_tvdb_is_offered_in_review_without_a_divergence(
        self, client, roster_stubs, monkeypatch
    ):
        """#862: with a key configured, a disc in review can always be switched,
        not only when the one-shot divergence check fired."""
        monkeypatch.setenv("TVDB_API_KEY", "tvdb-test-key")
        job_id = await _job()
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        options = {o["ordering"]: o for o in body["ordering_options"]}
        assert list(options) == ["aired", "tvdb"]
        # Offered, but not claimed to renumber anything: no divergence is known.
        assert options["tvdb"]["diverges"] is False
        assert body["ordering_available"] is True
        assert body["ordering_diverges"] is False
        assert body["current_ordering"] == "aired"
        assert body["tvdb_suggestion"] is None

    async def test_configured_tvdb_is_not_offered_outside_review(
        self, client, roster_stubs, monkeypatch
    ):
        """The switch endpoint only accepts REVIEW_NEEDED, so nothing to offer elsewhere."""
        monkeypatch.setenv("TVDB_API_KEY", "tvdb-test-key")
        job_id = await _job(state=JobState.MATCHING)
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        assert [o["ordering"] for o in body["ordering_options"]] == ["aired"]

    async def test_tvdb_job_roster(self, client, roster_stubs):
        await _show_pref(ordering="tvdb")
        job_id = await _job(episode_namespace="tvdb")
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        assert body["available"] is True
        assert body["episode_source"] == "tvdb"
        assert body["current_ordering"] == "tvdb"
        assert body["tvdb_suggestion"] is None
        assert [o["ordering"] for o in body["ordering_options"]].count("tvdb") == 1
        assert body["ordering_available"] is True
        # The roster was fetched under the job's namespace.
        assert roster_stubs["namespaces"] == ["tvdb"]

    async def test_tvdb_job_blanks_tmdb_projections(self, client, roster_stubs, monkeypatch):
        """TMDB groups projected over TheTVDB roster pairs are meaningless: the
        options stay (so the user can switch back) but carry no projection."""
        monkeypatch.setattr(
            "app.core.episode_ordering.build_ordering_options",
            lambda *a, **k: {
                "available": True,
                "diverges": True,
                "current": "aired",
                "options": [
                    {
                        "ordering": "aired",
                        "label": "Aired Order",
                        "tmdb_type": 1,
                        "diverges": False,
                        "projection": {"S01E01": "S01E01"},
                    },
                    {
                        "ordering": "dvd",
                        "label": "DVD Order",
                        "tmdb_type": 3,
                        "diverges": True,
                        "projection": {"S01E01": "S01E05"},
                    },
                ],
            },
        )
        await _show_pref(ordering="tvdb")
        job_id = await _job(episode_namespace="tvdb")
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        options = {o["ordering"]: o for o in body["ordering_options"]}
        assert set(options) == {"aired", "dvd", "tvdb"}
        for name in ("aired", "dvd"):
            assert options[name]["projection"] == {}
            assert options[name]["diverges"] is False

    async def test_tvdb_pref_with_tmdb_fallback_still_offers_tvdb(self, client, roster_stubs):
        await _show_pref(ordering="tvdb")
        job_id = await _job(
            episode_namespace="tmdb",
            episode_namespace_note="TheTVDB unavailable; matched with TMDB numbering",
        )
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        assert body["episode_source"] == "tmdb"
        assert body["current_ordering"] == "tvdb"
        assert [o["ordering"] for o in body["ordering_options"]].count("tvdb") == 1
        assert body["namespace_note"] == "TheTVDB unavailable; matched with TMDB numbering"

    async def test_empty_tvdb_roster_names_thetvdb(self, client, roster_stubs):
        roster_stubs["episodes"] = []
        job_id = await _job(episode_namespace="tvdb")
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        assert body["available"] is False
        assert body["reason"] == "Could not load season episodes from TheTVDB"

    async def test_empty_tmdb_roster_keeps_tmdb_reason(self, client, roster_stubs):
        roster_stubs["episodes"] = []
        job_id = await _job()
        body = (await client.get(f"/api/jobs/{job_id}/season-roster")).json()
        assert body["available"] is False
        assert body["reason"] == "Could not load season episodes from TMDB"

    async def test_coverage_scan_runs_in_the_job_namespace(self, client, roster_stubs, monkeypatch):
        seen = []

        def fake_coverage(*a, **k):
            from app.core.episode_namespace import current_namespace

            seen.append(current_namespace())
            return {}

        monkeypatch.setattr("app.api.routes.reference_coverage", fake_coverage)
        job_id = await _job(episode_namespace="tvdb")
        await client.get(f"/api/jobs/{job_id}/season-roster")
        assert seen == ["tvdb"]


@pytest.mark.unit
async def test_job_detail_carries_namespace_fields(client):
    job_id = await _job(
        episode_namespace="tvdb",
        episode_namespace_note="note",
        tvdb_divergence_json=json.dumps(_DIVERGENCE),
    )
    body = (await client.get(f"/api/jobs/{job_id}/detail")).json()
    assert body["episode_namespace"] == "tvdb"
    assert body["episode_namespace_note"] == "note"
    assert json.loads(body["tvdb_divergence_json"]) == _DIVERGENCE


@pytest.mark.unit
class TestManualSubtitleNamespace:
    """An uploaded subtitle for a TVDB job is classified and filed in TVDB numbering."""

    async def test_preview_and_commit_run_in_the_job_namespace(self, client, monkeypatch):
        seen = []

        def fake_classify(*a, **k):
            from app.core.episode_namespace import current_namespace

            seen.append(("preview", current_namespace()))
            return []

        def fake_commit(*a, **k):
            from app.core.episode_namespace import current_namespace

            seen.append(("commit", current_namespace()))
            return []

        monkeypatch.setattr("app.api.routes.classify_files", fake_classify)
        monkeypatch.setattr("app.api.routes.commit_files", fake_commit)
        job_id = await _job(episode_namespace="tvdb")

        r1 = await client.post(f"/api/jobs/{job_id}/subtitles/preview", json={"files": []})
        r2 = await client.post(f"/api/jobs/{job_id}/subtitles/commit", json={"files": []})
        assert r1.status_code == 200 and r2.status_code == 200
        assert seen == [("preview", "tvdb"), ("commit", "tvdb")]
