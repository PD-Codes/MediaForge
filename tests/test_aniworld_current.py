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
