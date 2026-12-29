"""Which library the folders of a location belong to.

A location (the download folder or a custom path) has media kinds of its own.
A folder inside it can be given to other libraries and then speaks for
everything below it, and a location inside another one is left to itself: the
innermost answer counts, so nothing is listed twice.

Stored next to the location's own kinds as JSON, folder -> kinds:
``{"Comics/One Piece": "manga", "Temp": "none"}``.
"""

import json
import os
import re
import time
from pathlib import Path

from ..logger import get_logger
from .media_kinds import (
    COMIC_SHELF_SLUGS, KIND_BOOK, KIND_COMIC, KIND_MANGA, KIND_VIDEO, SCANNABLE_SLUGS,
    normalize_kinds, parse_kinds)
from .media_types import BOOK_ALL_EXTS, COMIC_ARCHIVE_EXTS, COMIC_EXTS, VIDEO_EXTS

logger = get_logger(__name__)

# Folders nobody keeps media in, never offered in the dialog.
_SYSTEM_FOLDERS = frozenset({
    "$recycle.bin", "system volume information", "@eadir", "#recycle", "lost+found", "__macosx"})


def parse_folders(text) -> dict:
    """The stored JSON as ``{folder: [kinds]}``; the folder is relative to the
    location and written with "/". An empty list is "no library"."""
    try:
        return {str(folder): parse_kinds(kinds) for folder, kinds in json.loads(text or "{}").items()}
    except (ValueError, AttributeError):
        return {}


def dump_folders(folders) -> str:
    # Escaped: SQLite refuses the names of Linux folders that are not UTF-8.
    stored = {folder: normalize_kinds(kinds or "none") for folder, kinds in folders.items()}
    return json.dumps(stored, sort_keys=True) if stored else ""


class FolderKinds:
    """Answers for one location which libraries a folder in it belongs to."""

    def __init__(self, base, own, folders=None, inner=()):
        """*own*: the location's kinds, *folders*: see parse_folders(), *inner*:
        the relative parts of every location that lies inside this one."""
        self.base = Path(base)
        self.own = tuple(own)
        self.inner = ["/".join(parts) for parts in inner]
        # What was given to a folder before it became a location is void.
        self.folders = {folder: kinds for folder, kinds in (folders or {}).items()
                        if not any(self._below(folder, location) for location in self.inner)}
        self._at = {self._key(folder.split("/")): tuple(kinds) for folder, kinds in self.folders.items()}
        self._at.update({self._key(folder.split("/")): None for folder in self.inner})
        self._known = {}        # answers of of(), a scan asks once per file

    @staticmethod
    def _key(parts):
        return tuple(os.path.normcase(part) for part in parts)

    def _below(self, folder, top):
        top = self._key(top.split("/"))
        return self._key(folder.split("/"))[:len(top)] == top

    def _parts(self, folder):
        return self._key(Path(folder).relative_to(self.base).parts)

    def of(self, folder) -> tuple:
        """The kinds of the files directly in *folder*. ValueError if it is not
        in this location."""
        if not self._at:
            return self.own
        asked = os.fspath(folder)
        if asked not in self._known:
            kinds, parts = self.own, self._parts(folder)
            for depth in range(1, len(parts) + 1):
                kinds = self._at.get(parts[:depth], kinds)
                if kinds is None:
                    kinds = ()      # a location of its own
                    break
            self._known[asked] = kinds
        return self._known[asked]

    def reaches(self, folder, wanted) -> bool:
        """Whether *folder*, or a folder below it, belongs to one of *wanted*."""
        if not set(wanted).isdisjoint(self.of(folder)):
            return True
        if not self._at:
            return False
        parts = self._parts(folder)
        return any(kinds and key[:len(parts)] == parts and not set(wanted).isdisjoint(kinds)
                   for key, kinds in self._at.items())

    def path(self, folder) -> Path:
        """Where a key of *folders* is on disk."""
        return self.base.joinpath(*folder.split("/"))

    def given(self, wanted) -> list:
        """The folders that were given to one of *wanted*, in path order."""
        return [path for path in map(self.path, sorted(self.folders))
                if not set(wanted).isdisjoint(self.of(path))]

    def others(self, title, kind) -> list:
        """The folders in the folder *title* of a title of the library *kind* that
        are not part of it: given to other libraries, or locations of their own."""
        return [folder for folder in [*self.folders, *self.inner]
                if self._below(folder, title) and folder != title and kind not in self.of(self.path(folder))]

    def feeds(self) -> list:
        """Every library this location has something for."""
        kinds = set(self.own).union(*(given or () for given in self._at.values()))
        return [slug for slug in SCANNABLE_SLUGS if slug in kinds]


