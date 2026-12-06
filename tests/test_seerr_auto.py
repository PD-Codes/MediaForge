"""Seerr auto-download (web/seerr_auto.py): what it takes as a match, what it
downloads, and when it approves.

The rule everything here guards: a request is only ever acted on with an id
from the source itself that matches the request -- never on a title alone --
and a pending request is only approved once the download is under way.
"""

import uuid

import pytest

from mediaforge.web import seerr_auto as sa


@pytest.fixture()
def clean_settings(app):
    """Leave the auto-download settings as they were found."""
    from mediaforge.web.db import get_setting, set_setting

    keys = (sa.K_ENABLED, sa.K_INTERVAL, sa.K_SPECIALS, sa.K_PATHS)
    with app.app_context():
        before = {k: get_setting(k) for k in keys}
    yield
    with app.app_context():
        for key, value in before.items():
            set_setting(key, value if value is not None else "")


def _details(imdb="tt0000001", name="Some Show", **extra):
    det = {"name": name, "originalName": name, "externalIds": {"imdbId": imdb}}
    det.update(extra)
    return det


def _wire_sources(monkeypatch, hits, page_ids, tmdb_ok=False):
    """hits: {source_id: {term: [urls]}}, page_ids: {url: "tt..." / "" / None}."""
    searched = []

    def fake_search(source_id, term):
        searched.append((source_id, term))
        return list(hits.get(source_id, {}).get(term, []))

    monkeypatch.setattr(sa, "_search", fake_search)
    monkeypatch.setattr(sa, "_catalogue_urls", lambda source_id, tmdb_id: [])
    monkeypatch.setattr(sa, "_page_imdb", lambda source_id, url, is_movie: page_ids.get(url))
    monkeypatch.setattr(sa, "_tmdb_configured", lambda: tmdb_ok)
    return searched


A1 = "https://aniworld.to/anime/stream/show-a"
A2 = "https://aniworld.to/anime/stream/show-a-reupload"
S1 = "https://serienstream.to/serie/show-a"


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def test_a_single_hit_with_the_requests_imdb_is_the_match(monkeypatch):
    _wire_sources(monkeypatch, {"aniworld": {"Some Show": [A1]}}, {A1: "tt0000001"})
    assert sa.find_match(_details(), 42, "tv") == {"state": "match", "source": "aniworld", "url": A1}


def test_a_title_match_with_another_id_is_no_match(monkeypatch):
    _wire_sources(monkeypatch, {"aniworld": {"Some Show": [A1]}}, {A1: "tt9999999"})
    assert sa.find_match(_details(), 42, "tv")["state"] == sa.S_NO_MATCH


def test_the_next_source_is_tried_when_the_first_has_no_verified_hit(monkeypatch):
    _wire_sources(monkeypatch,
                  {"aniworld": {"Some Show": [A1]}, "sto": {"Some Show": [S1]}},
                  {A1: "tt9999999", S1: "tt0000001"})
    assert sa.find_match(_details(), 42, "tv")["source"] == "sto"


def test_two_pages_with_the_same_id_on_one_source_are_ambiguous(monkeypatch):
    _wire_sources(monkeypatch, {"aniworld": {"Some Show": [A1, A2]}},
                  {A1: "tt0000001", A2: "tt0000001"})
    assert sa.find_match(_details(), 42, "tv")["state"] == sa.S_AMBIGUOUS


def test_pages_without_any_id_cannot_be_verified(monkeypatch):
    _wire_sources(monkeypatch, {"aniworld": {"Some Show": [A1]}}, {A1: ""})
    assert sa.find_match(_details(), 42, "tv")["state"] == sa.S_NO_ID


