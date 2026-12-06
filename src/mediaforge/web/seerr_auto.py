"""Seerr auto-download: fulfil Seerr requests without an admin in the loop.

What it does
------------
When it is switched on (Integrations > Seerr), a background worker fetches the
open Seerr requests -- pending and approved, not yet available -- every few
minutes. Each one is looked up BY NAME on the sources that carry an id for what
they host, and every hit is checked against the request's IMDb id. Only a
single verified hit counts: it is downloaded, and a pending request is then
approved in Seerr. A request approved in Seerr is not the same as one
MediaForge can deliver, so the approval follows the download, not the other
way round. Nothing is ever taken on a title match alone.

Which sources
-------------
Verification needs an id that comes from the source itself. AniWorld and
SerienStream link IMDb on the series page -- series, and AniWorld's (anime)
films. Every other source is left out: MegaKino's site no longer exposes an
IMDb id since it moved to DataLife Engine (models/megakino_to/scraper.py),
FilmPalast never did, Filmo's id is itself a TMDB *title* lookup, 9anime and
Aniwaves link none, and hanime is an adult source. So a movie is only found
when it is an anime film on AniWorld; anything else stays a manual request.

Series and Auto-Sync
--------------------
A series is always taken whole -- users often request season 1 of a show with
five -- except season 0 (specials, and AniWorld's films of the series), which
is a setting. The download goes through a new Auto-Sync job: that machinery
already knows what is on disk, what is online in the configured language and
where each part goes. The job is kept only while more is to come (the show is
still running, the source lists fewer episodes than TMDB, or some episodes are
not available in the language yet). Otherwise it is removed again as soon as
it has queued everything; the queued downloads stay.

Approval
--------
Only once a download is visibly under way: something got queued, was already
queued or is on disk. A match whose episodes are not out in the configured
language yet gets its Auto-Sync job, but the request stays pending until the
first download for it shows up in the queue or the history.

Retry
-----
A request without a verified hit is looked at again after RECHECK_SECONDS:
sources add shows all the time. Errors, and sources that did not answer, are
retried after ERROR_RETRY_SECONDS -- for a few attempts, then daily.

Worker host
-----------
In MEDIAFORGE_WORKER_MODE=external the worker lives in another process. So
"check now" and settings changes reach it through app_settings (K_WAKE, polled
while idle), and its status is read from the worker_heartbeats table.

Used by: app.py and worker_host.py (start), routes/seerr.py (settings, state,
"check now").
"""

import json
import re
import threading
import time
from datetime import datetime, timezone

from ..logger import get_logger

logger = get_logger(__name__)

WORKER = "seerr_auto"

# Settings keys (app_settings)
K_ENABLED = "seerr_auto_enabled"
K_INTERVAL = "seerr_auto_interval"
K_SPECIALS = "seerr_auto_specials"
K_PATHS = "seerr_auto_paths"
K_WAKE = "seerr_auto_wake"        # bumped by wake(); seen by a worker in any process

DEFAULT_INTERVAL_MINUTES = 15
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 1440

RECHECK_SECONDS = 24 * 3600      # no verified hit: look again tomorrow
ERROR_RETRY_SECONDS = 3600
MAX_PER_CYCLE = 5                # requests resolved per run; the rest waits for the next
MAX_CANDIDATES = 6               # search hits checked per source and title
MAX_FAST_RETRIES = 6             # attempts at the short retry, then daily
POLL_SECONDS = 30                # idle: how often settings and K_WAKE are re-read
START_DELAY = 30.0               # let the app finish starting before the first run
PRUNE_AFTER_SECONDS = 30 * 86400 # forget requests that left Seerr's open list
ALIVE_SECONDS = 180              # a heartbeat younger than this means "running"

ADDED_BY = "seerr"               # owner of the queue rows and Auto-Sync jobs created here

# Seerr's request states (see routes/seerr.py)
_STATUS_PENDING = 1

# Source id -> what it can deliver with a verifiable id. Order matters: the
# first source with a verified hit wins (AniWorld before SerienStream, so an
# anime listed on both comes from the anime site).
SOURCES = {
    "aniworld": {"label": "AniWorld", "series": True, "movies": True},
    "sto": {"label": "SerienStream", "series": True, "movies": False},
}
_SERIES_ORDER = ("aniworld", "sto")
_MOVIE_ORDER = ("aniworld",)

# Why every other built-in source is not used -- shown in the settings, so an
# admin does not have to guess. Codes; static/integrations.js words them.
_EXCLUDED_REASONS = {
    "filmpalast": "no_id",
    "megakino": "no_id_since_redesign",
    "filmo": "title_lookup_only",
    "nineanime": "no_id",
    "aniwaves": "no_id",
    "hanime": "adult",
}

