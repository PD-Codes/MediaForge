"""Manga and book sources from modules: registration, title window, download,
online reading and Auto-Sync, all with one made-up site and no network."""

import json
import zipfile
from urllib.parse import quote

import pytest

TITLE_URL = "https://manga.example/title/7-sea-of-salt"
BOOK_URL = "https://books.example/book/42"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
JPG = b"\xff\xd8\xff\xe0" + b"1" * 64


class _Site:
    """What the made-up site answers; tests change it."""

    def __init__(self):
        self.calls = []
        self.fed = []           # the languages chosen when the home page asked
        self.details = {"title": "Sea of Salt: Origins", "poster_url": "https://manga.example/p.jpg",
                        "description": "A \x0blighthouse & the sea.", "genres": ["Drama"], "year": 2021,
                        "authors": ["Mara Winter"], "languages": ["en", "de"], "rtl": True}
        self.chapters = {
            "en": [{"id": 13, "number": "2.5", "title": "Interlude"}, {"id": 12, "number": 2, "volume": 1},
                   {"id": 11, "number": 1.0, "title": "Low tide"}, {"id": 99, "number": "1", "title": "again"},
                   {"id": 14, "number": None, "title": "Extra 3"}],
            "de": [{"id": 21, "number": 1, "title": "Ebbe"}],
        }
        self.pages = {"11": ["https://cdn.example/1.png", "https://cdn.example/2.jpg", "https://cdn.example/3.png"]}
        self.answers = {"https://cdn.example/1.png": PNG, "https://cdn.example/2.jpg": JPG,
                        "https://cdn.example/3.png": PNG, "https://books.example/42.epub": b"PK\x03\x04 a book"}

    def get(self, url, headers=None, **_):
        self.calls.append((url, headers))
        return _Answer(self.answers.get(url))


class _Answer:
    def __init__(self, body):
        self.body, self.headers = body, {"Content-Length": str(len(body or b""))}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def close(self):
        pass

    def raise_for_status(self):
        if self.body is None:
            raise OSError("404 Client Error")

    def iter_content(self, _size):
        yield self.body


@pytest.fixture()
def site(app, monkeypatch, tmp_path):
    from mediaforge import home_feed, providers, reading_sources, search
    from mediaforge.web import db

    site = _Site()
    # What other tests left behind would be downloaded first, or to.
    for item in db.get_queue():
        db.remove_from_queue(item["id"])
    for path in db.get_custom_paths():
        db.remove_custom_path(path["id"])
    monkeypatch.setenv("MEDIAFORGE_DOWNLOAD_PATH", str(tmp_path))
    monkeypatch.setattr(reading_sources._http, "get", site.get)
    monkeypatch.setattr(reading_sources.time, "sleep", lambda _s: None)
    monkeypatch.setattr(reading_sources, "_memo", {})
    reading_sources.register_reading_source(
        "fakemanga", "fakemanga", "FakeManga", kind="manga",
        url_pattern=r"https://manga\.example/title/[\w-]+",
        search=lambda word: [{"title": "Sea of Salt: Origins", "url": TITLE_URL, "poster_url": ""}],
        details=lambda url: site.details,
        chapters=lambda url, language: site.chapters[language],
        pages=lambda chapter: site.pages[chapter["id"]], languages=("de", "en", "fr"),
        feed={"new": lambda: site.fed.append(reading_sources.shown_languages("fakemanga")) or [
            {"title": "Sea of Salt: Origins", "url": TITLE_URL}]},
        headers={"Referer": "https://manga.example/"})
    reading_sources.register_reading_source(
        "fakebooks", "fakebooks", "FakeBooks", kind="book", url_pattern=r"https://books\.example/book/\d+",
        search=lambda word: [], details=lambda url: {"title": "Salt - A Novel", "authors": ["Mara Winter"]},
        file=lambda chapter: {"url": "https://books.example/42.epub", "ext": "epub"})
    yield site
    for item in ("fakemanga", "fakebooks"):
        providers.unregister_provider(item)
        search.unregister_search_source(item)
        home_feed.unregister_home_feed_source(item)
    for path in db.get_custom_paths():
        if path["name"] in ("Manga", "eBooks"):
            db.remove_custom_path(path["id"])


