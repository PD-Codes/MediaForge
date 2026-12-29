"""Finding books on disk.

The video scanner in ``routes/library.py`` is positional: a directory directly
under the library root is a title, and a file only counts if its *name* carries
an ``SxxExx`` marker. Neither assumption survives contact with a book library.
In a Calibre layout the top-level directory is the **author**, the book sits one
level further down in ``Title (id)/``, and no filename anywhere matches an
episode pattern -- run the video scanner over ``X:\\_Calibre`` and it finds
exactly nothing.

So books get their own pass, and it is driven by the file extension rather than
by the shape of the tree:

    for every file under <base>, at any depth:
        if its extension is a book format -> candidate

Where the file sits then only *informs* the metadata (an ``metadata.opf`` next
to it, a parent folder that looks like an author name); it never decides whether
the file counts. That is what lets a book that exists both loose in the library
root and inside a Calibre folder merge into one entry -- see
:func:`identity.merge_groups`.
"""
from __future__ import annotations

import os
from pathlib import Path

from ...logger import get_logger
from ..media_kinds import KIND_BOOK
from ..media_types import (
    BOOK_ALL_EXTS,
    BOOK_CONVERTIBLE_EXTS,
    BOOK_EXTS,
    BOOK_SIDECAR_NAMES,
    book_format_sort_key,
)
from . import calibre_db
from .identity import (
    clean_title,
    extract_year,
    looks_like_author_folder,
    merge_groups,
    normalize,
    split_filename,
    split_series,
)
from .opf import parse_opf

logger = get_logger(__name__)

# Raise whenever the shape or content of a book entry changes. The API compares
# it against what is in the library cache and re-reads a location whose books
# were produced by an older scanner -- without it, a fix to (say) how Calibre's
# HTML descriptions are flattened only reaches books scanned AFTER the update,
# and every existing shelf keeps showing the bug with nothing on disk changed
# to trigger a rescan.
BOOKS_FORMAT_VERSION = 4   # v4: DRM-protected files marked as unreadable

# A runaway walk is worse than an incomplete one: the scan holds a lock the
# whole library shares. 200k book files is far beyond any real collection.
_MAX_BOOK_FILES = 200_000

# Directories never worth descending into.
_SKIP_DIRS = frozenset(
    {".calibre", ".caltrash", "__pycache__", ".git", ".svn", "$recycle.bin", "_to_delete"}
)

_COVER_NAMES = ("cover.jpg", "cover.jpeg", "cover.png")

_DESCRIPTION_LIMIT = 1200


def _is_book_file(name: str) -> bool:
    lowered = name.lower()
    if lowered.startswith(".") or lowered.startswith(".temp_"):
        return False
    if lowered.endswith(".part") or ".part" in lowered:
        return False
    if lowered in BOOK_SIDECAR_NAMES:
        return False
    return os.path.splitext(lowered)[1] in BOOK_ALL_EXTS


def _walk_book_files(base: Path, folders=None):
    """Yield ``(Path, os.stat_result)`` for every book file under ``base``.

    Hand-rolled on ``os.scandir`` rather than ``Path.rglob`` because the stat
    result comes free with the directory entry here -- over a network share
    that is the difference between one syscall per file and three.
    """
    stack = [base]
    seen_dirs: set = set()
    count = 0
    while stack:
        current = stack.pop()
        try:
            # Resolving guards against a symlink loop walking forever.
            real = current.resolve()
            if real in seen_dirs:
                continue
            seen_dirs.add(real)
            entries = list(os.scandir(current))
        except (OSError, ValueError):
            continue
        wanted = folders is None or KIND_BOOK in folders.of(current)
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() in _SKIP_DIRS or entry.name.startswith("."):
                        continue
                    if folders is None or folders.reaches(entry.path, (KIND_BOOK,)):
                        stack.append(Path(entry.path))
                elif wanted and entry.is_file(follow_symlinks=False) and _is_book_file(entry.name):
                    count += 1
                    if count > _MAX_BOOK_FILES:
                        logger.warning(
                            "[Books] Stopped after %s files under %s", _MAX_BOOK_FILES, base
                        )
                        return
                    yield Path(entry.path), entry.stat()
            except OSError:
                continue


