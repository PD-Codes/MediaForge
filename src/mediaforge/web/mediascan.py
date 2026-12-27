"""MediaScan — library scanning from Plex / Jellyfin and mediaplayer refresh.

Two independent jobs live here:
  * A cache of the media server's full library (title + TMDB/IMDB/TVDB ids),
    refreshed on a 24-h timer or shortly after a download completes, so
    "already in your library" checks elsewhere in the app are cheap local
    lookups instead of a live API call.
  * Triggering a Jellyfin/Plex library refresh after a download finishes, so
    the new file shows up without the user manually rescanning.

Used by: ``web/app.py`` starts the 24-h scheduler at boot; ``web/queue_worker.py``
calls the post-download refresh + delayed rescan after a completed download;
``web/routes/integrations.py`` exposes the manual-trigger and status-polling
endpoints backed by ``_run_mediascan`` / ``_mediascan_status``.

detail.library_scan (scan duration, entry count, errors) is wired at the
end of ``_run_mediascan()``. detail.integrations (media-server connection
errors) is wired in ``_trigger_mediaplayer_refresh()``'s except block.
flag.library_scan (pure usage counter) fires once per scan run that actually
starts -- a duplicate request that hits the "already running" guard is not a
second use. flag.integrations.mediascan fires only when a Jellyfin/Plex
refresh call was really made, not when it was skipped for missing
credentials. See telemetry/registry.py.
"""

import threading
from urllib.parse import quote

from ..logger import get_logger
from ..telemetry import client as telemetry_client
from ..telemetry import events as telemetry_events
from .db import (
    get_setting,
    get_tmdb_cache_bulk_light,
    replace_mediascan_cache,
)

logger = get_logger(__name__)


def _normalize_media_url(raw: str) -> str:
    """Ensure a media-server URL has an http(s):// scheme."""
    # Imported lazily: queue_worker imports this module at module level, so a
    # top-level import here would create a circular import.
    from .queue_worker import _normalize_media_url as _impl
    return _impl(raw)


def jellyfin_headers(token: str) -> dict:
    """The auth header for every Jellyfin request.

    Jellyfin 12 answers the older ways (X-Emby-Token, ?api_key=) with 401, on
    upgraded servers too. This one works on 10.x and 12.x.
    """
    return {"Authorization": 'MediaBrowser Token="%s"' % quote(token.strip(), safe="")}


# ─────────────────────────────────────────────────────────────────────────────
#  MediaScan — persistent scan-status (survives page navigation)
# ─────────────────────────────────────────────────────────────────────────────

_mediascan_status: dict = {
    "running":      False,
    "started_at":   None,   # float epoch
    "finished_at":  None,   # float epoch
    "count":        0,
    "total":        0,
    "error":        None,
    "source":       "",     # "plex" | "jellyfin"
}
_mediascan_status_lock = threading.Lock()

# Timer handle for the post-download delayed refresh
_mediascan_delay_timer: threading.Timer | None = None
_mediascan_delay_lock  = threading.Lock()

# 24-h scheduler
# Named rather than inlined because the heartbeat's "next run" has to agree
# with the loop's own wait -- two copies of 86400 would drift apart the first
# time somebody tuned one of them.
_MEDIASCAN_INTERVAL_SECONDS = 86400
_mediascan_scheduler_thread: threading.Thread | None = None
_mediascan_scheduler_stop   = threading.Event()


def _mediascan_get_credentials() -> dict:
    """
    Return credentials for MediaScan from its own settings keys.
    The Plex token (mediaplayer_apikey) is the only shared field — one OAuth
    login works for both MediaPlayer and MediaScan.
    """
    source   = get_setting("mediascan_source", "") or ""
    jf_url   = _normalize_media_url(get_setting("mediascan_jf_url",   "") or "")
    jf_key   = get_setting("mediascan_jf_apikey", "") or ""
    plex_url = _normalize_media_url(get_setting("mediascan_plex_url", "") or "")
    plex_key = get_setting("mediaplayer_apikey", "") or ""  # shared Plex token
    return {
        "svc":      source,
        "jf_url":   jf_url,
        "jf_key":   jf_key,
        "plex_url": plex_url,
        "plex_key": plex_key,
    }