def _forget_rows():
    """The rows of the start page that earlier tests left in the cache."""
    from mediaforge.web import db
    from mediaforge.web.routes import browse
    browse._browse_cache.clear()
    with db.get_db() as conn:
        conn.execute("DELETE FROM browse_cache")


def _chapter_urls(client, language="en"):
    sections = client.get("/api/seasons?url=" + quote(TITLE_URL)).get_json()["seasons"]
    section = next(s for s in sections if s["language"] == {"en": "English", "de": "German"}[language])
    return {e["episode_number"] or e["title_en"]: e for e in
            client.get("/api/episodes?url=" + quote(section["url"], safe="")).get_json()["episodes"]}


def _run_queue_once(monkeypatch):
    """One pass of the real worker loop."""
    from mediaforge.web import queue_worker as qw
    passes = iter([False, True])
    monkeypatch.setattr(qw._watchdog, "restart_requested", lambda _name: next(passes))
    monkeypatch.setattr(qw._watchdog, "worker_exiting", lambda _name: None)
    monkeypatch.setattr(qw, "_schedule_mediascan_delayed", lambda **_: None)
    monkeypatch.setattr(qw, "_trigger_mediaplayer_refresh", lambda **_: None)
    qw._queue_worker()


def _download(client, monkeypatch, urls, title="Sea of Salt: Origins", series=TITLE_URL, provider="FakeManga"):
    from mediaforge.web import db
    answer = client.post("/api/download", json={
        "episodes": urls, "language": "English", "provider": provider, "title": title, "series_url": series})
    assert answer.status_code == 200, answer.get_json()
    _run_queue_once(monkeypatch)
    row = next(i for i in db.get_queue() if i["id"] == answer.get_json()["queue_id"])
    db.remove_from_queue(row["id"])
    return row


def test_url_forms_belong_to_the_source(site):
    from mediaforge.providers import resolve_provider, series_url_for
    from mediaforge.reading_sources import chapter_number, reading_source_for
    chapter = TITLE_URL + "#lang=en&chapter=13&n=2.5"
    for url in (TITLE_URL, TITLE_URL + "/", TITLE_URL + "#lang=de", chapter):
        assert reading_source_for(url).label == "FakeManga"
    assert resolve_provider(chapter).episode_pattern.fullmatch(chapter)
    assert series_url_for(chapter) == TITLE_URL
    assert chapter_number(chapter) == "2.5" and chapter_number(TITLE_URL) == ""
    assert reading_source_for("https://aniworld.to/anime/stream/naruto") is None
    assert reading_source_for("") is None and reading_source_for("nonsense") is None


def test_half_a_registration_is_taken_back(site):
    from mediaforge.providers import thirdparty_provider_ids
    from mediaforge.reading_sources import register_reading_source
    args = dict(kind="manga", url_pattern="x", search=list, details=dict, pages=list)
    with pytest.raises(ValueError):          # the search id is taken
        register_reading_source("another", "fakemanga", "Another", **args)
    assert "another" not in thirdparty_provider_ids()
    with pytest.raises(ValueError):
        register_reading_source("another", "another", "Another", **{**args, "kind": "comic"})
    with pytest.raises(ValueError):
        register_reading_source("another", "another", "Another", **args, file=dict)


def test_title_window_answers(site, as_user):
    client = as_user("user")
    title = client.get("/api/series?url=" + quote(TITLE_URL)).get_json()
    assert title["title"] == "Sea of Salt: Origins" and title["reading"] == "manga" and title["online"]
    assert title["authors"] == ["Mara Winter"] and title["provider"] == "FakeManga"
    seasons = client.get("/api/seasons?url=" + quote(TITLE_URL)).get_json()["seasons"]
    assert [(s["season_number"], s["language"]) for s in seasons] == [(1, "English"), (2, "German")]
    # Lowest number first, one entry per number, the one without a number last.
    assert list(_chapter_urls(client)) == ["1", "2", "2.5", "Extra 3"]
    assert _chapter_urls(client)["1"]["title_en"] == "Low tide"
    providers = client.get("/api/providers?url=" + quote(TITLE_URL)).get_json()["providers"]
    assert providers == {"English": ["FakeManga"], "German": ["FakeManga"]}

    site.details = {}
    from mediaforge import reading_sources
    reading_sources._memo.clear()
    failed = client.get("/api/series?url=" + quote(TITLE_URL))
    assert failed.status_code == 502 and "FakeManga" in failed.get_json()["error"]


