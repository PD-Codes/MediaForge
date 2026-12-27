"""Full & Selective Backup: export/import of settings and user data.

This module owns the portable backup format used by the "Backup" settings tab.
It serializes a chosen set of *categories* (settings + user-data tables, never
caches) into a single ``.mfbackup`` JSON envelope and restores them again.

Design notes
------------
* Non-sensitive values are stored as plain text so a backup stays portable and
  diff-able across installations.
* Sensitive settings (see ``db.SENSITIVE_KEYS`` / ``is_sensitive_key``) are
  encrypted at rest with an install-specific Fernet key derived from
  ``~/.mediaforge/.flask_secret`` -- that key is NOT portable. So on export we
  decrypt them with the local key and re-encrypt them under a key derived from
  the user-supplied backup password (PBKDF2-SHA256 -> Fernet). On import we
  decrypt with the password and write the plain values back through the
  import transaction, re-encrypting them with the *target* install's local key.
* A backup password is always required (even when no secrets are present), per
  product decision.

Public API: ``list_categories``, ``export_backup``, ``preview_backup``,
``import_backup``. Flask wiring lives in ``routes/backup.py``.
"""

import base64
import json
import time

from ..logger import get_logger
from . import db as _db
from .db import get_db, get_setting, is_sensitive_key
from .language_groups import group_id_for, group_ref, is_group_ref

logger = get_logger(__name__)

FORMAT_NAME = "mediaforge-backup"
FORMAT_VERSION = 1
_PBKDF2_ITERATIONS = 600_000

# Settings keys that are install-specific / derived and must never be migrated
# to another installation.
_SETTING_DENYLIST = frozenset({
    "env_migrated",
})

# Category catalog. "settings" is special-cased; every other category is a
# set of concrete tables. Cache tables (tmdb_cache, provider_cache,
# browse_cache, catalogue_entries, catalogue_meta, library_cache,
# mediascan_cache, uptime_heartbeats, devinfo_posts) are deliberately absent --
# they are never backed up. The catalogue tables in particular are a snapshot
# of a live website: restoring yesterday elsewhere buys nothing a refresh does
# not, and they are the largest tables in the database.
BACKUP_CATEGORIES: dict = {
    "settings":       {"kind": "settings", "default": True},
    "favourites":     {"kind": "tables", "default": True,
                       "tables": ["favourites", "media_ignored", "seerr_hidden"]},
    "history":        {"kind": "tables", "default": True,
                       "tables": ["download_history"]},
    "watch_progress": {"kind": "tables", "default": True,
                       "tables": ["watch_progress", "reading_progress",
                                  "reading_bookmarks", "reading_highlights"]},
    "custom_paths":   {"kind": "tables", "default": True,
                       "tables": ["custom_paths"]},
    "language_groups": {"kind": "tables", "default": True,
                        "tables": ["language_groups"]},
    "users":          {"kind": "tables", "default": True,
                       "tables": ["users", "user_notification_prefs"]},
    "queues":         {"kind": "tables", "default": False,
                       "tables": ["download_queue", "autosync_jobs",
                                  "encoding_queue", "upscale_queue"]},
    "calendar":       {"kind": "tables", "default": False,
                       "tables": ["calendar_media", "calendar_episodes"]},
    "push":           {"kind": "tables", "default": False,
                       "tables": ["push_subscriptions"]},
}

# Columns that hold the id of a row in another table. Ids are only meaningful
# inside one installation, so a merge translates them. "language" is a label,
# or "group:<id>" for a language group. Declared foreign keys are followed too.
_ID_REFERENCES = {
    "user_id": "users",
    "custom_path_id": "custom_paths",
    "movie_custom_path_id": "custom_paths",
    "language": "language_groups",
}
_QUEUE_REFERENCES = {
    "encoding_queue": "queue_item_id",
    "upscale_queue": "queue_item_id",
    "download_history": "queue_id",
}

# What identifies a referenced row in any installation. Exported along with
# tables that refer to them, so a partial backup stays resolvable.
_REFERENCED_BY = {
    "users": ["username"],
    "custom_paths": ["path"],
    "language_groups": ["name", "languages"],
}
# Referenced tables come first: the rows that point to them need the new ids.
_MERGE_FIRST = [*_REFERENCED_BY, "download_queue"]

# Per-account rows without an enforced foreign key (same list as delete_user()).
_PER_USER_TABLES = ("user_ui_prefs", "user_group_members", "user_notification_prefs",
                    "push_subscriptions", "seerr_hidden", "devinfo_user_read")