def _mediascan_fetch_jellyfin(jf_url: str, jf_key: str) -> list:
    """Fetch all TV-shows and movies from Jellyfin and return normalised entries."""
    import urllib.request as _req
    import json as _json

    # A failed request raises: returning what was fetched so far would make
    # _run_mediascan() replace the whole cache with a partial (or empty) list.
    entries = []
    page = 1000
    for item_type in ("Series", "Movie"):
        start = 0
        while True:
            url = (
                f"{jf_url}/Items"
                f"?Recursive=true"
                f"&IncludeItemTypes={item_type}"
                f"&fields=ProviderIds,Name"
                f"&StartIndex={start}"
                f"&Limit={page}"
            )
            try:
                with _req.urlopen(_req.Request(url, headers=jellyfin_headers(jf_key)), timeout=30) as r:
                    data = _json.loads(r.read())
            except Exception as exc:
                logger.warning("[MediaScan] Jellyfin fetch failed for %s: %s", item_type, exc)
                raise RuntimeError("Jellyfin fetch failed for %s: %s" % (item_type, exc)) from exc
            items = data.get("Items") or []
            for item in items:
                pids = item.get("ProviderIds") or {}
                entries.append({
                    "tmdb_id":    str(pids.get("Tmdb") or "").strip() or None,
                    "imdb_id":    str(pids.get("Imdb") or "").strip() or None,
                    "tvdb_id":    str(pids.get("Tvdb") or "").strip() or None,
                    "title":      item.get("Name") or "",
                    "media_type": "show" if item_type == "Series" else "movie",
                })
            start += len(items)
            if len(items) < page or start >= int(data.get("TotalRecordCount") or 0):
                break
    return entries


def _mediascan_parse_plex_guid(guid_str: str) -> tuple:
    """
    Parse a Plex GUID string into (source, id).

    Handles two formats:
    - New Plex agents (Guid array items):  "tmdb://12345", "imdb://tt123", "tvdb://456"
    - Old Plex agents (item.guid field):   "com.plexapp.agents.thetvdb://12345/1/1?lang=en"
                                           "com.plexapp.agents.imdb://tt1234567?lang=en"
                                           "com.plexapp.agents.themoviedb://12345?lang=en"
    Returns ("tmdb"|"imdb"|"tvdb"|"", extracted_id_or_"")
    """
    import re as _re
    g = (guid_str or "").strip()
    # New format
    for prefix, key in (("tmdb://", "tmdb"), ("imdb://", "imdb"), ("tvdb://", "tvdb")):
        if g.startswith(prefix):
            return key, g[len(prefix):]
    # Old agent format  com.plexapp.agents.XYZ://ID/...?...
    m = _re.match(r"com\.plexapp\.agents\.([\w]+)://([^/?]+)", g)
    if m:
        agent = m.group(1).lower()
        raw_id = m.group(2)
        if "themoviedb" in agent or "tmdb" in agent:
            return "tmdb", raw_id
        if "imdb" in agent:
            return "imdb", raw_id
        if "thetvdb" in agent or "tvdb" in agent:
            return "tvdb", raw_id
    return "", ""