def test_only_the_chosen_languages_are_shown(site, as_user):
    from mediaforge import reading_sources
    from mediaforge.web import db
    client = as_user("admin")

    def choose(*codes):
        return client.put("/api/settings", json={"source_languages_fakemanga": list(codes)}).status_code

    def shown():
        answer = client.get("/api/seasons?url=" + quote(TITLE_URL)).get_json()
        return [(s["season_number"], s["language"]) for s in answer["seasons"]], answer["other_languages"]

    def rows():
        return [i["title"] for i in client.get("/api/home-feed").get_json()["rows"]["manga"]]
    everything = [(1, "English"), (2, "German")]
    _forget_rows()
    try:
        assert shown() == (everything, []) and rows()
        assert choose("de") == 200
        # The number stays: it is part of what the queue and Auto-Sync know.
        assert shown() == ([(2, "German")], [])
        assert reading_sources.shown_languages("fakemanga") == ["de"], "what a module asks"
        assert reading_sources.ReadingTitle(TITLE_URL).languages == ["en", "de"], "Auto-Sync sees all"
        entry = client.get("/api/settings").get_json()["sources"]["languages"]["fakemanga"]
        assert entry["shown"] == ["de"] and [o["code"] for o in entry["offered"]] == ["de", "en", "fr"]
        # The rows of the start page are kept per choice.
        assert rows() and rows() and site.fed == [[], ["de"]]
        assert choose("fr") == 200 and shown() == ([], ["English", "German"])
        assert rows() and site.fed == [[], ["de"], ["fr"]]
        assert choose("xx") == 400 and reading_sources.shown_languages("fakemanga") == ["fr"]
        assert choose() == 200 and shown() == (everything, [])
        assert as_user("user").put("/api/settings", json={"source_languages_fakemanga": []}).status_code == 403
    finally:
        db.delete_setting("source_languages_fakemanga")
        _forget_rows()


def test_chapter_download_ends_up_on_the_manga_shelf(site, as_user, monkeypatch, tmp_path):
    from mediaforge.web import db
    client = as_user("user")
    chapters = _chapter_urls(client)
    row = _download(client, monkeypatch, [chapters["1"]["url"]])
    assert row["status"] == "completed", row["errors"]

    stored = tmp_path / "Manga" / "Sea of Salt Origins" / "Sea of Salt Origins - Chapter 001.cbz"
    with zipfile.ZipFile(stored) as archive:
        assert archive.namelist() == ["ComicInfo.xml", "0001.png", "0002.jpg", "0003.png"]
        assert archive.read("0002.jpg") == JPG
        info = archive.read("ComicInfo.xml").decode()
    from mediaforge.web.comics import comicinfo
    parsed = comicinfo.parse_bytes(info.encode())
    assert parsed["series"] == "Sea of Salt: Origins" and parsed["number"] == "1" and parsed["rtl"] is True
    assert "<LanguageISO>en</LanguageISO>" in info and "<Web>" + TITLE_URL in info
    assert [p.name for p in stored.parent.iterdir()] == [stored.name]        # no .part left
    assert {h["Referer"] for _u, h in site.calls} == {"https://manga.example/"}

    # The location was created for it, and the window knows the chapter now.
    location = next(p for p in db.get_custom_paths() if p["name"] == "Manga")
    assert (location["path"], location["media_kinds"]) == (str(tmp_path / "Manga"), "manga")
    chapters = _chapter_urls(client)
    assert [c["downloaded"] for c in chapters.values()] == [True, False, False, False]
    assert not _chapter_urls(client, "de")["1"]["downloaded"]
    offered = client.get("/api/custom-paths?url=" + quote(TITLE_URL)).get_json()["paths"]
    assert [p["name"] for p in offered] == ["Manga"]

    history, _total = db.get_download_history(limit=5)
    assert history[0]["target_path"] == str(stored) and history[0]["episode_url"].endswith("&n=1")

    # Once more: nothing is fetched, nothing is written twice.
    before = len(site.calls)
    assert _download(client, monkeypatch, [chapters["1"]["url"]])["status"] == "completed"
    assert len(site.calls) == before