# Categories registered at runtime by third-party modules (see
# register_backup_category). Kept separate from the frozen core catalog above so
# a module can add its own tables to the backup without a core release.
# Module *settings* (keys prefixed ``module:<id>:``) are already covered by the
# "settings" category, so this is only needed for modules that own extra tables.
_MODULE_CATEGORIES: dict = {}


def register_backup_category(category_id: str, tables, default: bool = False) -> bool:
    """Let a third-party module add its own tables to the backup catalog.

    ``category_id`` must be unique (a core id or an already-registered one is
    rejected). ``tables`` is the list of table names to export/import for this
    category. Returns True if newly registered.

    A merge gives rows with an INTEGER PRIMARY KEY a new id. ``user_id``,
    ``custom_path_id`` and declared FOREIGN KEYs follow along; for the latter
    list the referenced table first.

    Example (from a module's setup):
        from mediaforge.web.backup import register_backup_category
        register_backup_category("mymodule", ["mymodule_items"], default=True)
    """
    if not category_id or category_id in BACKUP_CATEGORIES or category_id in _MODULE_CATEGORIES:
        return False
    _MODULE_CATEGORIES[category_id] = {
        "kind": "tables",
        "default": bool(default),
        "tables": list(tables or []),
    }
    return True


def _all_categories() -> dict:
    """Core catalog plus any module-registered categories."""
    return {**BACKUP_CATEGORIES, **_MODULE_CATEGORIES}


class BackupError(Exception):
    """Raised for any user-facing backup/restore failure (bad password,
    unsupported format, corrupt file, ...)."""


# ---------------------------------------------------------------------------
# Password-based encryption (PBKDF2-SHA256 -> Fernet)
# ---------------------------------------------------------------------------