def _mediascan_fetch_plex(plex_url: str, plex_key: str) -> list:
    """Fetch all libraries from Plex and return normalised entries."""
    import urllib.request as _req
    import json as _json

    entries = []

    # 1. Get list of sections
    try:
        url = f"{plex_url}/library/sections?X-Plex-Token={plex_key}&Accept=application/json"
        req = _req.Request(url, headers={"Accept": "application/json"})
        with _req.urlopen(req, timeout=15) as r:
            sections_data = _json.loads(r.read())
    except Exception as exc:
        # Raise instead of returning []: an empty list would wipe the cache.
        logger.warning("[MediaScan] Plex sections fetch failed: %s", exc)
        raise RuntimeError("Plex sections fetch failed: %s" % exc) from exc

    directories = (
        sections_data.get("MediaContainer", {}).get("Directory") or []
    )

    for section in directories:
        sec_id   = section.get("key", "")
        sec_type = section.get("type", "")   # "show" | "movie"
        if sec_type not in ("show", "movie"):
            continue
        plex_type = 2 if sec_type == "show" else 1
        url = (
            f"{plex_url}/library/sections/{sec_id}/all"
            f"?type={plex_type}"
            f"&includeGuids=1"
            f"&Accept=application/json"
            f"&X-Plex-Token={plex_key}"
        )
        req = _req.Request(url, headers={"Accept": "application/json"})
        try:
            with _req.urlopen(req, timeout=30) as r:
                data = _json.loads(r.read())
        except Exception as exc:
            logger.warning("[MediaScan] Plex section %s fetch failed: %s", sec_id, exc)
            raise RuntimeError("Plex section %s fetch failed: %s" % (sec_id, exc)) from exc

        items = data.get("MediaContainer", {}).get("Metadata") or []
        for item in items:
            tmdb_id = imdb_id = tvdb_id = None

            # New agents: Guid array (list of {id: "tmdb://..."})
            for guid_obj in item.get("Guid") or []:
                key, val = _mediascan_parse_plex_guid(guid_obj.get("id", ""))
                if key == "tmdb" and not tmdb_id:
                    tmdb_id = val
                elif key == "imdb" and not imdb_id:
                    imdb_id = val
                elif key == "tvdb" and not tvdb_id:
                    tvdb_id = val

            # Old agents: single guid string on the item itself
            if not tmdb_id and not imdb_id and not tvdb_id:
                key, val = _mediascan_parse_plex_guid(item.get("guid", ""))
                if key == "tmdb":
                    tmdb_id = val
                elif key == "imdb":
                    imdb_id = val
                elif key == "tvdb":
                    tvdb_id = val

            entries.append({
                "tmdb_id":    tmdb_id,
                "imdb_id":    imdb_id,
                "tvdb_id":    tvdb_id,
                "title":      item.get("title") or "",
                "media_type": sec_type,
            })

    return entries


def _mediascan_resolve_ids(entries: list) -> list:
    """
    Post-fetch resolution pass: for entries missing a tmdb_id, try to find one
    by looking up the imdb_id in the local CineInfo tmdb_cache (free, no API call).
    This helps with Plex anime items that only have TVDB/IMDB GUIDs.
    """
    country = get_setting("cineinfo_country", "DE") or "DE"
    pending = [e for e in entries if not e.get("tmdb_id") and e.get("imdb_id")]
    if not pending:
        return entries

    # CineInfo writes "<imdb_id>|||<country>|||<ui language>" (see
    # tmdb_cache._tmdb_lookup_cached). This looked up "<imdb_id>|||<country>",
    # a key nothing ever writes, so the pass never resolved anything -- at the
    # cost of one connection per entry. Now one bulk read over both languages.
    keys = {}
    for entry in pending:
        for lang in ("de", "en"):
            keys["%s|||%s|||%s" % (entry["imdb_id"], country, lang)] = entry["imdb_id"]
    try:
        hits = get_tmdb_cache_bulk_light(list(keys))
    except Exception:
        logger.debug("[MediaScan] CineInfo cache read failed", exc_info=True)
        hits = {}
    found = {}
    for key, imdb_id in keys.items():
        info = hits.get(key)
        if info and info.get("found") and info.get("tmdb_id") and imdb_id not in found:
            found[imdb_id] = str(info["tmdb_id"])

    resolved = len(pending)
    improved = 0
    for entry in pending:
        tmdb_id = found.get(entry["imdb_id"])
        if tmdb_id:
            entry["tmdb_id"] = tmdb_id
            improved += 1

    if improved:
        logger.info("[MediaScan] Resolved %d/%d IMDB→TMDB IDs from CineInfo cache", improved, resolved)
    return entries