def test_broken_page_fails_the_chapter_without_a_file(site, as_user, monkeypatch, tmp_path):
    client = as_user("user")
    site.answers["https://cdn.example/3.png"] = b"<html>blocked</html>"
    row = _download(client, monkeypatch, [_chapter_urls(client)["1"]["url"]])
    assert row["status"] == "failed" and "image" in json.loads(row["errors"])[0]["error"]
    assert not [p for p in (tmp_path / "Manga").rglob("*") if p.is_file()]


def test_chapters_of_other_tools_count_as_present(site, as_user, tmp_path):
    from mediaforge.web import db
    comics = tmp_path / "old comics"
    folder = comics / "Sea of Salt - Origins"
    folder.mkdir(parents=True)
    for name in ("Vol.01 Ch.002.cbz", "Sea of Salt - Chapter 001 [de].cbz"):
        (folder / name).write_bytes(b"x")
    cp_id = db.add_custom_path("Old comics", str(comics), media_kinds="comic")
    try:
        client = as_user("admin")
        english, german = _chapter_urls(client), _chapter_urls(client, "de")
        assert [n for n, c in english.items() if c["downloaded"]] == ["2"]
        assert german["1"]["downloaded"]
    finally:
        db.remove_custom_path(cp_id)


@pytest.mark.parametrize("title", ["Room #1", "Re:ZERO, Chapter 2: A Week", "A" * 130, "\u7121" * 100, "CON"])
def test_every_chapter_has_a_file_of_its_own(site, tmp_path, title):
    from mediaforge import reading_sources
    site.details = {**site.details, "title": title}
    site.chapters["en"] = [{"id": number, "number": n, "title": t} for number, (n, t) in enumerate((
        (5, ""), (None, "Chapter 5 omake"), ("12-13", ""), (12, ""), ("5a", ""),
        (None, "Extra"), (None, "Extra?"), (None, ""), (None, "")))]
    site.pages = {str(number): ["https://cdn.example/1.png"] for number in range(9)}
    chapters = reading_sources.ReadingSection(TITLE_URL + "#lang=en").episodes
    assert [c.episode_number for c in chapters] == ["5", "5a", "12", "12-13", "", "", "", "", ""]
    for chapter in chapters:
        chapter.selected_path = tmp_path
        assert chapter.download() is True           # no other one was taken for it
        assert reading_sources.ReadingChapter(chapter.url, selected_path=tmp_path).download() is False
    folder, = tmp_path.iterdir()
    names = [path.name for path in folder.iterdir()]
    assert len(names) == 9 and max(len(name.encode()) for name in names) < 250


def test_similar_titles_have_folders_of_their_own(tmp_path):
    from mediaforge.reading_sources import existing_folder, safe_name
    for name in ("One Piece", "K-ON!", "Akira (1988)", "Kaguya-sama - Love is War"):
        (tmp_path / name).mkdir()

    def found(title):
        return getattr(existing_folder(tmp_path, title), "name", None)

    assert found("One Piece (Official Colored)") is None and found("K-ON!!") is None
    assert found("ONE PIECE") == "One Piece" and found("Akira") == "Akira (1988)"
    assert found("Kaguya-sama: Love is War") == "Kaguya-sama - Love is War"
    (tmp_path / "Akira").mkdir()
    assert found("Akira") == "Akira"
    long = "A story whose title does not want to end, volume after volume, year after year, part "
    assert safe_name(long + "1") != safe_name(long + "2")


def test_chapter_urls_that_do_not_match_the_list(site):
    from mediaforge.reading_sources import ReadingChapter
    # The language is part of the file name.
    with pytest.raises(ValueError):
        ReadingChapter(TITLE_URL + "#lang=x/../../evil&chapter=11&n=1")
    # Another upload took the place of the queued one.
    assert ReadingChapter(TITLE_URL + "#lang=en&chapter=gone&n=2.5").entry["id"] == "13"
    with pytest.raises(LookupError):
        ReadingChapter(TITLE_URL + "#lang=en&chapter=gone&n=7")