# What happened to a request
S_QUEUED = "queued"        # downloads queued, nothing left to follow
S_AUTOSYNC = "autosync"    # an Auto-Sync job follows the series
S_NO_MATCH = "no_match"    # no source lists it (with a matching id)
S_AMBIGUOUS = "ambiguous"  # several pages on one source carry the same id
S_NO_ID = "no_id"          # nothing to verify against
S_ERROR = "error"
STATES = (S_QUEUED, S_AUTOSYNC, S_NO_MATCH, S_AMBIGUOUS, S_NO_ID, S_ERROR)
_DONE = (S_QUEUED, S_AUTOSYNC)

_IMDB_RE = re.compile(r"tt\d{5,10}", re.IGNORECASE)
_SPLIT_RE = re.compile(r"\s*[:–—-]\s+")

_stop = threading.Event()
_kick = threading.Event()
_thread = None
_thread_lock = threading.Lock()
_cycle_lock = threading.Lock()   # one cycle at a time
_status = {"last_run": None, "next_run": None}


class _Transient(Exception):
    """Seerr or a source did not answer; try again later."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _get(key, default=""):
    from .db import get_setting
    try:
        value = get_setting(key, default)
    except Exception:
        return default
    return default if value is None else value


def is_enabled() -> bool:
    return _get(K_ENABLED, "0") == "1"


def interval_minutes() -> int:
    try:
        value = int(_get(K_INTERVAL, str(DEFAULT_INTERVAL_MINUTES)))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_MINUTES
    return max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, value))


def include_specials() -> bool:
    return _get(K_SPECIALS, "0") == "1"


def _empty_paths() -> dict:
    return {sid: {kind: None for kind in ("series", "movies") if caps[kind]}
            for sid, caps in SOURCES.items()}


def path_settings() -> dict:
    """{source_id: {"series"/"movies": custom_path_id or None}} as stored."""
    out = _empty_paths()
    try:
        stored = json.loads(_get(K_PATHS, "") or "{}")
    except (TypeError, ValueError):
        stored = {}
    if not isinstance(stored, dict):
        return out
    for sid, kinds in out.items():
        entry = stored.get(sid)
        if not isinstance(entry, dict):
            continue
        for kind in kinds:
            value = entry.get(kind)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                kinds[kind] = value
    return out


def _path_for(source_id: str, kind: str):
    """The custom path id to download *kind* from *source_id* to, or None for
    the default download path. A path deleted since it was chosen counts as
    unset, rather than failing every download."""
    from .db import get_custom_path_by_id
    path_id = path_settings().get(source_id, {}).get(kind)
    if path_id is None:
        return None
    try:
        return path_id if get_custom_path_by_id(path_id) else None
    except Exception:
        return None


def save_settings(data: dict) -> str | None:
    """Validate and store a settings update. Returns an error code or None.

    Every key is optional; what is missing stays as it is.
    """
    from .db import get_custom_paths, set_setting

    if not isinstance(data, dict):
        return "invalid_payload"
    updates = {}
    if "enabled" in data:
        updates[K_ENABLED] = "1" if data["enabled"] is True else "0"
    if "include_specials" in data:
        updates[K_SPECIALS] = "1" if data["include_specials"] is True else "0"
    if "interval_minutes" in data:
        value = data["interval_minutes"]
        if (isinstance(value, bool) or not isinstance(value, int)
                or not MIN_INTERVAL_MINUTES <= value <= MAX_INTERVAL_MINUTES):
            return "invalid_interval"
        updates[K_INTERVAL] = str(value)
    if "paths" in data:
        paths = data["paths"]
        if not isinstance(paths, dict):
            return "invalid_paths"
        known = {p["id"] for p in get_custom_paths()}
        merged = path_settings()   # what is not sent stays as it is
        for sid, entry in paths.items():
            if sid not in merged or not isinstance(entry, dict):
                return "invalid_paths"
            for kind, value in entry.items():
                if kind not in merged[sid]:
                    return "invalid_paths"
                if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                          or value not in known):
                    return "invalid_paths"
                merged[sid][kind] = value
        updates[K_PATHS] = json.dumps(merged, sort_keys=True)

    for key, value in updates.items():
        set_setting(key, value)
    if updates:
        wake()   # the loop re-reads switch and interval right away
    return None


def _iso(ts):
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def excluded_sources() -> list:
    """[{"id", "label", "reason"}] for every search source not used here.

    Module sources get "module": the app cannot know whether a module's pages
    carry an id. A switched-off adult source is not listed at all.
    """
    try:
        from .source_policy import search_sources
        sources = search_sources(include_adult=True)
    except Exception:
        return []
    out = []
    for source in sources:
        sid = source.get("id")
        if sid in SOURCES:
            continue
        if source.get("adult") and not source.get("enabled"):
            continue
        reason = "module" if source.get("thirdparty") else _EXCLUDED_REASONS.get(sid, "no_id")
        out.append({"id": sid, "label": source.get("label") or sid, "reason": reason})
    return out


def settings_payload() -> dict:
    """Everything the settings section and the Seerr page need (admin only)."""
    from .db import get_custom_paths, seerr_auto_state_counts
    from .routes.seerr import _seerr_config

    url, key = _seerr_config()
    counts = {state: 0 for state in STATES}
    if url:
        try:
            for state, n in seerr_auto_state_counts(_instance(url)).items():
                if state in counts:
                    counts[state] = n
        except Exception as exc:
            logger.debug("[SeerrAuto] Could not count states: %s", exc)
    try:
        custom_paths = [{"id": p["id"], "name": p["name"], "path": p["path"]}
                        for p in get_custom_paths()]
    except Exception:
        custom_paths = []
    return {
        "enabled": is_enabled(),
        "interval_minutes": interval_minutes(),
        "include_specials": include_specials(),
        "paths": path_settings(),
        "sources": [{"id": sid, "label": caps["label"], "series": caps["series"],
                     "movies": caps["movies"]} for sid, caps in SOURCES.items()],
        "excluded_sources": excluded_sources(),
        "custom_paths": custom_paths,
        "configured": bool(url and key),
        "status": {**_heartbeat(), "counts": counts},
    }


def _heartbeat() -> dict:
    """The worker's status from worker_heartbeats -- valid whichever process
    runs it (see "Worker host" above)."""
    entry = {}
    try:
        from .worker_registry import STATE_WORKING, snapshot
        entry = next((e for e in snapshot() if e.get("worker") == WORKER), {})
    except Exception:
        STATE_WORKING = "working"
    age = entry.get("age")
    return {
        "running": age is not None and age < ALIVE_SECONDS,
        "busy": entry.get("state") == STATE_WORKING,
        "last_run": entry.get("last_run") or None,
        "next_run": (entry.get("next_run") or None) if is_enabled() else None,
        "last_error": entry.get("last_error") or "",
    }


def request_states(seerr_url: str, with_detail: bool = False) -> dict:
    """{request_id: {"state", "source"[, "detail"]}} for the Seerr page.

    ``detail`` (reason codes, the competing URLs of an ambiguous match) is for
    admins only; everybody else sees what happened, not why.
    """
    from .db import get_seerr_auto_states
    try:
        rows = get_seerr_auto_states(_instance(seerr_url))
    except Exception:
        return {}
    out = {}
    for rid, row in rows.items():
        item = {"state": row["state"], "source": row["source_id"]}
        if with_detail:
            item["detail"] = row["detail"]
        out[rid] = item
    return out


def _instance(seerr_url: str) -> str:
    return (seerr_url or "").strip().rstrip("/").lower()


# ---------------------------------------------------------------------------
# Language and hoster: the global defaults
# ---------------------------------------------------------------------------

def default_language() -> str:
    """The global language default: the Auto-Sync language (Settings >
    Auto-Sync), the only app-wide one there is."""
    import os

    from .language_groups import is_group_ref

    value = _get("sync_language", "") or os.environ.get("MEDIAFORGE_SYNC_LANGUAGE", "") or "German Dub"
    if is_group_ref(value):
        try:
            from .language_groups import resolve_chain
            if not resolve_chain(value):
                return "German Dub"
        except Exception:
            return "German Dub"
    return value


def default_provider() -> str:
    """The first hoster of the configured hoster order."""
    from .runtime_state import get_provider_order
    try:
        order = get_provider_order()
    except Exception:
        order = []
    return order[0] if order else "VOE"



# ---------------------------------------------------------------------------
# Finding and verifying
# ---------------------------------------------------------------------------

def _norm_imdb(value) -> str:
    match = _IMDB_RE.search(str(value or ""))
    return match.group(0).lower() if match else ""


def _imdb_of(details: dict) -> str:
    """The request's IMDb id from Seerr's detail payload (movies carry it as
    ``imdbId``, series under ``externalIds``)."""
    return (_norm_imdb(details.get("imdbId"))
            or _norm_imdb((details.get("externalIds") or {}).get("imdbId")))


def _search_titles(details: dict, is_movie: bool) -> list:
    """The names to search for: the localized title, then the original one."""
    keys = ("title", "originalTitle") if is_movie else ("name", "originalName")
    titles = []
    for key in keys:
        value = (details.get(key) or "").strip()
        if value and value.lower() not in (t.lower() for t in titles):
            titles.append(value)
    return titles


def _variants(title: str):
    """The title itself, then looser spellings the sources' searches find
    more often (their searches choke on apostrophes; TMDB adds subtitles)."""
    seen = set()
    for value in (
        title,
        title.replace("'", "’") if "'" in title else title.replace("’", "'"),
        title.replace("'", "").replace("’", ""),
        _SPLIT_RE.split(title)[0],
    ):
        value = (value or "").strip()
        if value and value.lower() not in seen:
            seen.add(value.lower())
            yield value


def _search(source_id: str, term: str) -> list:
    """Series page URLs a source's own search returns for *term*."""
    from ..config import MEDIAFORGE_SERIES_PATTERN, SERIENSTREAM_SERIES_PATTERN
    from .. import search as search_mod

    urls = []
    if source_id == "aniworld":
        items = search_mod.query(term)
        if items is None:
            # No JSON came back: a challenge or block page, not "no hits".
            raise _Transient("aniworld search unavailable")
        for item in items:
            link = item.get("link") or ""
            url = "https://aniworld.to" + link if link.startswith("/") else link
            if MEDIAFORGE_SERIES_PATTERN.fullmatch(url):
                urls.append(url)
    elif source_id == "sto":
        items = search_mod.query_s_to(term)
        if items is None:
            raise _Transient("sto search unavailable")
        for item in items:
            link = item.get("link") or ""
            url = "https://serienstream.to" + link if link.startswith("/") else link
            if SERIENSTREAM_SERIES_PATTERN.fullmatch(url):
                urls.append(url)
    return urls


