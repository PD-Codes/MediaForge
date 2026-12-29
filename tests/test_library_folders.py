"""Which folder of a location belongs to which library (web/library_folders.py)."""

import os
import sys
import threading
import time
import zipfile

import pytest


def _file(path, data=b"x" * 64):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _cbz(path, manga=None, **info):
    path.parent.mkdir(parents=True, exist_ok=True)
    if manga is not None:
        info["Manga"] = manga
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("001.jpg", b"\xff\xd8\xff\xe0page")
        if info:
            zf.writestr("ComicInfo.xml", "<ComicInfo>%s</ComicInfo>" % "".join(
                "<%s>%s</%s>" % (k, v, k) for k, v in info.items()))
    return path


@pytest.fixture()
def media(app, tmp_path, monkeypatch):
    """A location "Media" that is changed and read again without background threads."""
    from mediaforge.web import db
    from mediaforge.web.routes import library, library_folders
    monkeypatch.setattr(library, "_lib_queue_comic_covers", lambda rows: None)
    monkeypatch.setattr(library, "_lib_queue_book_covers", lambda rows: None)

    def rescan(path_keys, restart_watcher=False):
        targets = [t for t in library._lib_build_scan_targets() if library._lib_path_key(t[1]) in path_keys]
        with library._lib_scan_lock:
            library._lib_do_scan_locked(targets, False)
    monkeypatch.setattr(library_folders, "lib_rescan", rescan)

    class Media:
        root = tmp_path / "Media"

        def add(self, kinds, root=None):
            root = root or self.root
            root.mkdir(parents=True, exist_ok=True)
            with app.app_context():
                key = str(db.add_custom_path("Pytest", str(root), media_kinds=kinds))
                self.scan(key)
            return key

        def scan(self, *keys):
            with app.app_context():
                rescan(set(keys))

        def set(self, client, key, kinds, **folders):
            folders = {name.replace("__", "/"): given for name, given in folders.items()}
            return client.put("/api/library/folders", json={"locations": {key: {"kinds": kinds, "folders": folders}}})

    before = {p["id"] for p in db.get_custom_paths()}
    yield Media()
    with app.app_context():
        for path in db.get_custom_paths():
            if path["id"] not in before:
                db.remove_custom_path(path["id"])


def _shelf(client, kind, key=None):
    """{name: [file names]} of one shelf, of one location."""
    out = {}
    for loc in client.get("/api/library?kind=" + kind).get_json()["locations"]:
        if key and str(loc["custom_path_id"]) != key:
            continue
        for row in loc["comics"]:
            out.setdefault(row["series"], []).extend(i["file"] for i in row["issues"])
        for row in loc["books"]:
            out.setdefault(row["title"], []).extend(f["ext"] for f in row["formats"])
        for row in loc["titles"] or []:
            out.setdefault(row["folder"], []).extend(e["file"] for eps in row["seasons"].values() for e in eps)
    return out


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------
def test_the_innermost_folder_decides():
    from mediaforge.web.library_folders import FolderKinds
    kinds = FolderKinds("/m", ("comic",), {"Manga": ["manga"], "Manga/Color": ["comic"], "Temp": []}, [("Films",)])
    assert kinds.of("/m") == kinds.of("/m/Marvel/X-Men") == ("comic",)
    assert kinds.of("/m/Manga/Naruto") == ("manga",) and kinds.of("/m/Manga/Color/One") == ("comic",)
    assert kinds.of("/m/Temp/x") == () and kinds.of("/m/Films/x") == ()
    assert kinds.reaches("/m/Manga", ("comic",)) and not kinds.reaches("/m/Temp", ("comic", "manga"))
    assert kinds.feeds() == ["manga", "comic"]
    assert [p.name for p in kinds.given(("manga",))] == ["Manga"]


def test_stored_kinds_survive_the_round_trip():
    from mediaforge.web.library_folders import dump_folders, parse_folders
    from mediaforge.web.media_kinds import normalize_kinds, parse_kinds
    folders = {"Bücher/Neu": ["book"], "Temp": [], "Beides": ["comic", "manga"]}
    assert parse_folders(dump_folders(folders)) == folders
    assert parse_folders("") == parse_folders("nonsense") == parse_folders("[1]") == {}
    # "No library" is only what somebody chose; an empty value still means videos.
    assert parse_kinds("none") == [] and normalize_kinds(["none"]) == "none"
    assert parse_kinds("") == ["video"] and normalize_kinds([]) == "video"