def test_without_an_imdb_id_nothing_is_searched_unless_tmdb_can_verify(monkeypatch):
    searched = _wire_sources(monkeypatch, {"aniworld": {"Some Show": [A1]}}, {A1: "tt0000001"})
    assert sa.find_match(_details(imdb=""), 42, "tv")["state"] == sa.S_NO_ID
    assert searched == []

    _wire_sources(monkeypatch, {"aniworld": {"Some Show": [A1]}}, {A1: "tt0000001"}, tmdb_ok=True)
    monkeypatch.setattr(sa, "_tmdb_of_imdb", lambda imdb, media_type: "42")
    assert sa.find_match(_details(imdb=""), 42, "tv")["state"] == "match"


def test_a_looser_spelling_is_only_searched_when_the_exact_one_finds_nothing(monkeypatch):
    searched = _wire_sources(monkeypatch, {"aniworld": {"Show": [A1]}}, {A1: "tt0000001"})
    match = sa.find_match(_details(name="Show: The Subtitle"), 42, "tv")
    assert match["state"] == "match"
    aniworld_terms = [term for source, term in searched if source == "aniworld"]
    assert aniworld_terms == ["Show: The Subtitle", "Show"]


def test_movies_are_only_looked_for_where_movies_can_be_verified(monkeypatch):
    searched = _wire_sources(monkeypatch, {}, {})
    det = {"title": "A Film", "originalTitle": "A Film", "imdbId": "tt0000002"}
    assert sa.find_match(det, 7, "movie")["state"] == sa.S_NO_MATCH
    assert {source for source, _term in searched} == {"aniworld"}


@pytest.mark.parametrize("value, expected", [
    ("https://www.imdb.com/title/tt0944947/", "tt0944947"),
    ("TT0944947", "tt0944947"),
    ("", ""),
    (None, ""),
    ("12345", ""),
])
def test_imdb_ids_are_normalised(value, expected):
    assert sa._norm_imdb(value) == expected


# ---------------------------------------------------------------------------
# Downloading through Auto-Sync
# ---------------------------------------------------------------------------

@pytest.fixture()
def fake_sync(app, monkeypatch):
    """Replace the Auto-Sync run with one that writes a given report."""
    from mediaforge.web import autosync_worker as aw

    state = {"report": {}, "jobs": []}

    def _fake(job, report=None, **kwargs):
        state["jobs"].append(dict(job))
        report.update(state["report"])
        return report

    monkeypatch.setattr(aw, "_run_autosync_for_job", _fake)
    yield state


def _series_url():
    return f"https://aniworld.to/anime/stream/pytest-seerr-{uuid.uuid4().hex[:10]}"


def _job_for(app, url):
    from mediaforge.web.db import find_autosync_by_url, remove_autosync_job
    with app.app_context():
        job = find_autosync_by_url(url)
        if job:
            remove_autosync_job(job["id"])
    return job


def test_a_finished_series_with_everything_queued_leaves_no_job(app, fake_sync, clean_settings):
    url = _series_url()
    fake_sync["report"] = {"ok": True, "would_queue": 12, "episodes_online": 12, "episodes_local": 0}
    det = _details(status="Ended", seasons=[{"seasonNumber": 0, "episodeCount": 3},
                                            {"seasonNumber": 1, "episodeCount": 12}])
    with app.app_context():
        outcome = sa._run_job("aniworld", url, "Some Show", det, is_movie=False, films_only=False)
    assert outcome["state"] == sa.S_QUEUED and outcome["started"] is True
    assert _job_for(app, url) is None
    # Owned by "seerr", all seasons except 0, in the global default language.
    job = fake_sync["jobs"][0]
    assert job["added_by"] == sa.ADDED_BY
    assert '"0": false' in job["episode_filter"]
    assert job["language"] == sa.default_language()


