"""Where the chapters and books of a reading source live on disk.

``reading_sources.py`` knows the site; this knows the library: which locations
hold manga or books, what is already there, and where a download goes when
nobody picked a folder.
"""

from pathlib import Path

from ..logger import get_logger
from ..reading_sources import existing_folder, files_in
from .db import add_custom_path, get_custom_paths, update_custom_path
from .media_kinds import KIND_BOOK, KIND_COMIC, KIND_MANGA, parse_kinds

logger = get_logger(__name__)

# Folder below the download folder that is used until a location of that kind
# exists. The name is also the location's label in the settings.
_DEFAULT_FOLDERS = {KIND_MANGA: "Manga", KIND_BOOK: "eBooks"}

# Locations in which a chapter counts as "already there". Manga files were kept
# in comic locations before manga had a library of its own.
_HOME_OF = {KIND_MANGA: (KIND_MANGA, KIND_COMIC), KIND_BOOK: (KIND_BOOK,)}


def holds_kind(media_kinds, kind) -> bool:
    """Whether a location with these media kinds may hold *kind*."""
    return bool(set(parse_kinds(media_kinds)) & set(_HOME_OF[kind]))


def locations(kind) -> list:
    """[(custom path id or None, label, folder, kinds)] of every location that
    may hold *kind*, the default folder included even while it is no location."""
    from .routes.library import _lib_build_scan_targets, _lib_kinds_map, _lib_path_key, _lib_resolve_base
    kinds_of = _lib_kinds_map()
    found = []
    for label, cp_id, base in _lib_build_scan_targets():
        kinds = kinds_of.get(_lib_path_key(cp_id)) or ()
        if holds_kind(kinds, kind):
            found.append((cp_id, "" if cp_id is None else label, Path(base), kinds))
    fallback = Path(_lib_resolve_base()) / _DEFAULT_FOLDERS[kind]
    if all(base != fallback for _id, _label, base, _kinds in found):
        found.append((None, _DEFAULT_FOLDERS[kind], fallback, ()))
    return found


def find_files(title, also=None) -> dict:
    """{key of files_in(): (folder, location, custom path id, label)} of what is
    on disk of a :class:`~mediaforge.reading_sources.ReadingTitle`. The tuple is
    what routes/search.py's ``_build_locations`` takes. *also*: the id of a
    custom path to look in although it is no location for this kind."""
    from .routes.library import _lib_build_scan_targets
    name, found, places = title.folder_title, {}, locations(title.source.kind)
    if also and all(cp_id != also for cp_id, *_ in places):
        places += [(cp_id, label, Path(base), ()) for label, cp_id, base in _lib_build_scan_targets()
                   if cp_id == also]
    for cp_id, label, base, _kinds in places:
        folder = existing_folder(base, name) if name else base
        if folder is not None:
            for key in files_in(folder, title):
                found.setdefault(key, (folder, base, cp_id, label))
    return found


def target_location(kind, title) -> "int | None":
    """The location a download goes to when the user picked none: where the
    title already is, else the first one for this kind, else a new one.
    None means the default download folder itself."""
    places = locations(kind)
    for cp_id, _label, base, kinds in places:
        # The default folder is among them too, but only counts if it is one.
        if kind == KIND_MANGA and kinds and existing_folder(base, title) is not None:
            return cp_id
    own = [cp_id for cp_id, _label, _base, kinds in places if kind in kinds]
    return own[0] if own else _create_location(kind)


def _create_location(kind) -> int:
    from .library_watcher import get_watcher
    from .routes.library import _lib_build_scan_targets, _lib_resolve_base, _lib_watcher_scan_callback
    name = _DEFAULT_FOLDERS[kind]
    folder = Path(_lib_resolve_base()) / name
    folder.mkdir(parents=True, exist_ok=True)
    same = next((p for p in get_custom_paths() if Path(p["path"]).expanduser() == folder), None)
    if same:
        # Already a location, for something else.
        update_custom_path(same["id"], media_kinds=",".join([*parse_kinds(same["media_kinds"]), kind]))
        return same["id"]
    cp_id = add_custom_path(name, str(folder), media_kinds=kind)
    logger.info("[Reading] No %s location yet, created %s", kind, folder)
    watcher = get_watcher()
    if watcher.active:
        # It only watches what existed when it started.
        watcher.restart(_lib_build_scan_targets(), _lib_watcher_scan_callback)
    return cp_id