def _catalogue_urls(source_id: str, tmdb_id) -> list:
    """Catalogue entries web/catalogue_ids.py already tied to this TMDB id.

    Only candidates: that link came from a title lookup, so it is verified
    like any search hit.
    """
    if source_id not in ("aniworld", "sto"):
        return []
    from .db._core import get_db
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT url FROM catalogue_entries WHERE source_id = ? AND tmdb_id = ?",
            (source_id, str(tmdb_id)),
        ).fetchall()
        return [r["url"] for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def _candidates(source_id: str, titles: list, tmdb_id) -> list:
    from ..providers import normalize_url

    urls = list(_catalogue_urls(source_id, tmdb_id))
    for title in titles:
        for term in _variants(title):
            try:
                hits = _search(source_id, term)
            except _Transient:
                raise
            except Exception as exc:
                raise _Transient(f"{source_id} search failed: {type(exc).__name__}") from exc
            if hits:
                urls.extend(hits[:MAX_CANDIDATES])
                break   # looser spellings only when the exact one finds nothing
    out = []
    for url in urls:
        try:
            url = normalize_url(url)
        except Exception:
            continue
        if url not in out:
            out.append(url)
    return out


def _page_imdb(source_id: str, url: str, is_movie: bool):
    """The IMDb id the series page carries: "tt..." / "" (none on the page) /
    None (unreachable). A page without even a title is a block or error page,
    not a page without an id, so it counts as unreachable."""
    from ..providers import resolve_provider

    try:
        series = resolve_provider(url).series_cls(url)
        if not (series.title or "").strip():
            return None
        return _norm_imdb(series.imdb)
    except Exception as exc:
        logger.debug("[SeerrAuto] %s page %s unreadable: %s", source_id, url, exc)
        return None


def _tmdb_of_imdb(imdb_id: str, media_type: str):
    """TMDB id for an IMDb id via MediaForge's own TMDB lookup (needs a key)."""
    from .tmdb_cache import lookup_media
    try:
        info = lookup_media(imdb_id=imdb_id, media_type=media_type)
    except Exception:
        return None
    return str(info.get("tmdb_id")) if info and info.get("tmdb_id") else None


def _tmdb_configured() -> bool:
    try:
        from .tmdb_cache import is_tmdb_configured
        return bool(is_tmdb_configured())
    except Exception:
        return False


def find_match(details: dict, tmdb_id, media_type: str) -> dict:
    """Search the sources for this request and verify every hit by id.

    Returns {"state": ...} with "source" and "url" for a single verified hit.
    """
    is_movie = media_type == "movie"
    imdb = _imdb_of(details)
    if not imdb and not _tmdb_configured():
        return {"state": S_NO_ID, "detail": "request_has_no_imdb"}
    titles = _search_titles(details, is_movie)
    if not titles:
        return {"state": S_NO_ID, "detail": "request_has_no_title"}

    found_any = False   # some page answered the search
    found_id = False    # some page carried an id
    unreachable = 0     # hits whose page did not load
    for source_id in (_MOVIE_ORDER if is_movie else _SERIES_ORDER):
        verified = []
        for url in _candidates(source_id, titles, tmdb_id):
            page_id = _page_imdb(source_id, url, is_movie)
            if page_id is None:
                unreachable += 1
                continue
            found_any = True
            if not page_id:
                continue
            found_id = True
            if imdb:
                matches = page_id == imdb
            else:
                matches = _tmdb_of_imdb(page_id, media_type) == str(tmdb_id)
            if matches and url not in verified:
                verified.append(url)
        if len(verified) == 1:
            return {"state": "match", "source": source_id, "url": verified[0]}
        if len(verified) > 1:
            return {"state": S_AMBIGUOUS, "source": source_id,
                    "detail": ", ".join(verified[:3])}
    if unreachable:
        # One of the unread pages may be the one: look again soon, not tomorrow.
        return {"state": S_NO_MATCH, "detail": "pages_unreachable", "retry": ERROR_RETRY_SECONDS}
    if found_any and not found_id:
        return {"state": S_NO_ID, "detail": "sources_have_no_imdb"}
    return {"state": S_NO_MATCH, "detail": ""}


# ---------------------------------------------------------------------------
# Downloading
# ---------------------------------------------------------------------------

def _episode_filter(films_only: bool = False):
    from .autosync_worker import _normalize_episode_filter
    if films_only:
        flt = {"mode": "selected", "seasons": {}, "include_movies": True}
    elif include_specials():
        flt = {"mode": "all", "seasons": {}, "include_movies": True}
    else:
        flt = {"mode": "all", "seasons": {"0": False}, "include_movies": False}
    return _normalize_episode_filter(flt)


def _more_to_come(details: dict, online: int) -> bool:
    """Whether TMDB still expects episodes this source does not list yet."""
    status = (details.get("status") or "").strip().lower()
    if details.get("inProduction") or details.get("nextEpisodeToAir"):
        return True
    if status in ("returning series", "in production", "planned", "pilot"):
        return True
    expected = 0
    for season in details.get("seasons") or []:
        try:
            if int(season.get("seasonNumber") or 0) > 0:
                expected += int(season.get("episodeCount") or 0)
        except (TypeError, ValueError):
            continue
    return online < expected


def _run_job(source_id: str, url: str, title: str, details: dict,
             is_movie: bool, films_only: bool) -> dict:
    """Queue everything missing through an Auto-Sync job; keep the job only
    while more is to come.

    Returns the outcome plus "started": whether a download is visibly under way
    (see "Approval" above).
    """
    from .autosync_worker import _run_autosync_for_job, request_manual_sync
    from .db import (add_autosync_job, find_autosync_by_url, get_autosync_job,
                     remove_autosync_job)
    from .language_groups import is_group_ref

    existing = find_autosync_by_url(url)
    if existing and existing.get("added_by") != ADDED_BY:
        # Somebody's own job follows this series: it decides what to fetch.
        if not existing.get("enabled"):
            return {"state": S_ERROR, "detail": "existing_job_disabled"}
        if request_manual_sync(existing["id"]) not in ("queued", "running", "pending"):
            return {"state": S_ERROR, "detail": "existing_job_failed"}
        return {"state": S_AUTOSYNC, "job_id": existing["id"],
                "detail": "existing_job", "started": False}

    kind = "movies" if is_movie else "series"
    if existing:
        # Ours: another request for the same series, or a run that died before
        # it could remove its job. Either way it is run again, not trusted.
        job_id = existing["id"]
    else:
        job_id = add_autosync_job(
            title=title,
            series_url=url,
            language=default_language(),
            provider=default_provider(),
            custom_path_id=_path_for(source_id, kind),
            added_by=ADDED_BY,
            path_unavailable_action="skip",
            episode_filter=_episode_filter(films_only),
            movie_custom_path_id=_path_for(source_id, "movies"),
        )
    job = get_autosync_job(job_id)
    report = {}
    try:
        _run_autosync_for_job(job, report=report)
    except Exception as exc:
        report = {"ok": False, "error": type(exc).__name__}
    if not report.get("ok"):
        # Removed, so the retry starts clean instead of finding a half-done job.
        remove_autosync_job(job_id)
        if report.get("transient") or report.get("blocked") == "layout_backoff":
            raise _Transient(str(report.get("blocked") or "sync_failed"))
        # Codes only: report["error"] can carry paths or upstream text.
        return {"state": S_ERROR, "detail": str(report.get("blocked") or "sync_failed")}

    queued = int(report.get("would_queue") or 0)
    # A group overlapping a queued/running entry is skipped WHOLE (see
    # is_series_queued_or_running), so "already" may hide episodes that are
    # missing anyway -- it never counts as complete.
    already = sum(int(s.get("count") or 0) for s in report.get("skipped") or []
                  if s.get("reason") == "already_queued")
    online = int(report.get("episodes_online") or 0)
    local = int(report.get("episodes_local") or 0)
    if online == 0:
        # The verified page lists nothing (for this filter): no download, no approval.
        remove_autosync_job(job_id)
        return {"state": S_NO_MATCH, "detail": "nothing_online"}

    language = job.get("language") or ""
    # Counting only adds up for one plain language: with a group or "All
    # Languages" the report mixes upgrades and per-language maxima.
    plain = language != "All Languages" and not is_group_ref(language)
    complete = plain and already == 0 and queued + local >= online
    keep = not complete or (not is_movie and _more_to_come(details, online))
    started = queued + already + local > 0
    detail = f"{queued} queued" if started else "waiting_start"
    if keep:
        return {"state": S_AUTOSYNC, "job_id": job_id, "detail": detail, "started": started}
    remove_autosync_job(job_id)
    return {"state": S_QUEUED, "detail": detail, "started": started}


def _download_started(url: str) -> bool:
    """Whether the queue or the history has any download for this page."""
    from .db._core import get_db
    if not url:
        return False
    variants = (url.rstrip("/"), url.rstrip("/") + "/")
    conn = get_db()
    try:
        for table in ("download_queue", "download_history"):
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE series_url IN (?, ?) LIMIT 1", variants,
            ).fetchone()
            if row:
                return True
        return False
    except Exception:
        return False
    finally:
        conn.close()