@pytest.mark.parametrize("report, det", [
    # Still running on TMDB.
    ({"ok": True, "would_queue": 5, "episodes_online": 5}, _details(status="Returning Series")),
    # The source lists fewer episodes than TMDB.
    ({"ok": True, "would_queue": 5, "episodes_online": 5},
     _details(status="Ended", seasons=[{"seasonNumber": 1, "episodeCount": 8}])),
    # Online, but not in the language yet.
    ({"ok": True, "would_queue": 3, "episodes_online": 5},
     _details(status="Ended", seasons=[{"seasonNumber": 1, "episodeCount": 5}])),
])
def test_the_job_stays_while_more_is_to_come(app, fake_sync, report, det):
    url = _series_url()
    fake_sync["report"] = report
    with app.app_context():
        outcome = sa._run_job("aniworld", url, "Some Show", det, is_movie=False, films_only=False)
    assert outcome["state"] == sa.S_AUTOSYNC
    assert _job_for(app, url) is not None


def test_a_failed_sync_leaves_no_half_done_job(app, fake_sync):
    url = _series_url()
    fake_sync["report"] = {"ok": False, "blocked": "path_unavailable"}
    with app.app_context():
        outcome = sa._run_job("aniworld", url, "Some Show", _details(), is_movie=False, films_only=False)
    assert outcome == {"state": sa.S_ERROR, "detail": "path_unavailable"}
    assert _job_for(app, url) is None


def test_a_verified_page_with_nothing_online_is_not_taken(app, fake_sync):
    url = _series_url()
    fake_sync["report"] = {"ok": True, "would_queue": 0, "episodes_online": 0}
    with app.app_context():
        outcome = sa._run_job("aniworld", url, "A Film", {}, is_movie=True, films_only=True)
    assert outcome["state"] == sa.S_NO_MATCH
    assert _job_for(app, url) is None


def test_someone_elses_job_does_the_work_and_approval_waits(app, fake_sync, monkeypatch):
    from mediaforge.web import autosync_worker as aw
    from mediaforge.web.db import add_autosync_job

    url = _series_url()
    synced = []
    monkeypatch.setattr(aw, "request_manual_sync",
                        lambda job_id, **kw: synced.append(job_id) or "queued")
    with app.app_context():
        job_id = add_autosync_job(title="Mine", series_url=url, language="German Dub",
                                  provider="VOE", added_by="test-admin")
        outcome = sa._run_job("aniworld", url, "Some Show", _details(), is_movie=False, films_only=False)
    assert outcome["state"] == sa.S_AUTOSYNC and outcome["job_id"] == job_id
    assert outcome["started"] is False          # nothing visibly started yet
    assert synced == [job_id] and fake_sync["jobs"] == []
    assert _job_for(app, url) is not None       # the user's job is never removed


def test_a_disabled_job_of_someone_else_is_not_taken_over(app, fake_sync, monkeypatch):
    from mediaforge.web import autosync_worker as aw
    from mediaforge.web.db import add_autosync_job, update_autosync_job

    url = _series_url()
    monkeypatch.setattr(aw, "request_manual_sync", lambda job_id, **kw: "queued")
    with app.app_context():
        job_id = add_autosync_job(title="Mine", series_url=url, language="German Dub",
                                  provider="VOE", added_by="test-admin")
        update_autosync_job(job_id, enabled=0)
        outcome = sa._run_job("aniworld", url, "Some Show", _details(), is_movie=False, films_only=False)
    assert outcome == {"state": sa.S_ERROR, "detail": "existing_job_disabled"}
    _job_for(app, url)


def test_an_own_left_over_job_is_run_again_not_trusted(app, fake_sync):
    from mediaforge.web.db import add_autosync_job

    url = _series_url()
    fake_sync["report"] = {"ok": True, "would_queue": 4, "episodes_online": 4}
    with app.app_context():
        add_autosync_job(title="Some Show", series_url=url, language="German Dub",
                         provider="VOE", added_by=sa.ADDED_BY)
        outcome = sa._run_job("aniworld", url, "Some Show", _details(status="Ended"),
                              is_movie=False, films_only=False)
    assert len(fake_sync["jobs"]) == 1
    assert outcome["state"] == sa.S_QUEUED
    assert _job_for(app, url) is None


