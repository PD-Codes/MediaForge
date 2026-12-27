"""Auto-sync worker — periodic new/missing-episode detection and queueing."""

import html
import json
import os
import queue as _queue_module
import re
import threading
import time
from pathlib import Path

from ..config import INVERSE_LANG_LABELS, LANG_KEY_MAP
from ..logger import get_logger
from ..models.common.common import _LOOSE_MIN_REVERSE, loose_title_key
from ..providers import resolve_provider
from ..reading_sources import reading_source_for
from ..languages import language_present_in
from .db import (
    add_to_queue,
    get_autosync_job,
    get_autosync_jobs,
    get_cached_tracks,
    get_custom_path_by_id,
    get_custom_paths,
    get_setting,
    get_setting_int,
    is_series_queued_or_running,
    prune_audio_track_cache,
    prune_download_history,
    set_cached_tracks,
    update_autosync_job,
)
from .language_groups import (
    deletes_replaced,
    is_group_ref,
    labels_from_provider_data,
    pick_language,
    resolve_chain,
)
from .queue_worker import _dl_lock
from .episode_marker import EPISODE_MARKER_RE
from .library_aliases import alias_index as _alias_index
from .library_aliases import folder_for_title as _folder_for_title
from .reading_library import find_files, locations
from ..telemetry import client as telemetry_client
from ..telemetry import events as telemetry_events
from .runtime_state import (
    LAYOUT_BACKOFF_MINUTES,
    SYNC_ADAPTIVE_PAUSE_MAP,
    SYNC_ADAPTIVE_UNIT_MAP,
    SYNC_RETRY_MAP,
    SYNC_SCHEDULE_MAP,
    _queued_sync_jobs,
    _syncing_jobs,
    _syncing_jobs_lock,
    is_layout_backoff_active,
    layout_backoff_remaining,
    trigger_layout_backoff,
)

logger = get_logger(__name__)

# Auto-sync worker state
_autosync_worker_started = False
# Guards the check-then-set in _ensure_autosync_worker(); mirrors
# queue_worker.py's _queue_lock.
_autosync_start_lock = threading.Lock()

_last_history_prune: "float" = 0.0  # throttle: download-history retention prune (~hourly)

# One shared provider_data prefetch pool for the whole process, created lazily.
#
# It used to be a fresh ThreadPoolExecutor per sync run. A pool does not create
# its workers up front — submit() spawns one whenever fewer than max_workers
# exist — so a per-run pool had to grow five brand-new OS threads on every single
# run, and every run was one more chance to hit the process thread ceiling. One
# long-lived pool spawns at most five threads ever: after that submit() only
# appends to the pool's queue and the next free worker picks the job up.
#
# Shared across concurrently running sync jobs on purpose. Five prefetch threads
# in total is the ceiling, instead of five per job: the background loop and the
# manual-sync runner below can have a few jobs in flight at the same time.
_pd_pool = None
_pd_pool_lock = threading.Lock()



# Sub-folders of a scan root, shared by every job:
# {root: (mtime_ns, listed_at, [(name, path)])}. Every due job listed every scan
# root again -- a "Sync all" over 300 jobs read the same SMB directory 300
# times. A root's mtime changes whenever a folder is added to or removed from
# it, which is exactly when the listing goes stale; the TTL covers file systems
# with a coarse mtime.
_ROOT_FOLDERS: dict = {}
_ROOT_FOLDERS_LOCK = threading.Lock()
_ROOT_FOLDERS_TTL = 60.0


def _root_folders(base) -> list:
    """``[(name, path)]`` of the directories directly under *base* (cached)."""
    key = str(base)
    try:
        mtime = os.stat(key).st_mtime_ns
    except OSError:
        return []
    now = time.monotonic()
    with _ROOT_FOLDERS_LOCK:
        hit = _ROOT_FOLDERS.get(key)
        if hit and hit[0] == mtime and now - hit[1] < _ROOT_FOLDERS_TTL:
            return hit[2]
    folders = []
    try:
        with os.scandir(key) as entries:
            for entry in entries:
                try:
                    if entry.is_dir():
                        folders.append((entry.name, entry.path))
                except OSError:
                    continue
    except OSError:
        return []
    with _ROOT_FOLDERS_LOCK:
        if len(_ROOT_FOLDERS) > 256:
            _ROOT_FOLDERS.clear()
        _ROOT_FOLDERS[key] = (mtime, now, folders)
    return folders


# What may follow the title in the name of a series folder: nothing, a tag in
# brackets ("(" ends the title already), or something a naming template or
# release name appends. Any other word makes it a different title, and so does
# a bracket with several plain words: "Fate stay night [Unlimited Blade Works]".
_FOLDER_SUFFIX_RE = re.compile(
    r"""[\W_]*(?:$
    |[\[{](?:[^\]}]*\d|[^\W\d_]*[\]}]|(?:german|english|japanese|dual|multi)\b)
    |(?:
        19\d\d|20[0-3]\d|none                      # {year}, None when unknown
        |(?:imdb|tvdb|tmdb)\w*|tt\d+                # {imdbid}
        |(?:season|staffel)[\W_]*\d+|s\d{1,3}(?:e\d+)?
        |(?:german|english|japanese)[\W_]+(?:dub|sub|dl)
        |\d{3,4}p
    )(?![^\W_]))""",
    re.VERBOSE,
)


def _folder_is_series(folder_name, title, aliases) -> bool:
    """Is *folder_name* the folder of exactly this series?

    Stricter than library_aliases.folder_holds_title(), which accepts any
    common prefix: good enough for a badge, but here a "Naruto Shippuden"
    folder would count as "Naruto", hiding missing episodes and offering a
    different show's files for replacement. A show known under another name
    still matches through the alias index.
    """
    if _folder_for_title(title, aliases) == folder_name.strip().lower():
        return True
    key = loose_title_key(title)
    head = html.unescape(folder_name).lower().split("(")[0]
    seen = ""
    # Word by word, so that "Monster" does not end inside "Monsters 2019".
    for word in re.finditer(r"[^\W_]+", head):
        seen += word.group()
        if seen == key:
            return bool(_FOLDER_SUFFIX_RE.match(head, word.end()))
    return False


def _folder_has_shorter_title(folder_name, title) -> bool:
    """Could another provider have stored this series here, under a title
    without the subtitle ("Call of the Night" for "Call of the Night:
    Yofukashi no Uta")? titles_match()'s second rule, with its length floor.
    It may just as well be a different show, see _scan_languages()."""
    key = loose_title_key(folder_name)
    return len(key) >= _LOOSE_MIN_REVERSE and loose_title_key(title).startswith(key)


def _get_pd_pool():
    """Return the shared prefetch pool, creating it on first use.

    Constructing the executor allocates no threads, so this cannot fail on a
    thread-starved process — submit() is where that shows up, and the caller
    handles it there.
    """
    global _pd_pool
    with _pd_pool_lock:
        if _pd_pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _pd_pool = ThreadPoolExecutor(
                max_workers=5, thread_name_prefix="autosync-pd"
            )
        return _pd_pool


# ---------------------------------------------------------------------------
# Custom path reachability
# ---------------------------------------------------------------------------
# is_dir() on an unreachable network share (NAS asleep, VPN down, mapped drive
# gone) can block for tens of seconds. Every job checks its custom path before
# it does anything else, and a job on hold is re-checked over and over, so one
# offline share used to cost that timeout once per job per check -- with many
# jobs on the same share, the worker spent its whole round waiting on it.
#
# Only the NEGATIVE answer is reused. "Reachable" is always checked fresh:
# trusting a stale "reachable" would let a sync scan a share that just went
# away, find no files, and queue the whole series again.
_PATH_UNAVAILABLE_TTL = 60  # seconds an "unreachable" answer is reused
_path_unavailable_until: dict = {}  # path -> time.monotonic() deadline
_path_unavailable_lock = threading.Lock()


def _custom_path_reachable(path_str) -> bool:
    """Whether a custom download path is reachable right now (see above)."""
    key = str(path_str)
    with _path_unavailable_lock:
        until = _path_unavailable_until.get(key)
        if until is not None and time.monotonic() < until:
            return False
    try:
        ok = Path(key).expanduser().is_dir()
    except Exception:
        ok = False
    with _path_unavailable_lock:
        if ok:
            _path_unavailable_until.pop(key, None)
        else:
            _path_unavailable_until[key] = time.monotonic() + _PATH_UNAVAILABLE_TTL
    return ok


# A job on hold (custom path unreachable, path_unavailable_action=hold) never
# gets a new last_check, so the poll loop sees it as due on every 10 s tick.
# Re-trying it that often bought nothing but a log line and a path probe per
# job per tick; once a minute still resumes it promptly once the path is back.
_HOLD_RECHECK_SECONDS = 60
_hold_last_attempt: dict = {}  # job_id -> time.monotonic() of the last attempt


# ---------------------------------------------------------------------------
# Manually requested syncs
# ---------------------------------------------------------------------------
# "Sync now", "Sync all", a new job's first scan and a changed episode filter
# all want a sync outside the schedule. Each used to get a thread of its own,
# so "Sync all" with a hundred jobs started a hundred concurrent syncs: a
# hundred series pages fetched at once from the same site (the fastest way
# into a rate limit or a bot wall), all of them competing for the same five
# prefetch threads, and every job marked "running" for as long as that took.
#
# They now go through a small queue with a fixed number of daemon worker
# threads. Daemon threads on purpose, and the reason this is not a
# ThreadPoolExecutor: an executor's threads are joined at interpreter exit, so
# a long "Sync all" backlog would hold up every shutdown and restart until the
# last queued job had run.
_MANUAL_SYNC_WORKERS = 2
_manual_sync_queue = _queue_module.Queue()
_manual_sync_threads: list = []
_manual_sync_threads_lock = threading.Lock()