# ---------------------------------------------------------------------------
# Reading the locations
# ---------------------------------------------------------------------------
def test_every_library_gets_its_own_folders(as_user, media):
    _cbz(media.root / "Comics" / "Batman" / "Batman 001.cbz")
    _cbz(media.root / "Manga" / "Naruto" / "Naruto 001.cbz")
    _file(media.root / "Books" / "Frank Herbert" / "Dune.epub")
    _file(media.root / "Books" / "Papers" / "Plan.pdf")
    _file(media.root / "Temp" / "Loose.epub")
    _cbz(media.root / "Temp" / "Old" / "Old 001.cbz")
    client = as_user("admin")
    key = media.add("book,manga,comic")
    assert "Batman" in _shelf(client, "manga", key)         # what the dialog is there for

    assert media.set(client, key, ["none"], Comics=["comic"], Manga=["manga"], Books=["book"]).status_code == 200
    assert set(_shelf(client, "comic", key)) == {"Batman"}
    assert set(_shelf(client, "manga", key)) == {"Naruto"}
    assert set(_shelf(client, "book", key)) == {"Dune", "Plan"}
    assert _shelf(client, "video", key) == {}
    counts = client.get("/api/library/overview").get_json()["counts"]
    assert counts["manga"]["primary"] == counts["comic"]["primary"] == 1


def test_files_of_a_mixed_folder_are_sorted_by_what_they_say(as_user, media):
    root = media.root
    _cbz(root / "One Piece" / "One Piece - Chapter 001.cbz", "YesAndRightToLeft", Volume="1")
    _cbz(root / "One Piece" / "One Piece - Chapter 002 [de].cbz")       # says nothing, follows the first
    _cbz(root / "Batman" / "Batman 001.cbz", "No")
    _cbz(root / "Unknown" / "Unknown 001.cbz", "Unknown")
    client = as_user("admin")
    key = media.add("comic,manga")
    expected = ({"One Piece", "Unknown"}, {"Batman", "Unknown"})
    assert (set(_shelf(client, "manga", key)), set(_shelf(client, "comic", key))) == expected
    row = next(s for loc in client.get("/api/library?kind=manga").get_json()["locations"]
               for s in loc["comics"] if s["series"] == "One Piece")
    assert row["issue_count"] == 2 and [i.get("language") for i in row["issues"]] == [None, "de"]
    # The next scan takes the rows over and has to come to the same result.
    media.scan(key)
    assert (set(_shelf(client, "manga", key)), set(_shelf(client, "comic", key))) == expected


def test_unchanged_files_are_not_opened_again(as_user, media, monkeypatch):
    from mediaforge.web.comics import scanner
    _cbz(media.root / "A" / "A 001.cbz", "Yes")
    _cbz(media.root / "B" / "B 001.cbz")
    client = as_user("admin")
    key = media.add("comic,manga")
    opened = []
    read = scanner._read_container
    monkeypatch.setattr(scanner, "_read_container", lambda path, *a: opened.append(path.name) or read(path, *a))
    media.scan(key)
    assert opened == []
    media.set(client, key, ["comic", "manga"], B=["manga"])
    assert opened == ["B 001.cbz"], "only what is read differently now"


def test_a_location_in_another_one_is_listed_once(as_user, media):
    _file(media.root / "Dark" / "Dark S01E01.mkv")
    _file(media.root / "Series" / "Friends" / "Friends S01E01.mkv")
    client = as_user("admin")
    outer = media.add("video")
    assert "Series" in _shelf(client, "video", outer)
    inner = media.add("video", media.root / "Series")
    media.scan(outer)
    assert set(_shelf(client, "video", outer)) == {"Dark"}
    assert set(_shelf(client, "video", inner)) == {"Friends"}


def test_changes_in_foreign_folders_are_not_read(app, as_user, media, monkeypatch):
    from mediaforge.web.routes import library
    _file(media.root / "Dark" / "Dark S01E01.mkv")
    extra = _file(media.root / "Temp" / "Temp S01E01.mkv")
    key = media.add("video")
    media.set(as_user("admin"), key, ["video"], Temp=["none"])
    scanned = []
    monkeypatch.setattr(library, "_lib_scan_title_folder", lambda *a: scanned.append(a[1]))
    with app.app_context():
        assert library._lib_apply_partial(key, "Media", int(key), media.root, [str(extra)], False) is True
    assert scanned == []


