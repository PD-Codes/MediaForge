"""Highlights and notes of the eBook reader (routes/reading.py)."""
import json

import pytest

from mediaforge.web import backup, db

CFI = "epubcfi(/6/4!/4/2,/1:0,/1:%d)"


@pytest.fixture(autouse=True)
def _no_highlights(app):
    yield
    conn = db.get_db()
    try:
        conn.execute("DELETE FROM reading_highlights")
        conn.commit()
    finally:
        conn.close()


def _add(client, book="dune", n=5, **extra):
    return client.post("/api/reading/highlight", json={
        "book": book, "location": CFI % n, "text": "Fear is the mind-killer", **extra})


def _list(client, book="dune"):
    return client.get("/api/reading/highlights?book=" + book).get_json()["highlights"]


def test_create_change_list_delete(as_user):
    client = as_user("user")
    made = _add(client, color="green", note="Litany", chapter="One", percent=12.5).get_json()
    assert made["ok"]
    [row] = _list(client)
    assert (row["id"], row["text"], row["note"], row["color"], row["chapter"], row["percent"]) == (
        made["id"], "Fear is the mind-killer", "Litany", "green", "One", 12.5)

    # Only what is named changes.
    assert client.post("/api/reading/highlight", json={"id": made["id"], "color": "pink"}).status_code == 200
    assert (_list(client)[0]["color"], _list(client)[0]["note"]) == ("pink", "Litany")
    assert client.post("/api/reading/highlight", json={"id": made["id"], "note": ""}).status_code == 200
    assert (_list(client)[0]["color"], _list(client)[0]["note"]) == ("pink", "")
    assert _list(client, "another book") == []

    assert client.post("/api/reading/highlight/delete", json={"id": made["id"]}).status_code == 200
    assert _list(client) == []
    assert client.post("/api/reading/highlight", json={"id": made["id"], "note": "x"}).status_code == 404


def test_marking_the_same_passage_twice_keeps_its_note(as_user):
    client = as_user("user")
    first = _add(client, note="mine").get_json()["id"]
    assert _add(client, color="blue").get_json()["id"] == first
    [row] = _list(client)
    assert (row["note"], row["color"]) == ("mine", "blue")


@pytest.mark.parametrize("extra", [
    {"color": "red; background: url(x)"}, {"color": ["yellow"]}, {"note": "x" * 5001}, {"note": 7},
    {"location": "12"}, {"location": "epubcfi(" + "/2" * 600 + ")"}, {"text": "  "}, {"book": ""},
])
def test_invalid_input_is_refused_not_trimmed(as_user, extra):
    client = as_user("user")
    assert _add(client, **extra).status_code == 400
    assert _list(client) == []


@pytest.mark.parametrize("bad", [[], {"id": "1"}, {"id": True}, {"id": 2 ** 70}, {"id": -1}])
def test_malformed_ids_are_refused(as_user, bad):
    client = as_user("user")
    assert client.post("/api/reading/highlight", json=bad).status_code == 400
    assert client.post("/api/reading/highlight/delete", json=bad).status_code == 400


def test_a_full_book_takes_no_more_but_can_still_be_changed(as_user, monkeypatch):
    monkeypatch.setattr(db.misc, "MAX_HIGHLIGHTS_PER_BOOK", 2)
    client = as_user("user")
    assert [_add(client, n=n).status_code for n in (1, 2, 3)] == [200, 200, 409]
    assert _add(client, n=2, color="pink").status_code == 200
    assert _add(client, book="other", n=3).status_code == 200


def test_accounts_never_see_or_change_each_others_notes(as_user, client):
    mine = _add(as_user("user"), note="private").get_json()["id"]
    # Written while the instance had no login; positions fall back to these.
    db.add_reading_highlight("dune", CFI % 9, "shared", username="")

    other = as_user("admin")
    assert _list(other) == []
    assert other.post("/api/reading/highlight", json={"id": mine, "note": "x"}).status_code == 404
    other.post("/api/reading/highlight/delete", json={"id": mine})

    assert [h["note"] for h in _list(as_user("user"))] == ["private"]


def test_a_request_without_an_account_gets_no_shared_notes(as_user, monkeypatch):
    db.add_reading_highlight("dune", CFI % 9, "shared", username="")
    client = as_user("user")
    monkeypatch.setattr("mediaforge.web.routes.reading.get_current_user_info", lambda: (None, False))
    assert client.get("/api/reading/highlights?book=dune").status_code == 401
    assert _add(client).status_code == 401
    assert client.post("/api/reading/highlight/delete", json={"id": 1}).status_code == 401


def test_backup_brings_positions_bookmarks_and_highlights_back(as_user):
    client = as_user("user")
    client.post("/api/reading/save", json={"book": "dune", "location": "40", "percent": 40})
    client.post("/api/reading/bookmark", json={"book": "dune", "location": "41", "kind": "pdf"})
    _add(client, note="keep me")
    blob = backup.export_backup(["watch_progress"], "", allow_no_password=True)
    assert {"reading_progress", "reading_bookmarks", "reading_highlights"} <= set(json.loads(blob)["data"])

    client.post("/api/reading/reset", json={"book": "dune"})
    client.post("/api/reading/bookmark/delete", json={"book": "dune", "location": "41"})
    client.post("/api/reading/highlight/delete", json={"id": _list(client)[0]["id"]})
    backup.import_backup(blob, "", ["watch_progress"], mode="merge")
    assert client.get("/api/reading/get?book=dune").get_json()["location"] == "40"
    assert len(client.get("/api/reading/bookmarks?book=dune").get_json()["bookmarks"]) == 1
    assert _list(client)[0]["note"] == "keep me"
    # A second import does not double anything.
    backup.import_backup(blob, "", ["watch_progress"], mode="merge")
    assert len(_list(client)) == 1