def test_a_series_goes_on_where_it_is(site, app, tmp_path):
    from mediaforge.web import db
    from mediaforge.web.reading_library import target_location
    comics, manga = tmp_path / "comics", tmp_path / "Manga"
    (comics / "Sea of Salt Origins").mkdir(parents=True)
    ids = [db.add_custom_path("Comics", str(comics), media_kinds="comic"),
           db.add_custom_path("Old", str(manga), media_kinds="comic")]
    try:
        with app.app_context():
            assert target_location("manga", "Sea of Salt: Origins") == ids[0]
            # The folder a new location would get is one already.
            assert target_location("manga", "Another Title") == ids[1]
        assert set(db.get_custom_path_by_id(ids[1])["media_kinds"].split(",")) == {"comic", "manga"}
    finally:
        for cp_id in ids:
            db.remove_custom_path(cp_id)


@pytest.mark.parametrize("folders, there, expected", [
    # A folder for manga in a comic location takes the new ones.
    ({"Manga": "manga"}, ["Manga/Naruto", "Batman"], "Manga"),
    # A single series that was given to manga does not.
    ({"Naruto": "manga"}, ["Naruto/Vol 1", "Naruto/Vol 2"], None),
    # What is there already goes on, wherever that is.
    ({"Manga": "manga", "Sea of Salt Origins": "manga"}, ["Manga/Naruto", "Sea of Salt Origins"], "."),
    # The anime of the same name is not the manga.
    ({"Manga": "manga", "Sea of Salt Origins": "video"}, ["Manga", "Sea of Salt Origins"], "Manga"),
])
def test_a_download_goes_into_the_folder_for_manga(site, app, tmp_path, folders, there, expected):
    from mediaforge.web import db
    from mediaforge.web.reading_library import target_folder, target_location
    root = tmp_path / "Media"
    for name in there:
        (root / name).mkdir(parents=True)
    cp_id = db.add_custom_path("Media", str(root), media_kinds="comic", folder_kinds=json.dumps(folders))
    try:
        with app.app_context():
            location = target_location("manga", "Sea of Salt: Origins")
            assert (location == cp_id) is (expected is not None)
            if expected:
                assert target_folder("manga", "Sea of Salt: Origins", location, root) == root / expected
            # Picked by hand: the location itself if nothing in it is for manga.
            assert target_folder("manga", "Sea of Salt: Origins", cp_id, root) == root / (expected or "")
    finally:
        db.remove_custom_path(cp_id)


def test_chapters_in_a_folder_for_manga_are_found_and_added(site, as_user, monkeypatch, tmp_path):
    from mediaforge.web import db
    root = tmp_path / "Media"
    (root / "Manga").mkdir(parents=True)
    cp_id = db.add_custom_path("Media", str(root), media_kinds="comic", folder_kinds='{"Manga": "manga"}')
    client = as_user("user")
    try:
        paths = client.get("/api/custom-paths?url=" + quote(TITLE_URL)).get_json()["paths"]
        assert [p["id"] for p in paths] == [cp_id]
        row = _download(client, monkeypatch, [_chapter_urls(client)["1"]["url"]])
        assert row["status"] == "completed", row["errors"]
        assert list((root / "Manga").glob("*/*.cbz")) and not (tmp_path / "Manga").exists()
        assert _chapter_urls(client)["1"]["downloaded"]
    finally:
        db.remove_custom_path(cp_id)


def test_job_of_a_removed_module_fails_once(site, as_user, monkeypatch):
    from mediaforge import providers
    client = as_user("user")
    urls = [c["url"] for c in _chapter_urls(client).values()]
    started = []
    monkeypatch.setattr("mediaforge.web.queue_worker.record_download_history",
                        lambda *a, **k: started.append(a), raising=False)
    real = client.post

    def post(*args, **kwargs):
        answer = real(*args, **kwargs)
        providers.unregister_provider("fakemanga")
        return answer

    monkeypatch.setattr(client, "post", post)
    row = _download(client, monkeypatch, urls)
    assert row["status"] == "failed" and "Modul" in row["errors"]
    assert len(json.loads(row["errors"])) == 1 and not started