# ---------------------------------------------------------------------------
# Videos
# ---------------------------------------------------------------------------
def test_a_shelf_of_videos_becomes_a_location(as_user, media):
    from mediaforge.web import db
    _file(media.root / "Series" / "Dark" / "Season 1" / "Dark S01E01.mkv")
    _file(media.root / "Series" / "Friends" / "Friends S01E01.mkv")
    _file(media.root / "Series" / "Notes" / "Plan.epub")
    client = as_user("admin")
    key = media.add("comic")
    answer = media.set(client, key, ["comic"], Series=["video"], Series__Notes=["book"]).get_json()
    assert answer["created"] == ["Series"]
    made = next(p for p in db.get_custom_paths() if p["name"] == "Series")
    assert (made["media_kinds"], made["folder_kinds"]) == ("video", '{"Notes": "book"}')
    assert set(_shelf(client, "video", str(made["id"]))) == {"Dark", "Friends"}
    assert set(_shelf(client, "book", str(made["id"]))) == {"Plan"}
    assert next(loc for loc in answer["locations"] if loc["key"] == key)["folders"] == {}


def test_a_single_title_stays_where_it_is(as_user, media):
    _file(media.root / "Dark" / "Staffel 1" / "Dark S01E01.mkv")
    _cbz(media.root / "Batman" / "Batman 001.cbz")
    client = as_user("admin")
    key = media.add("comic")
    assert media.set(client, key, ["comic"], Dark=["video"]).get_json()["created"] == []
    assert set(_shelf(client, "video", key)) == {"Dark"} and set(_shelf(client, "comic", key)) == {"Batman"}


@pytest.mark.parametrize("files, single", [
    (["Staffel 1/a.mkv", "Staffel 2/b.mkv"], True),
    (["Dark S01E01.mkv"], True),
    (["Inception.mkv", "Extras/x.mkv"], True),
    (["Inception.mkv", "Heat.mkv"], False),
    (["Dark/Dark S01E01.mkv", "Friends/Friends S01E01.mkv"], False),
    (["East Blue/Shelf 001.mkv", "Skypiea/Shelf 150.mkv"], True),
    (["Shelf Life/Shelf Life S01E01.mkv", "Shelf/Shelf S01E01.mkv"], False),   # the letter S, say
    (["Shelf.mkv", "Heat/Heat.mkv", "Alien/Alien.mkv", "Dune/Dune.mkv"], True),
    (["Inception.mkv", "Heat/Heat.mkv"], False),
    ([], False),
])
def test_one_title_or_a_shelf(tmp_path, files, single):
    from mediaforge.web.library_folders import holds_one_title
    folder = tmp_path / "Shelf"
    folder.mkdir()
    for name in files:
        _file(folder / name)
    assert holds_one_title(folder, "video") is single


@pytest.mark.parametrize("name", ["Filme", "Movies", "Serien"])
def test_a_shelf_with_its_first_film_is_no_title(tmp_path, name):
    from mediaforge.web.library_folders import holds_one_title
    assert holds_one_title(_file(tmp_path / name / "Inception.mkv").parent, "video") is False


def test_shelves_of_the_same_name_get_names_of_their_own(as_user, media):
    for shelf in ("A/Films", "B/Films"):
        for film in ("Heat", "Alien"):
            _file(media.root / shelf / film / (film + ".mkv"))
    _file(media.root / "german-dub" / "Dark" / "Dark S01E01.mkv")
    key = media.add("comic")
    given = {"A__Films": ["video"], "B__Films": ["video"], "german-dub__Dark": ["video"]}
    created = media.set(as_user("admin"), key, ["comic"], **given).get_json()["created"]
    assert len(created) == len(set(created)) == 2, "and a language folder is no location"