def _has_films(url: str) -> bool:
    """Whether an AniWorld page has a films collection (``/filme``)."""
    from ..providers import resolve_provider
    try:
        seasons = resolve_provider(url).series_cls(url).seasons or []
    except Exception:
        return False
    return any(getattr(season, "are_movies", False) for season in seasons)


def _download(match: dict, title: str, details: dict, is_movie: bool) -> dict:
    source_id, url = match["source"], match["url"]
    # A film on AniWorld sits in the page's films collection -- unless the page
    # is the film itself, listed as an ordinary season.
    films_only = is_movie and _has_films(url)
    return _run_job(source_id, url, title, details, is_movie=is_movie, films_only=films_only)


def _approve(seerr_url: str, seerr_key: str, request_id: int) -> bool:
    from .routes.seerr import _moderate, invalidate_seerr_list_cache
    try:
        ok, _code = _moderate(seerr_url, seerr_key, request_id, "approve")
    except Exception:
        return False
    if ok:
        invalidate_seerr_list_cache()
    return ok


def _fire_hook(title: str, outcome: dict, request: dict, is_movie: bool) -> None:
    """Tell modules about it (registry.register_event_hook, "on_seerr_auto")."""
    try:
        from .notifications import notif_lang, tr
        from .thirdparties.registry import fire_event_hooks
        label = SOURCES.get(outcome.get("source"), {}).get("label", "")
        body = tr(notif_lang(None),
                  f"Seerr-Anfrage automatisch übernommen ({label}).",
                  f"Seerr request taken over automatically ({label}).")
        fire_event_hooks(
            "on_seerr_auto",
            title=title, body=body, event="on_seerr_auto", username=None,
            status=outcome["state"], is_movie=is_movie,
            request_id=request.get("id"),
            tmdb_id=(request.get("media") or {}).get("tmdbId"),
            source=outcome.get("source"), url=outcome.get("url"),
        )
    except Exception as exc:
        logger.debug("[SeerrAuto] Event hooks failed: %s", exc)