def _manual_sync_loop(work_queue):
    """Worker thread of the manual-sync runner: one queued job at a time.

    The queue is passed in rather than read from the module global on every
    turn, so a thread stays bound to the queue it was started for.
    """
    while True:
        job_id, kwargs = work_queue.get()
        try:
            # Re-read the job: it may have been edited or deleted while it was
            # waiting, and running it with the settings it had when somebody
            # clicked "Sync all" ten minutes ago would be wrong either way.
            job = get_autosync_job(job_id)
            with _syncing_jobs_lock:
                _queued_sync_jobs.discard(job_id)
            if job:
                _run_autosync_for_job(job, **kwargs)
        except Exception:
            logger.exception("[AutoSync] Manual sync of job %s failed", job_id)
        finally:
            with _syncing_jobs_lock:
                _queued_sync_jobs.discard(job_id)
            work_queue.task_done()


def request_manual_sync(job_id, **kwargs) -> str:
    """Queue a sync for *job_id* outside the schedule.

    ``kwargs`` are passed on to ``_run_autosync_for_job`` (force_notify,
    queue_downloads, ...). Returns what happened, for the caller to report:

    * ``"queued"``  -- accepted, runs as soon as a runner thread is free
    * ``"running"`` -- this job is syncing right now, nothing was queued
    * ``"pending"`` -- already waiting in the queue, nothing was added
    * ``"failed"``  -- no runner thread could be started (process at its
      thread limit) and none is alive to pick the job up

    Used by: routes/autosync.py (create, filter change, Sync now, Sync all).
    """
    with _syncing_jobs_lock:
        if job_id in _syncing_jobs:
            return "running"
        if job_id in _queued_sync_jobs:
            return "pending"
        _queued_sync_jobs.add(job_id)

    work_queue = _manual_sync_queue
    with _manual_sync_threads_lock:
        _manual_sync_threads[:] = [t for t in _manual_sync_threads if t.is_alive()]
        while len(_manual_sync_threads) < _MANUAL_SYNC_WORKERS:
            thread = threading.Thread(target=_manual_sync_loop, args=(work_queue,),
                                      daemon=True, name="autosync-manual")
            try:
                thread.start()
            except RuntimeError as exc:  # can't start new thread
                logger.warning("[AutoSync] Could not start a manual-sync thread: %s", exc)
                break
            _manual_sync_threads.append(thread)
        have_runner = bool(_manual_sync_threads)

    if not have_runner:
        with _syncing_jobs_lock:
            _queued_sync_jobs.discard(job_id)
        return "failed"
    work_queue.put((job_id, kwargs))
    return "queued"


def _normalize_episode_filter(value):
    """Normalise an episode_filter payload to a JSON string or None.

    Accepts a dict (from the API), a JSON string, or None. An empty/invalid
    value or an "all"-mode filter with no exclusions and no movies collapses to
    None, which means "no filter" (legacy behaviour).

    Used by: routes/autosync.py when creating/updating autosync jobs via the API.
    """
    import json
    if value is None:
        return None
    from .autosync_filter import parse_filter
    flt = parse_filter(value)
    if flt is None:
        return None
    # Collapse a no-op filter to NULL so legacy behaviour is preserved exactly.
    if (flt.get("mode") == "all" and not flt.get("seasons")
            and not flt.get("include_movies") and "from" not in flt):
        return None
    return json.dumps(flt, ensure_ascii=False)


def _parse_sync_days(raw, default="0,1,2,3,4,5,6"):
    """Parse a CSV of weekday indices (0=Mon..6=Sun) into a sorted set of ints."""
    if raw is None or str(raw).strip() == "":
        raw = default
    out = set()
    for part in str(raw).split(","):
        part = part.strip()
        if part == "":
            continue
        try:
            v = int(part)
        except ValueError:
            continue
        if 0 <= v <= 6:
            out.add(v)
    return out


def _parse_sync_times(raw, default="06:00"):
    """Parse a CSV of HH:MM into a sorted list of (hour, minute) tuples."""
    if raw is None or str(raw).strip() == "":
        raw = default
    seen = set()
    out = []
    for part in str(raw).split(","):
        part = part.strip()
        if part == "":
            continue
        if ":" not in part:
            continue
        hh, _, mm = part.partition(":")
        try:
            h, m = int(hh), int(mm)
        except ValueError:
            continue
        if 0 <= h <= 23 and 0 <= m <= 59 and (h, m) not in seen:
            seen.add((h, m))
            out.append((h, m))
    out.sort()
    return out


def _normalize_sync_times(raw):
    """Return a normalized CSV "HH:MM,HH:MM" string, or "" if none valid."""
    return ",".join(f"{h:02d}:{m:02d}" for (h, m) in _parse_sync_times(raw, default=""))


def _norm_title(s):
    """Lowercase, strip punctuation/diacritics-ish to bare alnum tokens."""
    import re, unicodedata
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _title_is_confident(source, candidates, threshold=0.86):
    """Whether *source* clearly refers to the same title as one of *candidates*.

    Used to decide if a TMDB-localized title may safely replace the original
    site title. Errs toward False (keep the original) when unsure, so a wrong
    TMDB match (e.g. a spin-off) never overrides the real title.

    Used by: tmdb_cache.py when deciding whether to substitute a localized
    TMDB title for the original site title.
    """
    import difflib
    src = _norm_title(source)
    if not src:
        return False
    best = 0.0
    for c in candidates:
        cn = _norm_title(c)
        if not cn:
            continue
        if cn == src:
            return True
        r = difflib.SequenceMatcher(None, src, cn).ratio()
        if r > best:
            best = r
    return best >= threshold


def _job_notif_lang(job):
    """Best-effort UI language ('en' or 'de') for the user who created *job*.

    Thin wrapper around notifications.notif_lang(), which is now the single
    implementation shared by the queue worker, this worker and the
    notification channels themselves.
    """
    from .notifications import notif_lang
    return notif_lang(job.get("added_by"))


def _tr(lang, de, en):
    """Shared DE/EN string picker -- see notifications.tr()."""
    from .notifications import tr
    return tr(lang, de, en)