def test_groups_keep_what_they_could_see(as_user, media):
    from mediaforge.web import groups
    _file(media.root / "Series" / "Dark" / "Dark S01E01.mkv")
    _file(media.root / "Series" / "Friends" / "Friends S01E01.mkv")
    key = media.add("comic")
    group, _ = groups.create_group("pytest-folders", "Pytest", scope=[key])
    try:
        client = as_user("admin")
        media.set(client, key, ["comic"], Series=["video"])
        assert len(groups.get_group(group)["scope"]) == 2
        (media.root / "New").mkdir()
        client.post("/api/custom-paths", json={"name": "Pytest", "path": str(media.root / "New"), "existing": True})
        assert len(groups.get_group(group)["scope"]) == 3
    finally:
        groups.delete_group(group)


def test_groups_go_on_seeing_locations_that_lie_in_theirs(app, media):
    """Until now such a location was listed with the outer one as well."""
    from mediaforge.web import db, groups
    from mediaforge.web.routes import library
    outer = media.add("video")
    # Whichever was there first.
    innermost, inner = media.add("video", media.root / "Series" / "Old"), media.add("video", media.root / "Series")
    alone = media.add("video", media.root.parent / "Other")
    group, _ = groups.create_group("pytest-nested", "Pytest", scope=[outer])
    try:
        db.set_setting("nested_locations_shared", "")
        with app.app_context():
            library.lib_share_nested_locations()
            assert sorted(groups.get_group(group)["scope"]) == sorted([outer, inner, innermost])
            groups.update_group(group, scope=[outer])           # taken away later on
            library.lib_share_nested_locations()
        assert groups.get_group(group)["scope"] == [outer] and alone
    finally:
        groups.delete_group(group)


# ---------------------------------------------------------------------------
# The dialog
# ---------------------------------------------------------------------------
def test_browsing_shows_what_is_inside(as_user, media):
    for number in range(23):
        (media.root / ("Series %d" % number)).mkdir(parents=True)
    _cbz(media.root / "Manga" / "Naruto" / "Naruto 001.cbz")
    _file(media.root / "Movies" / "Heat" / "Heat.mkv")
    _file(media.root / "Movies" / "Alien" / "Alien.mkv")
    (media.root / "$RECYCLE.BIN").mkdir()
    client = as_user("admin")
    key = media.add("video")

    def browse(**args):
        return client.get("/api/library/folders/browse", query_string={"location": key, "kinds": "video", **args})
    first = browse().get_json()
    assert (first["total"], len(first["folders"])) == (25, 20)
    rows = {row["name"]: row for row in first["folders"]}
    assert rows["Manga"]["suggest"] == "manga" and rows["Manga"]["found"]["comic"] == 1
    assert rows["Movies"]["suggest"] == "video", "as it is, the shelf would be one title"
    assert [r["name"] for r in first["folders"][2:5]] == ["Series 0", "Series 1", "Series 2"]
    assert len(browse(page=1).get_json()["folders"]) == 5
    assert [r["name"] for r in browse(q="nar", folder="Manga").get_json()["folders"]] == ["Naruto"]
    assert browse(folder="../..").status_code == 400
    assert browse(location="999999").status_code == 404


@pytest.mark.skipif(sys.platform == "win32", reason="names and links of other systems")
def test_unusual_folders_do_not_stop_the_dialog(as_user, media):
    outside = _cbz(media.root.parent / "Elsewhere" / "Akira" / "Akira 001.cbz").parent.parent
    media.root.mkdir()
    (media.root / "Linked").symlink_to(outside)
    (media.root / "Self").symlink_to(media.root / "Self")
    broken = os.fsdecode(b"Caf\xe9")
    _cbz(media.root / broken / "a.cbz")
    for name in ("100²", "Room 2"):
        (media.root / name).mkdir()
    client = as_user("admin")
    key = media.add("comic")
    names = [r["name"] for r in client.get("/api/library/folders/browse?location=" + key).get_json()["folders"]]
    assert {"100²", "Room 2", "Linked", broken} <= set(names)
    assert media.set(client, key, ["comic"], **{"Linked": ["manga"], broken: ["manga"]}).status_code == 200
    assert set(_shelf(client, "manga", key)) == {broken}
    assert set(client.get("/api/library/folders").get_json()["locations"][-1]["folders"]) == {"Linked", broken}