@pytest.mark.parametrize("report, language", [
    # Part of it overlaps a queued entry, so the whole group was skipped.
    ({"ok": True, "would_queue": 0, "episodes_online": 10,
      "skipped": [{"reason": "already_queued", "count": 10}]}, "German Dub"),
    # A language chain: the counts do not add up, so it is never "complete".
    ({"ok": True, "would_queue": 6, "episodes_online": 6}, "group:pytest"),
])
def test_uncertain_counts_keep_the_job(app, fake_sync, monkeypatch, report, language):
    from mediaforge.web import language_groups

    monkeypatch.setattr(sa, "default_language", lambda: language)
    monkeypatch.setattr(language_groups, "is_group_ref", lambda value: str(value).startswith("group:"))
    url = _series_url()
    fake_sync["report"] = report
    det = _details(status="Ended", seasons=[{"seasonNumber": 1, "episodeCount": 6}])
    with app.app_context():
        outcome = sa._run_job("aniworld", url, "Some Show", det, is_movie=False, films_only=False)
    assert outcome["state"] == sa.S_AUTOSYNC and outcome["started"] is True
    _job_for(app, url)


def test_nothing_in_the_language_yet_means_no_approval_yet(app, fake_sync):
    url = _series_url()
    fake_sync["report"] = {"ok": True, "would_queue": 0, "episodes_online": 5}
    with app.app_context():
        outcome = sa._run_job("aniworld", url, "Some Show", _details(status="Ended"),
                              is_movie=False, films_only=False)
    assert outcome["state"] == sa.S_AUTOSYNC
    assert outcome["started"] is False and outcome["detail"] == "waiting_start"
    _job_for(app, url)


def test_specials_follow_the_setting(app, clean_settings):
    from mediaforge.web.db import set_setting
    with app.app_context():
        set_setting(sa.K_SPECIALS, "1")
        assert '"include_movies": true' in sa._episode_filter()
        set_setting(sa.K_SPECIALS, "0")
        assert '"0": false' in sa._episode_filter()
        assert '"include_movies": false' in sa._episode_filter()


# ---------------------------------------------------------------------------
# Approval
# ---------------------------------------------------------------------------

@pytest.fixture()
def wired_request(monkeypatch):
    from mediaforge.web.routes import seerr as seerr_routes

    calls = {"approved": [], "download": {"state": sa.S_QUEUED, "detail": "3 queued", "started": True}}
    monkeypatch.setattr(seerr_routes, "_fetch_details",
                        lambda url, key, targets: {targets[0]: _details()})
    monkeypatch.setattr(sa, "find_match",
                        lambda det, tmdb_id, mt: {"state": "match", "source": "aniworld", "url": A1})
    monkeypatch.setattr(sa, "_download", lambda match, title, det, is_movie: dict(calls["download"]))
    monkeypatch.setattr(sa, "_approve",
                        lambda url, key, rid: calls["approved"].append(rid) or True)
    return calls


def _request(rid=7, status=1, media_type="tv"):
    return {"id": rid, "status": status, "createdAt": "2026-12-01T00:00:00Z",
            "media": {"tmdbId": 42}, "_media_type": media_type}


def test_a_pending_request_is_approved_once_its_download_is_under_way(wired_request):
    outcome = sa.process_request("http://seerr", "key", _request(status=1))
    assert outcome["state"] == sa.S_QUEUED and outcome["approved"] is True
    assert wired_request["approved"] == [7]


def test_an_already_approved_request_is_not_approved_again(wired_request):
    outcome = sa.process_request("http://seerr", "key", _request(status=2))
    assert outcome["approved"] is True
    assert wired_request["approved"] == []


def test_nothing_is_approved_when_the_download_did_not_start(wired_request):
    wired_request["download"] = {"state": sa.S_ERROR, "detail": "path_unavailable"}
    outcome = sa.process_request("http://seerr", "key", _request(status=1))
    assert outcome["state"] == sa.S_ERROR
    assert wired_request["approved"] == []

    wired_request["download"] = {"state": sa.S_AUTOSYNC, "detail": "waiting_start", "started": False}
    outcome = sa.process_request("http://seerr", "key", _request(status=1))
    assert outcome["state"] == sa.S_AUTOSYNC and outcome["approved"] is False
    assert wired_request["approved"] == []