def _report_library_scan(source, *, status, duration=None, count=None, error_type=None):
    """Submit a detail.library_scan telemetry event for one finished scan run
    (see registry.py's "detail.library_scan" -- "Scan-Dauer, Anzahl neu
    gefundener Titel und aufgetretene Fehler"). Metadata is limited to the
    source ("plex"/"jellyfin"), duration, entry count and, on failure, the
    exception class name -- never a title or the raw exception message
    (which could echo a configured URL/hostname). Wrapped in its own
    try/except so a telemetry bug can never affect a scan run.
    """
    try:
        metadata = {"source": source}
        if duration is not None:
            metadata["duration_seconds"] = round(duration, 1)
        if count is not None:
            metadata["entry_count"] = count
        if error_type:
            metadata["error_type"] = error_type
        event = telemetry_events.build_feature_detail_event(
            "detail.library_scan", action="scan", status=status, metadata=metadata,
        )
        if event:
            telemetry_client.submit(event)
    except Exception:
        logger.debug("[Telemetry] failed to build/submit detail.library_scan event", exc_info=True)


def _report_library_scan_started():
    """Submit the flag.library_scan stage-2 usage counter for one scan run.

    A pure counter -- build_feature_flag_event() takes no metadata at all, the
    source/duration/count context belongs to detail.library_scan above.
    Wrapped in its own try/except so a telemetry bug can never affect a scan.
    """
    try:
        telemetry_client.submit(telemetry_events.build_feature_flag_event("flag.library_scan"))
    except Exception:
        logger.debug("[Telemetry] failed to build/submit flag.library_scan event", exc_info=True)


def _report_mediaplayer_refresh_used():
    """Submit the flag.integrations.mediascan stage-2 usage counter for one
    media-server library refresh that was actually sent (see registry.py:
    "Nur, dass die MediaScan (Jellyfin/Plex-Abgleich)-Integration aktiv
    verbunden ist"). Not sent when the refresh was skipped for missing
    credentials -- that is not a use of the integration. Wrapped in its own
    try/except so a telemetry bug can never affect the refresh call itself.
    """
    try:
        telemetry_client.submit(
            telemetry_events.build_feature_flag_event("flag.integrations.mediascan"))
    except Exception:
        logger.debug("[Telemetry] failed to build/submit flag.integrations.mediascan event",
                     exc_info=True)


def _report_mediaplayer_error(svc, exc):
    """Submit a detail.integrations telemetry event for a failed Jellyfin/Plex
    library-refresh call (see registry.py's "detail.integrations"). Only the
    exception class name is sent, never the raw message. Wrapped in its own
    try/except so a telemetry bug can never affect the refresh call itself.
    """
    try:
        event = telemetry_events.build_feature_detail_event(
            "detail.integrations", action="connect", status="error",
            metadata={"integration": "mediaplayer_" + (svc or "unknown"),
                      "error_type": type(exc).__name__},
        )
        if event:
            telemetry_client.submit(event)
    except Exception:
        logger.debug("[Telemetry] failed to build/submit detail.integrations event", exc_info=True)