@pytest.mark.parametrize("folder", ["..", "../x", "a/../..", "", "/etc", "a//b", "."])
def test_folders_outside_the_location_are_refused(as_user, media, folder):
    from mediaforge.web import db
    key = media.add("comic")
    answer = as_user("admin").put("/api/library/folders", json={
        "locations": {key: {"kinds": ["manga"], "folders": {folder: ["manga"]}}}})
    assert answer.status_code == 400
    assert db.get_custom_path_by_id(int(key))["media_kinds"] == "comic", "nothing is stored of a bad request"


def test_only_admins_reach_the_dialog(as_user, media):
    key = media.add("comic")
    client = as_user("user")
    for answer in (client.get("/api/library/folders"),
                   client.get("/api/library/folders/browse?location=" + key),
                   client.put("/api/library/folders", json={"locations": {}}),
                   client.post("/api/library/comic/shelf", json={"path": "x", "kind": "comic"})):
        assert answer.status_code == 403
    assert all("folder_kinds" not in p for p in client.get("/api/custom-paths").get_json()["paths"])


@pytest.mark.parametrize("page", ["/library", "/library/video", "/library/books", "/library/manga", "/library/comics"])
def test_the_dialog_is_on_every_library_page_for_admins(as_user, page):
    for role, there in (("admin", True), ("user", False)):
        text = as_user(role).get(page).get_data(as_text=True)
        assert ('id="libFolders"' in text, "data-library-folders" in text) == (there, there), role


def test_a_folder_to_read_has_to_exist(as_user, media):
    from mediaforge.web import db
    client = as_user("admin")
    media.root.mkdir()
    body = {"name": "Pytest", "media_kinds": ["none"], "existing": True}
    assert client.post("/api/custom-paths", json={**body, "path": str(media.root / "typo")}).status_code == 404
    added = client.post("/api/custom-paths", json={**body, "path": str(media.root)}).get_json()
    assert db.get_custom_path_by_id(added["id"])["media_kinds"] == "none"
    (media.root / "x").mkdir()
    again = client.post("/api/custom-paths", json={**body, "path": str(media.root / "x" / "..")})
    assert again.status_code == 409


def test_a_folder_that_became_a_location_is_out_of_the_other_one(as_user, media):
    _cbz(media.root / "Comics" / "DC" / "Batman" / "Batman 001.cbz")
    client = as_user("admin")
    key = media.add("comic")
    media.set(client, key, ["comic"], Comics=["manga"], Comics__DC=["book"], Other=[])
    inner = media.add("comic", media.root / "Comics")
    media.scan(key)
    folders = {loc["key"]: loc["folders"] for loc in client.get("/api/library/folders").get_json()["locations"]}
    assert (folders[key], folders[inner]) == ({"Other": []}, {})
    assert _shelf(client, "comic", inner) == {"Batman": ["Batman 001.cbz"]}


@pytest.mark.parametrize("name, kinds, suggested", [
    ("eBooks", ["video", "book", "comic"], "book"),
    ("eBooks", ["book"], ""),                         # is set already
    ("Frank Herbert", ["book", "comic"], ""),         # an EPUB is a book either way
])
def test_books_are_suggested_for_a_folder_that_is_called_so(tmp_path, name, kinds, suggested):
    from mediaforge.web.library_folders import look_inside, suggest_kind
    folder = _file(tmp_path / name / "Dune.epub").parent
    assert suggest_kind(folder, look_inside(folder, float("inf")), kinds) == suggested


def test_the_download_folder_keeps_its_folders_too(as_user, media, app):
    from mediaforge.web import db
    from mediaforge.web.routes import library
    client = as_user("admin")
    before = next(loc for loc in client.get("/api/library/folders").get_json()["locations"] if loc["key"] == "default")
    try:
        assert media.set(client, "default", ["video", "comic"], Manga=["manga"]).status_code == 200
        with app.app_context():
            assert library.lib_folder_settings()["default"] == (["video", "comic"], {"Manga": ["manga"]})
            assert library._lib_kinds_map()["default"] == ["video", "manga", "comic"]
    finally:
        media.set(client, "default", before["kinds"] or ["none"], **before["folders"])
        db.set_setting("default_path_media_kinds", ",".join(before["kinds"]))