def test_a_waiting_approval_is_paid_once_a_download_shows_up(app, monkeypatch):
    from mediaforge.web.db import add_to_queue, get_seerr_auto_states, save_seerr_auto_state

    instance = f"http://seerr-{uuid.uuid4().hex[:8]}"
    url = _series_url()
    approved = []
    monkeypatch.setattr(sa, "_approve", lambda u, k, rid: approved.append(rid) or True)
    request = _request(rid=11, status=1)
    with app.app_context():
        save_seerr_auto_state(instance, 11, state=sa.S_AUTOSYNC, detail="waiting_start",
                              target_url=url, approved=0)
        row = get_seerr_auto_states(instance)[11]
        sa._settle_approval(instance, instance, "key", request, row, 1e12)
        assert approved == []
        add_to_queue("Some Show", url, [url + "/staffel-1/episode-1"], "German Dub", "VOE",
                     username=sa.ADDED_BY, source="sync")
        sa._settle_approval(instance, instance, "key", request, row, 1e12)
        assert approved == [11]
        assert get_seerr_auto_states(instance)[11]["approved"] == 1


def test_a_failed_approval_backs_off(app, monkeypatch):
    from mediaforge.web.db import get_seerr_auto_states, save_seerr_auto_state

    instance = f"http://seerr-{uuid.uuid4().hex[:8]}"
    calls = []
    monkeypatch.setattr(sa, "_approve", lambda u, k, rid: calls.append(rid) and False)
    with app.app_context():
        save_seerr_auto_state(instance, 12, state=sa.S_QUEUED, detail="3 queued", approved=0)
        sa._settle_approval(instance, instance, "key", _request(rid=12), get_seerr_auto_states(instance)[12], 1000.0)
        row = get_seerr_auto_states(instance)[12]
        assert row["approved"] == 0 and row["next_check_at"] == 1000.0 + sa.ERROR_RETRY_SECONDS
        sa._settle_approval(instance, instance, "key", _request(rid=12), row, 1001.0)
    assert calls == [12]


# ---------------------------------------------------------------------------
# The cycle
# ---------------------------------------------------------------------------

def test_a_cycle_goes_oldest_first_keeps_its_limit_and_owes_failed_approvals(app, monkeypatch):
    from mediaforge.web.db import get_seerr_auto_states, save_seerr_auto_state
    from mediaforge.web.routes import seerr as seerr_routes

    instance = f"http://seerr-{uuid.uuid4().hex[:8]}"
    requests = [
        {"id": 3, "status": 1, "createdAt": "2026-12-03"},
        {"id": 1, "status": 1, "createdAt": "2026-12-01"},
        {"id": 2, "status": 1, "createdAt": "2026-12-02"},
        {"id": 4, "status": 1, "createdAt": "2026-12-04"},
        {"id": 5, "status": 1, "createdAt": "2026-12-05"},
    ]
    monkeypatch.setattr(seerr_routes, "_fetch_request_list", lambda url, key: list(requests))
    processed, approved = [], []
    monkeypatch.setattr(sa, "process_request",
                        lambda url, key, req: processed.append(req["id"]) or {"state": sa.S_NO_MATCH})
    monkeypatch.setattr(sa, "_approve", lambda url, key, rid: approved.append(rid) or True)

    with app.app_context():
        # 4 was taken over, but its approval failed; 5 waits for its recheck.
        save_seerr_auto_state(instance, 4, state=sa.S_QUEUED, approved=0)
        save_seerr_auto_state(instance, 5, state=sa.S_NO_MATCH, next_check_at=9e12)
        summary = sa.run_cycle(instance, "key", limit=2)
        states = get_seerr_auto_states(instance)

    assert processed == [1, 2]
    assert summary["checked"] == 2
    assert approved == [4] and states[4]["approved"] == 1
    assert states[1]["state"] == sa.S_NO_MATCH and states[1]["next_check_at"] > 0
    assert 3 not in states


