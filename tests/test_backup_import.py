"""Importing a backup must not destroy, swap or mix up accounts.

Row ids are only meaningful inside one installation. A merge used to insert
rows under their old ids (INSERT OR REPLACE), so a backup whose user 1 was
somebody else replaced the local user 1; a "replace" cleared tables the backup
did not even contain and could leave an instance without any account.

Every test works on throwaway databases with the schema of the real app.
"""

import json
import sqlite3

import pytest

from mediaforge.web import backup, db
from mediaforge.web.db import _core

PW = "admin-pw-123"


@pytest.fixture()
def instance(app, tmp_path, monkeypatch):
    """instance(name) switches to that installation, creating it if needed."""
    source = sqlite3.connect(str(_core.DB_PATH))
    schema = ";".join(
        sql for (sql,) in source.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"
            " AND name NOT LIKE 'sqlite_%' ORDER BY type = 'index'"))
    source.close()

    def _switch(name):
        path = tmp_path / (name + ".db")
        if not path.exists():
            conn = sqlite3.connect(str(path))
            conn.executescript(schema)
            conn.close()
        monkeypatch.setattr(_core, "DB_PATH", path)

    return _switch


def _run(sql, *params):
    conn = db.get_db()
    try:
        cur = conn.execute(sql, params)
        rows = [tuple(r) for r in cur.fetchall()]
        conn.commit()
        return rows
    finally:
        conn.close()


def _export(*categories, drop=()):
    env = json.loads(backup.export_backup(list(categories), "", allow_no_password=True))
    for table in drop:
        env["data"].pop(table)
    return json.dumps(env).encode()


def _import(blob, *categories, mode="merge"):
    return backup.import_backup(blob, "", list(categories), mode)


def _foreign_backup(instance, *categories):
    """Installation B, where the user ids 1 and 2 are bob and carol."""
    instance("b")
    bob = db.create_user("bob", "bob-pw-12345", role="admin")
    carol = db.create_user("carol", "carol-pw-123")
    db.add_favourite("https://x/show", "Show", None, "bob")
    db.hide_seerr_request(bob, 7, "bob hid this")
    _run("INSERT INTO user_notification_prefs VALUES (?, 'k', 'carol')", carol)
    db.db_add_push_subscription("https://push/bob", "a", "p", bob)
    return _export(*categories)


# ------------------------------------------------------------------- replace

def test_replace_keeps_accounts_when_the_backup_has_no_users_table(instance):
    instance("a")
    db.create_user("alice", PW, role="admin")
    db.hide_seerr_request(1, 5, "hidden")
    db.add_favourite("https://x/old", "Old", None, "alice")
    blob = _export("users", "favourites", drop=("users", "seerr_hidden"))
    db.add_favourite("https://x/later", "Later", None, "alice")

    _import(blob, "users", "favourites", mode="replace")

    assert db.verify_user("alice", PW)[0]
    assert _run("SELECT title FROM seerr_hidden") == [("hidden",)]
    assert _run("SELECT title FROM favourites") == [("Old",)]    # really replaced


def test_export_leaves_out_tables_that_do_not_exist(instance):
    instance("a")
    _run("DROP TABLE users")
    assert "users" not in json.loads(_export("users"))["data"]


def test_replace_without_any_admin_is_rolled_back(instance):
    instance("a")
    db.create_user("alice", PW, role="admin")
    db.add_favourite("https://x/1", "Mine", None, "alice")
    env = json.loads(_export("users", "favourites"))
    env["data"].update(users=[], favourites=[])

    with pytest.raises(backup.BackupError, match="administrator"):
        _import(json.dumps(env).encode(), "users", "favourites", mode="replace")

    assert db.verify_user("alice", PW)[0]
    assert _run("SELECT title FROM favourites") == [("Mine",)]


def test_replace_restores_the_same_instance_with_its_ids(instance):
    instance("a")
    for name in ("gone", "alice", "carl"):
        db.create_user(name, PW, role="admin")
    db.delete_user(1)
    db.hide_seerr_request(3, 5, "hidden")
    db.set_user_ui_prefs(3, {"accent": "#112233"})
    blob = _export("users", "favourites")
    db.create_user("dave", PW)
    db.set_user_ui_prefs(4, {"mediaplayer_user_ok": "abc"}, allow_protected=True)

    _import(blob, "users", "favourites", mode="replace")

    assert _run("SELECT id, username FROM users ORDER BY id") == [(2, "alice"), (3, "carl")]
    assert _run("SELECT user_id FROM seerr_hidden") == [(3,)]
    # carl keeps his preferences, the next account with id 4 inherits nothing.
    assert _run("SELECT user_id, key FROM user_ui_prefs") == [(3, "accent")]