def _run_autosync_for_job(job, force_notify=False, queue_downloads: bool = True,
                          dry_run: bool = False, report: dict | None = None):
    """Check a single autosync job for new/missing episodes and queue them.

    Guarded by `_syncing_jobs`/`_syncing_jobs_lock` so the same job never runs
    concurrently (a slow provider fetch could otherwise overlap with the next
    10s poll tick). Roughly:

      1. If the job has a custom_path_id, verify the target directory is
         reachable; otherwise skip/hold the job depending on configuration.
      2. Phase 1 — count episodes available online (language-independent) to
         cheaply detect whether anything new has appeared since last check.
      3. Phase 2 — for each configured language, scan disk for what's already
         downloaded and queue whatever online episodes are missing (checking
         per-episode language availability first to avoid queuing episodes
         that would fail in the queue worker).
      4. Persist last_check/episodes_found/etc. and notify on newly queued
         episodes.

    On failure, transient network errors are logged without incrementing the
    job's retry_count (they're expected to resolve on their own); other
    errors increment retry_count, which `_autosync_worker` uses to schedule a
    short-interval retry.

    ``dry_run`` answers "what would this job do if it ran right now?" without
    doing any of it. It implies ``queue_downloads=False`` and additionally
    suppresses the two side effects that version does NOT suppress:

    * the job's own bookkeeping (``last_check``, ``episodes_found``,
      ``last_new_*``, ``retry_count``, the filter-dirty flag) -- a preview that
      resets the schedule and clears the "new episodes" badge has changed the
      thing it was asked to describe, and the next real run would then find
      nothing new;
    * notifications and telemetry, for the same reason.

    Pass a ``report`` dict to have the plan written into it: which languages
    were checked, which episodes would be queued, and which were skipped and
    why. That is what the Dry-Run button in the UI shows, and it is the whole
    point -- an Auto-Sync job that is about to queue 200 episodes because of a
    filter typo should be able to say so before it does it.

    Used by: `_autosync_worker`'s poll loop, once per enabled job whose
    schedule/retry window is due; routes/autosync.py for the preview.
    """
    if dry_run:
        queue_downloads = False
    if report is None:
        report = {}
    report.setdefault("job_id", job.get("id"))
    report.setdefault("title", job.get("title"))
    report.setdefault("dry_run", bool(dry_run))
    report.setdefault("languages", [])
    report.setdefault("would_queue", 0)
    report.setdefault("skipped", [])
    import os
    from datetime import datetime
    from pathlib import Path
    from .autosync_filter import (
        chapter_included, episode_included, movie_included, parse_filter)

    job_id = job["id"]

    # A layout-change backoff is currently open (see the exception handler
    # below and runtime_state.trigger_layout_backoff()) — skip this job
    # without even attempting a fetch. This is what keeps a burst of due
    # jobs from each hitting the same broken parse and each firing their own
    # notification: only the job that first detects the problem does that;
    # everyone else due during the window just waits it out.
    if is_layout_backoff_active():
        logger.info(
            "Auto-sync skipped '%s' — AniWorld layout-change backoff active for another %.0fs",
            job.get("title", "?"), layout_backoff_remaining(),
        )
        report["blocked"] = "layout_backoff"
        return report

    with _syncing_jobs_lock:
        if job_id in _syncing_jobs:
            logger.info("Auto-sync skipped job %d — already running", job_id)
            report["blocked"] = "already_running"
            return report
        _syncing_jobs.add(job_id)

    try:
        # Telemetry: stage-2 usage counter — fires once per actual sync
        # attempt (not for skipped/held jobs above), no title/URL involved.
        # Not for a dry run: the docstring promises a preview no telemetry.
        if not dry_run:
            telemetry_client.submit(telemetry_events.build_feature_flag_event("flag.autosync"))

        # ------------------------------------------------------------------ #
        # Custom Path availability check                                       #
        # If the job has a custom_path_id, verify the directory is accessible #
        # before doing any online fetching. Depending on the job's             #
        # path_unavailable_action setting we either skip or hold.              #
        # ------------------------------------------------------------------ #
        _cp_ids = [cid for cid in (job.get("custom_path_id"), job.get("movie_custom_path_id")) if cid]
        _source = reading_source_for(job.get("series_url"))
        if _source:
            # The chapters may be in any of these: with one of them offline the
            # whole series would count as missing.
            _cp_ids += [cid for cid, *_ in locations(_source.kind) if cid and cid not in _cp_ids]
        _cp_record = None
        _cp_available = True
        for _cp_id in _cp_ids:
            _rec = get_custom_path_by_id(_cp_id)
            if not _rec:
                _cp_available = False
                _cp_record = {"path": _tr(_job_notif_lang(job),
                                          f"ID #{_cp_id} (gelöscht/nicht gefunden)",
                                          f"ID #{_cp_id} (deleted/not found)")}
                break
            # Cached for a minute when unreachable -- see _custom_path_reachable.
            if not _custom_path_reachable(_rec["path"]):
                _cp_available = False
                _cp_record = _rec
                break

        if _cp_ids and not _cp_available:
            _global_action = os.environ.get("MEDIAFORGE_SYNC_PATH_UNAVAILABLE_ACTION", "skip").lower()
            _action = (job.get("path_unavailable_action") or _global_action or "skip").lower()
            _was_on_hold = bool(job.get("on_hold"))

            report["blocked"] = "path_unavailable"
            report["error"] = _tr(
                _job_notif_lang(job),
                "Custom Path nicht erreichbar: ",
                "Custom path unreachable: ",
            ) + str(_cp_record["path"] if _cp_record else _cp_ids)
            if dry_run:
                # Hold and skip below both write to the job (on_hold, last_check,
                # last_error) and the first one also notifies. A preview does
                # neither -- it reports what a real run would run into.
                return report

            if _action == "hold":
                if not _was_on_hold:
                    # First time going on hold — persist state + notify
                    _lang = _job_notif_lang(job)
                    update_autosync_job(
                        job["id"],
                        on_hold=1,
                        last_error=_tr(_lang,
                            "Custom Path nicht erreichbar — Sync pausiert (Hold)",
                            "Custom path unreachable — sync paused (hold)"),
                    )
                    logger.warning(
                        "Auto-sync HOLD for '%s' — custom path '%s' not accessible",
                        job.get("title", "?"),
                        _cp_record["path"] if _cp_record else _cp_ids,
                    )
                    try:
                        from .notifications import notify_all
                        notify_all(
                            title=job.get("title", "Auto-Sync"),
                            body=_tr(_lang,
                                "⚠️ Sync pausiert: Custom Path nicht erreichbar — ",
                                "⚠️ Sync paused: custom path unreachable — ")
                                + str(_cp_record['path'] if _cp_record else _tr(_lang, 'Unbekannt', 'Unknown')),
                            event="on_sync_hold",
                            username=job.get("added_by"),
                        )
                    except Exception as e:
                        logger.warning("[AutoSync] Hold notification failed: %s", e)
                else:
                    logger.info(
                        "Auto-sync still on HOLD for '%s' — custom path still unavailable",
                        job.get("title", "?"),
                    )
                return report  # wait for next cycle
            else:
                # action == "skip" (default)
                logger.info(
                    "Auto-sync SKIP for '%s' — custom path not accessible (action=skip)",
                    job.get("title", "?"),
                )
                update_autosync_job(
                    job["id"],
                    last_check=__import__("datetime").datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                    last_error=_tr(_job_notif_lang(job),
                        "Custom Path nicht erreichbar — Sync übersprungen",
                        "Custom path unreachable — sync skipped") + f": {_cp_record['path']}",
                )
                return report
        elif job.get("on_hold") and not dry_run:
            # Path is accessible — if we were on hold, clear it and notify resume
            update_autosync_job(job["id"], on_hold=0, last_error=None)
            logger.info(
                "Auto-sync RESUME for '%s' — custom path is accessible again",
                job.get("title", "?"),
            )
            try:
                from .notifications import notify_all
                _lang = _job_notif_lang(job)
                notify_all(
                    title=job.get("title", "Auto-Sync"),
                    body=_tr(_lang,
                        "▶️ Sync wird fortgesetzt: Custom Path ist wieder erreichbar — ",
                        "▶️ Sync resuming: custom path is reachable again — ")
                        + str(_cp_record['path'] if _cp_record else ''),
                    event="on_sync_resume",
                    username=job.get("added_by"),
                )
            except Exception as e:
                logger.warning("[AutoSync] Resume notification failed: %s", e)

        lang_sep = os.environ.get("MEDIAFORGE_LANG_SEPARATION", "0") == "1"

        # Language fallback group (see web/language_groups.py): an ordered chain
        # instead of one language, resolved here and never passed on — every
        # queue entry this run creates carries a concrete language label.
        # Checked before the series page is fetched: a job that cannot run must
        # say why instead of failing later with whatever the network said.
        lang_chain = []
        if is_group_ref(job.get("language")):
            if not lang_sep:
                # Turned off after the job was created. Without per-language
                # folders a group cannot tell which language an existing file is
                # in, so it could neither skip nor upgrade correctly.
                raise RuntimeError(
                    "language groups require the 'Separate languages into folders' "
                    "setting — enable it again or pick a single language for this job"
                )
            lang_chain = resolve_chain(job["language"])
            if not lang_chain:
                # The group was deleted (or emptied) behind this job's back.
                # Failing loudly beats syncing nothing and reporting success.
                raise RuntimeError(
                    f"language group '{job['language']}' no longer exists — "
                    "pick a language or another group for this job"
                )

        prov = resolve_provider(job["series_url"])
        if prov.series_cls is None or prov.season_cls is None:
            # Some providers have no series/season concept for Auto-Sync to
            # drive at all -- e.g. a movie-only site, or MegaKino specifically,
            # where a series URL and a movie URL share the exact same shape
            # (MEGAKINO_SERIES_PATTERN == MEGAKINO_MOVIE_PATTERN in config.py)
            # and can only be told apart by hitting the JSON API, which
            # resolve_provider() never does -- see providers.py's PROVIDERS
            # comment. This is a permanent mismatch, not a transient failure:
            # retrying will never succeed, and leaving it to reach
            # `prov.series_cls(...)` below throws an uncaught
            # `TypeError: 'NoneType' object is not callable` every single
            # cycle forever. Disable the job once, with a clear reason, and
            # notify a single time instead.
            _lang = _job_notif_lang(job)
            _msg = _tr(_lang,
                f"Auto-Sync wird für „{prov.name}“ nicht unterstützt "
                "(diese Seite hat kein Serien-/Staffel-Konzept, das sich "
                "aus der URL erkennen lässt).",
                f"Auto-Sync is not supported for \"{prov.name}\" "
                "(this site has no series/season concept that can be "
                "detected from the URL).",
            )
            report["blocked"] = "unsupported_provider"
            report["error"] = _msg
            if dry_run:
                # The real run disables the job and notifies; a preview only
                # says that it would.
                return report
            logger.warning(
                "Auto-sync job '%s' targets provider '%s' which has no "
                "series_cls/season_cls -- disabling the job instead of "
                "retrying forever.",
                job.get("title", "?"), prov.name,
            )
            update_autosync_job(
                job["id"],
                enabled=0,
                last_error=_msg,
                last_check=__import__("datetime").datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
            )
            telemetry_client.submit(telemetry_events.build_feature_detail_event(
                "detail.autosync", action="run", status="unsupported_provider",
                metadata={"provider": prov.name},
            ))
            try:
                from .notifications import notify_all
                notify_all(
                    title=job.get("title", "Auto-Sync"),
                    body="⚠️ " + _msg + " " + _tr(_lang,
                        "Auto-Sync wurde für diesen Job deaktiviert.",
                        "Auto-Sync has been disabled for this job."),
                    event="on_sync_error",
                    username=job.get("added_by"),
                )
            except Exception as notif_exc:
                logger.warning("[AutoSync] Unsupported-provider notification failed: %s", notif_exc)
            return report
        series = prov.series_cls(url=job["series_url"])
        reading = _source.kind if _source else ""       # "manga", "book" or ""

        if not job.get("cover_url") and not dry_run:
            _poster = getattr(series, "poster_url", None)
            if callable(_poster):
                try:
                    _poster = _poster()
                except Exception:
                    _poster = None
            if _poster:
                update_autosync_job(job["id"], cover_url=_poster)
                job["cover_url"] = _poster


        # Only use lang_sep for "All Languages" when the global setting is enabled;
        # otherwise scan root directory to avoid phantom missing-episode detection.
        if job.get("language") == "All Languages" and not lang_sep:
            logger.warning(
                "Auto-sync job '%s' uses 'All Languages' but lang_separation is off — scanning root.",
                job.get("title", "?"),
            )

        from .lang_folders import LANG_FOLDER_MAP
        from .lang_folders import SYNC_ALL_LANGUAGES

        lang_folder_map = LANG_FOLDER_MAP

        target_languages = []
        if job.get("language") == "All Languages":
            disable_eng_sub = os.environ.get("MEDIAFORGE_DISABLE_ENGLISH_SUB", "0") == "1"
            for lang in SYNC_ALL_LANGUAGES:
                if disable_eng_sub and lang == "English Sub":
                    continue
                target_languages.append(lang)
        elif lang_chain:
            # Handled as one chain further down, not language by language.
            target_languages = []
        else:
            target_languages.append(job["language"])

        # Additional languages whose audio tracks go into the file `language`
        # produces (see the extras pass further down). Stored as a JSON list;
        # anything unreadable is treated as "none" rather than failing the
        # whole sync run over a column that is optional by design.
        _extra_langs = []
        try:
            _raw_extra = job.get("extra_languages")
            if _raw_extra:
                _extra_langs = [
                    x for x in json.loads(_raw_extra)
                    if isinstance(x, str) and x and x != job.get("language")
                ]
        except (TypeError, ValueError):
            logger.warning(
                "Auto-sync job '%s': extra_languages is not a JSON list — ignored.",
                job.get("title", "?"),
            )
        if _extra_langs and os.environ.get("MEDIAFORGE_DISABLE_ENGLISH_SUB", "0") == "1":
            _extra_langs = [x for x in _extra_langs if x != "English Sub"]

        # Phase 1: Count all episodes available online (language-independent).
        # This is done before any disk scan so we can decide early whether
        # new episodes have appeared since the last check.
        # We keep the episode object so Phase 2 can lazily check language
        # availability via provider_data before actually queuing.
        previous_episodes_found = job.get("episodes_found", 0)
        _flt = parse_filter(job.get("episode_filter"))
        _movies_on = movie_included(_flt)
        _filter_dirty = bool(job.get("filter_dirty"))
        # Resolve the path for movies/specials: dedicated path falls back to the
        # series path when unset.
        _movie_path_id = job.get("movie_custom_path_id") or job.get("custom_path_id")
        # list of (season_num, ep_num, url, ep_obj, is_movie, name_candidates)
        #
        # season_num/ep_num are the pair a NEW download would be named after;
        # name_candidates additionally holds the name an *existing* file may
        # carry. The two differ only for AniWorld with absolute numbering on,
        # where the same episode is S02E062 now and S02E001 in a library from
        # before the switch -- see AniworldEpisode.file_number_candidates.
        online_episodes = []
        if reading and job["language"] not in [season.label for season in series.seasons]:
            raise RuntimeError(f"{prov.name} has no chapters in {job['language']}")
        for season in series.seasons:
            if reading and season.label != job["language"]:
                continue    # a section per language, only one is followed
            season_obj = prov.season_cls(url=season.url, series=series)
            if getattr(season_obj, "are_movies", False):
                # Movies / specials collection (aniworld "/filme"). Controlled
                # solely by the filter's include_movies flag — no per-episode
                # filtering. Legacy (no filter) keeps skipping movies.
                if not _movies_on:
                    logger.debug(
                        "Auto-sync: skipping movie season for '%s'",
                        job.get("title", "?"),
                    )
                    continue
                for ep in season_obj.episodes:
                    _msn = ep.season.season_number
                    online_episodes.append((
                        _msn, ep.episode_number, ep.url, ep, True,
                        getattr(ep, "file_number_candidates",
                                ((_msn, ep.episode_number),)),
                    ))
                continue
            for ep in season_obj.episodes:
                _sn = ep.season.season_number
                _en = ep.episode_number
                if not episode_included(_flt, _sn, _en):
                    continue
                if reading and not chapter_included(_flt, _en):
                    continue
                # The episode filter is written against the numbers the site
                # shows ("Folge 1"), but from here on every comparison is
                # against file names on disk. With AniWorld's absolute-numbering
                # option on those are not the same number -- the file says
                # S02E062 -- so the tuple carries the number the file actually
                # gets. Equal to the site's own numbering for every other
                # provider and whenever the option is off.
                online_episodes.append((
                    _sn,
                    getattr(ep, "file_episode_number", _en),
                    ep.url, ep, False,
                    getattr(ep, "file_number_candidates", ((_sn, _en),)),
                ))

        total_online_count = len(online_episodes)

        def _count_local(present_pairs):
            """How many of the filtered episodes are on disk.

            Counts EPISODES, not file names: one that exists under the old
            naming scheme still counts, and one that exists under both must not
            count twice. That is also why this walks online_episodes instead of
            intersecting two sets of pairs -- the episodes in scope are exactly
            the ones the filter let through, and each brings its own list of
            names it may go by.
            """
            return sum(
                1 for (_s, _e, _u, _o, _m, _cand) in online_episodes
                if any(pair in present_pairs for pair in _cand)
            )
        is_first_run = previous_episodes_found == 0
        has_new_episodes_online = total_online_count > previous_episodes_found

        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

        if not is_first_run and not has_new_episodes_online:
            logger.info(
                "Auto-sync: no new episodes online for '%s' (%d found, unchanged) — will still check local files",
                job["title"],
                total_online_count,
            )

        if has_new_episodes_online:
            new_count = total_online_count - previous_episodes_found
            logger.info(
                "Auto-sync: %d new episode(s) detected for '%s' (was %d, now %d)",
                new_count,
                job["title"],
                previous_episodes_found,
                total_online_count,
            )
            pass  # notification fires in Phase 2 when episodes are actually queued

        # Phase 2: Per language — scan disk and queue missing episodes.
        total_new_queued = 0
        max_local_found = 0

        # If the series page didn't parse, stop here — do not sync "nothing".
        #
        # A title of None means the markup had no series-title block: the site served a
        # captcha, a block page, an error page, or changed its layout. The episode list
        # scraped from that same page is then empty too — and an empty episode list is
        # indistinguishable, further down, from "this series genuinely has no new
        # episodes". The run would end in the success path, clear last_error, reset the
        # new-episode counter and record a clean last_check. A blocked fetch would look
        # exactly like being up to date, which is the worst thing a sync can do quietly.
        #
        # So: say what happened, in a sentence that names the likely cause, and let the
        # normal error handling retry it next cycle. Checked before any per-episode
        # request goes out: a page that did not parse is not worth one more request.
        series_title = getattr(series, "title", None)
        if not series_title:
            # The provider already worked out *why* while it still had the evidence (status
            # code, body, the page itself) — see AniworldSeries.page_problem. Repeating a
            # vaguer version of that here would mean the user reads "could not read the
            # series page" in the job card while the log knows it was an HTTP 503.
            problem = (getattr(series, "page_problem", None)
                       or "could not read the series page (no title in the response)")
            raise RuntimeError(f"{problem} — sync skipped, not treated as 'no new episodes'")

        # Compute scan_roots once — same for all languages
        raw = os.environ.get("MEDIAFORGE_DOWNLOAD_PATH", "")
        if raw:
            dl_base = Path(raw).expanduser()
            if not dl_base.is_absolute():
                dl_base = Path.home() / dl_base
        else:
            dl_base = Path.home() / "Downloads"

        scan_roots = [dl_base]
        for cp in get_custom_paths():
            cp_path = Path(cp["path"]).expanduser()
            if not cp_path.is_absolute():
                cp_path = Path.home() / cp_path
            scan_roots.append(cp_path)

        title_clean = (getattr(series, "title_cleaned", "") or series_title).lower()
        # Shared with the library scanner and the download dialog -- a local
        # copy here is how the two drifted apart in the first place.
        ep_re = EPISODE_MARKER_RE
        # One table read per sync run. _scan_base() below is called once per
        # scan root and loops every folder inside it, so resolving the index
        # inside that loop would be a query per folder per root.
        _alias_cache = _alias_index()

        # mtime-based scan cache: {base_path_str -> (mtime, [{(s, e): [paths]}])}
        # Avoids re-scanning the same folder multiple times within one sync run.
        _scan_cache: dict = {}

        def _scan_base(base: Path) -> list:
            """Map (season, episode) -> file paths found under base (mtime-cached).

            The first map holds the series' own folders, every further one a
            folder with a shorter title.

            The paths are what a language upgrade needs: to replace an episode
            with a better-language copy, the old file has to be nameable, not
            just countable.
            """
            key = str(base)
            try:
                mtime = base.stat().st_mtime if base.is_dir() else 0
            except OSError:
                mtime = 0
            cached = _scan_cache.get(key)
            if cached and cached[0] == mtime:
                return cached[1]
            maps: list = [{}]
            if base.is_dir() and title_clean:
                # os.scandir instead of Path.iterdir() + is_dir(): this loop
                # visits every folder of every scan root, once per job, and
                # is_dir() on a Path is one more stat per folder -- over SMB
                # that is a network round trip each. A DirEntry answers is_dir()
                # from the directory listing itself on Windows (and from d_type
                # on most Linux filesystems). The name test goes first because
                # it costs nothing at all.
                _folders = []
                for _name, _path in _root_folders(base):
                    if _folder_is_series(_name, title_clean, _alias_cache):
                        _folders.append((Path(_path), maps[0]))
                    elif _folder_has_shorter_title(_name, title_clean):
                        maps.append({})
                        _folders.append((Path(_path), maps[-1]))
                for folder, eps in _folders:
                    for f in folder.rglob("*"):
                        if f.is_file():
                            m = ep_re.search(f.name)
                            if m:
                                eps.setdefault(
                                    (int(m.group(1)), int(m.group(2))), []
                                ).append(f)
            _scan_cache[key] = (mtime, maps)
            return maps

        def _present_paths(present, candidates) -> list:
            """Files on disk for one episode, under any name it may carry.

            `present` is a _scan_languages() result; `candidates` the episode's
            file_number_candidates. Flattened because an episode that exists
            under both naming schemes has to be reported once, with all its
            files -- an upgrade has to be able to delete every copy, not just
            the one whose name happens to match today's setting.
            """
            paths = []
            for pair in candidates:
                paths.extend(present.get(pair, []))
            return paths

        def _scan_languages(languages) -> dict:
            """(season, episode) -> paths already on disk for any of `languages`."""
            found: dict = {}
            for lang in languages:
                folder = lang_folder_map.get(lang, lang.lower().replace(" ", "-"))
                own: dict = {}
                shorter = []
                for root in scan_roots:
                    first, *others = _scan_base((root / folder) if lang_sep else root)
                    shorter += others
                    for pair, paths in first.items():
                        own.setdefault(pair, []).extend(paths)
                # A folder with a shorter title is the start of this library as
                # long as it only holds what the own folders lack. The same
                # episode in both means that it is a different show.
                for eps in (own, *(m for m in shorter if not m.keys() & own.keys())):
                    for pair, paths in eps.items():
                        found.setdefault(pair, []).extend(paths)
            return found

        # What is on disk already, per language this run looks at -- scanned
        # BEFORE any provider_data is requested, because it decides which
        # episodes need provider_data at all.
        present_by_lang = {lang: _scan_languages([lang]) for lang in lang_chain}
        downloaded_by_lang = {
            lang: set(find_files(series, job.get("custom_path_id")) if reading else _scan_languages([lang]))
            for lang in target_languages
        }

        # The (audio, subtitles) pair each target language stands for, used to
        # ask provider_data whether an episode is offered in it. Compared by
        # string value so it works for both aniworld and s.to enums (separate
        # classes with identical values). None: no availability check possible
        # for that label, the episode is queued on "missing" alone.
        target_lang_strs = {}
        for target_lang in target_languages:
            _lang_str = None
            _lang_key = INVERSE_LANG_LABELS.get(target_lang)
            if _lang_key:
                _target_enum = LANG_KEY_MAP.get(_lang_key)
                if _target_enum:
                    _lang_str = (_target_enum[0].value, _target_enum[1].value)
            target_lang_strs[target_lang] = _lang_str

        # provider_data costs one request per episode -- it is the episode's
        # own page. It used to be fetched for EVERY episode of the series on
        # every run, including the hundreds that were downloaded long ago and
        # for which the answer changes nothing: a caught-up 500-episode series
        # cost 500 requests per sync, and with many jobs one round of the
        # (single, sequential) worker took longer than the sync interval. Jobs
        # then sat at "due" indefinitely while the site got hammered into rate
        # limits. Only episodes whose answer can change what this run does are
        # fetched now:
        #   * fallback group: not on disk in the group's first (best) language.
        #     Present there already, the episode is left alone whatever the
        #     site offers -- see the group pass below.
        #   * single language / All Languages: missing on disk in a language
        #     whose availability can be checked.
        need_pd: dict = {}  # url -> episode object, insertion-ordered
        for (_s, _e, _url, _ep, _is_movie, _cand) in online_episodes:
            if lang_chain and not _present_paths(present_by_lang[lang_chain[0]], _cand):
                need_pd[_url] = _ep
                continue
            for target_lang in target_languages:
                if target_lang_strs[target_lang] is None:
                    continue
                if not any(pair in downloaded_by_lang[target_lang] for pair in _cand):
                    need_pd[_url] = _ep
                    break

        # Shared across all languages — one request per episode, not one per
        # episode per language (N+1).
        _pd_cache: dict = {}  # url -> pd_data dict (or None on error)

        def _fetch_pd(ep_url, ep_obj):
            if ep_url in _pd_cache:
                return
            try:
                pd = ep_obj.provider_data
                _pd_cache[ep_url] = pd._data if hasattr(pd, "_data") else pd
            except Exception as exc:
                logger.debug("Auto-sync: provider_data prefetch failed for %s: %s", ep_url, exc)
                _pd_cache[ep_url] = None

        # Submit everything to the shared pool and wait for it, the way the old
        # per-run `with ThreadPoolExecutor(...)` block did.
        #
        # The pool is a speed optimisation, not a requirement. Should submit()
        # still fail to grow the pool (RuntimeError: can't start new thread, i.e.
        # the process is out of threads), fall back to fetching serially rather
        # than aborting the whole sync run — a slow sync still queues episodes, a
        # dead one queues nothing. _fetch_pd skips URLs already in the cache, so
        # re-running over the full list is idempotent.
        if need_pd:
            import concurrent.futures as _cf
            _pd_futures = []
            try:
                _pool = _get_pd_pool()
                for _url, _ep in need_pd.items():
                    _pd_futures.append(_pool.submit(_fetch_pd, _url, _ep))
                _cf.wait(_pd_futures)
            except RuntimeError as _pool_exc:
                logger.warning(
                    "Auto-sync: prefetch pool could not grow (%s) — fetching provider_data "
                    "serially. The process is at its thread limit.", _pool_exc
                )
                _cf.wait(_pd_futures)  # let whatever was accepted finish first
                for _url, _ep in need_pd.items():
                    _fetch_pd(_url, _ep)
        logger.debug(
            "Auto-sync: '%s' — provider data fetched for %d of %d episode(s)",
            job.get("title", "?"), len(need_pd), total_online_count,
        )

        # What this run will queue: (language, series_urls, movie_urls,
        # {episode_url: [files to delete afterwards]}). Both modes below fill
        # the same plan so the queueing code stays single.
        queue_plan = []

        if lang_chain:
            # Fallback group. One pass over the episode list instead of one per
            # language, with a per-language view of what is already on disk —
            # which is exactly why groups require lang_separation: the language
            # of an existing file is only knowable from its folder.
            #
            # Per episode, three outcomes:
            #   * already there in the best available language  -> nothing
            #   * not there at all                              -> download
            #   * there, but only in a worse language than the  -> upgrade:
            #     best one now available                           re-download,
            #                                                      then replace
            # Whether the upgrade replaces the old file or leaves both languages
            # on disk is the group's own "delete old files" switch.
            _replace_old_files = deletes_replaced(job["language"])
            local_pairs = set()
            for _lang_present in present_by_lang.values():
                local_pairs |= _lang_present.keys()
            max_local_found = _count_local(local_pairs)

            # language -> ([series urls], [movie urls], {url: [old paths]})
            chain_buckets: dict = {}
            for (s_num, e_num, url, ep_obj, is_movie, candidates) in online_episodes:
                # Languages this episode is already on disk in, best-ranked ones
                # first — everything ranked below `chosen` is what an upgrade
                # would replace.
                have_ranks = [
                    rank for rank, lang in enumerate(lang_chain)
                    if _present_paths(present_by_lang[lang], candidates)
                ]
                if have_ranks and min(have_ranks) == 0:
                    # Already there in the group's first (best) language: there
                    # is nothing to download and nothing to upgrade to, whatever
                    # the site offers -- which is why its provider_data was not
                    # fetched at all.
                    continue
                available = labels_from_provider_data(_pd_cache.get(url))
                chosen = pick_language(lang_chain, available)
                if not chosen:
                    # Either the episode has none of the chain's languages yet,
                    # or the prefetch failed — same conservative skip as the
                    # single-language path: try again next cycle.
                    logger.debug(
                        "Auto-sync: S%02dE%02d of '%s' offers none of %s — skipping",
                        s_num, e_num, job["title"], ", ".join(lang_chain),
                    )
                    continue
                chosen_rank = lang_chain.index(chosen)
                if have_ranks and min(have_ranks) <= chosen_rank:
                    # Already there in the best language available right now
                    # (or in an even better one) — leave it alone.
                    continue

                replaced = []
                if have_ranks:
                    if _replace_old_files:
                        for rank in have_ranks:
                            replaced.extend(
                                str(p) for p in _present_paths(
                                    present_by_lang[lang_chain[rank]], candidates
                                )
                            )
                    logger.info(
                        "Auto-sync: upgrading S%02dE%02d of '%s' from '%s' to '%s' (%s)",
                        s_num, e_num, job["title"], lang_chain[min(have_ranks)], chosen,
                        f"{len(replaced)} old file(s) will be replaced" if replaced
                        else "old file(s) are kept",
                    )
                elif chosen != lang_chain[0]:
                    logger.info(
                        "Auto-sync: S%02dE%02d of '%s' not available in '%s' — "
                        "falling back to '%s'",
                        s_num, e_num, job["title"], lang_chain[0], chosen,
                    )
                bucket = chain_buckets.setdefault(chosen, ([], [], {}))
                bucket[1 if is_movie else 0].append(url)
                if replaced:
                    bucket[2][url] = replaced

            for chosen_lang in lang_chain:  # keep the chain's order in the queue
                if chosen_lang in chain_buckets:
                    series_urls, movie_urls, replace_map = chain_buckets[chosen_lang]
                    queue_plan.append((chosen_lang, series_urls, movie_urls, replace_map, None))

        for target_lang in target_languages:
            # Downloaded (season, episode) pairs, scanned once above
            downloaded_eps = downloaded_by_lang[target_lang]

            in_scope_local = _count_local(downloaded_eps)
            if in_scope_local > max_local_found:
                max_local_found = in_scope_local

            # The lang-enum target for language-availability checks (see
            # target_lang_strs above).
            _target_lang_str = target_lang_strs[target_lang]

            # Collect episode URLs that are not yet present on disk AND whose
            # target language is actually available online. Movies/specials are
            # collected separately so they can be queued to their own path.
            missing_series = []
            missing_movies = []
            for (s_num, e_num, url, ep_obj, is_movie, candidates) in online_episodes:
                # Any of the episode's names counts as "already there", so
                # turning absolute numbering on does not re-download a library
                # that is complete under the old scheme.
                if any(pair in downloaded_eps for pair in candidates):
                    continue
                # Check language availability before queuing to avoid
                # "No provider data found for language" errors in the queue worker.
                if _target_lang_str is not None:
                    # Use pre-fetched provider_data from cache (avoids repeated HTTP requests)
                    pd_data = _pd_cache.get(url)
                    if pd_data is None:
                        # Prefetch failed — skip conservatively to avoid queueing
                        # episodes that will fail with "No provider data for language"
                        logger.debug(
                            "Auto-sync: provider data unavailable for S%02dE%02d of '%s' — skipping",
                            s_num, e_num, job["title"],
                        )
                        lang_available = False
                    else:
                        try:
                            lang_available = any(
                                (k[0].value, k[1].value) == _target_lang_str
                                for k in pd_data
                            )
                        except Exception as exc:
                            logger.warning(
                                "Auto-sync: could not check language availability for S%02dE%02d of '%s': %s — skipping conservatively",
                                s_num, e_num, job["title"], exc,
                            )
                            lang_available = False  # can't verify → skip to avoid failed queue entries
                    if not lang_available:
                        logger.debug(
                            "Auto-sync: S%02dE%02d not yet available in '%s' for '%s' — skipping",
                            s_num, e_num, target_lang, job["title"],
                        )
                        continue
                if is_movie:
                    missing_movies.append(url)
                else:
                    missing_series.append(url)

            queue_plan.append((target_lang, missing_series, missing_movies, {}, None))

        # ── Extra languages: one more audio track in the primary's file ──────
        # Same idea as the manual multi-language download (routes/queue.py):
        # `language` is the primary and produces the file, each extra language
        # is queued as its own item carrying path_language so it resolves to
        # the primary's folder and dupecheck muxes into the file already there.
        #
        # "Already present" cannot be answered from folders here -- that is the
        # whole point of the merge, the English track lives INSIDE the German
        # file and english-dub/ stays empty. So the primary's file is read for
        # the tracks it actually holds, cached per (path, mtime, size) in
        # db/audio_tracks.py: a caught-up series costs one index lookup per
        # episode, and a file that gained a track changes its mtime, so the
        # next cycle notices without anyone invalidating anything.
        #
        # Left out for fallback groups and "All Languages": a group means "the
        # first of these that exists" and "All Languages" means one file per
        # language, and neither can also mean "all of them in one file".
        if _extra_langs and not lang_chain and job.get("language") != "All Languages":
            primary_present = _scan_languages([job["language"]])

            def _file_has(paths, lang):
                """Whether any file for this episode already carries `lang`."""
                for p in paths:
                    tracks = get_cached_tracks(p)
                    if tracks is None:
                        # models.common.check_downloaded() is the same probe the
                        # download runs, so both sides read the file identically.
                        try:
                            from ..models.common.common import check_downloaded
                            probed = check_downloaded(p)
                        except Exception as exc:
                            logger.debug("Auto-sync: could not probe %s: %s", p, exc)
                            continue
                        if not probed.get("exists"):
                            continue
                        tracks = {
                            "audio_langs": probed["audio_langs"],
                            "video_langs": probed["video_langs"],
                        }
                        set_cached_tracks(p, tracks["audio_langs"], tracks["video_langs"])
                    if language_present_in(
                        tracks["audio_langs"], tracks["video_langs"], lang
                    ):
                        return True
                return False

            for extra_lang in _extra_langs:
                extra_series, extra_movies = [], []
                for (s_num, e_num, url, ep_obj, is_movie, candidates) in online_episodes:
                    paths = _present_paths(primary_present, candidates)
                    # No file yet: the primary's own item will create it and is
                    # queued ahead of this one, so the track still lands right.
                    if paths and _file_has(paths, extra_lang):
                        continue
                    (extra_movies if is_movie else extra_series).append(url)
                if extra_series or extra_movies:
                    queue_plan.append(
                        (extra_lang, extra_series, extra_movies, {}, job["language"])
                    )

        _src = ("sync:all_langs"
                if job.get("language") == "All Languages" else "sync")
        for (target_lang, missing_series, missing_movies, replace_map, _path_lang) in queue_plan:
            # Queue series episodes and movie episodes as separate entries so they
            # can land in different download paths.
            for (_group, _path_id, _kind) in (
                (missing_series, job.get("custom_path_id"), "series"),
                (missing_movies, _movie_path_id, "movies"),
            ):
                if not _group:
                    continue
                with _dl_lock:
                    # Skip only if THESE episodes already overlap a queued/running
                    # item for this language (lets series + movies queue together).
                    if is_series_queued_or_running(
                        job["series_url"], language=target_lang,
                        requested_episodes=_group,
                    ):
                        logger.info(
                            "Auto-sync skipped '%s' (%s, %s) — already queued/running",
                            job["title"], target_lang, _kind,
                        )
                        report["skipped"].append({
                            "language": target_lang, "kind": _kind,
                            "count": len(_group), "reason": "already_queued",
                        })
                        continue

                    total_new_queued += len(_group)
                    report["languages"].append({
                        "language": target_lang,
                        "kind": _kind,
                        "count": len(_group),
                        # Enough to recognise what it is, not the whole list:
                        # a job catching up on a 200-episode series would
                        # otherwise return a payload nobody can read.
                        "sample": _group[:10],
                        "custom_path_id": _path_id,
                    })
                    report["would_queue"] += len(_group)
                    if queue_downloads:
                        add_to_queue(
                            title=job["title"],
                            series_url=job["series_url"],
                            episodes=_group,
                            language=target_lang,
                            provider=job["provider"],
                            username=job.get("added_by"),
                            custom_path_id=_path_id,
                            source=_src,
                            replace_paths={
                                u: replace_map[u] for u in _group if u in replace_map
                            },
                            path_language=_path_lang,
                        )
                if queue_downloads:
                    logger.info(
                        "Auto-sync queued %d %s episode(s) for '%s' (%s)",
                        len(_group), _kind, job["title"], target_lang,
                    )

        update_fields = {
            "last_check": now_str,
            "episodes_found": total_online_count,
            "local_episodes_found": max_local_found,
            "retry_count": 0,
        }

        # Only update last_new_found / last_new_count when episodes genuinely appeared online.
        # After a filter change (filter_dirty) the previous baseline was measured
        # against a different scope, so the delta is meaningless — recompute the
        # baseline silently and clear the flag without firing a "new" badge.
        if has_new_episodes_online and not _filter_dirty:
            update_fields["last_new_found"] = now_str
            update_fields["last_new_count"] = total_online_count - previous_episodes_found
        else:
            # Reset badge counter so UI shows "up to date" after a clean check
            update_fields["last_new_count"] = 0
        if _filter_dirty:
            update_fields["filter_dirty"] = 0

        update_fields["last_error"] = None  # clear any previous error on success

        report["episodes_online"] = total_online_count
        report["episodes_local"] = max_local_found
        report["ok"] = True

        if dry_run:
            # Everything below this point mutates something. A preview that
            # resets last_check and clears the "new episodes" badge has changed
            # the thing it was asked to describe, and the next real run would
            # then find nothing new.
            logger.info("Auto-sync dry run for '%s': would queue %d episode(s)",
                        job.get("title", "?"), total_new_queued)
            return report

        update_autosync_job(job["id"], **update_fields)

        # Telemetry: stage-3 run statistic — no series title/URL, just the
        # outcome of this one sync attempt.
        telemetry_client.submit(telemetry_events.build_feature_detail_event(
            "detail.autosync", action="run", status="success",
            metadata={"episodes_found": total_online_count, "newly_queued": total_new_queued},
        ))

        # Notify when episodes were actually queued for download
        if total_new_queued > 0 and queue_downloads:
            from .notifications import media_count_text, notify_all
            _lang = _job_notif_lang(job)
            # Name the series in the body too, same as the queue worker's
            # download notifications -- a channel that shows only the body
            # (or a phone that truncates the heading) otherwise says
            # "3 new episodes" without ever saying of what.
            _name = job.get("title") or _tr(_lang, "Unbekannt", "Unknown")
            _what = media_count_text(_lang, total_new_queued, False, reading)
            notify_all(
                title=job["title"],
                body=_tr(_lang, f"⬇️ {_name}, neu: {_what}, Download läuft",
                         f"⬇️ {_name}, new: {_what}, downloading")
                if reading else
                _tr(_lang,
                    f"⬇️ {_name}, {total_new_queued} neue Folge wird heruntergeladen"
                    if total_new_queued == 1 else
                    f"⬇️ {_name}, {total_new_queued} neue Folgen werden heruntergeladen",
                    f"⬇️ {_name}, {total_new_queued} new episode is being downloaded"
                    if total_new_queued == 1 else
                    f"⬇️ {_name}, {total_new_queued} new episodes are being downloaded"),
                event="on_autosync",
                username=job.get("added_by"),
                episode_count=total_new_queued,
                reading=reading,
            )
    except Exception as e:
        from datetime import datetime

        # Transient network errors (timeout, connection refused, DNS) are
        # expected occasionally and should not count as retryable failures.
        # Log as WARNING without traceback and skip retry-count increment.
        #
        # "could not read the series page" belongs in that same category, and this is why:
        # it fires when the site hands back something that isn't the series page — an
        # outage, a maintenance page, a rate limit after a burst of jobs, a bot check. All
        # of those pass on their own. Counting them as real failures would burn through the
        # retry budget of every job in one bad sync cycle and start firing error
        # notifications about a site that was simply busy for a minute. The job still gets
        # its error text and still gets retried; it just doesn't get punished for weather.
        _net_keywords = ("ReadTimeout", "ConnectTimeout", "ConnectionError",
                         "TimeoutError", "timed out", "timeout", "ConnectionRefused",
                         "RemoteDisconnected", "NameResolutionError",
                         # …and the site telling us, in its own words, that it is not
                         # available right now. See AniworldSeries.__diagnose(): these are
                         # the phrases it produces for an outage, a rate limit or a bot
                         # wall. A layout change is deliberately NOT in this list — that
                         # one is our bug and should be shouted about, not shrugged off.
                         "is down or in maintenance", "rate-limiting us", "bot check",
                         "empty response", "refused the request",
                         "could not read the series page")
        _is_transient = any(kw.lower() in type(e).__name__.lower() or kw.lower() in str(e).lower()
                            for kw in _net_keywords)

        if dry_run:
            # A failed preview must not leave a mark on the job either. The
            # success path already returns before its own bookkeeping; this is
            # the same rule for the other half, and it is the half that is easy
            # to miss: without it a dry run against an unreachable provider
            # sets last_error, stamps last_check and burns a retry the user
            # never asked to spend -- and fires an error notification for a
            # run that never happened.
            report["ok"] = False
            report["error"] = str(e)
            report["transient"] = _is_transient
            logger.info("Auto-sync dry run for '%s' failed: %s",
                        job.get("title", "?"), e)
            return report

        # What telemetry gets to know. "error_type: RuntimeError" was true and told us
        # nothing: it could not distinguish "aniworld was down for a minute" from "their
        # layout changed and our parser is broken for everybody" — and those two want very
        # different reactions from us. So we send the *class* of failure and the HTTP status
        # instead, both derived from the message, never the message itself.
        #
        # Never the message itself, because it can contain a series URL, and never the job
        # title, because that is what the user is watching. A failure class and a status
        # code say everything we need and nothing about the person.
        _err_text = str(e).lower()
        if "layout" in _err_text:
            _failure = "layout_changed"        # our bug — the one worth paging about
        elif "isn't valid text" in _err_text:
            # See AniworldSeries.__diagnose(): a 200 with a real body that isn't
            # decodable text (usually a Content-Encoding we can't decompress, e.g.
            # Brotli without the niquests[brotli] extra) looks identical to a layout
            # change from here — title extraction fails either way — but the fix is
            # completely different (a dependency, not a parser update). Still "our
            # bug" and still every job's next attempt fails the same way, so it gets
            # the same shared-backoff treatment below, just with an accurate message.
            _failure = "decode_error"
        elif "is down or in maintenance" in _err_text or "empty response" in _err_text:
            _failure = "site_down"
        elif "rate-limiting" in _err_text:
            _failure = "rate_limited"
        elif "bot check" in _err_text:
            _failure = "bot_wall"
        elif "does not exist" in _err_text:
            _failure = "series_gone"
        elif _is_transient:
            _failure = "network"
        else:
            _failure = "other"

        _status_match = re.search(r"HTTP (\d{3})", str(e))
        _telemetry_meta = {
            "error_type": type(e).__name__,
            "failure": _failure,
            # A module's name is no business of ours, see build_download_event().
            "provider": ("module" if reading_source_for(job.get("series_url"))
                         else job.get("provider") or "aniworld"),
        }
        if _status_match:
            _telemetry_meta["http_status"] = int(_status_match.group(1))

        # A layout change (or a body we can't decode — see the decode_error branch
        # above) is "our bug" (see the _net_keywords comment above), but it is also, by
        # nature, everybody's bug at once: whatever the cause, every job's next attempt
        # fails the exact same way. Left alone, that means a burst of jobs due around
        # the same time (e.g. right after startup with 50 jobs configured) each hit the
        # same failure within seconds of each other and each fire their own
        # "Sync-Fehler" Pushover notification — a wall of duplicate alerts for one event.
        #
        # So both failure classes get handled before the transient/non-transient split
        # below: log it once as a warning (not an error — nothing here needs a stack
        # trace, the message already says exactly what's wrong), open a shared backoff
        # window that holds back every job due in the next few minutes by a few more
        # (see runtime_state.trigger_layout_backoff() and the check at the top of this
        # function), and notify only once per window instead of once per job.
        if _failure in ("layout_changed", "decode_error"):
            _is_new_backoff = trigger_layout_backoff()
            logger.warning(
                "Auto-sync: %s while checking '%s' — holding back sync jobs due in the "
                "next %d min by another %d min: %s",
                ("AniWorld's layout appears to have changed (parser needs updating)"
                 if _failure == "layout_changed" else
                 "AniWorld sent a response this build could not decode (see message)"),
                job.get("title", "?"), LAYOUT_BACKOFF_MINUTES, LAYOUT_BACKOFF_MINUTES, e,
            )
            update_autosync_job(
                job["id"],
                last_check=datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                last_error=str(e),
            )
            telemetry_client.submit(telemetry_events.build_feature_detail_event(
                "detail.autosync", action="run", status="layout_change_backoff",
                metadata=_telemetry_meta,
            ))
            if _is_new_backoff:
                _lang = _job_notif_lang(job)
                if _failure == "layout_changed":
                    _notif_body = _tr(_lang,
                        f"⚠️ AniWorld-Layout hat sich vermutlich geändert — Parser muss "
                        f"aktualisiert werden. Sync-Jobs pausieren für {LAYOUT_BACKOFF_MINUTES} Minuten.",
                        f"⚠️ AniWorld's layout appears to have changed — the parser needs "
                        f"updating. Sync jobs are pausing for {LAYOUT_BACKOFF_MINUTES} minutes.",
                    )
                else:
                    _notif_body = _tr(_lang,
                        f"⚠️ AniWorld hat eine Antwort geschickt, die nicht dekodiert werden "
                        f"konnte (fehlt evtl. Brotli-Unterstützung) — Sync-Jobs pausieren für "
                        f"{LAYOUT_BACKOFF_MINUTES} Minuten.",
                        f"⚠️ AniWorld sent a response that could not be decoded "
                        f"(possibly missing Brotli support) — sync jobs are pausing for "
                        f"{LAYOUT_BACKOFF_MINUTES} minutes.",
                    )
                try:
                    from .notifications import notify_all
                    notify_all(
                        title="Auto-Sync",
                        body=_notif_body,
                        event="on_sync_error",
                        username=job.get("added_by"),
                    )
                except Exception as notif_exc:
                    logger.warning("[AutoSync] Layout-change notification failed: %s", notif_exc)
            report["ok"] = False
            report["error"] = str(e)
            return report

        if _is_transient:
            logger.warning(
                "Auto-sync error for '%s' (%s, transient — will retry next cycle): %s",
                job.get("title", "?"), _failure, e,
            )
            update_autosync_job(
                job["id"],
                last_check=datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                # The user gets the plain sentence, not a category and not a stack trace:
                # "aniworld.to is down or in maintenance (HTTP 503)" is something you can
                # act on (wait), which "[Netzwerkfehler] RuntimeError" is not.
                last_error=str(e),
            )
            telemetry_client.submit(telemetry_events.build_feature_detail_event(
                "detail.autosync", action="run", status="transient_error",
                metadata=_telemetry_meta,
            ))
        else:
            # A module's site failing is no defect of this app.
            (logger.warning if reading_source_for(job.get("series_url")) else logger.error)(
                "Auto-sync failed for '%s': %s", job.get("title", "?"), e, exc_info=True)

            current_retry = job.get("retry_count", 0)
            max_retries = get_setting_int("sync_error_retries", 0, "MEDIAFORGE_SYNC_ERROR_RETRIES")
            new_retry = current_retry + 1

            update_autosync_job(
                job["id"],
                last_check=datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                last_error=str(e),
                retry_count=new_retry,
            )
            telemetry_client.submit(telemetry_events.build_feature_detail_event(
                "detail.autosync", action="run", status="failed",
                metadata=dict(_telemetry_meta, retry_count=new_retry),
            ))

        # Only send error notifications for non-transient failures
        if not _is_transient:
            only_notify_on_all_failed = get_setting("notif_sync_error_only_failed_all", "0") == "1"
            should_notify = True
            if only_notify_on_all_failed:
                if new_retry <= max_retries:
                    should_notify = False

            if should_notify:
                try:
                    from .notifications import notify_all
                    _lang = _job_notif_lang(job)
                    notify_all(
                        title=job.get("title", "Auto-Sync"),
                        body=_tr(_lang, "❌ Sync-Fehler: ", "❌ Sync error: ") + str(e)[:200],
                        event="on_sync_error",
                        username=job.get("added_by"),
                    )
                except Exception as notif_exc:
                    logger.warning("[AutoSync] Error notification failed: %s", notif_exc)
    finally:
        with _syncing_jobs_lock:
            _syncing_jobs.discard(job_id)

    # Every path through the body fills `report` in place, so returning it
    # here covers the early exits (path unavailable, layout backoff, already
    # running) as well as the successful one. A dry run that bailed out early
    # still has to say why rather than returning nothing.
    report.setdefault("ok", False)
    return report