def test_book_is_stored_by_author(site, as_user, monkeypatch, tmp_path):
    client = as_user("user")
    section = client.get("/api/seasons?url=" + quote(BOOK_URL)).get_json()["seasons"][0]
    book = client.get("/api/episodes?url=" + quote(section["url"], safe="")).get_json()["episodes"][0]
    assert book["episode_number"] == "" and not book["downloaded"]
    row = _download(client, monkeypatch, [book["url"]], "Salt - A Novel", BOOK_URL, "FakeBooks")
    assert row["status"] == "completed", row["errors"]
    stored = tmp_path / "eBooks" / "Mara Winter" / "Salt – A Novel.epub"
    assert stored.read_bytes() == site.answers["https://books.example/42.epub"]
    from mediaforge.web.books.scanner import scan_books
    shelf = scan_books(tmp_path / "eBooks")
    assert [(b["title"], b["authors"]) for b in shelf] == [("Salt – A Novel", ["Mara Winter"])]


def test_reading_online(site, as_user):
    client = as_user("user")
    chapters = _chapter_urls(client)
    url = quote(chapters["1"]["url"], safe="")
    info = client.get("/api/reading-source/pages?url=" + url).get_json()
    assert info["ok"] and info["count"] == 3 and info["rtl"] is True and info["strip"] is False
    assert info["prev"] is None and info["next"]["url"] == chapters["2"]["url"]
    assert info["title"].startswith("Sea of Salt: Origins")
    page = client.get(f"/api/reading-source/page?url={url}&n=1")
    assert page.data == JPG and page.mimetype == "image/jpeg"
    assert "sandbox" in page.headers["Content-Security-Policy"] and "private" in page.headers["Cache-Control"]
    assert client.get(f"/api/reading-source/page?url={url}&n=3").status_code == 404

    site.answers["https://cdn.example/1.png"] = b"<svg onload='x'/>"
    assert client.get(f"/api/reading-source/page?url={url}&n=0").status_code == 502
    missing = client.get("/api/reading-source/pages?url=" + quote(chapters["2"]["url"], safe=""))
    assert missing.status_code == 502 and missing.get_json()["ok"] is False
    assert client.get("/api/reading-source/pages?url=" + quote("https://aniworld.to/anime/stream/x")).status_code == 404
    # A book has a file, no pages.
    assert client.get("/api/reading-source/pages?url=" + quote(BOOK_URL + "#lang=en&chapter=", safe="")).status_code == 404


def test_switched_off_source_is_refused(site, as_user):
    from mediaforge.web import db
    client = as_user("user")
    url = quote(_chapter_urls(client)["1"]["url"], safe="")
    db.set_setting("source_enabled_fakemanga", "0")
    db.set_setting("sources_hide_in_search", "1")
    try:
        for path in ("/api/series?url=", "/api/reading-source/pages?url=", "/api/reading-source/page?n=0&url="):
            assert client.get(path + url).status_code == 403
    finally:
        db.set_setting("source_enabled_fakemanga", "1")
        db.set_setting("sources_hide_in_search", "0")


def test_page_addresses_stay_public(site):
    """The address comes from a website: it must not reach the local network."""
    import requests
    from mediaforge import reading_sources
    source = reading_sources.reading_source_for(TITLE_URL)
    with pytest.raises(ValueError):
        reading_sources.fetch_page(source, "file:///etc/passwd", attempts=1)
    real = requests.Session()
    real.trust_env = False
    import urllib.request
    if not urllib.request.getproxies():
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(reading_sources, "_http", real)
            with pytest.raises(Exception, match="refused|private"):
                reading_sources.fetch_page(source, "http://127.0.0.1:9/x.png", attempts=1)