# --------------------------------------------------------------------- merge

CATEGORIES = ("users", "favourites", "push")


def test_merge_of_a_foreign_backup_leaves_local_accounts_alone(instance):
    blob = _foreign_backup(instance, *CATEGORIES)
    instance("a")
    db.create_user("alice", PW, role="admin")
    db.create_user("carol", "local-carol-pw")
    db.hide_seerr_request(1, 7, "alice hid this")

    _import(blob, *CATEGORIES)

    # Same ids, names, roles and passwords as before; bob is new.
    assert _run("SELECT id, username, role FROM users ORDER BY id") == [
        (1, "alice", "admin"), (2, "carol", "user"), (3, "bob", "admin")]
    assert db.verify_user("alice", PW)[0]["id"] == 1
    assert db.verify_user("carol", "local-carol-pw")[0]
    assert not db.verify_user("carol", "carol-pw-123")[0]
    assert db.verify_user("bob", "bob-pw-12345")[0]["id"] == 3
    # bob's rows followed bob (1 -> 3), carol's found the local carol.
    assert _run("SELECT user_id, title FROM seerr_hidden ORDER BY user_id") == [
        (1, "alice hid this"), (3, "bob hid this")]
    assert _run("SELECT user_id, value FROM user_notification_prefs") == [(2, "carol")]
    assert _run("SELECT user_id FROM push_subscriptions") == [(3,)]


def test_merge_without_the_users_category_never_guesses_an_account(instance):
    blob = _foreign_backup(instance, "favourites")
    env = json.loads(blob)
    assert env["references"]["users"] == [{"id": 1, "username": "bob"},
                                          {"id": 2, "username": "carol"}]
    instance("a")
    db.create_user("alice", PW, role="admin")
    _import(blob, "favourites")
    assert _run("SELECT * FROM seerr_hidden") == []

    # A backup from before the references were written: nobody can tell.
    del env["references"]
    _import(json.dumps(env).encode(), "favourites")
    assert _run("SELECT * FROM seerr_hidden") == []

    # The account exists here under another id: found by its name.
    db.create_user("bob", PW)
    _import(blob, "favourites")
    assert _run("SELECT user_id FROM seerr_hidden") == [(2,)]


def test_merge_does_not_take_over_rows_another_account_owns(instance):
    instance("b")
    db.create_user("bob", PW, role="admin")
    db.add_autosync_job("Show", "https://x/show", "German Dub", "VOE", added_by="bob")
    db.db_add_push_subscription("https://push/1", "bob", "p", 1)
    blob = _export("users", "queues", "push")
    instance("a")
    db.create_user("alice", PW, role="admin")
    db.add_autosync_job("Mine", "https://x/show", "German Sub", "VOE", added_by="alice")
    db.db_add_push_subscription("https://push/1", "alice", "p", 1)

    _import(blob, "users", "queues", "push")

    assert _run("SELECT title, added_by FROM autosync_jobs") == [("Mine", "alice")]
    assert _run("SELECT user_id, auth FROM push_subscriptions") == [(1, "alice")]


def test_merge_survives_a_conflicting_sso_identity(instance):
    sso = ("INSERT INTO users (username, password_hash, auth_method, sso_issuer, sso_subject)"
           " VALUES (?, '', 'oidc', 'idp', 'subject-1')")
    instance("b")
    _run(sso, "new-name")
    db.hide_seerr_request(1, 7, "x")
    blob = _export("users", "favourites")
    instance("a")
    db.create_user("alice", PW, role="admin")
    _run(sso, "old-name")

    _import(blob, "users", "favourites")

    assert _run("SELECT username FROM users ORDER BY id") == [("alice",), ("old-name",)]
    assert _run("SELECT * FROM seerr_hidden") == []