def _derive_fernet_key(password: str, salt: bytes) -> bytes:
    """Derive a urlsafe-base64 Fernet key from *password* and *salt*."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    return base64.urlsafe_b64encode(kdf.derive(password.encode("utf-8")))


def _encrypt_blob(obj, password: str, salt: bytes) -> str:
    """Encrypt a JSON-serializable *obj* into a Fernet token string."""
    from cryptography.fernet import Fernet

    token = Fernet(_derive_fernet_key(password, salt)).encrypt(
        json.dumps(obj).encode("utf-8")
    )
    return token.decode("ascii")


def _decrypt_blob(token: str, password: str, salt: bytes):
    """Decrypt a Fernet token string back into the original object.

    Raises ``BackupError`` on a wrong password or tampered/corrupt token.
    """
    from cryptography.fernet import Fernet, InvalidToken

    try:
        raw = Fernet(_derive_fernet_key(password, salt)).decrypt(
            token.encode("ascii")
        )
    except InvalidToken as exc:
        raise BackupError("wrong password or corrupted backup") from exc
    return json.loads(raw.decode("utf-8"))


# ---------------------------------------------------------------------------
# BLOB-safe JSON encoding for table rows
# ---------------------------------------------------------------------------

def _encode_value(val):
    """Make a SQLite cell value JSON-serializable (bytes -> tagged base64)."""
    if isinstance(val, (bytes, bytearray)):
        return {"__bytes__": base64.b64encode(bytes(val)).decode("ascii")}
    return val


def _decode_value(val):
    """Reverse of :func:`_encode_value`."""
    if isinstance(val, dict) and "__bytes__" in val:
        return base64.b64decode(val["__bytes__"])
    return val


# ---------------------------------------------------------------------------
# Collectors
# ---------------------------------------------------------------------------

def _collect_settings():
    """Return ``(plain, secret)`` dicts of every app_settings key.

    ``plain`` holds non-sensitive keys as plain text; ``secret`` holds
    sensitive keys as plain text (they are encrypted under the backup password
    by the caller). Denylisted/derived keys are skipped.

    A value is routed to ``secret`` if its key is registered sensitive *or* the
    value is stored encrypted at rest (``enc:`` prefix). The second check is a
    security guard: a secret left behind by a currently-disabled module is not
    registered as sensitive this run, so without it the decrypted plaintext
    would leak into the portable ``plain`` section.
    """
    conn = get_db()
    try:
        rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    finally:
        conn.close()

    plain: dict = {}
    secret: dict = {}
    for row in rows:
        key = row["key"]
        if key in _SETTING_DENYLIST:
            continue
        raw = row["value"]
        value = get_setting(key)  # decrypts sensitive/enc: values transparently
        if value is None:
            continue
        if is_sensitive_key(key) or (raw or "").startswith(_db._ENC_PREFIX):
            secret[key] = value
        else:
            plain[key] = value
    return plain, secret


def _table_exists(conn, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _collect_table(conn, table: str, columns: str = "*"):
    """Return all rows of *table* as a list of JSON-safe dicts."""
    rows = conn.execute(f"SELECT {columns} FROM {table}").fetchall()  # noqa: S608 - fixed names
    return [{k: _encode_value(r[k]) for k in r.keys()} for r in rows]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def list_categories() -> list:
    """Return category metadata + current row counts for the UI."""
    conn = get_db()
    try:
        out = []
        for cid, meta in _all_categories().items():
            if meta["kind"] == "settings":
                cnt = conn.execute("SELECT COUNT(*) AS c FROM app_settings").fetchone()["c"]
            else:
                cnt = 0
                for tbl in meta["tables"]:
                    if _table_exists(conn, tbl):
                        cnt += conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()["c"]
            out.append({"id": cid, "default": meta["default"], "count": int(cnt)})
        return out
    finally:
        conn.close()


def export_backup(categories, password: str, allow_no_password: bool = False) -> bytes:
    """Serialise *categories* into a ``.mfbackup`` byte string.

    Normally a non-empty *password* is required and sensitive settings are
    encrypted under a key derived from it. If *allow_no_password* is True and no
    password is given, the backup is written **unencrypted**: sensitive values
    (API keys, passwords, tokens) are stored as readable plaintext alongside the
    rest. This is a deliberate, dangerous escape hatch — the caller must have
    confirmed the risk with the user first.
    """
    import os

    no_password = not password
    if no_password and not allow_no_password:
        raise BackupError("a backup password is required")

    catalog = _all_categories()
    selected = [c for c in categories if c in catalog]
    if not selected:
        raise BackupError("no valid categories selected")

    data: dict = {}
    secrets: dict = {}
    referenced: set = set()

    conn = get_db()
    try:
        for cid in selected:
            meta = catalog[cid]
            if meta["kind"] == "settings":
                plain, secret = _collect_settings()
                # In no-password mode secrets have nowhere safe to go, so they
                # are inlined into the plaintext settings section.
                data["settings"] = plain if not no_password else {**plain, **secret}
                if not no_password:
                    secrets.update(secret)
                referenced.update(("custom_paths", "language_groups"))
            else:
                for tbl in meta["tables"]:
                    # A missing table stays out of the file: an empty list
                    # would tell a "replace" import to clear it.
                    if _table_exists(conn, tbl):
                        data[tbl] = _collect_table(conn, tbl)
                        referenced.update(_references(conn, tbl).values())
        references = {
            tbl: _collect_table(conn, tbl, ", ".join(["id", *key]))
            for tbl, key in _REFERENCED_BY.items()
            if tbl in referenced and tbl not in data and _table_exists(conn, tbl)
        }
    finally:
        conn.close()

    envelope: dict = {
        "format": FORMAT_NAME,
        "format_version": FORMAT_VERSION,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "app_version": _app_version(),
        "categories": selected,
        "encrypted": not no_password,
        "data": data,
        "references": references,
    }
    if not no_password:
        salt = os.urandom(16)
        envelope["kdf"] = {
            "scheme": "pbkdf2-sha256",
            "salt": base64.b64encode(salt).decode("ascii"),
            "iterations": _PBKDF2_ITERATIONS,
        }
        # Present even with no secrets so a wrong password is still detectable.
        envelope["secrets"] = _encrypt_blob(secrets, password, salt)
    return json.dumps(envelope, ensure_ascii=False, indent=2).encode("utf-8")


def _parse_envelope(file_bytes: bytes) -> dict:
    try:
        env = json.loads(file_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BackupError("not a valid backup file") from exc
    if not isinstance(env, dict) or env.get("format") != FORMAT_NAME:
        raise BackupError("not a MediaForge backup file")
    if int(env.get("format_version", 0)) > FORMAT_VERSION:
        raise BackupError("backup was created by a newer version of MediaForge")
    return env


def preview_backup(file_bytes: bytes, password: str) -> dict:
    """Inspect a backup without writing anything.

    Returns metadata + per-category counts and whether *password* decrypts the
    secrets blob. Never mutates the database.
    """
    env = _parse_envelope(file_bytes)
    data = env.get("data", {})

    counts: dict = {}
    for cid in env.get("categories", []):
        meta = _all_categories().get(cid)
        if not meta:
            continue
        if meta["kind"] == "settings":
            counts[cid] = len(data.get("settings", {}))
        else:
            counts[cid] = sum(len(data.get(t, [])) for t in meta["tables"])

    encrypted = env.get("encrypted", True)
    password_ok = None
    if encrypted and password:
        salt = base64.b64decode(env["kdf"]["salt"])
        try:
            _decrypt_blob(env.get("secrets", ""), password, salt)
            password_ok = True
        except BackupError:
            password_ok = False

    return {
        "format_version": env.get("format_version"),
        "app_version": env.get("app_version"),
        "created_utc": env.get("created_utc"),
        "categories": env.get("categories", []),
        "counts": counts,
        "encrypted": encrypted,
        "password_ok": password_ok,
    }


def import_backup(file_bytes: bytes, password: str, categories, mode: str = "merge") -> dict:
    """Restore selected *categories* from a backup.

    ``mode`` is ``"merge"`` (rows are matched by what identifies them, never by
    id, see _merge_table(); settings overwrite existing keys) or ``"replace"``
    (restores this instance including its ids, clearing each table the backup
    contains first). All writes happen in a single transaction; any error rolls
    the whole import back, and so does ending up without an administrator.

    That promise used to be false: _restore_settings() went through
    db.set_setting(), which fetches the same request-cached connection and
    commits per key -- ending the transaction opened here. In "replace" mode
    _replace_table() had already run its DELETE FROM, so a failure afterwards
    reached rollback() with nothing left to roll back and the user's data was
    gone. Settings are now written with direct INSERTs on *this* connection, and
    the setting listeners fire only after the outer commit succeeded.
    """
    if mode not in ("merge", "replace"):
        raise BackupError("invalid import mode")

    env = _parse_envelope(file_bytes)
    data = env.get("data", {})

    # Unencrypted backups carry their (former) secrets inline in data.settings,
    # so no password/decryption is needed.
    if env.get("encrypted", True):
        if not password:
            raise BackupError("a backup password is required")
        salt = base64.b64decode(env["kdf"]["salt"])
        secrets = _decrypt_blob(env.get("secrets", ""), password, salt)
    else:
        secrets = {}

    catalog = _all_categories()
    available = set(env.get("categories", []))
    selected = [c for c in categories if c in catalog and c in available]
    if not selected:
        raise BackupError("no matching categories to import")

    applied_settings: list = []
    conn = get_db()
    try:
        conn.execute("BEGIN")
        accounts = _accounts(conn)
        tables = [(cid, tbl) for cid in selected if catalog[cid]["kind"] != "settings"
                  for tbl in catalog[cid]["tables"] if tbl in data]
        report = {cid: 0 for cid in selected}
        # {table: {id in the backup: id here}}. 0 is the pseudo-user of
        # instances without a login, not an account.
        id_maps: dict = {"users": {0: 0}}
        if mode == "merge":
            tables.sort(key=lambda item: _MERGE_FIRST.index(item[1])
                        if item[1] in _MERGE_FIRST else len(_MERGE_FIRST))
            known = {**env.get("references", {}), **data}
            for tbl in _REFERENCED_BY:
                if tbl in known and tbl not in {t for _cid, t in tables}:
                    _merge_table(conn, tbl, known[tbl], id_maps, write=False)
        for cid, tbl in tables:
            if mode == "merge":
                report[cid] += _merge_table(conn, tbl, data[tbl], id_maps)
            else:
                report[cid] += _replace_table(conn, tbl, data[tbl])

        if "settings" in selected:
            plain = data.get("settings", {})
            if mode == "merge":
                plain = _localize_settings(plain, id_maps)
            applied_settings = _restore_settings(conn, plain, secrets)
            report["settings"] = len(applied_settings)

        if mode == "replace":
            _drop_stale_account_rows(conn, accounts, {tbl for _cid, tbl in tables})
        if any(role == "admin" for _name, role in accounts.values()) and not any(
                role == "admin" for _name, role in _accounts(conn).values()):
            raise BackupError("the backup contains no administrator account, "
                              "nothing was imported")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # Only now that the data is durably committed do the side effects run.
    # _notify_setting_listeners() swallows listener errors itself, so a broken
    # third-party handler cannot make a successful import look failed.
    #
    # The audit hook is suppressed for the duration and replaced by a single
    # summary line below. A restore replays every stored setting, and one audit
    # row per setting means hundreds to thousands of near-identical entries
    # that push everything interesting out of the retention window -- for an
    # event that is far better described once, as "settings were restored from
    # a backup".
    from . import audit_hooks as _audit_hooks

    with _audit_hooks.suppressed_setting_audit():
        for key, value in applied_settings:
            _db._notify_setting_listeners(key, value)

    if applied_settings:
        _audit_hooks.record_lifecycle("settings_restored",
                                      count=len(applied_settings), mode=mode)

    logger.info("Backup import finished: %s (mode=%s)", report, mode)
    return report


# ---------------------------------------------------------------------------
# Restore helpers
# ---------------------------------------------------------------------------

def _restore_settings(conn, plain: dict, secrets: dict) -> list:
    """Write plain + secret settings on *conn* (re-encrypting sensitive keys).

    Settings are always merged (keys present in the backup overwrite the target
    value); keys absent from the backup are left untouched.

    This deliberately does NOT call db.set_setting(): that helper commits per
    key and would end the import transaction opened by import_backup(). The
    upsert below is the same statement set_setting() runs, minus the commit and
    minus the listener notification -- the caller fires the listeners once the
    whole import is committed.

    Returns the list of ``(key, value)`` pairs written, in plaintext, so the
    caller can notify the listeners afterwards.
    """
    applied: list = []
    for key, value in {**plain, **secrets}.items():
        if key in _SETTING_DENYLIST:
            continue
        stored = _db._encrypt_value(value) if is_sensitive_key(key) else value
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, stored),
        )
        applied.append((key, value))
    return applied


def _replace_table(conn, table: str, rows) -> int:
    """Replace the content of *table*, keeping only columns that exist locally.

    Table names come exclusively from the fixed ``BACKUP_CATEGORIES`` catalog,
    so interpolating them into SQL is safe.
    """
    if not _table_exists(conn, table):
        return 0

    existing_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    conn.execute(f"DELETE FROM {table}")

    inserted = 0
    for row in rows:
        cols = [c for c in row.keys() if c in existing_cols]
        if not cols:
            continue
        placeholders = ", ".join("?" for _ in cols)
        collist = ", ".join(cols)
        values = [_decode_value(row[c]) for c in cols]
        conn.execute(
            f"INSERT OR REPLACE INTO {table} ({collist}) VALUES ({placeholders})",
            values,
        )
        inserted += 1
    return inserted


def _accounts(conn) -> dict:
    """``{id: (username, role)}`` of every account, {} without a users table."""
    if not _table_exists(conn, "users"):
        return {}
    return {r["id"]: (r["username"], r["role"])
            for r in conn.execute("SELECT id, username, role FROM users").fetchall()}


def _drop_stale_account_rows(conn, before: dict, restored: set) -> None:
    """Drop what belonged to an account whose id is now free or someone else's.

    Otherwise that person would inherit its groups and preferences.
    """
    now = _accounts(conn)
    for uid, (username, _role) in before.items():
        if now.get(uid, ("",))[0] == username:
            continue
        for tbl in _PER_USER_TABLES:
            if tbl not in restored and _table_exists(conn, tbl):
                conn.execute(f"DELETE FROM {tbl} WHERE user_id = ?", (uid,))


def _references(conn, table: str) -> dict:
    """``{column: referenced table}`` for the id columns of *table*."""
    refs = {r["from"]: r["table"]
            for r in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
            if r["to"] in (None, "id")}
    for r in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if r["name"] in _ID_REFERENCES:
            refs[r["name"]] = _ID_REFERENCES[r["name"]]
    if table in _QUEUE_REFERENCES:
        refs[_QUEUE_REFERENCES[table]] = "download_queue"
    return refs


def _natural_key(conn, table: str) -> list:
    """The columns that identify a row of *table* in any installation, or []."""
    if table in _REFERENCED_BY:
        return _REFERENCED_BY[table]
    for index in conn.execute(f"PRAGMA index_list({table})").fetchall():
        if index["unique"] and not index["partial"]:
            cols = [r["name"] for r in
                    conn.execute(f"PRAGMA index_info({index['name']})").fetchall()]
            if None not in cols:
                return cols
    return []


def _localize_group(value, id_maps: dict):
    """Translate a "group:<id>" reference; any other value is returned as is.

    An unknown group becomes id 0, which reads like a deleted group everywhere.
    """
    if not is_group_ref(value):
        return value
    return group_ref(id_maps.get("language_groups", {}).get(group_id_for(value), 0))


def _localize_row(values: dict, refs: dict, id_maps: dict) -> bool:
    """Translate the id columns of a backup row in place.

    Returns False if its account is unknown here -- such a row must not be
    imported, it would end up with whoever has that id. Any other reference
    that cannot be resolved is left out.
    """
    for col, parent in refs.items():
        if values.get(col) is None:
            continue
        if col == "language":
            values[col] = _localize_group(values[col], id_maps)
            continue
        local = id_maps.get(parent, {}).get(values[col])
        if local is not None:
            values[col] = local
        elif parent == "users":
            return False
        else:
            del values[col]
    return True


def _localize_settings(plain: dict, id_maps: dict) -> dict:
    """Translate the settings that store a custom path or language group id.

    One that points to something unknown here is left out, so the local value
    stays.
    """
    paths = id_maps.get("custom_paths", {})
    out = dict(plain)
    for key in ("download_language", "sync_language"):
        if key in out:
            out[key] = _localize_group(out[key], id_maps)
            if out[key] == group_ref(0):
                del out[key]
    default_path = str(out.get("sync_default_custom_path") or "")
    if default_path:
        local = paths.get(int(default_path)) if default_path.isdigit() else None
        if local is None:
            del out["sync_default_custom_path"]
        else:
            out["sync_default_custom_path"] = str(local)
    try:
        by_source = json.loads(out.get("seerr_auto_paths") or "{}")
        if by_source:
            out["seerr_auto_paths"] = json.dumps({
                source: {kind: None if path_id is None else paths[path_id]
                         for kind, path_id in kinds.items()}
                for source, kinds in by_source.items()}, sort_keys=True)
    except (TypeError, ValueError, AttributeError, KeyError):
        del out["seerr_auto_paths"]
    return out


def _merge_table(conn, table: str, rows, id_maps: dict, write: bool = True) -> int:
    """Add *rows* to *table* without touching rows that belong to someone else.

    Ids in the backup are only used to look up references: a row is matched by
    its natural key (a UNIQUE constraint, or the whole row where there is none)
    and gets a new id if it is not here yet. A match is overwritten, except for
    accounts and for rows another account owns. ``write=False`` only records
    which backup id corresponds to which local one in *id_maps*.
    """
    if not _table_exists(conn, table):
        return 0
    info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    existing_cols = {r["name"] for r in info}
    refs = _references(conn, table)
    key = _natural_key(conn, table)
    pk = [r["name"] for r in info if r["pk"]]
    row_id = pk[0] if len(pk) == 1 and any(
        r["name"] == pk[0] and r["type"].upper() == "INTEGER" for r in info) else None
    if row_id in refs:                      # one row per account, not a row number
        key, row_id = [row_id], None
    id_map = id_maps.setdefault(table, {})

    changed = skipped = 0
    for row in rows:
        values = {c: _decode_value(v) for c, v in row.items() if c in existing_cols}
        backup_id = values.pop(row_id, None)
        if not _localize_row(values, refs, id_maps):
            skipped += 1
            continue
        if not values:
            continue

        match_cols = (key or [c for c in values if c not in refs or c == "language"]
                      or list(values))
        where = " AND ".join(f"{c} IS ?" for c in match_cols)
        match = [values.get(c) for c in match_cols]
        found = conn.execute(
            f"SELECT {row_id or 1} FROM {table} WHERE {where}", match).fetchone()
        local_id = found[0] if found else None
        if write and found and key and table != "users":
            owner = [c for c in ("user_id", "username", "added_by")
                     if c in values and c not in key]
            cols = [c for c in values if c not in key]
            if cols:
                changed += conn.execute(
                    f"UPDATE {table} SET " + ", ".join(f"{c} = ?" for c in cols)
                    + f" WHERE {where}" + "".join(f" AND {c} IS ?" for c in owner),
                    [values[c] for c in cols] + match + [values[c] for c in owner],
                ).rowcount
        elif write and not found:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO {table} ({', '.join(values)}) "
                f"VALUES ({', '.join('?' for _ in values)})", list(values.values()))
            if not cur.rowcount:
                skipped += 1
                continue
            local_id = cur.lastrowid
            changed += 1
        if backup_id is not None and local_id is not None:
            id_map[backup_id] = local_id
    if skipped and write:
        logger.warning("Backup merge: %d row(s) of %s skipped (unknown account or "
                       "conflicting data)", skipped, table)
    return changed


def _app_version() -> str:
    try:
        from ..config import VERSION
        return VERSION or "unknown"
    except Exception:
        return "unknown"