def _run_mediascan(source: str | None = None) -> None:
    """
    Core refresh: fetch library from Plex / Jellyfin and populate mediascan_cache.
    Runs in a background thread. Updates _mediascan_status throughout.
    """
    # No `global` needed: the dict is only mutated in place (.update() and
    # item assignment), never rebound. Declaring it anyway trips flake8's
    # F824 and fails CI.
    import time as _t

    creds = _mediascan_get_credentials()
    # Determine effective source
    if not source:
        source = get_setting("mediascan_source", "") or ""
    if not source:
        source = creds["svc"]  # fall back to whatever mediaplayer has

    with _mediascan_status_lock:
        if _mediascan_status["running"]:
            logger.info("[MediaScan] Scan already running, skipping duplicate request")
            return
        _mediascan_status.update({
            "running":     True,
            "started_at":  _t.time(),
            "finished_at": None,
            "count":       0,
            "total":       0,
            "error":       None,
            "source":      source,
        })

    # Telemetry: stage-2 usage counter -- one event per run that actually
    # starts, placed after the "already running" guard above so a duplicate
    # request does not count as a second scan.
    _report_library_scan_started()

    # Heartbeat: reported from here rather than from the 24-h scheduler loop,
    # because a manual refresh and the scheduled one are the same run as far as
    # an operator is concerned -- instrumenting only the loop would show the
    # worker as idle right through a scan somebody triggered by hand.
    from . import worker_registry as _wr
    _wr.working("mediascan", detail=str(source))

    try:
        logger.info("[MediaScan] Starting library fetch from %s", source)

        if source == "jellyfin":
            if not creds["jf_url"] or not creds["jf_key"]:
                raise ValueError("Jellyfin URL oder API-Key nicht konfiguriert (MediaPlayer-Integration prüfen)")
            entries = _mediascan_fetch_jellyfin(creds["jf_url"], creds["jf_key"])
        elif source == "plex":
            if not creds["plex_url"] or not creds["plex_key"]:
                raise ValueError("Plex URL oder Token nicht konfiguriert (MediaPlayer-Integration prüfen)")
            entries = _mediascan_fetch_plex(creds["plex_url"], creds["plex_key"])
        else:
            raise ValueError(f"Unbekannte MediaScan-Quelle: {source!r}")

        with _mediascan_status_lock:
            _mediascan_status["total"] = len(entries)

        # Resolution pass: fill in missing tmdb_id from local CineInfo cache
        # for items that only have imdb_id. This is cheap (local DB lookup).
        entries = _mediascan_resolve_ids(entries)

        replace_mediascan_cache(entries)

        with _mediascan_status_lock:
            _mediascan_status.update({
                "running":     False,
                "finished_at": _t.time(),
                "count":       len(entries),
                "error":       None,
            })
        logger.info("[MediaScan] Completed — %d entries cached", len(entries))
        _report_library_scan(source, status="success",
                              duration=_t.time() - _mediascan_status["started_at"],
                              count=len(entries))
        # next_run follows the scheduler's fixed 24-h period (see
        # _start_mediascan_scheduler): the scheduler restarts its wait after
        # every run, so "now + 24 h" is exactly when it comes back.
        try:
            import datetime as _dtm

            _wr.done("mediascan", detail="%d entries" % len(entries),
                     next_run=(_dtm.datetime.now() + _dtm.timedelta(
                         seconds=_MEDIASCAN_INTERVAL_SECONDS)).isoformat(timespec="seconds"),
                     extra={"entries": len(entries)})
        except Exception:
            logger.debug("[MediaScan] Could not report scan completion", exc_info=True)

    except Exception as exc:
        logger.error("[MediaScan] Fetch failed: %s", exc)
        with _mediascan_status_lock:
            _mediascan_status.update({
                "running":     False,
                "finished_at": _t.time(),
                "error":       str(exc),
            })
        _report_library_scan(source, status="error",
                              duration=_t.time() - _mediascan_status["started_at"],
                              error_type=type(exc).__name__)
        _wr.fail("mediascan", str(exc), detail=str(source))


def _schedule_mediascan_delayed(delay: float = 120.0) -> None:
    """
    Schedule a one-shot mediascan refresh after *delay* seconds.
    If one is already pending, reset the timer.
    """
    global _mediascan_delay_timer
    if get_setting("mediascan_enabled", "0") != "1":
        return
    source = get_setting("mediascan_source", "") or ""
    if source == "folders" or not source:
        return

    def _fire():
        logger.info("[MediaScan] Post-download delayed refresh firing")
        t = threading.Thread(target=_run_mediascan, daemon=True)
        t.start()

    with _mediascan_delay_lock:
        if _mediascan_delay_timer and _mediascan_delay_timer.is_alive():
            _mediascan_delay_timer.cancel()
        _mediascan_delay_timer = threading.Timer(delay, _fire)
        _mediascan_delay_timer.daemon = True
        _mediascan_delay_timer.start()
    logger.info("[MediaScan] Post-download refresh scheduled in %.0fs", delay)


