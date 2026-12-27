"""The one place that answers "what may this session see?".

Two things can limit an account, and they must not be two implementations:

* the **kids role** (``users.role = 'kids'``) — assigned by an admin, permanent
  for that account, with nothing to switch off. This is the case for a child
  who has their own login.
* the **kids mode** (the per-account ``home_max_fsk`` preference, entered from
  the home page and left with a PIN) — for a shared account where a child is
  sitting in front of it right now.

``ceiling()`` collapses both into one number, and every enforcement point in
the app asks it rather than looking at roles or preferences itself. The point
of a single function is that adding a *third* way to be limited later cannot
miss a page: there is exactly one thing to change.

What is enforced where:

    home feed         routes/browse.py      (_feed_apply_age_limit)
    search            routes/search.py
    advanced search   routes/search.py
    pasted site URLs  routes/search.py, routes/stream.py (refuse_source)
    manga and books   routes/search.py, routes/reading_source.py (refuse_reading)
    starting one      every route that queues a download or an Auto-Sync job
                      (refuse_download)
    library + player  routes/library.py, routes/stream.py
    downloads         routes/queue.py
    settings/modules  web/app.py (the blanket route gate)

The honest limit of all of this: it can only judge a title TMDB has a
certification for. Anything unrated from a *built-in* source is shown,
deliberately — dropping every unrated title would empty the app on an instance
without a TMDB key, and an empty app is one people switch the protection off
for. Cards from a third-party module are the exception (``require_rating``):
the core has no idea what a module's catalogue contains, so with a ceiling
active an unrated module card is hidden instead. The one restriction that does
not depend on ratings at all is the adult source, which is excluded by media
type before anything is fetched.
"""

from __future__ import annotations

from .db import get_setting

# What "kids" means when nobody said otherwise. Matches the default of the
# home-page mode, so a role and a mode limit to the same thing.
_DEFAULT_KIDS_FSK = "6"


def _session_role() -> str:
    from flask import session
    try:
        return str(session.get("user_role") or "user")
    except Exception:
        return "user"


def is_kids_account() -> bool:
    """True when the logged-in account IS a kids account (the role).

    Distinct from being *in* kids mode: a kids account cannot leave, is never
    offered the mode switch, and is refused everywhere the mode only filters.
    """
    return _session_role() == "kids"


def kids_max_fsk() -> str:
    """The instance's configured age limit, as a string ("" never happens)."""
    value = (get_setting("home_kids_max_fsk", _DEFAULT_KIDS_FSK) or "").strip()
    return value if value in ("0", "6", "12", "16") else _DEFAULT_KIDS_FSK


def ceiling():
    """The age ceiling for this request, or ``None`` when there is none.

    The role wins over the preference and is not merely combined with it: a
    kids account that also had a *higher* mode value stored would otherwise
    talk itself out of its own restriction.
    """
    if is_kids_account():
        return int(kids_max_fsk())

    from flask import session
    from .db import get_user_ui_prefs
    try:
        uid = session.get("user_id")
        raw = (get_user_ui_prefs(uid).get("home_max_fsk") or "").strip() if uid is not None else ""
    except Exception:
        raw = ""
    return int(raw) if raw.isdigit() else None


def has_session() -> bool:
    """Whether this request carries a logged-in account at all.

    Not every request does: the external REST API authenticates with a key,
    the calendar feed with a query-string token, and a module can register a
    route with either. ``ceiling()`` answers ``None`` for those -- correctly,
    since there is no account whose preference could be read -- and callers
    that only asked "is there a limit?" then read that as "no limit".
    """
    from flask import session
    try:
        return session.get("user_id") is not None
    except Exception:
        return False


