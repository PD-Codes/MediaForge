from types import SimpleNamespace
from unittest.mock import Mock

from mediaforge import search
from mediaforge.catalogue import parse_aniworld_catalogue
from mediaforge.models.aniworld_to import AniworldEpisode, AniworldSeason

SITE = "https://aniworld.to"
SAVED = SITE + "/anime/stream/sample"


def test_current_aniworld_links_keep_saved_url_keys(as_user, monkeypatch):
    payload = {"shows": [{"name": "Sample", "url": "/anime/sample"}]}
    monkeypatch.setattr(search, "GLOBAL_SESSION", Mock(get=Mock(
        return_value=SimpleNamespace(json=lambda: payload),
    )))
    result = as_user("admin").post("/api/search", json={"site": "aniworld", "keyword": "Sample"})
    assert result.get_json()["results"] == [{"title": "Sample", "url": SAVED}]
    html = '<li data-search="sample alt"><a href="/anime/sample">Sample</a></li>'
    assert parse_aniworld_catalogue(html, SITE)[0]["url"] == SAVED


def test_season_zero_uses_saved_film_url_and_new_player_link(monkeypatch):
    monkeypatch.setattr(AniworldSeason, "_html", """<table class="episode-table"><tr
        class="episode-row" onclick="window.location='/anime/sample/staffel-0/episode-3'">
        <td><span class="episode-title-eng">The Movie</span></td></tr></table>""")
    film, = AniworldSeason(SITE + "/anime/sample/staffel-0").episodes
    assert (film.url, film.title_en) == (SAVED + "/filme/film-3", "The Movie")

    monkeypatch.setattr(AniworldEpisode, "_html", """<button class="hb-host-item"
        data-language-id="2" data-provider-name="VOE" data-play-url="/r?t=fake&amp;t2=1">
        VOE</button>""")
    episode = AniworldEpisode(url=film.url, selected_language="English Sub", selected_provider="VOE")
    assert episode.redirect_url == SITE + "/r?t=fake&t2=1"


def test_seasons_route_only_fetches_season_pages_for_counts(as_user, monkeypatch):
    from mediaforge.web.routes import search as routes

    fetched = []

    class Season:
        def __init__(self, number):
            self.season_number = number
            self.url = f"https://aniworld.to/anime/stream/test/staffel-{number}"

        @property
        def episode_count(self):
            fetched.append(self.season_number)
            return self.season_number * 10

    series = SimpleNamespace(seasons=[Season(n) for n in range(1, 6)])
    monkeypatch.setattr(routes, "_cached_series_model", lambda prov, url: series)

    def counts(**query):
        query["url"] = "https://aniworld.to/anime/stream/test"
        resp = as_user("user").get("/api/seasons", query_string=query)
        return [s["episode_count"] for s in resp.get_json()["seasons"]]

    assert counts(counts=0) == [None] * 5
    assert fetched == []
    assert counts() == [10, 20, 30, 40, 50]
    assert sorted(fetched) == [1, 2, 3, 4, 5]


def test_dead_primary_mirror_gets_a_short_connect_timeout(monkeypatch):
    from mediaforge import mirrors

    monkeypatch.setattr(mirrors, "_active", {})
    monkeypatch.setattr(mirrors, "get_mirrors", lambda site=None: ["aniworld.to", "aniworld.cc"])
    session = Mock(timeout=(10, 30))
    session.request.side_effect = [ConnectionError("dead"), Mock(status_code=200)]

    mirrors.request_with_failover(session, "GET", "https://aniworld.to/x")

    first, last = session.request.call_args_list
    assert first.kwargs["timeout"] == (2.0, 30)
    assert "timeout" not in last.kwargs


def test_search_falls_back_to_catalogue_on_typo(monkeypatch):
    from mediaforge.web import db
    from mediaforge.web.routes import search as routes

    url = "https://aniworld.to/anime/stream/one-piece"
    monkeypatch.setattr(db, "load_catalogue", lambda site: [
        {"title": "One Piece", "url": url}, {"title": "Naruto", "url": url + "-x"}])

    results = routes._fuzzy_catalogue_search
    assert results("onepice", "aniworld") == [{"title": "One Piece", "url": url}]
    assert results("onepiece", "aniworld") == [{"title": "One Piece", "url": url}]
    assert results("xyzabc", "aniworld") == []
