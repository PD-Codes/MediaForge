"""The dialog "Which folder holds what" (static/library_folders.js).

Reads and stores the libraries of every location and of the folders inside it
(web/library_folders.py) and lists those folders. For admins only, see
``_admin_only`` in app.py.
"""

import os
import re
import time
from pathlib import Path

from flask import jsonify, request

from ...logger import get_logger
from ..db import add_custom_path, get_all_library_cache_shared, get_custom_paths
from ..groups import share_scope
from ..lang_folders import LANG_FOLDERS
from ..library_folders import (
    FolderKinds, dump_folders, holds_one_title, look_inside, media_folders, suggest_kind)
from ..media_kinds import COMIC_SHELF_SLUGS, KIND_NONE, KIND_VIDEO, SCANNABLE_SLUGS, normalize_kinds, parse_kinds
from .library import (
    _lib_build_scan_targets, _lib_path_key, _lib_recently_unreachable, _lib_resolved_bases,
    lib_folder_kinds, lib_keys_around, lib_rescan, lib_save_folders)

logger = get_logger(__name__)

_PER_PAGE = 20
# What a page of folders may spend on looking into them.
_LOOK_SECONDS = 1.5


def _overview() -> list:
    kinds, out = lib_folder_kinds(), []
    for label, cp_id, base in _lib_build_scan_targets():
        key = _lib_path_key(cp_id)
        folders = kinds[key].folders
        offline = _lib_recently_unreachable(key)
        out.append({
            "key": key,
            "name": "" if cp_id is None else label,
            "path": str(base),
            "kinds": list(kinds[key].own),
            "folders": folders,
            "missing": [folder for folder in folders
                        if not offline and not kinds[key].path(folder).is_dir()],
        })
    return out


def _inside(base, folder) -> Path:
    """The folder "a/b" of a request in *base*, ValueError if it leads anywhere
    else. A link stays what it is: whoever put it there wanted the folder here."""
    parts = str(folder).split("/")
    # Path("C:").name is "" on Windows, Path("a\\b").name is "b".
    if any(part in ("", "..") or Path(part).name != part or "\x00" in part for part in parts):
        raise ValueError(folder)
    return Path(base).joinpath(*parts)


def _clean_folders(value, base) -> dict:
    """{folder: kinds} of a request. ValueError if one is not inside *base*."""
    return {_inside(base, folder).relative_to(base).as_posix(): [
        kind for kind in parse_kinds(kinds or KIND_NONE) if kind in SCANNABLE_SLUGS]
        for folder, kinds in (value or {}).items()}


def _split_off(kinds):
    """``(folders that stay, {folder: (kinds, folders in it)})`` of a FolderKinds.

    The video library takes every folder directly in a location for one title.
    So a folder given to it that is a whole shelf has to be a location of its
    own, and so does the folder around a single title that lies deeper."""
    roots = set()
    for folder, given in kinds.folders.items():
        path = kinds.path(folder)
        if KIND_VIDEO not in given or path.name in LANG_FOLDERS or not path.is_dir():
            continue
        if not holds_one_title(path, KIND_VIDEO):
            roots.add(folder)
        elif "/" in folder and KIND_VIDEO not in kinds.of(path.parent) and path.parent.name not in LANG_FOLDERS:
            roots.add(folder.rsplit("/", 1)[0])
    stay, split = {}, {root: (kinds.of(kinds.path(root)), {}) for root in roots}
    for folder, given in kinds.folders.items():
        root = max((r for r in roots if (folder + "/").startswith(r + "/")), key=len, default=None)
        if root is None:
            stay[folder] = given
        elif folder != root:
            split[root][1][folder[len(root) + 1:]] = given
    return stay, split


def _save(key, label, kinds) -> list:
    """Store one location; the names of the locations that were split off it."""
    known = {base for _id, base in _lib_resolved_bases(_lib_build_scan_targets())}
    kinds = FolderKinds(kinds.base, kinds.own, {
        folder: given for folder, given in kinds.folders.items() if kinds.path(folder).resolve() not in known})
    stay, split = _split_off(kinds)
    lib_save_folders(key, stay, kinds.own)
    names = {p["name"] for p in get_custom_paths()}
    created = []
    for root in sorted(split):
        given, folders = split[root]
        path = kinds.path(root)
        name = path.name if path.name not in names else f"{label} – {path.name}"
        cp_id = add_custom_path(name, str(path), media_kinds=normalize_kinds(given or KIND_NONE),
                                folder_kinds=dump_folders(folders))
        share_scope(cp_id, key)
        names.add(name)
        created.append(name)
    return created


def _series_folders(series, rows, base) -> list:
    """The folders that hold *series* and nothing else, [] if there are none."""
    from ...models.common.common import loose_title_key
    name = series.get("sort_series")
    others = [Path(issue["path"]).parent for row in rows if row.get("sort_series") != name
              for issue in row.get("issues") or ()]
    own = {Path(issue["path"]).parent for issue in series.get("issues") or ()}

    def alone(folder):
        return folder != base and folder.is_relative_to(base) and not any(
            other.is_relative_to(folder) for other in others)
    together = Path(os.path.commonpath(own))
    # "Batman" with a folder per volume, but not the shelf "Manga" that holds
    # "Batman" and "Batman (2016)" so far.
    called = loose_title_key(together.name)
    if alone(together) and (together in own or called and loose_title_key(series.get("series")).startswith(called)):
        return [together]
    return sorted(own) if all(alone(folder) for folder in own) else []