# ---------------------------------------------------------------------------
# From the shelf
# ---------------------------------------------------------------------------
def test_a_series_changes_the_shelf(as_user, media):
    from mediaforge.web import db
    batman = _cbz(media.root / "Batman" / "Vol 1" / "Batman 001.cbz")
    _cbz(media.root / "Batman" / "Vol 2" / "Batman 002.cbz", Series="Batman")
    _cbz(media.root / "Batman" / "Vol 1" / "Batman 003.cbz", Series="Batman")
    batman.unlink()
    _cbz(media.root / "Naruto" / "Naruto 001.cbz")
    client = as_user("admin")
    key = media.add("comic,manga")
    path = str(media.root / "Batman" / "Vol 2" / "Batman 002.cbz")
    assert client.post("/api/library/comic/shelf", json={"path": path, "kind": "comic"}).status_code == 200
    assert set(_shelf(client, "manga", key)) == {"Naruto"}
    assert set(_shelf(client, "comic", key)) == {"Batman", "Naruto"}
    assert db.get_custom_path_by_id(int(key))["folder_kinds"] == '{"Batman": "comic"}'


def test_the_button_moves_the_series_and_not_the_shelf_around_it(as_user, media):
    from mediaforge.web import db
    first = _cbz(media.root / "Manga" / "Batman" / "Batman 001.cbz")
    _cbz(media.root / "Manga" / "Batman (2016)" / "Batman (2016) 001.cbz", Series="Batman")
    client = as_user("admin")
    key = media.add("comic,manga")
    assert client.post("/api/library/comic/shelf", json={"path": str(first), "kind": "comic"}).status_code == 200
    assert "Manga/Batman" in db.get_custom_path_by_id(int(key))["folder_kinds"]


def test_the_button_moves_the_folders_in_the_series_too(as_user, media):
    path = _cbz(media.root / "Batman" / "Vol 1" / "Batman 001.cbz", Series="Batman")
    _cbz(media.root / "Batman" / "Vol 2" / "Batman 002.cbz", Series="Batman")
    client = as_user("admin")
    key = media.add("comic")
    media.set(client, key, ["comic"], Batman=["manga"], Batman__Vol__1=["manga"], **{"Batman/Vol 2": ["manga"]})
    assert client.post("/api/library/comic/shelf", json={"path": str(path), "kind": "comic"}).status_code == 200
    assert (set(_shelf(client, "comic", key)), _shelf(client, "manga", key)) == ({"Batman"}, {})


def test_the_button_leaves_the_other_libraries_of_these_folders_alone(as_user, media):
    from mediaforge.web import db
    path = _cbz(media.root / "Batman" / "Batman 001.cbz", Series="Batman")
    _cbz(media.root / "Batman" / "Extra" / "Batman 002.cbz", Series="Batman")
    _file(media.root / "Batman" / "Extra" / "Batman - The Novel.epub")
    _cbz(media.root / "Batman" / "Books" / "Comics" / "Batman 003.cbz", Series="Batman")
    client = as_user("admin")
    key = media.add("comic")
    media.set(client, key, ["comic"], Batman__Extra=["book", "comic"], Batman__Books=["book"],
              Batman__Books__Comics=["comic"])
    assert client.post("/api/library/comic/shelf", json={"path": str(path), "kind": "manga"}).status_code == 200
    assert (len(_shelf(client, "manga", key)["Batman"]), _shelf(client, "comic", key)) == (3, {})
    assert _shelf(client, "book", key)
    # And back again, without a trace of it.
    assert client.post("/api/library/comic/shelf", json={"path": str(path), "kind": "comic"}).status_code == 200
    assert db.get_custom_path_by_id(int(key))["folder_kinds"] == (
        '{"Batman/Books": "book", "Batman/Books/Comics": "comic", "Batman/Extra": "book,comic"}')


def test_series_that_share_a_folder_cannot_change_the_shelf_alone(as_user, media):
    first = _cbz(media.root / "All" / "a.cbz", Series="Akira", Number="1")
    _cbz(media.root / "All" / "b.cbz", Series="Batman", Number="1")
    client = as_user("admin")
    media.add("comic,manga")
    answer = client.post("/api/library/comic/shelf", json={"path": str(first), "kind": "comic"})
    assert (answer.status_code, answer.get_json()["code"]) == (409, "shared_folder")
    assert client.post("/api/library/comic/shelf", json={"path": "/x", "kind": "comic"}).status_code == 404
    assert client.post("/api/library/comic/shelf", json={"path": str(first), "kind": "book"}).status_code == 400