def allows_adult() -> bool:
    """Whether the 18+ source may be fetched for this request at all.

    A request with no session is refused rather than waved through. The rule
    used to be "no ceiling means no limit", and with no session there is no
    ceiling -- so any route authenticating by something other than a cookie
    (the v1 API, the ICS feed, a module's own endpoint) got the adult source
    by default, without anyone having decided that.

    Opting in to the adult source is a per-account decision, and an account is
    exactly what these requests do not have. Refusing is the only answer that
    does not invent one.
    """
    if not has_session():
        return False
    limit = ceiling()
    return limit is None or limit >= 18


def source_of(url):
    """The source_policy.search_sources() entry of the site behind *url*, or
    None when no content source owns it."""
    from .routes.direct_link import _site_source_for
    from .source_policy import search_sources
    source_id = _site_source_for(url)
    if source_id is None:
        # A module's provider and its search source share the item id, but
        # search_sources() lists them under the search source's site id.
        from ..providers import _EXTRA_PROVIDERS, resolve_provider
        from ..search import _EXTRA_SEARCH_SOURCES
        try:
            provider = resolve_provider(url)
        except Exception:
            return None
        item_id = next((k for k, p in list(_EXTRA_PROVIDERS.items()) if p is provider), None)
        source_id = (_EXTRA_SEARCH_SOURCES.get(item_id) or {}).get("site_id") or item_id
    return next((s for s in search_sources() if s["id"] == source_id), None)


def refuse_source(*urls):
    """The 403 answer when this session may not use the site behind one of
    *urls*, else None.

    Every route that scrapes or streams a client-supplied site URL calls this
    first. The rule is the search box's own: an adult or opt-in source has to
    be switched on; any other switched-off source stays usable while the
    search still offers it ("Also hide disabled sources from search results"
    unticked). An unknown site is not refused here -- the route reports it.
    """
    from flask import jsonify
    for url in urls:
        source = source_of(url)
        if source is None:
            continue
        if source["adult"] and not allows_adult():
            return jsonify({"error": "not permitted", "code": "age_limited"}), 403
        if not source["enabled"]:
            searchable = (not source["adult"] and not source["opt_in"]
                          and source.get("searchable", True)
                          and get_setting("sources_hide_in_search", "0") != "1")
            if not searchable:
                return jsonify({"error": "This source is switched off in the settings",
                                "code": "source_disabled"}), 403
    return None


def refuse_reading(title):
    """The 403 answer when a manga or book (``reading_sources.ReadingTitle``) is
    rated above the ceiling, else None. These come from modules only, so without
    a rating they stay closed as well, see :func:`permits`."""
    from flask import jsonify
    limit = ceiling()
    if limit is None or permits({"fsk": title.fsk}, limit, require_rating=True):
        return None
    return jsonify({"error": "not permitted", "code": "age_limited"}), 403


def refuse_download(*urls):
    """The 403 answer when this session may not download from *urls*, else None.

    A kids ACCOUNT may not download at all. Not "may download things under the
    limit": the limit is judged from TMDB metadata that may simply be absent, so
    an allowed download would be one nobody could vouch for -- and the file it
    produces then sits in the library forever. The kids MODE (a shared account,
    PIN-protected) only loses the adult sources: an adult is the one who set it
    and can step back out of it.
    """
    from flask import jsonify
    if is_kids_account():
        return jsonify({"error": "not permitted", "code": "age_limited"}), 403
    return refuse_source(*urls)


def rating_of(item) -> "int | None":
    """The age rating carried by a result/library item, or None if unrated.

    Accepts the two shapes the app passes around: a browse/search result with
    an inlined ``tmdb`` dict, and a library title with a flat ``fsk``.
    """
    if not isinstance(item, dict):
        return None
    value = item.get("fsk")
    if value in (None, ""):
        value = (item.get("tmdb") or {}).get("fsk") if isinstance(item.get("tmdb"), dict) else None
    if value in (None, ""):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def permits(item, limit=None, require_rating=False) -> bool:
    """Whether *item* may be shown. Unrated items pass — see the module note.

    ``require_rating`` flips that for content the core cannot vouch for: a
    third-party module's card carries whatever the module put in it, so
    "unrated" there means "nobody looked", not "TMDB has no certification".
    With a ceiling active those are hidden rather than shown.
    """
    limit = ceiling() if limit is None else limit
    if limit is None:
        return True
    rating = rating_of(item)
    if rating is None:
        return not require_rating
    return rating <= limit


