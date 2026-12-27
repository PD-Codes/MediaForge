"""Download queue routes.

Extracted from create_app as a plain route-registration function
(no Flask blueprint: endpoint names stay bare so url_for() keeps working).
"""

from ...reading_sources import reading_source_for
from ..age_gate import refuse_download
from ..db import add_to_queue
from ..db import cancel_queue_item
from ..db import clear_completed
from ..db import get_queue
from ..db import get_queue_without_episodes
from ..db import get_queue_item
from ..db import move_queue_item
from ..db import move_queue_item_to
from ..db import remove_from_queue
from ..db import restart_queue_item_inplace
from ..db import retry_single_episode
from ..db import update_queue_progress
from ..runtime_state import _active_cancel_events
from ..runtime_state import _active_cancel_events_lock
from ..runtime_state import is_queue_paused
from ..runtime_state import request_episode_skip
from ..runtime_state import set_queue_paused
from .. import runtime_state
from ..auth import get_current_user
from ..request_context import anonymise_foreign_rows as _anonymise
from ..request_context import get_current_user_info as _get_current_user_info
from ..language_groups import is_group_ref
from ..language_groups import lang_separation_enabled
from ..language_groups import language_display
from ..language_groups import resolve_chain
from ..queue_worker import _dl_lock
from flask import jsonify
from flask import request
import atexit
import concurrent.futures
import json
import os
import threading


# ---------------------------------------------------------------------------
# Non-TMDB poster fallback (background-resolved, cache-only on the request path)
# ---------------------------------------------------------------------------
# Some sources have no TMDB entry at all (an adult-content module, for
# example) or the admin never configured a TMDB key, so the TMDB-cache lookup
# in _attach_cached_posters() below never has anything to attach for them.
# Their Provider's own series page usually already carries a poster -- the
# same poster_url the browse/search cards show -- but getting it means
# constructing ``series_cls(url=...)`` and reading ``.poster_url``, which for
# most providers triggers a real, uncached network fetch (see
# routes/browse.py's ``_prefetch_worker``, which does the exact same
# construction from a background thread for exactly this reason). /api/queue
# is polled every ~2s, so that fetch must never happen inline on this
# request's own thread -- the same rule _attach_cached_posters()'s docstring
# already states for TMDB.
#
# Cached through db.get_provider_cache()/set_provider_cache() -- the same
# namespaced, TTL'd table Crunchyroll's/Fernsehserien.de's availability pills
# already share -- rather than a plain process-memory dict, so a resolved
# poster survives a restart instead of every queue view re-fetching once per
# run. resolve_provider() checks third-party providers (register_provider)
# exactly like built-in ones, so this works the same for a module's own
# content source with no extra wiring -- as long as the module also called
# image_proxy.register_image_hosts() for its poster's CDN, or the proxy will
# still 403 it.
_QUEUE_POSTER_NAMESPACE = "queue_poster_fallback"
_QUEUE_POSTER_TTL = 86400.0  # 24h, matches provider_cache's own housekeeping window

_queue_poster_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="queue-poster")
atexit.register(_queue_poster_pool.shutdown, wait=False)

# series_url values a background resolve is already running for -- without
# this, every ~2s poll before the first fetch completes would submit another
# one for the same URL (the pool has only one worker, so they would queue up
# behind each other and each still hit the network in turn).
_queue_poster_inflight: set = set()
_queue_poster_inflight_lock = threading.Lock()


# Attribute names a provider class may expose its poster under. The series
# classes settled on ``poster_url``; the movie-only ones (MegakinoMovie,
# FilmoMovie, FilmPalastEpisode) all call it ``image_url``, which is why they
# have to be listed here -- see _resolve_queue_poster_bg.
_POSTER_ATTRS = ("poster_url", "poster", "image_url")