def test_an_error_is_retried_sooner_than_a_missing_match(app, monkeypatch):
    from mediaforge.web.db import get_seerr_auto_states
    from mediaforge.web.routes import seerr as seerr_routes

    instance = f"http://seerr-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(seerr_routes, "_fetch_request_list",
                        lambda url, key: [{"id": 1, "status": 1, "createdAt": "a"},
                                          {"id": 2, "status": 1, "createdAt": "b"}])

    def fake(url, key, req):
        if req["id"] == 1:
            raise sa._Transient("down")
        return {"state": sa.S_NO_MATCH}

    monkeypatch.setattr(sa, "process_request", fake)
    with app.app_context():
        sa.run_cycle(instance, "key")
        states = get_seerr_auto_states(instance)
    assert states[1]["state"] == sa.S_ERROR
    assert states[1]["next_check_at"] < states[2]["next_check_at"]


# ---------------------------------------------------------------------------
# Settings and API
# ---------------------------------------------------------------------------

def test_the_settings_api_is_admin_only(as_user):
    assert as_user("user").get("/api/seerr/auto").status_code == 403
    assert as_user("user").put("/api/seerr/auto", json={"enabled": True}).status_code == 403
    assert as_user("user").post("/api/seerr/auto/run").status_code == 403


def test_invalid_settings_change_nothing(as_user, clean_settings):
    client = as_user("admin")
    before = client.get("/api/seerr/auto").get_json()
    for body, code in (
        ({"enabled": True, "interval_minutes": 1}, "invalid_interval"),
        ({"interval_minutes": "15"}, "invalid_interval"),
        ({"paths": {"sto": {"movies": None}}}, "invalid_paths"),
        ({"paths": {"megakino": {"movies": None}}}, "invalid_paths"),
        ({"paths": {"aniworld": {"series": 987654}}}, "invalid_paths"),
    ):
        resp = client.put("/api/seerr/auto", json=body)
        assert resp.status_code == 400 and resp.get_json()["error"] == code
    assert client.get("/api/seerr/auto").get_json()["enabled"] == before["enabled"]


def test_settings_round_trip(app, as_user, clean_settings, tmp_path):
    from mediaforge.web.db import add_custom_path, remove_custom_path

    with app.app_context():
        path_id = add_custom_path("Pytest Anime", str(tmp_path))
    try:
        client = as_user("admin")
        resp = client.put("/api/seerr/auto", json={
            "enabled": False, "interval_minutes": 30, "include_specials": True,
            "paths": {"aniworld": {"series": path_id, "movies": None}},
        })
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["interval_minutes"] == 30 and data["include_specials"] is True
        assert data["paths"]["aniworld"] == {"series": path_id, "movies": None}
        assert data["paths"]["sto"] == {"series": None}
        assert {s["id"] for s in data["sources"]} == {"aniworld", "sto"}
        # Every other source is listed with the reason it is not used.
        excluded = {s["id"]: s["reason"] for s in data["excluded_sources"]}
        assert excluded["megakino"] == "no_id_since_redesign"
        assert excluded["filmpalast"] == "no_id"
        assert excluded["filmo"] == "title_lookup_only"
        assert not set(excluded) & {"aniworld", "sto"}
    finally:
        with app.app_context():
            remove_custom_path(path_id)


def test_check_now_needs_the_switch(as_user, clean_settings):
    client = as_user("admin")
    client.put("/api/seerr/auto", json={"enabled": False})
    assert client.post("/api/seerr/auto/run").status_code == 409