def _run_due_job(snapshot) -> bool:
    """Run one job the poll loop found due -- if it still is.

    A round over many jobs takes a while, and the list it works through was
    read when the round started. By the time a job's turn comes it may have
    been disabled, deleted, edited, synced by hand or put into the manual-sync
    queue. Running the stale snapshot ignored all of that: a disabled job ran
    anyway, an edited one ran with its old language or filter, and one synced
    by hand a minute earlier ran a second time. So the job is read again here
    and only run if nothing happened to it in the meantime.

    Jobs on hold are only retried every _HOLD_RECHECK_SECONDS (see there).

    Returns True when the job ran.
    """
    job_id = snapshot.get("id")
    with _syncing_jobs_lock:
        if job_id in _queued_sync_jobs or job_id in _syncing_jobs:
            return False

    if snapshot.get("on_hold"):
        now_mono = time.monotonic()
        last_try = _hold_last_attempt.get(job_id)
        if last_try is not None and now_mono - last_try < _HOLD_RECHECK_SECONDS:
            return False
        _hold_last_attempt[job_id] = now_mono
    else:
        _hold_last_attempt.pop(job_id, None)

    job = get_autosync_job(job_id)
    if not job or not job.get("enabled"):
        return False
    if job.get("last_check") != snapshot.get("last_check"):
        # Checked since this round started (Sync now, Sync all, ...). When it
        # is due next follows from that run, on the next round.
        return False

    from . import worker_registry as _wr
    _wr.working("autosync", detail=job.get("title", ""))
    try:
        _run_autosync_for_job(job)
    finally:
        _wr.done("autosync", detail=job.get("title", ""))
    return True