def _resolve_queue_poster_bg(series_url):
    """Background worker: resolve one item's poster via its Provider class
    and cache the result -- positive or negative, so a source with no poster
    (or a provider that's down) is not retried on every poll.

    Falls back to ``episode_cls`` when a Provider has no ``series_cls``. That
    is not an edge case: a movie-only source registers the film itself as the
    "episode" and declares no series class at all (MegakinoFilm, Filmo,
    FilmPalast -- see providers.py). Without the fallback this function found
    nothing for any of them and every movie in the queue rendered the
    placeholder, no matter how good the poster on its page was.
    """
    poster = ""
    try:
        from ...providers import resolve_provider
        from .image_proxy import _poster_proxy

        prov = resolve_provider(series_url)
        cls = getattr(prov, "series_cls", None) or getattr(prov, "episode_cls", None)
        if cls:
            inst = cls(url=series_url)
            raw = ""
            for attr in _POSTER_ATTRS:
                raw = getattr(inst, attr, "") or ""
                if raw:
                    break
            if raw:
                poster = _poster_proxy(raw)
    except Exception:
        pass
    try:
        from ..db import set_provider_cache
        set_provider_cache(_QUEUE_POSTER_NAMESPACE, series_url, {"poster": poster})
    except Exception:
        pass
    with _queue_poster_inflight_lock:
        _queue_poster_inflight.discard(series_url)


def _queue_poster_fallback(series_url):
    """Cached, non-blocking read: returns a cached poster URL, or None if
    nothing is cached yet (including "resolved to no poster") -- kicking off
    a background resolve in that case so the *next* poll finds it."""
    from ..db import get_provider_cache

    cached = get_provider_cache(_QUEUE_POSTER_NAMESPACE, series_url, ttl=_QUEUE_POSTER_TTL)
    if cached is not None:
        return cached.get("poster") or None

    with _queue_poster_inflight_lock:
        if series_url in _queue_poster_inflight:
            return None
        _queue_poster_inflight.add(series_url)
    _queue_poster_pool.submit(_resolve_queue_poster_bg, series_url)
    return None


def _attach_cached_posters(items):
    """Add a poster URL to queue rows — cache-only on this request's own
    thread, never a live fetch.

    download_queue has no poster column and /api/queue is polled every two
    seconds, so a lookup that could reach out to a source site or TMDB
    inline is out of the question. Two independent cache layers feed
    ``poster``, in order:

    1. The TMDB cache the browse/search pages already fill (below).
    2. For anything still unset afterwards -- no TMDB key configured, or a
       source with no TMDB entry at all -- the provider-resolved fallback
       above (:func:`_queue_poster_fallback`), itself only ever a cache read
       plus a fire-and-forget background resolve on a miss.

    Either way ``poster`` is left unset when there is no hit yet, and the
    queue hub falls back to its gradient placeholder for that poll. The URL
    handed to the client is always the /api/img proxy, never a source site
    or image.tmdb.org directly (same rule as everywhere else — see
    routes/image_proxy.py).
    """
    try:
        from ..db import get_setting
        from ..db import get_tmdb_cache_bulk_light
        from flask import session
        import urllib.parse as _up

        if get_setting("cineinfo_tmdb_api_key", ""):
            country = get_setting("cineinfo_country", "DE") or "DE"
            ui_lang = session.get("ui_language", "de")

            keys = {}
            for it in items:
                title = it.get("title")
                # TMDB has the anime's poster, not the manga's.
                if title and not it.get("reading"):
                    keys[title] = title + "|||" + country + "|||" + ui_lang
            if keys:
                # The light projection: reading the poster path used to parse
                # each title's whole TMDB payload -- credits and all -- on
                # every 2-second poll (see db.get_tmdb_cache_bulk_light).
                hits = get_tmdb_cache_bulk_light(list(set(keys.values())))
                for it in items:
                    path = (hits.get(keys.get(it.get("title"), "")) or {}).get("poster_path")
                    if path and not it.get("reading"):
                        raw = "https://image.tmdb.org/t/p/w154" + path
                        it["poster"] = "/api/img?url=" + _up.quote(raw, safe="")

        for it in items:
            if it.get("poster"):
                continue
            series_url = it.get("series_url") or ""
            if not series_url:
                continue
            poster = _queue_poster_fallback(series_url)
            if poster:
                it["poster"] = poster
    except Exception:
        # A missing poster must never cost the queue its response.
        pass