def test_autosync_follows_one_language(site, app, monkeypatch, tmp_path):
    from mediaforge.web import autosync_worker as aw
    job = {"id": 1, "title": "Sea of Salt: Origins", "series_url": TITLE_URL, "language": "English",
           "provider": "FakeManga", "enabled": 1, "cover_url": "x"}

    def run(**changes):
        report = aw._new_report() if hasattr(aw, "_new_report") else None
        return aw._run_autosync_for_job({**job, **changes}, dry_run=True, **({"report": report} if report else {}))

    with app.app_context():
        report = run()
        assert report["ok"], report
        assert (report["episodes_online"], report["would_queue"]) == (4, 4)
        folder = tmp_path / "Manga" / "Sea of Salt Origins"
        folder.mkdir(parents=True)
        for name in ("Chapter 001", "Chapter 002.5", "Extra 3"):
            (folder / f"Sea of Salt Origins - {name}.cbz").write_bytes(b"x")
        report = run()
        assert (report["episodes_local"], report["would_queue"]) == (3, 1)
        assert report["languages"][0]["sample"][0].endswith("chapter=12&n=2")
        assert run(language="German")["would_queue"] == 1
        # "From chapter 2": chapter 1 and the extra without a number are left out.
        later = aw._normalize_episode_filter({"mode": "all", "from": 2})
        assert run(episode_filter=later)["episodes_online"] == 2
        assert aw._normalize_episode_filter({"mode": "all", "from": None}) is None
        failed = run(language="French")
        assert not failed["ok"] and "French" in failed["error"]


def test_autosync_looks_everywhere_before_it_loads(site, app, tmp_path):
    from mediaforge.web import autosync_worker as aw, db
    job = {"id": 1, "title": "Sea of Salt: Origins", "series_url": TITLE_URL, "language": "English",
           "provider": "FakeManga", "enabled": 1, "cover_url": "x"}
    nas, videos = tmp_path / "nas", tmp_path / "videos"
    (videos / "Sea of Salt Origins").mkdir(parents=True)
    (videos / "Sea of Salt Origins" / "Chapter 1.cbz").write_bytes(b"x")
    ids = [db.add_custom_path("NAS", str(nas), media_kinds="manga"),
           db.add_custom_path("Videos", str(videos), media_kinds="video")]
    try:
        with app.app_context():
            # Offline is not the same as empty.
            assert aw._run_autosync_for_job(job, dry_run=True)["blocked"] == "path_unavailable"
            nas.mkdir()
            aw._path_unavailable_until.clear()
            assert aw._run_autosync_for_job(job, dry_run=True)["would_queue"] == 4
            # The job's own folder counts, whatever else is in it.
            assert aw._run_autosync_for_job({**job, "custom_path_id": ids[1]}, dry_run=True)["would_queue"] == 3
    finally:
        for cp_id in ids:
            db.remove_custom_path(cp_id)


def test_limited_account_sees_only_rated_hits(site, as_user, monkeypatch):
    from mediaforge import search
    from mediaforge.web import age_gate
    client = as_user("user")
    body = {"keyword": "salt", "site": "fakemanga"}
    assert len(client.post("/api/search", json=body).get_json()["results"]) == 1
    chapter = quote(_chapter_urls(client)["1"]["url"], safe="")
    monkeypatch.setattr(age_gate, "ceiling", lambda: 12)
    assert client.post("/api/search", json=body).get_json()["results"] == []
    for path in ("/api/series?url=", "/api/episodes?url=", "/api/reading-source/page?n=0&url="):
        assert client.get(path + chapter).status_code == 403
    site.details["fsk"] = "6"
    from mediaforge import reading_sources
    reading_sources._memo.clear()
    assert client.get("/api/series?url=" + chapter).status_code == 200
    assert client.get("/api/reading-source/page?n=0&url=" + chapter).status_code == 200
    monkeypatch.setitem(search._EXTRA_SEARCH_SOURCES["fakemanga"], "search_fn",
                        lambda _w: [{"title": "Sea of Salt: Origins", "url": TITLE_URL, "fsk": "6"}])
    assert len(client.post("/api/search", json=body).get_json()["results"]) == 1


def test_wording_of_messages():
    from mediaforge.web.notifications import download_body_text
    from mediaforge.web.queue_worker import _chapter_range_for
    urls = [TITLE_URL + f"#lang=en&chapter={n}&n={n}" for n in (4, 5, 6)]
    text = download_body_text("de", "Salz", "completed", count=3, reading="manga",
                              episode_range=_chapter_range_for(urls))
    assert "3 Kapitel" in text and "4–6" in text
    assert "1 book" in download_body_text("en", "Salt", "completed", count=1, reading="book")