def test_the_reader_goes_by_the_folder(as_user, media):
    manga = _cbz(media.root / "Manga" / "Naruto" / "Naruto 001.cbz")
    comic = _cbz(media.root / "Batman" / "Batman 001.cbz")
    client = as_user("admin")
    key = media.add("comic")
    media.set(client, key, ["comic"], Manga=["manga"])
    assert [client.get("/api/library/comic/pages", query_string={"path": str(path)}).get_json()["rtl"]
            for path in (manga, comic)] == [True, False]


# ---------------------------------------------------------------------------
# What else a folder's name decides
# ---------------------------------------------------------------------------
def test_a_renamed_or_deleted_title_takes_its_folder_along(as_user, media):
    from mediaforge.web import db
    _file(media.root / "Dark" / "Dark S01E01.mkv")
    client = as_user("admin")
    key = media.add("comic")
    media.set(client, key, ["comic"], Dark=["video"], Dark__Season=["video"])
    body = {"folder": "Dark", "custom_path_id": int(key)}
    assert client.post("/api/library/rename", json={**body, "new_name": "Dark 2"}).status_code == 200
    assert db.get_custom_path_by_id(int(key))["folder_kinds"] == '{"Dark 2": "video", "Dark 2/Season": "video"}'
    assert client.post("/api/library/delete", json={**body, "folder": "Dark 2"}).status_code == 200
    assert db.get_custom_path_by_id(int(key))["folder_kinds"] == ""


def test_what_is_not_part_of_a_title_survives_it(as_user, media):
    """The page of the title does not show it, so nobody knows it would go too."""
    from mediaforge.web import db
    _file(media.root / "Dark" / "Dark S01E01.mkv")
    art = _cbz(media.root / "Dark" / "Art" / "Dark S01E01.cbz")
    _file(media.root / "Lost" / "Lost S01E01.mkv")
    old = _file(media.root / "Lost" / "Old" / "Lost S01E01.mkv")
    client = as_user("admin")
    key, target = media.add("video"), media.add("video", media.root.parent / "Target")
    media.set(client, key, ["video"], Dark__Art=["comic"])
    media.add("video", old.parent)
    for title, kept in (("Dark", art), ("Lost", old)):
        body = {"folder": title, "custom_path_id": int(key)}
        for refused in (client.post("/api/library/delete", json=body),
                        client.post("/api/library/move", json={
                            "folder": title, "from_custom_path_id": int(key), "to_custom_path_id": int(target)})):
            assert refused.status_code == 409 and kept.parent.name in refused.get_json()["error"]
        assert client.post("/api/library/delete", json={**body, "season": 1}).status_code == 200
        assert kept.exists() and not (media.root / title / (title + " S01E01.mkv")).exists()
    # A folder's setting follows a new name, a location would point to nothing.
    codes = [client.post("/api/library/rename", json={
        "folder": title, "custom_path_id": int(key), "new_name": title + " 2"}).status_code for title in ("Dark", "Lost")]
    assert codes == [200, 409] and "Dark 2/Art" in db.get_custom_path_by_id(int(key))["folder_kinds"]


def test_a_folder_that_is_gone_holds_nothing_back(as_user, media):
    _file(media.root / "Dark" / "Dark S01E01.mkv")
    (media.root / "Dark" / "Art").mkdir()
    client = as_user("admin")
    key = media.add("video")
    media.set(client, key, ["video"], Dark__Art=["comic"])
    (media.root / "Dark" / "Art").rmdir()
    assert client.post("/api/library/delete", json={"folder": "Dark", "custom_path_id": int(key)}).status_code == 200


def test_a_location_that_is_empty_stays_when_an_episode_goes(as_user, media):
    _file(media.root / "Dark" / "Season 1" / "Dark S01E01.mkv")
    _file(media.root / "Dark" / "Season 2" / "Dark S02E01.mkv")
    client = as_user("admin")
    key = media.add("video")
    media.add("manga", media.root / "Dark" / "Manga")
    assert client.post("/api/library/delete", json={
        "folder": "Dark", "custom_path_id": int(key), "season": 1, "episode": 1}).status_code == 200
    assert sorted(p.name for p in (media.root / "Dark").iterdir()) == ["Manga", "Season 2"]