def test_merge_translates_paths_groups_queue_and_calendar_ids(instance):
    instance("b")
    path = db.add_custom_path("Films", "/b/films")
    _run("INSERT INTO language_groups (name, languages) VALUES ('G', '[\"German Dub\"]')")
    db.add_autosync_job("S", "https://x/s", "group:1", "VOE", custom_path_id=path)
    _run("INSERT INTO download_queue (title, series_url, episodes, total_episodes, language,"
         " provider, username, custom_path_id) VALUES ('Q','u','[]',1,'group:1','VOE','bob',?)", path)
    _run("INSERT INTO upscale_queue (title, file_path, queue_item_id) VALUES ('U','/f',1)")
    media = db.save_calendar_media(100, "M", "M", "")
    db.save_calendar_episode(media, 1, 1, "E", "E", "2026-01-01", "")
    db.set_setting("sync_default_custom_path", str(path))
    db.set_setting("sync_language", "group:1")
    db.set_setting("seerr_auto_paths", json.dumps({"src": {"series": path, "movies": None}}))
    cats = ("settings", "custom_paths", "language_groups", "queues", "calendar")
    blob = _export(*cats)

    instance("a")
    db.add_custom_path("Local", "/a")
    _run("INSERT INTO language_groups (name, languages) VALUES ('L', '[]')")
    _run("INSERT INTO download_queue (title, series_url, episodes, total_episodes, language,"
         " provider, username) VALUES ('A','a','[]',1,'German Dub','VOE','alice')")
    db.save_calendar_media(200, "Other", "Other", "")

    _import(blob, *cats)
    first = {t: _run("SELECT * FROM " + t) for t in (
        "custom_paths", "language_groups", "autosync_jobs", "download_queue",
        "upscale_queue", "calendar_media", "calendar_episodes")}

    assert _run("SELECT id, name FROM custom_paths") == [(1, "Local"), (2, "Films")]
    assert _run("SELECT language, custom_path_id FROM autosync_jobs") == [("group:2", 2)]
    assert _run("SELECT id, username, language, custom_path_id FROM download_queue") == [
        (1, "alice", "German Dub", None), (2, "bob", "group:2", 2)]
    assert _run("SELECT queue_item_id FROM upscale_queue") == [(2,)]
    assert _run("SELECT m.tmdb_id FROM calendar_episodes e"
                " JOIN calendar_media m ON m.id = e.media_id") == [(100,)]
    settings = dict(_run("SELECT key, value FROM app_settings"))
    assert settings["sync_default_custom_path"] == "2"
    assert settings["sync_language"] == "group:2"
    assert json.loads(settings["seerr_auto_paths"]) == {"src": {"series": 2, "movies": None}}

    # Merging the same file again adds nothing.
    _import(blob, *cats)
    assert {t: _run("SELECT * FROM " + t) for t in first} == first


def test_locations_are_told_apart_by_their_path(instance):
    """Both installations call it "Films"; the jobs must not change folders."""
    instance("b")
    path = db.add_custom_path("Films", "/b/films")
    db.add_autosync_job("S", "https://x/s", "German Dub", "VOE", custom_path_id=path)
    blob = _export("custom_paths", "queues")
    instance("a")
    db.add_custom_path("Films", "/a/films")
    db.add_custom_path("Renamed", "/b/films")

    _import(blob, "custom_paths", "queues")

    assert _run("SELECT p.path FROM autosync_jobs j JOIN custom_paths p"
                " ON p.id = j.custom_path_id") == [("/b/films",)]
    assert sorted(_run("SELECT path FROM custom_paths")) == [("/a/films",), ("/b/films",)]


def test_merge_overwrites_matching_rows_and_keeps_the_rest(instance):
    instance("a")
    db.create_user("alice", PW, role="admin")
    db.add_favourite("https://x/1", "Old title", None, "alice")
    db.add_favourite("https://x/ownerless", "None", None, None)
    blob = _export("favourites", "users")
    _run("UPDATE favourites SET title = 'New title'")
    db.add_favourite("https://x/2", "Later", None, "alice")

    _import(blob, "favourites", "users")

    assert _run("SELECT id, title FROM favourites ORDER BY id") == [
        (1, "Old title"), (2, "None"), (3, "Later")]
    assert db.verify_user("alice", PW)[0]["id"] == 1


def test_a_backup_from_before_a_table_existed_imports_cleanly(instance):
    instance("a")
    db.create_user("alice", PW, role="admin")
    db.add_favourite("https://x/1", "T", None, "alice")
    blob = _export("favourites", "users", drop=("seerr_hidden", "user_notification_prefs"))
    env = json.loads(blob)
    del env["references"]
    for mode in ("merge", "replace"):
        assert _import(json.dumps(env).encode(), "favourites", "users", mode=mode)
        assert db.verify_user("alice", PW)[0]