def _folder_cover(folder: Path) -> str:
    for name in _COVER_NAMES:
        candidate = folder / name
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def _candidate_for(path: Path, stat_result, opf_cache: dict, base: Path = None) -> dict:
    """Build one pre-merge candidate from a single file.

    *base* is the library root. It matters for exactly one decision: a file
    lying loose in the root has no author folder above it, and using the root's
    own name would file every such book under an "author" called after the
    drive or folder the library happens to live in.
    """
    folder = path.parent
    if folder not in opf_cache:
        opf_path = folder / "metadata.opf"
        try:
            opf_cache[folder] = parse_opf(opf_path) if opf_path.is_file() else {}
        except OSError:
            opf_cache[folder] = {}
    opf = opf_cache[folder]

    file_title, file_author = split_filename(path.stem)

    title = opf.get("title") or file_title or path.stem
    authors = list(opf.get("authors") or [])
    if not authors and file_author:
        authors = [file_author]
    is_root = base is not None and folder == base
    if not authors and not is_root and looks_like_author_folder(folder.name):
        authors = [folder.name]

    series = opf.get("series") or ""
    series_index = opf.get("series_index")
    if not series:
        series, series_index = split_series(title)

    # A trailing "(2019)" is the one part of a bracketed group worth keeping.
    # clean_title() deletes EVERY bracketed group -- right for "(GER)(KAZE)",
    # wrong for the only date many downloads carry -- so the year has to come
    # out of the RAW title. Running extract_year() on the cleaned one, which is
    # what this did at first, finds nothing: the brackets it looks for are
    # already gone by then.
    _raw_without_year, file_year = extract_year(title)
    display_title = clean_title(_raw_without_year or title)

    return {
        "path": str(path),
        "ext": path.suffix.lower(),
        "size": int(getattr(stat_result, "st_size", 0) or 0),
        "mtime": float(getattr(stat_result, "st_mtime", 0) or 0),
        "folder": str(folder),
        "title": display_title or clean_title(title),
        "file_year": file_year,
        "authors": authors,
        "series": series,
        "series_index": series_index,
        "opf": opf,
    }


def _first_file_year(bucket: list) -> str:
    """The first year read out of a filename in this bucket, as a string."""
    for cand in bucket:
        year = cand.get("file_year")
        if year:
            return str(year)
    return ""


def _pick(bucket: list, key: str, default=None):
    """First non-empty value of ``key`` across a bucket's OPF payloads."""
    for cand in bucket:
        value = (cand.get("opf") or {}).get(key)
        if value not in (None, "", [], {}):
            return value
    return default


def _is_drm(cand: dict) -> bool:
    """Whether one scanned MOBI-family file is encrypted.

    Only the formats that have a PalmDB header are asked -- an EPUB or PDF
    never is. Any failure reads as "not protected", so a file this cannot
    inspect stays listed exactly as before.
    """
    if cand.get("ext") not in BOOK_CONVERTIBLE_EXTS:
        return False
    try:
        from .convert import is_drm_protected
        return is_drm_protected(Path(cand["path"]))
    except Exception:
        return False