def _start_mediascan_scheduler() -> None:
    """Start a daemon thread that triggers a mediascan every 24 h.

    Used by: called once at startup from ``web/app.py``."""
    global _mediascan_scheduler_thread
    import time as _t

    def _report_waiting():
        """Say what the scheduler is waiting for, before it waits for it.

        The loop sleeps first, so without this the Operations card read
        "never / never / Inactive" for a whole day after every restart --
        indistinguishable from a scanner that never started. Reporting
        "disabled" explicitly matters just as much: an unconfigured MediaScan
        looked exactly like a broken one.
        """
        try:
            import datetime as _dt

            from . import worker_registry as _wr
            nxt = (_dt.datetime.now()
                   + _dt.timedelta(seconds=_MEDIASCAN_INTERVAL_SECONDS)
                   ).isoformat(timespec="seconds")
            source = get_setting("mediascan_source", "") or ""
            # Empty string, not None: beat() writes next_run with COALESCE, so
            # None would leave a stale "next run" on a scanner that was just
            # switched off.
            if get_setting("mediascan_enabled", "0") != "1":
                _wr.idle("mediascan", detail="disabled", next_run="")
            elif not source or source == "folders":
                _wr.idle("mediascan", detail="no source configured", next_run="")
            else:
                _wr.idle("mediascan", detail=source, next_run=nxt)
        except Exception:
            logger.debug("[MediaScan] Could not report scheduler state", exc_info=True)

    def _loop():
        # Wait 24 h, then refresh, repeat
        _report_waiting()
        while not _mediascan_scheduler_stop.wait(timeout=_MEDIASCAN_INTERVAL_SECONDS):
            if get_setting("mediascan_enabled", "0") == "1":
                source = get_setting("mediascan_source", "") or ""
                if source and source != "folders":
                    logger.info("[MediaScan] 24-h scheduled refresh")
                    _run_mediascan()
            # Re-report after every tick: the setting may have been switched on
            # or off while we slept, and the card should say so.
            _report_waiting()
            _mediascan_scheduler_stop.wait(timeout=1)  # re-check flag quickly

    _mediascan_scheduler_stop.clear()
    _mediascan_scheduler_thread = threading.Thread(target=_loop, name="mediascan-scheduler", daemon=True)
    _mediascan_scheduler_thread.start()
    logger.info("[MediaScan] 24-h scheduler started")


def _trigger_mediaplayer_refresh(title: str | None = None, selected_path: str | None = None) -> None:
    """Trigger a library refresh on Jellyfin or Plex after a successful download.

    Used by: ``web/queue_worker.py`` after a completed download, and
    ``web/routes/integrations.py`` for a manual refresh action."""
    try:
        svc  = get_setting("mediaplayer_type", "")       # "jellyfin" | "plex"
        url  = _normalize_media_url(get_setting("mediaplayer_url",  "") or "")
        key  = get_setting("mediaplayer_apikey", "") or ""
        if not svc or not key:
            return
        # For Plex the URL lives in mediaplayer_plex_url, not mediaplayer_url
        if svc == "plex":
            plex_url_check = _normalize_media_url(get_setting("mediaplayer_plex_url", "") or "")
            if not plex_url_check:
                logger.warning("Plex library refresh skipped: keine Plex-URL konfiguriert")
                return
        elif not url:
            logger.warning("Mediaplayer refresh skipped: keine Server-URL konfiguriert")
            return

        import urllib.request as _urllib_req

        if svc == "jellyfin":
            req = _urllib_req.Request(
                f"{url}/Library/Refresh",
                data=b"",
                method="POST",
                headers={**jellyfin_headers(key), "Content-Type": "application/json"},
            )
            _urllib_req.urlopen(req, timeout=10)
            logger.info("Jellyfin library refresh triggered")
            _report_mediaplayer_refresh_used()

        elif svc == "plex":
            # Plex: refresh the specific section or the whole library
            plex_url = _normalize_media_url(get_setting("mediaplayer_plex_url", "") or "") or url
            section = (get_setting("mediaplayer_plex_section", "") or "").strip()
            if section:
                req_url = f"{plex_url}/library/sections/{section}/refresh?X-Plex-Token={key}"
            else:
                req_url = f"{plex_url}/library/sections/all/refresh?X-Plex-Token={key}"
            req = _urllib_req.Request(req_url, method="GET")
            _urllib_req.urlopen(req, timeout=10)
            logger.info("Plex library refresh triggered (section=%s)", section or "all")
            _report_mediaplayer_refresh_used()

    except Exception as exc:
        logger.warning("Media-player refresh failed: %s", exc)
        _report_mediaplayer_error(svc if 'svc' in locals() else None, exc)