def test_only_a_finished_move_drops_the_settings_of_the_folder(as_user, media):
    from mediaforge.web import db
    from mediaforge.web.routes import library
    source = _file(media.root / "Dark" / "Dark S01E01.mkv").parent
    client = as_user("admin")
    key, target = media.add("comic"), media.add("video", media.root.parent / "Target")
    media.set(client, key, ["comic"], Dark=["video"])

    library._move_jobs["pytest"] = {"status": "running"}
    library._lib_move_worker("pytest", str(source), str(_file(media.root / "file") / "Dark"), lambda: pytest.fail("moved"))
    assert library._move_jobs.pop("pytest")["status"] == "error" and source.exists()

    job = client.post("/api/library/move", json={
        "folder": "Dark", "from_custom_path_id": int(key), "to_custom_path_id": int(target)}).get_json()["job_id"]
    for _ in range(100):
        if client.get("/api/library/move_status/" + job).get_json()["status"] == "done":
            break
        time.sleep(0.05)
    assert not source.exists() and db.get_custom_path_by_id(int(key))["folder_kinds"] == ""


def test_a_manga_folder_is_no_downloaded_anime(app, media):
    from mediaforge.web.routes.browse import downloaded_folder_names
    (media.root / "Pytest Anime").mkdir(parents=True)
    media.add("video")
    (media.root.parent / "M" / "Pytest Manga").mkdir(parents=True)
    media.add("manga", media.root.parent / "M")
    with app.app_context():
        names = downloaded_folder_names()
    assert "Pytest Anime" in names and "Pytest Manga" not in names


def test_a_rescan_waits_for_the_one_that_is_running(app, media, monkeypatch):
    from mediaforge.web.routes import library
    done = threading.Event()
    monkeypatch.setattr(library, "_lib_do_scan_locked", lambda targets, lang_sep: done.set())
    with library._lib_scan_lock:
        with app.app_context():
            library.lib_rescan({"default"})
        assert not done.wait(0.3)
    assert done.wait(5)


def test_many_changes_are_read_in_one_go(app, media, monkeypatch):
    """...and a file watcher that does not come back does not keep them from it."""
    from mediaforge.web.routes import library
    keys = {media.add("video", media.root.parent / name) for name in "abc"}
    scans, done = [], threading.Event()

    class Watcher:
        active = True

        def restart(self, *_args):
            raise OSError("inotify watch limit reached")
    monkeypatch.setattr(library, "_get_lib_watcher", Watcher)
    monkeypatch.setattr(library, "_lib_do_scan_locked", lambda targets, lang_sep: (
        scans.append({library._lib_path_key(t[1]) for t in targets}), done.set()))
    with library._lib_scan_lock:
        with app.app_context():
            for key in keys:
                library.lib_rescan({key}, restart_watcher=True)
    assert done.wait(5) and scans == [keys]


def test_the_watcher_leaves_a_share_alone_that_is_offline(tmp_path, monkeypatch):
    """An empty folder in its place would be read as an empty library."""
    from mediaforge.web import library_watcher
    if not library_watcher.WATCHDOG_AVAILABLE:
        pytest.skip("watchdog is not installed")
    (tmp_path / "here").mkdir()
    watcher = library_watcher.LibraryWatcher()
    try:
        watcher.start([("Share", 1, tmp_path / "nas"), ("Here", 2, tmp_path / "here"),
                       ("Downloads", None, tmp_path / "new")], lambda *_args: None)
        assert [w["path_key"] for w in watcher.watched] == ["2", "default"]
        assert not (tmp_path / "nas").exists() and (tmp_path / "new").is_dir()
    finally:
        watcher.stop()


def test_a_new_folder_for_downloads_is_created(as_user, media):
    answer = as_user("admin").post("/api/custom-paths", json={"name": "Pytest", "path": str(media.root / "New")})
    assert answer.status_code == 200 and (media.root / "New").is_dir()


def test_downloads_go_to_the_folder_given_to_their_kind(media):
    from mediaforge.web.library_folders import FolderKinds
    from mediaforge.web.reading_library import _shelf_in
    (media.root / "Manga").mkdir(parents=True)
    kinds = FolderKinds(media.root, ("comic", "manga"), {"Manga": ["manga"]})
    assert _shelf_in(kinds, "manga") == media.root / "Manga" and _shelf_in(kinds, "comic") == media.root