def _autosync_worker():
    """Background thread that periodically syncs all enabled autosync jobs.

    Uses short-polling (every 10 s) and checks each job's last_check
    against the configured interval so that schedule changes take effect
    immediately instead of blocking in a long sleep.

    Also throttles a ~hourly download-history retention prune on the same
    loop iteration, and computes the interval/weekly-slot/adaptive-pause
    scheduling logic that decides whether each job's `_run_autosync_for_job`
    should run this tick.

    Used by: started as a daemon thread by `_ensure_autosync_worker()`.
    """
    import os
    from datetime import datetime, timedelta, time as dtime

    while True:
        try:
            # Throttled download-history retention prune (~hourly, also on first cycle)
            global _last_history_prune
            _now_mono = time.monotonic()
            if _now_mono - _last_history_prune > 3600:
                _last_history_prune = _now_mono
                try:
                    _hrd = get_setting_int("history_retention_days", 30,
                                           "MEDIAFORGE_HISTORY_RETENTION_DAYS")
                    _pruned = prune_download_history(_hrd)
                    if _pruned:
                        logger.info("[History] pruned %d entries older than %d days", _pruned, _hrd)
                except Exception as _pe:
                    logger.debug("[History] prune failed: %s", _pe)
                # Same hourly slot: drop cached track lists whose file is gone,
                # so a library that gets reorganised does not grow the table
                # forever. Batched inside, so this cannot become a library walk.
                try:
                    _dropped = prune_audio_track_cache()
                    if _dropped:
                        logger.debug("[AudioTracks] pruned %d stale entries", _dropped)
                except Exception as _pe:
                    logger.debug("[AudioTracks] prune failed: %s", _pe)

            mode = (os.environ.get("MEDIAFORGE_SYNC_MODE", "interval") or "interval").lower()
            schedule_key = os.environ.get("MEDIAFORGE_SYNC_SCHEDULE", "0")
            interval = SYNC_SCHEDULE_MAP.get(schedule_key, 0)

            # Nothing to do when interval mode is disabled and we're not on a weekly plan.
            if mode != "weekly" and not interval:
                time.sleep(10)
                continue

            now = datetime.utcnow()
            jobs = get_autosync_jobs()
            max_retries = get_setting_int("sync_error_retries", 0, "MEDIAFORGE_SYNC_ERROR_RETRIES")
            retry_time_key = get_setting("sync_error_retry_time") or os.environ.get("MEDIAFORGE_SYNC_ERROR_RETRY_TIME", "5min")
            job_retry_interval = SYNC_RETRY_MAP.get(retry_time_key, 300)

            # Adaptive Auto-Sync: jobs that have not found a new episode for a long
            # time are slowed down to a wider re-check interval ("pause mode") until
            # something new appears again, after which they return to the normal cycle.
            adaptive_enabled = (get_setting("sync_adaptive_enabled")
                                or os.environ.get("MEDIAFORGE_SYNC_ADAPTIVE_ENABLED", "0")) == "1"
            adaptive_pause_key = (get_setting("sync_adaptive_pause_after")
                                  or os.environ.get("MEDIAFORGE_SYNC_ADAPTIVE_PAUSE_AFTER", "4w"))
            adaptive_pause_seconds = SYNC_ADAPTIVE_PAUSE_MAP.get(adaptive_pause_key, 4 * 7 * 86400)
            try:
                adaptive_retry_value = int(get_setting("sync_adaptive_retry_value")
                                           or os.environ.get("MEDIAFORGE_SYNC_ADAPTIVE_RETRY_VALUE", "2"))
            except (ValueError, TypeError):
                adaptive_retry_value = 2
            adaptive_retry_unit = (get_setting("sync_adaptive_retry_unit")
                                   or os.environ.get("MEDIAFORGE_SYNC_ADAPTIVE_RETRY_UNIT", "days"))
            adaptive_retry_interval = adaptive_retry_value * SYNC_ADAPTIVE_UNIT_MAP.get(adaptive_retry_unit, 86400)

            # Weekly plan: determine the most recent scheduled slot that has
            # already passed today (in local time), expressed as naive UTC so it
            # can be compared against the UTC-stored last_check.
            weekly_slot_utc = None
            if mode == "weekly":
                local_now = datetime.now()
                utc_off = datetime.now().astimezone().utcoffset() or timedelta(0)  # local - utc
                days = _parse_sync_days(os.environ.get("MEDIAFORGE_SYNC_DAYS", "0,1,2,3,4,5,6"))
                times = _parse_sync_times(os.environ.get("MEDIAFORGE_SYNC_TIMES", "06:00"))
                if local_now.weekday() in days and times:
                    passed = [datetime.combine(local_now.date(), dtime(h, m))
                              for (h, m) in times
                              if datetime.combine(local_now.date(), dtime(h, m)) <= local_now]
                    if passed:
                        weekly_slot_utc = max(passed) - utc_off  # local -> naive UTC

            due = []
            for job in jobs:
                if not job.get("enabled"):
                    continue
                last_check = job.get("last_check")
                try:
                    last_dt = (datetime.strptime(last_check, "%Y-%m-%d %H:%M:%S")
                               if last_check else datetime.min)
                except (ValueError, TypeError):
                    last_dt = datetime.min

                retry_count = job.get("retry_count", 0)
                in_retry = 0 < retry_count <= max_retries

                should_run = False
                if in_retry:
                    # A failed job retries on the short retry interval regardless of mode.
                    if now >= last_dt + timedelta(seconds=job_retry_interval):
                        should_run = True
                elif mode == "weekly":
                    # Run once per slot: the slot passed and the job hasn't run since.
                    if weekly_slot_utc is not None and last_dt < weekly_slot_utc <= now:
                        should_run = True
                else:
                    # Effective interval: normally the configured one, but widened
                    # to the adaptive "retry after" interval while a job is in pause
                    # mode (no new episode found for longer than the threshold).
                    eff_interval = interval
                    if interval and adaptive_enabled:
                        last_new = job.get("last_new_found")
                        ref_dt = None
                        if last_new:
                            try:
                                ref_dt = datetime.strptime(last_new, "%Y-%m-%d %H:%M:%S")
                            except (ValueError, TypeError):
                                ref_dt = None
                        if ref_dt is not None and now >= ref_dt + timedelta(seconds=adaptive_pause_seconds):
                            eff_interval = adaptive_retry_interval
                    if eff_interval and now >= last_dt + timedelta(seconds=eff_interval):
                        should_run = True

                if should_run:
                    due.append((last_dt, job))

            # Most overdue first. With more due jobs than one round can get
            # through before they are due again, plain id order kept serving
            # the low ids first while the rest waited round after round.
            due.sort(key=lambda item: (item[0], item[1].get("id") or 0))
            for _last_dt, job in due:
                _run_due_job(job)

            from . import worker_registry as _wr
            _wr.beat("autosync", state="idle", detail="%d job(s)" % len(jobs))
            time.sleep(10)
        except Exception as e:
            logger.error("Auto-sync worker error: %s", e, exc_info=True)
            try:
                from . import worker_registry as _wr
                _wr.fail("autosync", str(e))
            except Exception:
                pass
            time.sleep(30)


def _ensure_autosync_worker():
    """Start the auto-sync worker thread once.

    The `_autosync_worker_started` flag makes this idempotent — needed
    because Flask's debug-mode reloader can otherwise call it twice
    (parent + child process).

    Used by: app.py's create_app(), once per running server process.
    """
    global _autosync_worker_started
    # Check and set under a lock, the way _ensure_queue_worker() does it. The
    # bare check-then-set let two concurrent callers (debug reloader, or two
    # requests racing a lazy start) both pass and start two worker threads,
    # which then polled the same jobs and queued every episode twice.
    with _autosync_start_lock:
        if _autosync_worker_started:
            return
        _autosync_worker_started = True
    thread = threading.Thread(target=_autosync_worker, daemon=True, name="autosync-worker")
    thread.start()