def register_library_folder_routes(app):
    """Register the routes of the dialog on the Flask app."""

    @app.route("/api/library/folders")
    def api_library_folders():
        """Every location with its own kinds and the folders that belong
        elsewhere. GET /api/library/folders."""
        return jsonify({"locations": _overview()})

    @app.route("/api/library/folders/browse")
    def api_library_folders_browse():
        """The folders in one folder, 20 at a time, with what is in them.

        GET /api/library/folders/browse?location=<key>&folder=<a/b>&q=&page=
        &kinds=<what the folder counts as in the dialog, for the suggestions>"""
        args = request.args
        target = next((t for t in _lib_build_scan_targets() if _lib_path_key(t[1]) == args.get("location")), None)
        if target is None:
            return jsonify({"error": "unknown location"}), 404
        base = Path(target[2])
        try:
            here = _inside(base, args["folder"]) if args.get("folder") else base
        except ValueError:
            return jsonify({"error": "not a folder of this location"}), 400
        try:
            names = media_folders(here)
        except OSError:
            return jsonify({"error": "unreachable"}), 404
        query = args.get("q", "").strip().casefold()
        names = sorted((name for name in names if query in name.casefold()),
                       key=lambda name: [int(part) if part.isdecimal() else part.casefold()
                                         for part in re.split(r"(\d+)", name)])
        page = max(0, args.get("page", 0, type=int))
        page = min(page, max(0, (len(names) - 1) // _PER_PAGE))
        locations = {path: _lib_path_key(cp_id) for cp_id, path in _lib_resolved_bases(_lib_build_scan_targets())}
        kinds = parse_kinds(args.get("kinds") or KIND_NONE)
        deadline = time.monotonic() + _LOOK_SECONDS
        rows = []
        for name in names[page * _PER_PAGE:(page + 1) * _PER_PAGE]:
            path = here / name
            location = locations.get(path.resolve())
            if location:
                rows.append({"name": name, "location": location})
                continue
            found = look_inside(path, deadline)
            suggest = suggest_kind(path, found, kinds)
            found.pop("comic_file")
            rows.append({"name": name, "found": found, "suggest": suggest})
        return jsonify({"folders": rows, "total": len(names), "page": page, "per_page": _PER_PAGE})

    @app.route("/api/library/folders", methods=["PUT"])
    def api_library_folders_save():
        """Store what the dialog changed and read those locations again.

        PUT /api/library/folders {locations: {key: {kinds: [...], folders: {folder: [...]}}}};
        an empty list means "no library". Answers like the GET, plus the names of
        the folders that became locations of their own ("created")."""
        wanted = (request.get_json(silent=True) or {}).get("locations")
        targets = {_lib_path_key(cp_id): (label, Path(base)) for label, cp_id, base in _lib_build_scan_targets()}
        if not isinstance(wanted, dict) or not all(
                key in targets and isinstance(entry, dict) and isinstance(entry.get("folders") or {}, dict)
                for key, entry in wanted.items()):
            return jsonify({"error": "unknown location"}), 400
        try:
            changed = {key: FolderKinds(targets[key][1], parse_kinds(entry.get("kinds") or KIND_NONE),
                                        _clean_folders(entry.get("folders"), targets[key][1]))
                       for key, entry in wanted.items()}
        except (ValueError, OSError):
            return jsonify({"error": "not a folder of this location"}), 400
        created = []
        for key, kinds in changed.items():
            created += _save(key, targets[key][0], kinds)
        again = set(changed)
        if created:
            again = again.union(*(lib_keys_around(kinds.base) for kinds in changed.values()))
        lib_rescan(again, restart_watcher=bool(created))
        return jsonify({"ok": True, "created": created, "locations": _overview()})

    @app.route("/api/library/comic/shelf", methods=["POST"])
    def api_library_comic_shelf():
        """Move one series to the comic or the manga shelf by giving its folder
        to that library. POST /api/library/comic/shelf {path: <one of its
        issues>, kind: "comic"|"manga"}. Called from static/library_comics.js."""
        data = request.get_json(silent=True) or {}
        path, kind = str(data.get("path") or ""), data.get("kind")
        if kind not in COMIC_SHELF_SLUGS:
            return jsonify({"error": "unknown media kind"}), 400
        for key, entry in (get_all_library_cache_shared() or {}).items():
            rows = ((entry or {}).get("data") or {}).get("comics") or []
            series = next((row for row in rows if any(
                issue.get("path") == path for issue in row.get("issues") or ())), None)
            kinds = lib_folder_kinds().get(key) if series else None
            if kinds is None:
                continue
            folders = _series_folders(series, rows, kinds.base)
            if not folders:
                return jsonify({"error": "shares its folder with other series", "code": "shared_folder"}), 409
            for folder in folders:
                name = folder.relative_to(kinds.base).as_posix()
                # The comics in the folders in it go along, whatever else those hold stays.
                moved = {name: kinds.of(folder), **{
                    f: old for f, old in kinds.folders.items()
                    if f.startswith(name + "/") and set(old) & set(COMIC_SHELF_SLUGS)}}
                kinds = FolderKinds(kinds.base, kinds.own, {
                    f: old for f, old in kinds.folders.items() if f not in moved})
                for f in sorted(moved):
                    given = [k for k in moved[f] if k not in COMIC_SHELF_SLUGS] + [kind]
                    if set(kinds.of(kinds.path(f))) != set(given):
                        kinds = FolderKinds(kinds.base, kinds.own, {**kinds.folders, f: given})
            lib_save_folders(key, kinds.folders)
            lib_rescan({key})
            return jsonify({"ok": True})
        return jsonify({"error": "not in the library"}), 404