# ---------------------------------------------------------------------------
# One title or a shelf full of them
# ---------------------------------------------------------------------------
_PART_RE = re.compile(
    r"(?:(?:vol(?:ume)?|band|bd|v|tome|chapter|kapitel|chap|ch|c|part|teil|arc|season|staffel|book|buch|heft"
    r"|issue)[\s._-]*)?#?\d{1,4}(?:[.-]\d{1,4})?(?:\s*[-–].*)?", re.I)


# What lies beside a film in its own folder.
_EXTRAS_RE = re.compile(
    r"(?:extras?|bonus|specials?|featurettes?|behind[\s._-]the[\s._-]scenes|making[\s._-]of|deleted[\s._-]scenes"
    r"|interviews?|scenes|shorts|trailers?|samples?|subs?|subtitles?|untertitel|covers?|artwork)", re.I)


def _named_kind(name) -> str:
    """The library a folder of this name is a shelf of, "" for any other name."""
    return next((kind for kind, words in _NAMED if words.search(name)), "")


def _media_exts(kind):
    return {KIND_VIDEO: VIDEO_EXTS, KIND_BOOK: BOOK_ALL_EXTS}.get(kind, COMIC_EXTS)


def _entries(folder):
    """(folders, file names) directly in *folder*, without hidden and system ones."""
    folders, files = [], []
    with os.scandir(folder) as listing:
        for entry in listing:
            if entry.name.startswith(".") or entry.name.lower() in _SYSTEM_FOLDERS:
                continue
            try:
                (folders if entry.is_dir() else files).append(entry.name)
            except OSError:
                continue            # a link that points to itself
    return folders, files


def media_folders(folder) -> list:
    """The names of the folders in *folder* somebody may keep media in."""
    return _entries(folder)[0]


def holds_one_title(folder, kind) -> bool:
    """Whether *folder* is one series or film, and not a shelf full of them. A
    shelf takes new titles, and a shelf of videos has to be a location."""
    from ..models.common.common import loose_title_key
    from .routes.library import _lib_dir_season, _lib_parse_episode
    if kind == KIND_BOOK:
        return False
    folder, exts = Path(folder), _media_exts(kind)
    own = loose_title_key(folder.name)
    try:
        folders, files = _entries(folder)
        media = [name for name in files if os.path.splitext(name)[1].lower() in exts]
        if kind == KIND_VIDEO:
            if any(_lib_parse_episode(name, folder.name) for name in media):
                return True
            parts = [name for name in folders if _lib_dir_season(name) is not None]
        else:
            parts = [name for name in folders if _PART_RE.fullmatch(name)]
        if parts and len(parts) * 2 >= len(folders):
            return True
        # The issues of a series lie side by side, films of a shelf as well.
        if media and (kind != KIND_VIDEO or len(media) == 1):
            if own and any(loose_title_key(name).startswith(own) for name in media):
                return True
            if not _named_kind(folder.name) and all(map(_EXTRAS_RE.fullmatch, folders)):
                return True
        # "One Piece/East Blue/One Piece 001": the files say what the folder is,
        # unless they are called like the folder they are in.
        said = [(loose_title_key(name), loose_title_key(below)) for name in folders[:5]
                for below in [next((n for n in _entries(folder / name)[1]
                                    if os.path.splitext(n)[1].lower() in exts), "")] if below]
        return bool(own and said) and all(
            below.startswith(own) and not (name and below.startswith(name)) for name, below in said)
    except OSError:
        logger.debug("[Library] Cannot look into %s", folder, exc_info=True)
    return False