def process_request(seerr_url: str, seerr_key: str, request: dict) -> dict:
    """Find, verify and download one request; approve it when it was pending.

    Returns the outcome stored for it: {"state", "detail", "source", "url",
    "job_id", "queue_id", "approved", "title", "tmdb_id", "media_type"}.
    """
    from .routes.seerr import _fetch_details, _target_of, _title_of

    target = _target_of(request)
    if not target:
        return {"state": S_NO_ID, "detail": "request_has_no_tmdb"}
    tmdb_id, media_type = target
    is_movie = media_type == "movie"
    details = _fetch_details(seerr_url, seerr_key, [target]).get(target) or {}
    if not details:
        raise _Transient("seerr details unavailable")
    title = _title_of(details, tmdb_id, is_movie)
    base = {"title": title, "tmdb_id": tmdb_id, "media_type": media_type}

    match = find_match(details, tmdb_id, media_type)
    if match["state"] != "match":
        return {**base, **match}

    outcome = {**base, **_download(match, title, details, is_movie),
               "source": match["source"], "url": match["url"]}
    if outcome["state"] in _DONE:
        approved = request.get("status") != _STATUS_PENDING
        if not approved and outcome.get("started"):
            approved = _approve(seerr_url, seerr_key, request["id"])
        outcome["approved"] = approved
        _fire_hook(title, outcome, request, is_movie)
        logger.info("[SeerrAuto] '%s' -> %s (%s)%s", title, match["source"],
                    outcome["state"], "" if approved else ", approval pending")
    return outcome


