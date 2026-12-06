"""Hidden Seerr requests.

Part of the ``mediaforge.web.db`` package -- see its ``__init__`` for why the
former single 6939-line ``db.py`` was split up and how the public API stayed
byte-for-byte identical.
"""

from ...logger import get_logger

from ._core import get_db

logger = get_logger(__name__)


_CREATE_SEERR_HIDDEN_TABLE = """
CREATE TABLE IF NOT EXISTS seerr_hidden (
    user_id INTEGER NOT NULL,
    seerr_request_id INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    poster_url TEXT NOT NULL DEFAULT '',
    hidden_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, seerr_request_id)
);
"""


def init_seerr_hidden_db():
    conn = get_db()
    try:
        conn.execute(_CREATE_SEERR_HIDDEN_TABLE)
        conn.commit()
    finally:
        conn.close()


def hide_seerr_request(user_id: int, seerr_request_id: int, title: str = "", poster_url: str = "") -> None:
    conn = get_db()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO seerr_hidden (user_id, seerr_request_id, title, poster_url) VALUES (?, ?, ?, ?)",
            (user_id, seerr_request_id, title, poster_url),
        )
        conn.commit()
    finally:
        conn.close()


def unhide_seerr_request(user_id: int, seerr_request_id: int) -> None:
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM seerr_hidden WHERE user_id = ? AND seerr_request_id = ?",
            (user_id, seerr_request_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_hidden_seerr_request_ids(user_id: int) -> set:
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT seerr_request_id FROM seerr_hidden WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def get_hidden_seerr_requests(user_id: int) -> list:
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT seerr_request_id, title, poster_url, hidden_at FROM seerr_hidden WHERE user_id = ? ORDER BY hidden_at DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Seerr auto-download: what web/seerr_auto.py did with each request
# ---------------------------------------------------------------------------

# One row per request and Seerr instance: request ids are only unique within
# one instance, and a changed Seerr URL must not make a new instance's request
# #5 look like the old one's, already handled.
_CREATE_SEERR_AUTO_TABLE = """
CREATE TABLE IF NOT EXISTS seerr_auto_requests (
    instance      TEXT NOT NULL,
    request_id    INTEGER NOT NULL,
    tmdb_id       INTEGER,
    media_type    TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '',
    source_id     TEXT NOT NULL DEFAULT '',
    target_url    TEXT NOT NULL DEFAULT '',
    job_id        INTEGER,
    queue_id      INTEGER,
    approved      INTEGER NOT NULL DEFAULT 0,
    attempts      INTEGER NOT NULL DEFAULT 0,
    updated_at    REAL NOT NULL DEFAULT 0,
    next_check_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (instance, request_id)
);
"""

_SEERR_AUTO_FIELDS = (
    "tmdb_id", "media_type", "title", "state", "detail", "source_id",
    "target_url", "job_id", "queue_id", "approved", "attempts",
    "updated_at", "next_check_at",
)


def init_seerr_auto_db():
    conn = get_db()
    try:
        conn.execute(_CREATE_SEERR_AUTO_TABLE)
        conn.commit()
    finally:
        conn.close()


def get_seerr_auto_states(instance: str) -> dict:
    """{request_id: row dict} for every request handled on *instance*."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM seerr_auto_requests WHERE instance = ?", (instance,),
        ).fetchall()
        return {r["request_id"]: dict(r) for r in rows}
    finally:
        conn.close()


def save_seerr_auto_state(instance: str, request_id: int, **fields) -> None:
    """Insert or update the row of one request. Unknown fields are ignored."""
    values = {k: v for k, v in fields.items() if k in _SEERR_AUTO_FIELDS}
    if "state" not in values:
        raise ValueError("save_seerr_auto_state: state is required")
    columns = ["instance", "request_id"] + list(values)
    placeholders = ", ".join("?" for _ in columns)
    updates = ", ".join(f"{col} = excluded.{col}" for col in values)
    conn = get_db()
    try:
        conn.execute(
            f"INSERT INTO seerr_auto_requests ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT (instance, request_id) DO UPDATE SET {updates}",
            [instance, request_id] + list(values.values()),
        )
        conn.commit()
    finally:
        conn.close()


def seerr_auto_state_counts(instance: str) -> dict:
    """{state: number of requests} on *instance*."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT state, COUNT(*) AS n FROM seerr_auto_requests "
            "WHERE instance = ? GROUP BY state", (instance,),
        ).fetchall()
        return {r["state"]: r["n"] for r in rows}
    finally:
        conn.close()


def prune_seerr_auto_states(instance: str, open_request_ids, older_than: float) -> int:
    """Forget requests that left Seerr's open list (available, declined,
    deleted) and have not been touched since *older_than*. Returns the count."""
    keep = sorted({int(i) for i in open_request_ids})
    conn = get_db()
    try:
        sql = ("DELETE FROM seerr_auto_requests WHERE instance = ? AND updated_at < ?")
        params = [instance, older_than]
        if keep:
            sql += " AND request_id NOT IN (%s)" % ", ".join("?" for _ in keep)
            params += keep
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()