# ---------------------------------------------------------------------------
# What is in a folder, for the dialog
# ---------------------------------------------------------------------------
_NAMED = (
    (KIND_MANGA, re.compile(r"\b(mangas?|manhwas?|manhuas?|webtoons?)\b", re.I)),
    (KIND_COMIC, re.compile(r"\b(comics?|marvel|dc)\b", re.I)),
    (KIND_BOOK, re.compile(r"\b(e-?books?|books?|b(?:ü|ue)cher|romane|novels?|calibre)\b", re.I)),
    (KIND_VIDEO, re.compile(r"\b(filme?|movies?|serien|series|animes?|tv|shows?)\b", re.I)),
)
_LOOK_LIMIT = 400


def look_inside(folder, deadline) -> dict:
    """A short look at *folder*: ``{"video": n, "comic": n, "book": n, "pdf": n,
    "more": bool, "folders": bool, "comic_file": path or ""}``. It ends at
    *deadline* (time.monotonic()) or after a few hundred entries ("more")."""
    found = {"video": 0, "comic": 0, "book": 0, "pdf": 0, "more": False, "folders": False, "comic_file": ""}
    queue, seen = [Path(folder)], 0
    while queue:
        current = queue.pop(0)
        try:
            folders, files = _entries(current)
        except OSError:
            continue
        for name in files:
            ext = os.path.splitext(name)[1].lower()
            if ext == ".pdf":
                found["pdf"] += 1
            elif ext in COMIC_ARCHIVE_EXTS:
                found["comic"] += 1
                found["comic_file"] = found["comic_file"] or str(current / name)
            elif ext in BOOK_ALL_EXTS:
                found["book"] += 1
            elif ext in VIDEO_EXTS:
                found["video"] += 1
        found["folders"] = found["folders"] or bool(folders)
        queue += [current / name for name in sorted(folders)]
        seen += len(files) + len(folders)
        if queue and (seen > _LOOK_LIMIT or time.monotonic() > deadline):
            found["more"] = True
            break
    return found


def suggest_kind(folder, found, kinds) -> str:
    """The library *folder* seems to belong to, or "" when that is what it is
    set to already or when nothing says it clearly. *found*: look_inside(),
    *kinds*: what the folder counts as now."""
    from .comics import comicinfo
    folder = Path(folder)
    named = _named_kind(folder.name)
    present = {kind for kind, count in (
        (KIND_VIDEO, found["video"]), (KIND_BOOK, found["book"]), (KIND_COMIC, found["comic"])) if count}
    if named == KIND_VIDEO:
        # As a folder of a video library it would be listed as one title.
        return named if found["folders"] and present <= {KIND_VIDEO} and (
            found["video"] and not holds_one_title(folder, named)) else ""
    if found["pdf"] and named in (KIND_BOOK, *COMIC_SHELF_SLUGS):
        present.add(KIND_BOOK if named == KIND_BOOK else KIND_COMIC)
    if len(present) != 1:
        return ""
    kind = present.pop()
    if kind == KIND_COMIC:
        shelves = set(COMIC_SHELF_SLUGS) & set(kinds)
        if named in COMIC_SHELF_SLUGS:
            kind = named
        elif len(shelves) == 2:
            return ""               # its files are sorted one by one, see comics/scanner.py
        else:
            manga = comicinfo.read(found["comic_file"]).get("manga") if found["comic_file"] else None
            kind = KIND_MANGA if manga else KIND_COMIC if manga is False or not shelves else ""
    elif named and named != kind:
        return ""
    # Set already, unless its files still count for two reading libraries or its
    # own name says what it is.
    unclear = (named or found["comic"] or found["pdf"]) and len(set(kinds) - {KIND_VIDEO}) > 1
    return kind if kind and (kind not in kinds or unclear) else ""