def _retry_after(outcome: dict, attempts: int) -> float:
    if outcome["state"] in _DONE:
        return 0
    fast = outcome.get("retry") or (ERROR_RETRY_SECONDS if outcome["state"] == S_ERROR else 0)
    if fast and attempts < MAX_FAST_RETRIES:
        return fast
    return RECHECK_SECONDS


def _settle_approval(instance, seerr_url, seerr_key, request, row, now) -> None:
    """A request taken over earlier whose approval is still owed."""
    from .db import save_seerr_auto_state
    if row["approved"] or request.get("status") != _STATUS_PENDING:
        return
    if row["next_check_at"] > now:
        return   # backing off after a failed approval
    if row["detail"] == "waiting_start" and not _download_started(row["target_url"]):
        return   # nothing downloaded yet
    if _approve(seerr_url, seerr_key, request["id"]):
        save_seerr_auto_state(instance, request["id"], state=row["state"],
                              approved=1, next_check_at=0, updated_at=now)
    else:
        save_seerr_auto_state(instance, request["id"], state=row["state"],
                              next_check_at=now + ERROR_RETRY_SECONDS, updated_at=now)


def run_cycle(seerr_url: str, seerr_key: str, limit: int = MAX_PER_CYCLE) -> dict:
    """One pass over the open requests. Returns a small summary."""
    from .db import (get_seerr_auto_states, prune_seerr_auto_states,
                     save_seerr_auto_state)
    from .routes.seerr import _fetch_request_list

    instance = _instance(seerr_url)
    summary = {"checked": 0, "done": 0, "open": 0, "errors": 0}
    requests = _fetch_request_list(seerr_url, seerr_key)
    states = get_seerr_auto_states(instance)
    open_ids = [r.get("id") for r in requests if r.get("id") is not None]
    try:
        prune_seerr_auto_states(instance, open_ids, time.time() - PRUNE_AFTER_SECONDS)
    except Exception as exc:
        logger.debug("[SeerrAuto] Prune failed: %s", exc)

    # Oldest first: whoever has waited longest goes first.
    for request in sorted(requests, key=lambda r: r.get("createdAt") or ""):
        if _stop.is_set():
            break
        request_id = request.get("id")
        if request_id is None:
            continue
        row = states.get(request_id)
        now = time.time()
        if row and row["state"] in _DONE:
            _settle_approval(instance, seerr_url, seerr_key, request, row, now)
            continue
        if row and row["next_check_at"] > now:
            continue
        if summary["checked"] >= limit:
            # The rest waits for the next run -- but the scan goes on, so an
            # approval still owed further down is not held up by the limit.
            continue
        summary["checked"] += 1
        attempts = (row["attempts"] if row else 0) + 1
        try:
            outcome = process_request(seerr_url, seerr_key, request)
        except _Transient as exc:
            outcome = {"state": S_ERROR, "detail": str(exc)[:200]}
        except Exception as exc:
            logger.warning("[SeerrAuto] Request %s failed: %s", request_id, type(exc).__name__)
            logger.debug("[SeerrAuto] Request %s failure detail", request_id, exc_info=True)
            outcome = {"state": S_ERROR, "detail": type(exc).__name__}
        state = outcome["state"]
        if state == S_ERROR:
            summary["errors"] += 1
        elif state in _DONE:
            summary["done"] += 1
        else:
            summary["open"] += 1
        previous = row or {}
        save_seerr_auto_state(
            instance, request_id,
            state=state,
            detail=str(outcome.get("detail") or "")[:500],
            title=str(outcome.get("title") or previous.get("title") or "")[:300],
            tmdb_id=outcome.get("tmdb_id") or previous.get("tmdb_id"),
            media_type=outcome.get("media_type") or previous.get("media_type") or "",
            source_id=outcome.get("source") or "",
            target_url=outcome.get("url") or "",
            job_id=outcome.get("job_id"),
            queue_id=outcome.get("queue_id"),
            approved=1 if outcome.get("approved") else 0,
            attempts=attempts,
            updated_at=now,
            next_check_at=(now + _retry_after(outcome, attempts)) if state not in _DONE else 0,
        )
    return summary


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