def _may_touch_queue_item(item):
    """Whether the current request may act on this queue row.

    The queue is deliberately a SHARED view -- everyone sees every job, which
    is what makes it useful on a household server. Acting on someone else's
    job is a different question, and the answer was missing: cancel, remove,
    move, restart and the per-episode endpoints only ever took an id, so any
    logged-in account could kill a download it did not start.
    ``routes/history.py`` already had the pattern; the queue never got it.

    An item whose ``username`` is NULL belongs to nobody -- auth-disabled
    instances, or a job auto-sync created before jobs recorded an owner. Those
    are treated as the system's, which only an admin may touch. With auth off
    ``get_current_user_info()`` reports admin, so nothing changes there.
    """
    username, is_admin = _get_current_user_info()
    if is_admin:
        return True
    owner = (item or {}).get("username")
    return bool(owner) and owner == username


# Everything a foreign queue row is allowed to tell a non-admin. The point of
# showing it at all is "something else is ahead of you", so position, status
# and the episode counters stay -- without them the queue looks frozen while a
# stranger's 40-episode season runs, and "when am I up?" has no answer. The
# title, the series URL, the provider, the language, the poster and the error
# details are what identifies the OTHER person's viewing, and none of it is
# needed to answer that question.
_FOREIGN_QUEUE_FIELDS = (
    "id", "position", "status", "current_episode", "total_episodes", "hidden",
)


def _queue_item_for_request(queue_id):
    """``(item, None)`` if the caller may act on it, else ``(None, response)``.

    404 for both "gone" and "not yours" on purpose: a shared queue already
    shows the row, so hiding its existence buys nothing -- but 403 would still
    confirm which ids belong to which user for anyone probing the API.
    """
    item = get_queue_item(queue_id)
    if not item:
        return None, (jsonify({"error": "Queue item not found"}), 404)
    if not _may_touch_queue_item(item):
        return None, (jsonify({"error": "Queue item not found"}), 404)
    return item, None


_ERROR_SUMMARY_MAX = 256
_error_summaries: dict = {}


def _error_summary(raw_errors, explain):
    """error_explain.summarize() of a row's raw `errors` JSON, memoised by the
    raw text: finished rows keep their errors forever, and the queue hub
    re-classified every one of them on every 2-second poll."""
    hit = _error_summaries.get(raw_errors)
    if hit is not None or raw_errors in _error_summaries:
        return hit
    try:
        summary = explain(json.loads(raw_errors))
    except Exception:
        summary = None
    if len(_error_summaries) >= _ERROR_SUMMARY_MAX:
        _error_summaries.clear()
    _error_summaries[raw_errors] = summary
    return summary


def _restart_episodes(item):
    """The episode URLs a restart re-queues: the ones that failed when the
    row recorded any, otherwise the whole job. Returns (episodes, error)."""
    try:
        errors = json.loads(item.get("errors") or "[]")
        failed_urls = [e["url"] for e in errors if isinstance(e, dict) and e.get("url")]
    except Exception:
        failed_urls = []
    if failed_urls:
        return failed_urls, None
    try:
        return json.loads(item.get("episodes") or "[]"), None
    except Exception:
        return [], "unparsable"


def _item_urls(item) -> set:
    """Every episode URL of the row. The failed ones are looked up as well,
    because a per-episode retry shortens the row's own list."""
    urls = set()
    for column in ("episodes", "errors"):
        try:
            entries = json.loads(item.get(column) or "[]")
        except ValueError:
            continue
        urls.update(e.get("url") if isinstance(e, dict) else e for e in entries)
    return urls