def filter_items(items, limit=None, require_rating=False) -> list:
    """Drop everything rated above the ceiling. Safe on None/empty."""
    if not items:
        return items if isinstance(items, list) else []
    limit = ceiling() if limit is None else limit
    if limit is None:
        return items
    return [item for item in items if permits(item, limit, require_rating)]


def known_ratings(names) -> dict:
    """{name: {"tmdb_id", "fsk"}} for the titles with a known rating, in bulk."""
    from flask import session
    from .db import get_title_ratings, get_tmdb_cache_bulk_light
    country = get_setting("cineinfo_country", "DE") or "DE"
    try:
        ui_lang = session.get("ui_language", "de")
    except Exception:
        ui_lang = "de"
    keys = {name: name + "|||" + country + "|||" + ui_lang for name in names if name}
    known = get_title_ratings(keys, country)
    # Light projection: only the rating is read here (see db.caches).
    cached = get_tmdb_cache_bulk_light(list(keys.values())) or {}
    known.update({name: cached[key] for name, key in keys.items()
                  if key in cached and cached[key].get("fsk")})
    return known


def filter_tmdb_cards(cards, limit) -> list:
    """Drop TMDB suggestions (discover hits, recommendations) that are above
    *limit* or have no known rating.

    TMDB lists every title there is, so unlike a source's own listing an
    unrated card here means "nobody looked". The cache is keyed by title,
    hence the id check: a namesake's rating says nothing about this card.
    """
    def _name(card):
        return str(card.get("title") or card.get("name") or "")

    try:
        cached = known_ratings([_name(c) for c in cards])
    except Exception:
        cached = {}
    out = []
    for card in cards:
        hit = cached.get(_name(card)) or {}
        if (hit.get("tmdb_id") == (card.get("tmdb_id") or card.get("id"))
                and permits(hit, limit, require_rating=True)):
            out.append(card)
    return out


def filter_downloads(rows) -> list:
    """Queue or history rows as a limited session may see them: nothing from an
    adult source, nothing rated above the ceiling."""
    if not allows_adult():
        rows = [r for r in rows if not (source_of(r.get("series_url")) or {}).get("adult")]
    return filter_library_titles(rows)


def filter_library_titles(titles, limit=None) -> list:
    """Drop library titles (or home page cards, which say "title" instead of
    "folder") rated above the ceiling.

    A scanned title carries no rating -- the library knows file names, not
    certifications -- so the ratings come from the TMDB cache, looked up in ONE
    bulk query for the whole shelf rather than per title. A library with
    thousands of entries is exactly where a per-item lookup would turn a page
    load into a minute.

    Uncached titles are kept, for the same reason unrated ones are (see the
    module note). This is the weakest of the enforcement points and says so:
    it is a filter over metadata that may not exist, not a permission check.
    The one that cannot be talked around is the playback gate in
    routes/stream.py, which refuses the file itself.
    """
    if not titles:
        return titles if isinstance(titles, list) else []
    limit = ceiling() if limit is None else limit
    if limit is None:
        return titles

    def _name(title):
        return str(title.get("folder") or title.get("title") or "")

    names = [_name(t) for t in titles if isinstance(t, dict)]
    try:
        cached = known_ratings(names)
    except Exception:
        return titles          # no cache, no opinion -- do not hide the library

    out = []
    for title in titles:
        if not isinstance(title, dict):
            continue
        hit = cached.get(_name(title))
        if permits(hit or {}, limit):
            out.append(title)
    return out