def _beat(state, detail="", error=None):
    try:
        from .worker_registry import beat
        beat(WORKER, state=state, detail=detail,
             last_run=_iso(_status["last_run"]),
             next_run=_iso(_status["next_run"]) if is_enabled() else None,
             error=error)
    except Exception:
        pass


def _idle(seconds: float) -> bool:
    """Sleep up to *seconds*, waking early on wake() -- from this process
    (_kick) or another one (K_WAKE) -- and re-reading the interval as it goes,
    so a shorter one or a switch flipped on takes effect within POLL_SECONDS.
    True when the worker is to stop."""
    from .worker_registry import STATE_IDLE

    token = _get(K_WAKE, "")
    started = time.time()
    while not _stop.is_set():
        remaining = seconds - (time.time() - started)
        if is_enabled() and _status["last_run"]:
            # The interval may have changed while waiting.
            remaining = min(remaining, _status["last_run"] + interval_minutes() * 60 - time.time())
        if remaining <= 0:
            break
        if _kick.wait(timeout=min(POLL_SECONDS, remaining)):
            break
        if _get(K_WAKE, "") != token:
            break
        _beat(STATE_IDLE, detail="waiting" if is_enabled() else "off")
    _kick.clear()
    return _stop.is_set()


def run_once() -> dict | None:
    """One cycle now, if switched on and configured (None otherwise)."""
    from .worker_registry import STATE_ERROR, STATE_IDLE, STATE_WORKING

    with _cycle_lock:
        try:
            from .routes.seerr import _seerr_config
            if not is_enabled():
                return None
            url, key = _seerr_config()
            if not url or not key:
                _beat(STATE_IDLE, detail="Seerr not configured")
                return None
            _beat(STATE_WORKING, detail="checking Seerr requests")
            summary = run_cycle(url, key)
            _status["last_run"] = time.time()
            _beat(STATE_IDLE, detail="%d checked, %d taken over" % (summary["checked"], summary["done"]),
                  error="")
            return summary
        except Exception as exc:
            # Seerr's list itself was unreachable (or the settings were): no
            # request was touched.
            _status["last_run"] = time.time()
            logger.warning("[SeerrAuto] Cycle failed: %s", type(exc).__name__)
            logger.debug("[SeerrAuto] Cycle failure detail", exc_info=True)
            _beat(STATE_ERROR, detail="cycle failed", error=type(exc).__name__)
            return None


