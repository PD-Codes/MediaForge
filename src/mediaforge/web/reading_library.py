"""Where the chapters and books of a reading source live on disk.

``reading_sources.py`` knows the site; this knows the library: which folders
hold manga or books, what is already there, and where a download goes when
nobody picked a folder.
"""

from pathlib import Path

from ..logger import get_logger
from ..reading_sources import existing_folder, files_in
from .db import add_custom_path, get_custom_paths, update_custom_path
from .library_folders import FolderKinds, holds_one_title
from .media_kinds import KIND_BOOK, KIND_COMIC, KIND_MANGA, parse_kinds

logger = get_logger(__name__)

# Folder below the download folder that is used until a location of that kind
# exists. The name is also the location's label in the settings.
_DEFAULT_FOLDERS = {KIND_MANGA: "Manga", KIND_BOOK: "eBooks"}

# Kinds of the folders in which a chapter counts as "already there". Manga files
# were kept with the comics before manga had a library of its own.
_HOME_OF = {KIND_MANGA: (KIND_MANGA, KIND_COMIC), KIND_BOOK: (KIND_BOOK,)}


def _locations() -> list:
    """[(custom path id or None, label, FolderKinds)] of every location."""
    from .routes.library import _lib_build_scan_targets, _lib_path_key, lib_folder_kinds
    kinds = lib_folder_kinds()
    return [(cp_id, "" if cp_id is None else label, kinds[_lib_path_key(cp_id)])
            for label, cp_id, _base in _lib_build_scan_targets()]


def _places(kinds, kind) -> list:
    """The folders of one location (a FolderKinds) in which a title of *kind*
    may have its folder: a folder given to it holds titles or is one itself."""
    given = kinds.given(_HOME_OF[kind])
    own = [] if set(kinds.own).isdisjoint(_HOME_OF[kind]) else [kinds.base]
    return list(dict.fromkeys(own + given + [folder.parent for folder in given]))


def _folder_of(name, kinds, kind):
    """The folder of the title *name* in one location, or None."""
    for place in _places(kinds, kind):
        folder = existing_folder(place, name)
        if folder is not None and not set(kinds.of(folder)).isdisjoint(_HOME_OF[kind]):
            return folder
    return None


def _shelf_in(kinds, kind):
    """The folder of one location that takes new titles of *kind*, or None."""
    shelf = next((folder for folder in kinds.given((kind,)) if not holds_one_title(folder, kind)), None)
    return shelf or (kinds.base if kind in kinds.own else None)


def locations(kind) -> list:
    """[(custom path id or None, label, FolderKinds)] of every location that
    may hold *kind*, the default folder included even while it is no location."""
    found = [place for place in _locations() if _places(place[2], kind)]
    from .routes.library import _lib_resolve_base
    fallback = Path(_lib_resolve_base()) / _DEFAULT_FOLDERS[kind]
    if all(fallback not in _places(kinds, kind) for _id, _label, kinds in found):
        found.append((None, _DEFAULT_FOLDERS[kind], FolderKinds(fallback, (kind,))))
    return found


def find_files(title, also=None) -> dict:
    """{key of files_in(): (folder, location, custom path id, label)} of what is
    on disk of a :class:`~mediaforge.reading_sources.ReadingTitle`. The tuple is
    what routes/search.py's ``_build_locations`` takes. *also*: the id of a
    custom path to look in although it is no location for this kind."""
    name, kind, found = title.folder_title, title.source.kind, {}
    places = locations(kind)
    if also and all(cp_id != also for cp_id, *_ in places):
        places += [(cp_id, label, FolderKinds(kinds.base, (kind,)))
                   for cp_id, label, kinds in _locations() if cp_id == also]
    for cp_id, label, kinds in places:
        folders = [_folder_of(name, kinds, kind)] if name else [
            folder for folder in _places(kinds, kind) if kind in kinds.of(folder)]
        for folder in folders:
            for key in files_in(folder, title) if folder else ():
                found.setdefault(key, (folder, kinds.base, cp_id, label))
    return found


def target_location(kind, title) -> "int | None":
    """The location a download goes to when the user picked none: where the
    title already is, else the first one that takes this kind, else a new one.
    None means the default download folder itself."""
    places = _locations()
    for cp_id, _label, kinds in places:
        if kind == KIND_MANGA and _folder_of(title, kinds, kind) is not None:
            return cp_id
    for takes in (lambda kinds: kind in kinds.own, lambda kinds: _shelf_in(kinds, kind)):
        for cp_id, _label, kinds in places:
            if takes(kinds):
                return cp_id
    return _create_location(kind)


def target_folder(kind, title, location, base) -> Path:
    """The folder in a location (its custom path id or None, and its path) in
    which the download finds or creates the folder of *title*."""
    kinds = next((kinds for cp_id, _label, kinds in _locations() if cp_id == location), None)
    if kinds is None:
        return Path(base)
    folder = _folder_of(title, kinds, kind) if title else None
    return folder.parent if folder else _shelf_in(kinds, kind) or Path(base)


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
