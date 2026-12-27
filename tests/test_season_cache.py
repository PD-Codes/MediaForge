"""Season and episode lists stored in the database (web/routes/search.py)."""

import pytest

from mediaforge.models.aniworld_to import season as season_mod
from mediaforge.models.aniworld_to import series as series_mod
from mediaforge.web.routes import search as routes

BASE = "https://aniworld.to/anime/stream/cache-test"


def _page(url):
    if url == BASE:
        links = "".join(f'<a href="/anime/cache-test/staffel-{n}">{n}</a>' for n in (1, 2))
        return f'<h1 class="series-hero__title">Cache Test</h1>{links}'
    path = url.replace("https://aniworld.to/anime/stream", "/anime")
    return f"""<table class="episode-table"><tr class="episode-row"
        onclick="window.location='{path}/episode-1'">
        <td class="episode-title-ger">Eins</td><td class="episode-title-eng">One</td>
        <td class="episode-language-cell"><span class="lang-chip">
        <use href="#icon-flag-german"></use></span></td></tr></table>"""


class _Site:
    """Stands in for GLOBAL_SESSION and records what was fetched."""

    def __init__(self):
        self.fetched = []
        self.down = False

    def get(self, url, **kwargs):
        # Workers left over from other tests may fetch their own series here.
        if url.startswith(BASE):
            self.fetched.append(url)
        if self.down:
            raise ConnectionError("down")
        from types import SimpleNamespace
        return SimpleNamespace(status_code=200, text=_page(url), headers={}, url=url)


@pytest.fixture()
def site(app, monkeypatch):
    from mediaforge.web.db import evict_browse_cache

    fake = _Site()
    monkeypatch.setattr(series_mod, "GLOBAL_SESSION", fake)
    monkeypatch.setattr(season_mod, "GLOBAL_SESSION", fake)
    evict_browse_cache(ttl=-1)
    _restart(fake)
    yield fake
    evict_browse_cache(ttl=-1)
    routes._series_cache.clear()


def _restart(site):
    """Forget everything held in memory, like an app restart."""
    from mediaforge.models.common import page_cache

    routes._series_cache.clear()
    page_cache.forget()
    site.fetched.clear()


def _open(client):
    seasons = client.get("/api/seasons", query_string={"url": BASE, "counts": 0})
    assert seasons.status_code == 200, seasons.get_data(as_text=True)
    out = []
    for season in seasons.get_json()["seasons"]:
        resp = client.get("/api/episodes", query_string={"url": season["url"]})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        out.append(resp.get_json())
    return seasons.get_json(), out


def test_second_open_needs_no_request_and_answers_the_same(as_user, site):
    client = as_user("user")
    first = _open(client)
    assert first[1][0]["episodes"][0]["languages"] == ["German Dub"]
    assert len(site.fetched) == 3

    _restart(site)
    assert _open(client) == first
    counted = client.get("/api/seasons", query_string={"url": BASE}).get_json()["seasons"]
    assert [s["episode_count"] for s in counted] == [1, 1]
    assert site.fetched == []


def test_only_what_can_change_is_refreshed_after_hours(as_user, site, monkeypatch):
    client = as_user("user")
    _open(client)
    _restart(site)

    now = routes.time.time
    monkeypatch.setattr(routes.time, "time", lambda: now() + routes._STORED_TTL + 60)
    _open(client)
    assert site.fetched == [BASE, f"{BASE}/staffel-2"]


def test_stale_lists_are_served_while_the_site_is_down(as_user, site, monkeypatch):
    client = as_user("user")
    first = _open(client)
    _restart(site)
    site.down = True
    monkeypatch.setattr(routes, "_STORED_TTL", -1)
    monkeypatch.setattr(routes, "_STORED_TTL_OLD_SEASON", -1)
    assert _open(client) == first


def test_downloaded_is_checked_live(as_user, site, monkeypatch):
    client = as_user("user")
    _open(client)
    monkeypatch.setattr(routes, "_disk_episodes",
                        lambda *args: {(1, 1): (None, None, None, "")})
    monkeypatch.setattr(routes, "_build_locations", lambda hits: [])
    _, episodes = _open(client)
    assert [e["episodes"][0]["downloaded"] for e in episodes] == [True, False]
