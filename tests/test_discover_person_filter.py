"""Advanced Search actor filter: the discover allow-list and the JS gating.

Two things can silently break this filter without anything failing loudly:
the allow-list dropping ``with_people`` (the search then just ignores the
actor), and the front end sending it for series, where TMDB ignores people
filters and would return an unfiltered list that *looks* filtered.
"""

import re
from pathlib import Path

from mediaforge.web.routes.search import (
    _DISCOVER_ALLOWED_PARAMS,
    _sanitise_discover_params,
    clear_tmdb_discover_cache,
)

STATIC = Path(__file__).resolve().parents[1] / "src" / "mediaforge" / "web" / "static"


def test_with_people_survives_the_allow_list():
    params, _page = _sanitise_discover_params({"with_people": "31,192"})
    assert params["with_people"] == "31,192"


def test_unknown_params_are_still_dropped():
    assert "with_borked" not in _DISCOVER_ALLOWED_PARAMS
    params, _page = _sanitise_discover_params({"with_borked": "1"})
    assert "with_borked" not in params


def test_frontend_sends_with_people_only_for_movies():
    js = (STATIC / "advanced_search.js").read_text(encoding="utf-8")
    build = js[js.index("function buildParams()"):]
    build = build[: build.index("\n  }")]
    tv_branch = build[build.index('if (S.type === "tv")'):]
    # with_people must sit in the else-branch, i.e. after the tv block opens
    # and behind an "else".
    assert "with_people" in tv_branch
    assert re.search(r"\}\s*else if \(S\.people\.length\)", tv_branch)


def test_a_limited_account_gets_only_rated_series(as_user, users, monkeypatch):
    """TMDB ignores certification.lte for /discover/tv, so the answer itself
    is filtered -- after the shared cache, and without asking TMDB again."""
    import requests
    from mediaforge.web import db

    calls = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"page": 1, "total_results": 4, "results": [
                {"id": 1, "name": "Kids Show"}, {"id": 2, "name": "Grim Show"},
                {"id": 3, "name": "Unknown Show"}, {"id": 4, "name": "Namesake"}]}

    monkeypatch.setattr(requests, "get", lambda url, **k: calls.append(url) or _Resp())
    clear_tmdb_discover_cache()
    db.set_setting("cineinfo_tmdb_api_key", "k")
    for name, tmdb_id, fsk in (("Kids Show", 1, "6"), ("Grim Show", 2, "16"),
                               ("Namesake", 99, "0")):
        for lang in ("de", "en"):       # whichever the test account uses
            db.set_tmdb_cache(name + "|||DE|||" + lang,
                              {"found": True, "tmdb_id": tmdb_id, "fsk": fsk})
    client = as_user("user")

    def _names():
        data = client.get("/api/tmdb/discover?type=tv").get_json()
        assert data["total_results"] == 4
        return [r["name"] for r in data["results"]]

    everything = ["Kids Show", "Grim Show", "Unknown Show", "Namesake"]
    try:
        assert _names() == everything
        db.set_user_ui_prefs(users["user"], {"home_max_fsk": "6"}, allow_protected=True)
        assert _names() == ["Kids Show"]
        assert _names() == ["Kids Show"]        # served from the cache
        db.set_user_ui_prefs(users["user"], {"home_max_fsk": ""}, allow_protected=True)
        assert _names() == everything
        assert len(calls) == 1                  # one shared page, no rating lookups
        # Movies stay TMDB's own job.
        db.set_user_ui_prefs(users["user"], {"home_max_fsk": "6"}, allow_protected=True)
        client.get("/api/tmdb/discover?type=movie")
        assert "certification.lte=6" in calls[-1]
    finally:
        db.set_user_ui_prefs(users["user"], {"home_max_fsk": ""}, allow_protected=True)
        db.set_setting("cineinfo_tmdb_api_key", "")
        db.clear_tmdb_cache()
        clear_tmdb_discover_cache()


if __name__ == "__main__":
    test_with_people_survives_the_allow_list()
    test_unknown_params_are_still_dropped()
    test_frontend_sends_with_people_only_for_movies()
    print("ok")