def register_queue_routes(app):
    """Register the download queue CRUD, pause/resume and per-item control endpoints."""
    @app.route("/api/download", methods=["POST"])
    def api_download(payload=None):
        """Queue a new download for one or more episodes of a series.

        POST /api/download. Called from app.js's _submitDownloadGroups()
        and startDownloadAllLangs(), and from seerr.js, whenever the user
        submits a download from the search/series modal.

        *payload* is for internal callers (a module re-dispatching a queue
        request, an /api/v1/ route reusing this one): pass the body as a dict
        and the request body is not read at all. Without it nothing changes --
        Flask never passes it, so the HTTP path still reads request JSON.
        Before this, an internal caller's only way to add a server-side value
        was to mutate the parsed request body, which is shared state for the
        rest of the request.
        """
        data = payload if payload is not None else (request.get_json(silent=True) or {})
        episodes = data.get("episodes", [])
        # Multi-language download: `languages` is an ordered list whose FIRST
        # entry is the primary language. The primary is what `language` has
        # always meant -- it decides the target folder and the file name -- and
        # every further entry is queued as its own row that muxes one more audio
        # track into that same file. Callers that send only `language` (module
        # re-dispatch, /api/v1, seerr.js) are unaffected.
        extra_languages = []
        _langs = data.get("languages")
        if isinstance(_langs, list) and _langs:
            _seen = set()
            _ordered = []
            for _l in _langs:
                _l = str(_l).strip()
                if _l and _l not in _seen:
                    _seen.add(_l)
                    _ordered.append(_l)
            language = _ordered[0]
            extra_languages = _ordered[1:]
        else:
            language = data.get("language", "German Dub")
        provider = data.get("provider", "VOE")
        title = data.get("title", "Unknown")
        series_url = str(data.get("series_url", "")).strip().rstrip("/")
        if not series_url:
            return jsonify({"error": "series_url is required"}), 400

        if not episodes:
            return jsonify({"error": "episodes list is required"}), 400

        refused = refuse_download(series_url, *episodes)
        if refused:
            return refused

        if (
            language == "English Sub"
            and os.environ.get("MEDIAFORGE_DISABLE_ENGLISH_SUB", "0") == "1"
        ):
            return jsonify({"error": "English Sub downloads are disabled"}), 403

        # A language fallback group is stored as-is ("group:<id>") and resolved
        # per episode by the queue worker; all that's checked here is that it
        # can still work, so a stale dropdown can't queue an item that is
        # guaranteed to fail later. (resolve_chain also drops English Sub when
        # that language is globally disabled, hence the empty check covering a
        # group that consisted only of it.)
        if is_group_ref(language):
            if not lang_separation_enabled():
                return jsonify({"error": "Sprachgruppen benötigen die Einstellung 'Sprachen in Ordner trennen'."}), 400
            if not resolve_chain(language):
                return jsonify({"error": "Diese Sprachgruppe existiert nicht mehr."}), 400

        if extra_languages:
            # A fallback group means "take the first of these that exists", a
            # multi-selection means "take all of these". Combining the two has
            # no meaning the queue could act on, so it is refused rather than
            # silently resolved to one of the readings.
            if is_group_ref(language) or any(is_group_ref(x) for x in extra_languages):
                return jsonify({"error": "Sprachgruppen können nicht mit einer Mehrfach-Sprachauswahl kombiniert werden."}), 400
            if "All Languages" in extra_languages or language == "All Languages":
                return jsonify({"error": "'Alle Sprachen' kann nicht mit einer Mehrfach-Sprachauswahl kombiniert werden."}), 400
            # Deliberately NOT gated on dl_audio_track_merge. That setting is
            # about the automatic merge between two separately queued jobs --
            # a guess about intent. Picking several languages in one download
            # IS the intent, so the worker forces the merge for these rows
            # (queue_worker sets episode._force_track_merge).
            if os.environ.get("MEDIAFORGE_DISABLE_ENGLISH_SUB", "0") == "1":
                extra_languages = [x for x in extra_languages if x != "English Sub"]

        username = None
        if runtime_state.AUTH_ENABLED:
            user = get_current_user()
            if user:
                username = (
                    user.get("username")
                    if isinstance(user, dict)
                    else getattr(user, "username", None)
                )

        custom_path_id = data.get("custom_path_id")

        # Global lock to prevent race conditions during duplicate check + add
        with _dl_lock:
            # Check for duplicates before adding to queue
            from ..db import is_series_queued_or_running
            if is_series_queued_or_running(series_url, language, requested_episodes=episodes):
                return jsonify({"error": "Diese Episoden befinden sich bereits in der Warteschlange (gleiche Sprache)."}), 400

            upscale = bool(data.get("upscale", False))
            queue_id = add_to_queue(
                title,
                series_url,
                episodes,
                language,
                provider,
                username,
                custom_path_id=custom_path_id,
                upscale=upscale,
            )

            # One extra row per secondary language, queued AFTER the primary.
            # The worker is a single serial loop that claims by position, so
            # ordering here is what guarantees the primary's file exists before
            # anything tries to mux into it -- two rows running at once would
            # put two ffmpeg processes on the same output file.
            #
            # `upscale` is deliberately not repeated: it would re-encode the
            # finished file once per extra language. The primary row already
            # carries it, and it runs last in the chain anyway.
            extra_ids = []
            for _extra in extra_languages:
                if is_series_queued_or_running(series_url, _extra, requested_episodes=episodes):
                    continue
                extra_ids.append(add_to_queue(
                    title,
                    series_url,
                    episodes,
                    _extra,
                    provider,
                    username,
                    custom_path_id=custom_path_id,
                    upscale=False,
                    path_language=language,
                ))
        return jsonify({"queue_id": queue_id, "extra_queue_ids": extra_ids})
    @app.route("/api/queue")
    def api_queue():
        """Return all queue items plus ffmpeg encode progress and pause state.

        GET /api/queue. Polled by queue.js's loadQueue() to render the
        download queue modal.
        """
        from ...models.common.common import get_ffmpeg_progress

        # Reduced FIRST: everything below decorates rows with labels, error
        # summaries and posters, and none of that should be computed -- let
        # alone returned -- for a row the caller may not see.
        items = _anonymise(get_queue_without_episodes(), _FOREIGN_QUEUE_FIELDS)
        ffmpeg_pct = get_ffmpeg_progress()
        # Items using a fallback group store the internal "group:<id>"; the
        # queue rows show the group's name instead.
        from ..error_explain import summarize as _explain_errors

        _reading = {}       # series_url -> "manga", "book" or ""
        for _it in items:
            # No `episodes`: every row's full episode-URL list was ~80% of this
            # payload (polled every 2 s) and nothing that reads /api/queue
            # uses it; the hub works from total_episodes/current_episode.
            # /api/v1/queue still returns it.
            if _it.get("foreign"):
                continue
            _it["language_label"] = language_display(_it.get("language"))
            _url = _it.get("series_url") or ""
            if _url not in _reading:
                _source = reading_source_for(_url)
                _reading[_url] = _source.kind if _source else ""
            _it["reading"] = _reading[_url]
            # Secondary row of a multi-language download. Without saying so the
            # queue shows what looks like the same season queued twice; the
            # arrow says this row only adds a track to the other one's file.
            _pl = _it.get("path_language")
            if _pl and _pl != _it.get("language"):
                _it["merges_into_language"] = language_display(_pl)
                _it["language_label"] = "%s → %s" % (
                    _it["language_label"], language_display(_pl),
                )
            # Group this item's raw errors by cause. A twelve-episode job that
            # failed twelve times almost always failed for one reason, and the
            # queue is the place that has to say which -- a traceback there is
            # information nobody can act on.
            if _it.get("errors") and _it["errors"] != "[]":
                _it["error_summary"] = _error_summary(_it["errors"], _explain_errors)
        _attach_cached_posters(items)

        resp = jsonify({
            "items": items,
            "ffmpeg_progress": ffmpeg_pct,
            "paused": is_queue_paused()
        })
        # While nothing changes (most polls), the browser revalidates and
        # gets an empty 304 instead of the whole list again.
        resp.add_etag()
        return resp.make_conditional(request)
    @app.route("/api/queue/badge")
    def api_queue_badge():
        """Return just the active download count and its series URLs.

        GET /api/queue/badge. Polled by queue.js's badge timer on every page.
        Mirrors /api/encoding/queue/badge and /api/upscale/badge; the badge
        used to poll the full /api/queue payload instead.

        Also carries the running job, its ffmpeg progress and the pause flag:
        the home page's run strip (renderHomeRunStrip in app.js) has no poller
        of its own, and /api/queue only runs while the queue hub is open, so
        the strip froze on whatever snapshot it happened to get. This stays
        cheap -- five scalar columns plus an in-memory progress dict, no
        episodes JSON and no poster lookup.
        """
        from ...models.common.common import get_ffmpeg_progress
        from ..db import get_queue_badge_info
        info = get_queue_badge_info()

        _username, _is_admin = _get_current_user_info()
        _running = info.get("running")
        if not _is_admin:
            # `urls` marks browse cards as "currently downloading". Left whole
            # it would tell every account exactly which series the others are
            # fetching -- on the browse page, without even opening the queue.
            info["urls"] = info.get("urls_by_owner", {}).get(_username, [])
            # The counts stay instance-wide on purpose: the queue hub shows
            # foreign jobs as anonymous rows, so a badge that counted only own
            # jobs would disagree with the list right next to it.
            if _running and _running.get("username") != _username:
                _running = {k: _running.get(k) for k in _FOREIGN_QUEUE_FIELDS
                            if k in _running}
                _running["status"] = "running"
                _running["foreign"] = True

        # The encoding and upscale badge counts ride along (two COUNTs), so
        # the sidebar's two other 8-second badge polls can skip their own
        # request while this one runs (static/encoding_queue.js,
        # static/upscale_queue.js).
        from ..db import get_encoding_badge_count, get_upscale_badge_count
        extra = {}
        for name, fn in (("encoding", get_encoding_badge_count),
                         ("upscale", get_upscale_badge_count)):
            try:
                extra[name] = fn()
            except Exception:
                pass
        return jsonify({
            "ok": True,
            "badge": info["active"],
            "urls": info["urls"],
            "running": _running,
            "queued": info.get("queued", 0),
            "ffmpeg_progress": get_ffmpeg_progress(),
            "paused": is_queue_paused(),
            **extra,
        })
    @app.route("/api/queue/pause", methods=["POST"])
    def api_queue_pause():
        """Pause the download queue worker.

        POST /api/queue/pause. Called from queue.js's toggleQueuePause().

        Admin only: this halts the queue for every account on the instance,
        which is not a decision one user gets to make for the others. The
        per-item endpoints are owner-or-admin instead.
        """
        _username, _is_admin = _get_current_user_info()
        if not _is_admin:
            return jsonify({"error": "not permitted"}), 403
        set_queue_paused(True)
        return jsonify({"paused": True})
    @app.route("/api/queue/resume", methods=["POST"])
    def api_queue_resume():
        """Resume the download queue worker.

        POST /api/queue/resume. Called from queue.js's toggleQueuePause().

        Admin only, same reasoning as the pause endpoint above.
        """
        _username, _is_admin = _get_current_user_info()
        if not _is_admin:
            return jsonify({"error": "not permitted"}), 403
        set_queue_paused(False)
        return jsonify({"paused": False})
    @app.route("/api/queue/<int:queue_id>", methods=["DELETE"])
    def api_queue_remove(queue_id):
        """Remove a single queue item.

        DELETE /api/queue/<queue_id>. Called from queue.js's
        removeQueueItem().
        """
        _item, _denied = _queue_item_for_request(queue_id)
        if _denied:
            return _denied
        ok, err = remove_from_queue(queue_id)
        if not ok:
            return jsonify({"error": err}), 400
        return jsonify({"ok": True})
    @app.route("/api/queue/<int:queue_id>/cancel", methods=["POST"])
    def api_queue_cancel(queue_id):
        """Cancel a running or queued download item.

        POST /api/queue/<queue_id>/cancel. Called from queue.js's
        cancelQueueItem().
        """
        item, _denied = _queue_item_for_request(queue_id)
        if _denied:
            return _denied
        ok, err = cancel_queue_item(queue_id)
        if not ok:
            return jsonify({"error": err}), 400
        # Signal the worker to kill the active subprocess immediately. The same
        # event is handed to the captcha solver (see queue_worker), so a cancel
        # during a captcha tears the patchright browser down too.
        with _active_cancel_events_lock:
            ev = _active_cancel_events.get(queue_id)
        if ev is not None:
            ev.set()
        # Clear the "currently downloading" URL right here rather than waiting
        # for the worker to reach its own clear. queue.js derives the
        # "Cancelling..." state from status=cancelled + a non-empty
        # current_url; when the worker was parked in a blocking scrape the row
        # stayed stuck on "finishing current episode..." long after yt-dlp had
        # already stopped. The abort is immediate now, so the row should say so.
        try:
            update_queue_progress(queue_id, (item or {}).get("current_episode") or 0, "")
        except Exception:
            pass
        return jsonify({"ok": True})
    @app.route("/api/queue/<int:queue_id>/restart", methods=["POST"])
    def api_queue_restart(queue_id):
        """Restart a failed, cancelled or completed queue item.

        POST /api/queue/<queue_id>/restart. Called from queue.js's
        restartQueueItem(). Re-queues only the previously failed episode
        URLs when available, otherwise the full episode list.
        """
        item, _denied = _queue_item_for_request(queue_id)
        if _denied:
            return _denied
        if item["status"] not in ("failed", "cancelled", "completed"):
            return jsonify({"error": "Only failed, cancelled or completed items can be restarted"}), 400

        episodes, err = _restart_episodes(item)
        if err == "unparsable":
            return jsonify({"error": "Could not parse episode list"}), 500
        if not episodes:
            return jsonify({"error": "No episodes to restart"}), 400
        refused = refuse_download(*episodes)
        if refused:
            return refused

        # Reset the existing row in-place (no new row created)
        ok, err = restart_queue_item_inplace(queue_id, episodes)
        if not ok:
            return jsonify({"error": err}), 400
        return jsonify({"ok": True, "queue_id": queue_id, "episodes": len(episodes)})
    @app.route("/api/queue/<int:queue_id>/skip-episode", methods=["POST"])
    def api_queue_skip_episode(queue_id):
        """Signal the worker to skip the current episode after its active attempt finishes.

        POST /api/queue/<queue_id>/skip-episode. No confirmed frontend
        caller found in static/ or templates/ at time of writing.
        """
        item, _denied = _queue_item_for_request(queue_id)
        if _denied:
            return _denied
        if item["status"] != "running":
            return jsonify({"error": "Job is not running"}), 400
        request_episode_skip(queue_id)
        return jsonify({"ok": True})
    @app.route("/api/queue/<int:queue_id>/retry-episode", methods=["POST"])
    def api_queue_retry_episode(queue_id):
        """Retry a single failed episode URL, preserving all other episode errors.

        POST /api/queue/<queue_id>/retry-episode. No confirmed frontend
        caller found in static/ or templates/ at time of writing.
        """
        data = request.get_json(silent=True) or {}
        ep_url = data.get("url", "").strip()
        if not ep_url:
            return jsonify({"error": "Missing episode URL"}), 400
        item, _denied = _queue_item_for_request(queue_id)
        if _denied:
            return _denied
        if item["status"] not in ("failed", "cancelled", "completed"):
            return jsonify({"error": "Only failed, cancelled or completed items support per-episode retry"}), 400
        if ep_url not in _item_urls(item):
            return jsonify({"error": "Not an episode of this item"}), 400
        refused = refuse_download(ep_url)
        if refused:
            return refused
        ok, err = retry_single_episode(queue_id, ep_url)
        if not ok:
            return jsonify({"error": err}), 400
        return jsonify({"ok": True})
    @app.route("/api/queue/<int:queue_id>/move", methods=["POST"])
    def api_queue_move(queue_id):
        """Move a queue item up or down in the queue order.

        POST /api/queue/<queue_id>/move. Called from queue.js's
        moveQueueItem(id, direction).
        """
        data = request.get_json(silent=True) or {}
        direction = data.get("direction", "").strip()
        if direction not in ("up", "down"):
            return jsonify({"error": "direction must be 'up' or 'down'"}), 400
        _item, _denied = _queue_item_for_request(queue_id)
        if _denied:
            return _denied
        ok, err = move_queue_item(queue_id, direction)
        if not ok:
            return jsonify({"error": err}), 400
        return jsonify({"ok": True})
    @app.route("/api/queue/bulk", methods=["POST"])
    def api_queue_bulk():
        """Apply one action to several queue items at once.

        POST /api/queue/bulk with {"ids": [...], "action": "cancel"|"remove"|
        "retry"|"top"|"bottom"}. Called from queue.js's bulk toolbar.

        Every id is processed independently and its result reported: a
        selection of twenty where one item was already gone must not fail the
        other nineteen, and "it didn't work" without saying which one is the
        reason bulk actions get distrusted.
        """
        data = request.get_json(silent=True) or {}
        action = str(data.get("action", "")).strip()
        raw_ids = data.get("ids") or []
        if action not in ("cancel", "remove", "retry", "top", "bottom"):
            return jsonify({"error": "unknown action"}), 400

        # "retry" re-queues downloads, which is the one thing a kids account
        # must not do. The other actions stay open, matching the standing of
        # the singular endpoints they batch.
        if action == "retry":
            refused = refuse_download()
            if refused:
                return refused
        if not isinstance(raw_ids, list) or not raw_ids:
            return jsonify({"error": "no items selected"}), 400
        # Cap the batch. The ids come from a browser and each one is a
        # database round trip; an unbounded list is a free way to tie up a
        # worker thread for as long as the caller likes.
        if len(raw_ids) > 500:
            return jsonify({"error": "too many items"}), 400

        ids = []
        for value in raw_ids:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
        if action in ("top", "bottom"):
            # Each move puts the item in front of (behind) everything else, so
            # the order of processing decides the final order. Moving the
            # selection in reverse queue order for "top" (queue order for
            # "bottom") keeps the selected rows in their relative order --
            # processing them as sent used to reverse them.
            positions = {row["id"]: row.get("position") or 0 for row in get_queue()}
            ids.sort(key=lambda i: positions.get(i, 0), reverse=(action == "top"))

        done, failed = [], {}
        for queue_id in ids:
            # Same ownership rule as the singular endpoints this batches --
            # a bulk call must not be the way around them. Reported per id
            # rather than failing the whole batch, exactly like a row that
            # disappeared between selecting and submitting.
            _item, _denied = _queue_item_for_request(queue_id)
            if _denied:
                failed[str(queue_id)] = "not found"
                continue
            try:
                if action == "cancel":
                    ok, err = cancel_queue_item(queue_id)
                    if ok:
                        with _active_cancel_events_lock:
                            ev = _active_cancel_events.get(queue_id)
                        if ev is not None:
                            ev.set()
                        # Keep the episode counter, like the single cancel:
                        # resetting it made a cancelled job read "0 of N".
                        try:
                            update_queue_progress(
                                queue_id, (_item or {}).get("current_episode") or 0, "")
                        except Exception:
                            pass
                elif action == "remove":
                    ok, err = remove_from_queue(queue_id)
                elif action == "retry":
                    # Same rules as the single restart: only finished rows,
                    # and only the episodes that failed when there are any
                    # (this used to re-queue every episode of the job).
                    if _item.get("status") not in ("failed", "cancelled", "completed"):
                        ok, err = False, "not restartable"
                    else:
                        episodes, _perr = _restart_episodes(_item)
                        if not episodes:
                            ok, err = False, "no episodes"
                        elif refuse_download(*episodes):
                            ok, err = False, "not permitted"
                        else:
                            ok, err = restart_queue_item_inplace(queue_id, episodes)
                else:
                    ok, err = move_queue_item_to(queue_id, action)
                if ok:
                    done.append(queue_id)
                else:
                    failed[str(queue_id)] = err or "failed"
            except Exception as exc:
                failed[str(queue_id)] = str(exc)

        from .. import audit as _audit
        _audit.audit("queue", "bulk_%s" % action,
                     target="%d item(s)" % len(done),
                     detail={"ok": done, "failed": failed},
                     outcome="success" if not failed else "partial")

        return jsonify({"ok": True, "action": action,
                        "succeeded": done, "failed": failed})

    @app.route("/api/queue/completed", methods=["DELETE"])
    def api_queue_clear():
        """Remove all completed items from the queue.

        DELETE /api/queue/completed. Called from queue.js's
        clearOldQueueItems().

        Scoped to the caller's own finished rows rather than refused: tidying
        up after yourself is a reasonable thing for any account to do, and
        clearing everyone's history is not. Admins keep the whole queue.
        """
        username, is_admin = _get_current_user_info()
        clear_completed(username=None if is_admin else username)
        return jsonify({"ok": True})