def _run(delay: float):
    from .worker_registry import STATE_IDLE

    if delay and _idle(delay):
        return
    while not _stop.is_set():
        try:
            if is_enabled():
                run_once()
                seconds = interval_minutes() * 60
                _status["next_run"] = time.time() + seconds
                _beat(STATE_IDLE, detail="waiting")
            else:
                seconds = POLL_SECONDS
                _status["next_run"] = None
                _beat(STATE_IDLE, detail="off")
        except Exception as exc:
            # Nothing may end this thread: there is no watchdog for it.
            logger.warning("[SeerrAuto] Worker loop error: %s", type(exc).__name__)
            seconds = ERROR_RETRY_SECONDS
        try:
            if _idle(seconds):
                break
        except Exception:
            if _stop.wait(POLL_SECONDS):
                break
    _beat(STATE_IDLE, detail="stopped")


def start(delay: float = START_DELAY) -> bool:
    """Start the worker thread (idempotent). Idles itself while switched off."""
    global _thread
    with _thread_lock:
        if _thread is not None and _thread.is_alive():
            return False
        _stop.clear()
        _kick.clear()
        _thread = threading.Thread(target=_run, args=(delay,), daemon=True, name="seerr-auto")
        _thread.start()
        return True


def stop() -> None:
    _stop.set()
    _kick.set()


def wake() -> None:
    """Run the next cycle now instead of at the end of the interval -- in this
    process right away, in a separate worker host within POLL_SECONDS."""
    from .db import set_setting
    try:
        set_setting(K_WAKE, repr(time.time()))
    except Exception:
        pass
    _kick.set()