# ---------------------------------------------------------------------------
# Review follow-ups: outages, retries, the worker loop, settings, privacy
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("outcome, attempts, expected", [
    ({"state": sa.S_ERROR}, 1, sa.ERROR_RETRY_SECONDS),
    ({"state": sa.S_ERROR}, sa.MAX_FAST_RETRIES, sa.RECHECK_SECONDS),
    ({"state": sa.S_NO_MATCH}, 1, sa.RECHECK_SECONDS),
    ({"state": sa.S_NO_MATCH, "retry": sa.ERROR_RETRY_SECONDS}, 1, sa.ERROR_RETRY_SECONDS),
    ({"state": sa.S_QUEUED}, 1, 0),
])
def test_retry_intervals(outcome, attempts, expected):
    assert sa._retry_after(outcome, attempts) == expected


def test_a_page_that_did_not_load_is_looked_at_again_soon(monkeypatch):
    _wire_sources(monkeypatch, {"aniworld": {"Some Show": [A1]}}, {A1: None})
    result = sa.find_match(_details(), 42, "tv")
    assert result["state"] == sa.S_NO_MATCH and result["retry"] == sa.ERROR_RETRY_SECONDS


def test_a_search_that_returned_no_json_is_an_outage_not_no_hits(monkeypatch):
    from mediaforge import search as search_mod
    monkeypatch.setattr(search_mod, "query", lambda term: None)
    with pytest.raises(sa._Transient):
        sa._search("aniworld", "Some Show")


def test_the_worker_loop_survives_a_failing_cycle(monkeypatch):
    calls = []
    monkeypatch.setattr(sa, "is_enabled", lambda: True)
    monkeypatch.setattr(sa, "run_once", lambda: calls.append(1) or (_ for _ in ()).throw(RuntimeError("db locked")))
    stops = iter([False, True])
    monkeypatch.setattr(sa, "_idle", lambda seconds: next(stops))
    sa._run(0)   # must return normally, not raise
    assert len(calls) == 2


def test_paths_not_sent_stay_as_they_are(app, as_user, clean_settings, tmp_path):
    from mediaforge.web.db import add_custom_path, remove_custom_path

    with app.app_context():
        a = add_custom_path("Pytest A", str(tmp_path))
        b = add_custom_path("Pytest B", str(tmp_path))
    try:
        client = as_user("admin")
        client.put("/api/seerr/auto", json={"paths": {"aniworld": {"series": a, "movies": b}}})
        data = client.put("/api/seerr/auto", json={"paths": {"aniworld": {"series": None}}}).get_json()
        assert data["paths"]["aniworld"] == {"series": None, "movies": b}
    finally:
        with app.app_context():
            remove_custom_path(a)
            remove_custom_path(b)


def test_reasons_are_for_admins_only(app):
    from mediaforge.web.db import save_seerr_auto_state

    instance = f"http://seerr-{uuid.uuid4().hex[:8]}"
    with app.app_context():
        save_seerr_auto_state(instance, 1, state=sa.S_ERROR, detail="path_unavailable",
                              source_id="aniworld")
        assert sa.request_states(instance) == {1: {"state": sa.S_ERROR, "source": "aniworld"}}
        assert sa.request_states(instance, with_detail=True)[1]["detail"] == "path_unavailable"


def test_requests_that_left_seerr_are_forgotten_after_a_while(app):
    from mediaforge.web.db import (get_seerr_auto_states, prune_seerr_auto_states,
                                   save_seerr_auto_state)

    instance = f"http://seerr-{uuid.uuid4().hex[:8]}"
    with app.app_context():
        save_seerr_auto_state(instance, 1, state=sa.S_QUEUED, updated_at=100.0)   # gone, old
        save_seerr_auto_state(instance, 2, state=sa.S_QUEUED, updated_at=100.0)   # still open
        save_seerr_auto_state(instance, 3, state=sa.S_QUEUED, updated_at=9000.0)  # gone, recent
        assert prune_seerr_auto_states(instance, [2], older_than=5000.0) == 1
        assert sorted(get_seerr_auto_states(instance)) == [2, 3]