def _build_book(bucket: list, cover_by_folder: dict, catalogue: dict) -> dict:
    """Turn one merged bucket of files into the book entry the API returns."""
    # The longest title wins: Calibre truncates the filename it writes, so the
    # OPF-derived title of one member is regularly the complete one.
    titles = sorted((c.get("title") or "" for c in bucket), key=len, reverse=True)
    title = titles[0] if titles else ""

    authors: list = []
    for cand in bucket:
        for author in cand.get("authors") or []:
            if author and author not in authors:
                authors.append(author)

    series = ""
    series_index = None
    for cand in bucket:
        if cand.get("series"):
            series = cand["series"]
            series_index = cand.get("series_index")
            break

    record = calibre_db.lookup(catalogue, title, authors[0] if authors else "")
    if record:
        # The catalogue is authoritative for the fields the OPF often omits,
        # but it never overrides a title/author we already resolved from the
        # file itself -- that is what the user sees on disk.
        series = series or record.get("series") or ""
        if series_index is None:
            series_index = record.get("series_index")
        for author in record.get("authors") or []:
            if author not in authors:
                authors.append(author)

    formats = []
    seen_paths: set = set()
    for cand in sorted(bucket, key=lambda c: book_format_sort_key(c["ext"])):
        if cand["path"] in seen_paths:
            continue
        seen_paths.add(cand["path"])
        # A DRM-protected Kindle file is listed like .kfx is: as a format that
        # exists but cannot be opened. Deciding it here rather than at open
        # time is what lets the shelf say so without a conversion attempt --
        # it costs one ~100-byte header read per MOBI-family file, and the
        # answer is cached in the scan (hence BOOKS_FORMAT_VERSION 4).
        drm = _is_drm(cand)
        formats.append(
            {
                "ext": cand["ext"].lstrip("."),
                "path": cand["path"],
                "size": cand["size"],
                "mtime": cand["mtime"],
                "readable": cand["ext"] in BOOK_EXTS and not drm,
                "drm": drm,
            }
        )

    cover = ""
    for cand in bucket:
        candidate = cover_by_folder.get(cand["folder"])
        if candidate:
            cover = candidate
            break

    description = _pick(bucket, "description") or record.get("description") or ""
    tags = _pick(bucket, "tags") or record.get("tags") or []

    return {
        "key": "{}|{}".format(normalize(title), normalize(authors[0] if authors else "")),
        "title": title,
        "sort_title": normalize(title),
        "authors": authors[:8],
        "series": series,
        "series_index": series_index,
        "language": _pick(bucket, "language", ""),
        "isbn": _pick(bucket, "isbn") or record.get("isbn") or "",
        # Real metadata first; the filename's year is the fallback, so a
        # shelf sorted or filtered by date is not empty for everything that
        # was downloaded rather than imported.
        "published": (_pick(bucket, "published") or record.get("published")
                      or _first_file_year(bucket) or ""),
        "publisher": _pick(bucket, "publisher", ""),
        "rating": _pick(bucket, "rating"),
        "description": (description or "")[:_DESCRIPTION_LIMIT],
        "tags": list(tags)[:20],
        "cover_path": cover,
        "formats": formats,
        "total_size": sum(f["size"] for f in formats),
        "added_at": max((f["mtime"] for f in formats), default=0.0),
        "media_kind": "book",
        "meta_state": "local",
    }


def scan_books(base, folders=None) -> list:
    """Scan one library location for books. *folders*
    (library_folders.FolderKinds) says which folders hold any.

    Reads the filesystem plus, where present, ``metadata.opf`` and the Calibre
    ``metadata.db``. It deliberately does **not** open any EPUB/MOBI/PDF: those
    cost tens of milliseconds each and would make the first scan of a large
    library unbearable. Embedded metadata and cover extraction happen later, in
    a background pass, exactly as ffprobe results do for video.
    """
    base = Path(base)
    try:
        if not base.is_dir():
            return []
    except OSError:
        return []

    files = list(_walk_book_files(base, folders))
    if not files:
        return []

    # One cover per folder, and only when that folder holds a single book --
    # otherwise a stray cover.jpg in a dump directory would be handed to every
    # book in it.
    books_per_folder: dict = {}
    for path, _stat in files:
        books_per_folder[str(path.parent)] = books_per_folder.get(str(path.parent), 0) + 1
    cover_by_folder: dict = {}
    for folder, count in books_per_folder.items():
        if count == 1:
            found = _folder_cover(Path(folder))
            if found:
                cover_by_folder[folder] = found

    catalogue: dict = {}
    for root in dict.fromkeys([base, *(folders.given((KIND_BOOK,)) if folders else ())]):
        for title, records in calibre_db.load_catalogue(root / "metadata.db").items():
            catalogue.setdefault(title, []).extend(records)

    opf_cache: dict = {}
    candidates = [_candidate_for(path, st, opf_cache, base) for path, st in files]
    buckets = merge_groups(candidates)
    books = [_build_book(b, cover_by_folder, catalogue) for b in buckets]
    books.sort(key=lambda b: (b["sort_title"], b["title"].lower()))

    logger.info(
        "[Books] %s files -> %s books under %s", len(files), len(books), base
    )
    return books
