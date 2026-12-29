"""Manga and book sources that third-party modules add.

A video source brings model classes (see ``providers.py``). A reading source is
a handful of plain functions: what the site has, which chapters a title has and
which images (or which finished file) one chapter consists of.
:func:`register_reading_source` turns them into what the rest of the app already
understands -- a :class:`~mediaforge.providers.Provider` for the title window,
the queue and Auto-Sync, a search source, home page rows -- all under the
module's own ``item_id``, so switching the module off or removing it takes
everything along as usual.

A title is addressed by its page on the site. The chapters of one language and
a single chapter are that page plus a fragment written here
(``#lang=en``, ``#lang=en&chapter=123&n=7.5``): every chapter has a URL of its
own, and opening it in a browser still leads to the title page.
"""

from __future__ import annotations

import os
import re
import threading
import time
import unicodedata
import zipfile
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Callable, Optional, Pattern
from urllib.parse import parse_qsl, urlencode, urlparse
from xml.etree import ElementTree as ET

import requests

from .config import DEFAULT_USER_AGENT
from .logger import get_logger
from .models.common.common import clean_title, download_progress
from .netguard import public_only
from .providers import (
    Provider, all_providers, normalize_url, register_provider, resolve_provider, unregister_provider)

logger = get_logger(__name__)

# What a source can offer -> its media type on the home page and in the search.
READING_KINDS = {"manga": "manga", "book": "books"}

_LANGUAGES = {
    "ar": "Arabic", "de": "German", "en": "English", "es": "Spanish",
    "es-la": "Spanish (LATAM)", "fr": "French", "id": "Indonesian",
    "it": "Italian", "ja": "Japanese", "ko": "Korean", "nl": "Dutch",
    "pl": "Polish", "pt": "Portuguese", "pt-br": "Portuguese (BR)",
    "ru": "Russian", "th": "Thai", "tr": "Turkish", "uk": "Ukrainian",
    "vi": "Vietnamese", "zh": "Chinese", "zh-hk": "Chinese (HK)",
}

# What a language code looks like. It ends up in file names.
_LANGUAGE = r"[a-z]{2,3}(?:-[a-z0-9]{2,8})?"

_PAGE_THREADS = 4
_PAGE_MAX_BYTES = 64 * 1024 * 1024
_IMAGE_EXTS = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
               "image/gif": ".gif", "image/avif": ".avif"}

_http = requests.Session()


@dataclass(frozen=True)
class ReadingSource:
    """One registered source, see :func:`register_reading_source`."""

    source_id: str
    label: str
    kind: str
    title_re: Pattern
    details: Callable
    chapters: Optional[Callable] = None
    pages: Optional[Callable] = None
    file: Optional[Callable] = None
    languages: tuple = ()
    headers: dict = field(default_factory=dict)


class _UrlForm:
    """Recognizes one of the three URL forms. Stands in for a compiled pattern
    in Provider, which only ever asks for fullmatch()."""

    def __init__(self, title_re, form):
        self._title_re = title_re
        self._form = form

    def fullmatch(self, url):
        page, _, fragment = url.partition("#")
        fields = dict(parse_qsl(fragment, keep_blank_values=True))
        form = "chapter" if "chapter" in fields else "section" if "lang" in fields else "title"
        return self._title_re.fullmatch(page) if form == self._form else None


def register_reading_source(item_id, source_id, label, *, kind, url_pattern, search,
                            details, chapters=None, pages=None, file=None, languages=(),
                            feed=None, headers=None, adult=False, color=None) -> None:
    """Add a manga or book source from a module's ``register(app)``.

    - ``item_id``: the id the module passed to ``register_thirdparty()``. One
      reading source per item.
    - ``source_id``: ``a-z 0-9 _ -``; the id in the search, the filters and the
      Sources settings tab.
    - ``label``: the site's name as the user reads it.
    - ``kind``: ``"manga"`` or ``"book"`` -- which shelf, home page row and type
      filter the titles belong to.
    - ``url_pattern``: regular expression for the address of a title page.
    - ``search(keyword) -> [card]`` and ``feed={"new": fn, "popular": fn}`` with
      ``fn() -> [card]``: cards are ``{"title", "url", "poster_url", "genre", "fsk"}``;
      ``url`` must match ``url_pattern``. See ``home_feed.py`` for ``fsk``.
    - ``details(url) -> dict``: ``title`` (required), ``poster_url``,
      ``description``, ``genres``, ``year``, ``authors``, ``artists``,
      ``languages`` (codes such as ``"en"``, ``"pt-br"``; default ``["en"]``),
      ``fsk`` (age rating; without one an account with an age limit is refused),
      ``rtl`` (True: read right to left, False: left to right, missing: unknown)
      and ``strip`` (True: one long vertical strip).
    - ``chapters(url, language) -> [dict]``: ``id`` (required), ``number``
      (``7``, ``"7.5"``), ``title``, ``volume``; any order. Without it the title
      is one single piece.
    - ``pages(chapter) -> [image url]`` in reading order; MediaForge packs them
      into a CBZ with ComicInfo.xml and can show them without a download. *Or*
      ``file(chapter) -> {"url", "ext"}`` for a finished EPUB/PDF. ``chapter`` is
      the module's own dict plus ``title_url`` and ``language``.
    - ``languages``: the codes the site has chapters in. The user picks from
      them which ones to see (Settings -> Sources); the title window goes by
      that itself, ``search`` and ``feed`` have to, with
      :func:`shown_languages`. Missing: every language MediaForge knows.
    - ``headers``: sent with every image and file request (e.g. ``Referer``).
    - ``adult``: 18+, see ``search.register_search_source``.
    - ``color``: hex color of the source's dot on the home page.

    The functions run on worker and request threads, may do network work and may
    raise; their answers are kept for a few minutes. Posters need their hosts
    registered with ``register_image_hosts()``.
    """
    from .home_feed import register_home_feed_source, unregister_home_feed_source
    from .search import register_search_source, unregister_search_source

    if kind not in READING_KINDS:
        raise ValueError("register_reading_source: kind must be one of %s" % (tuple(READING_KINDS),))
    if (pages is None) == (file is None):
        raise ValueError("register_reading_source: pass either pages or file")
    for name, fn in (("details", details), ("chapters", chapters), ("pages", pages), ("file", file)):
        if fn is not None and not callable(fn):
            raise ValueError("register_reading_source: %s must be callable" % name)

    title_re = re.compile(url_pattern)
    source = ReadingSource(source_id=source_id, label=str(label or source_id), kind=kind,
                           title_re=title_re, details=details, chapters=chapters, pages=pages,
                           file=file, languages=tuple(languages or _LANGUAGES), headers=dict(headers or {}))
    media_type = "adult" if adult else READING_KINDS[kind]
    try:
        register_provider(item_id, Provider(
            name=source.label,
            series_pattern=_UrlForm(title_re, "title"),
            season_pattern=_UrlForm(title_re, "section"),
            episode_pattern=_UrlForm(title_re, "chapter"),
            series_cls=ReadingTitle, season_cls=ReadingSection, episode_cls=ReadingChapter,
            reading=source,
        ))
        register_search_source(item_id, source_id, search, label=source.label, adult=adult,
                               media_types=(READING_KINDS[kind],))
        if feed:
            register_home_feed_source(item_id, source_id, source.label, feed,
                                      media_type=media_type, color=color)
    except Exception:
        # Half a source would sit in some lists and be missing in others.
        unregister_provider(item_id)
        unregister_search_source(item_id)
        unregister_home_feed_source(item_id)
        raise


def reading_source_for(url) -> Optional[ReadingSource]:
    """The manga or book source *url* belongs to, or None for everything else."""
    try:
        return resolve_provider(url).reading if url else None
    except ValueError:
        return None


def reading_sources() -> dict:
    """Every registered manga and book source by its ``source_id``."""
    return {p.reading.source_id: p.reading for p in all_providers() if p.reading}


def languages_setting(source_id) -> str:
    """Name of the setting behind :func:`shown_languages`: codes with commas."""
    return "source_languages_" + source_id


def shown_languages(source_id) -> list:
    """The language codes the user wants to see of a source, [] for all."""
    from .web.db import get_setting
    source = reading_sources().get(source_id)
    chosen = str(get_setting(languages_setting(source_id), "") or "").split(",")
    return [code for code in source.languages if code in chosen] if source else []


def is_chapter_url(url) -> bool:
    """Whether *url* has the form of a chapter's, its module may be gone."""
    fields = dict(parse_qsl(str(url or "").partition("#")[2], keep_blank_values=True))
    return "chapter" in fields and "lang" in fields


def chapter_number(url) -> str:
    """The chapter number a chapter URL carries, "" for every other URL."""
    return dict(parse_qsl(str(url).partition("#")[2])).get("n", "") if is_chapter_url(url) else ""


def language_label(code) -> str:
    return _LANGUAGES.get(code, str(code).upper())


# ---------------------------------------------------------------------------
# What a source answered, kept for a few minutes
# ---------------------------------------------------------------------------
_MEMO_SECONDS = 300
_memo: dict = {}
_memo_lock = threading.Lock()


def _memoized(key, produce):
    """``produce()``, remembered for a few minutes. Callers that arrive while it
    runs wait for that one run -- the reader asks for several pages at once."""
    now = time.monotonic()
    with _memo_lock:
        for old in [k for k, (until, _f) in _memo.items() if until <= now]:
            del _memo[old]
        hit = _memo.get(key)
        if hit is None:
            future = Future()
            _memo[key] = (now + _MEMO_SECONDS, future)
    if hit is not None:
        return hit[1].result(timeout=120)
    try:
        value = produce()
    except BaseException as exc:
        with _memo_lock:
            _memo.pop(key, None)
        future.set_exception(exc)
        raise
    future.set_result(value)
    return value


# ---------------------------------------------------------------------------
# The three model classes of a reading source
# ---------------------------------------------------------------------------
def _split(url):
    """(source, title page URL, fragment fields) of any URL of a reading source."""
    url = normalize_url(str(url or ""))
    source = resolve_provider(url).reading
    if source is None:
        raise ValueError(f"Not a manga or book source: {url}")
    page, _, fragment = url.partition("#")
    return source, page, dict(parse_qsl(fragment, keep_blank_values=True))


def _names(value) -> list:
    values = [value] if isinstance(value, str) else (value or [])
    return list(dict.fromkeys(str(v).strip() for v in values if str(v or "").strip()))


_NUMBER = r"\d+(?:\.\d+)?"
# 12, 7.5, 5a, 12-13
_CHAPTER_NUMBER = rf"{_NUMBER}(?:-{_NUMBER})?[a-uw-z]?"


def _number_text(value) -> str:
    """12.0 -> "12", "012.50" -> "12.5", "05A" -> "5a", None -> ""."""
    text = str("" if value is None else value).strip().lower()
    return re.sub(_NUMBER, lambda m: format(Decimal(m.group()).normalize(), "f"), text)


def safe_name(value, length=80, size=150) -> str:
    """A title as a folder or file name on every platform. Windows has room for
    260 characters in a whole path, Linux for 255 bytes in one name."""
    name = clean_title(value).encode("utf-8", "ignore").decode()
    name = re.sub(r"[\x00-\x1f\s]+", " ", name).strip(" .")
    cut = name[:length].encode()[:size].decode("utf-8", "ignore")
    if cut != name:
        # Two titles with the same beginning are still two titles.
        name = f"{cut.strip(' .')}~{zlib.crc32(name.encode()) & 0xffff:04x}"
    if re.fullmatch(r"con|prn|aux|nul|com\d|lpt\d", name, re.IGNORECASE):
        name += "_"     # device names on Windows
    return name or "Untitled"


class ReadingTitle:
    """series_cls: one manga or one book."""

    def __init__(self, url, **_):
        self.source, self.url, _fields = _split(url)

    @cached_property
    def _details(self) -> dict:
        details = dict(_memoized(("details", self.url), lambda: self.source.details(self.url)) or {})
        if not str(details.get("title") or "").strip():
            raise LookupError(f"{self.source.label}: title not found")
        return details

    @property
    def title(self) -> str:
        return str(self._details["title"]).strip()

    @property
    def title_cleaned(self) -> str:
        return safe_name(self.title)

    @property
    def folder_title(self) -> str:
        """What its folder inside a library location is called: one per manga;
        books are filed by author, where the book scanner reads the author from.
        "" = no folder."""
        if self.source.kind == "manga":
            return self.title
        return self.authors[0] if self.authors else ""

    @property
    def description(self) -> str:
        return str(self._details.get("description") or "")

    @property
    def poster_url(self) -> str:
        return str(self._details.get("poster_url") or "")

    @property
    def release_year(self) -> str:
        return str(self._details.get("year") or "")

    @property
    def genres(self) -> list:
        return _names(self._details.get("genres"))

    @property
    def authors(self) -> list:
        return _names(self._details.get("authors"))

    @property
    def artists(self) -> list:
        return _names(self._details.get("artists"))

    @property
    def rtl(self) -> Optional[bool]:
        value = self._details.get("rtl")
        return None if value is None else bool(value)

    @property
    def strip(self) -> bool:
        return bool(self._details.get("strip"))

    @property
    def fsk(self):
        return self._details.get("fsk")

    @cached_property
    def languages(self) -> list:
        codes = [code.lower() for code in _names(self._details.get("languages"))]
        return [code for code in codes if re.fullmatch(_LANGUAGE, code)] or ["en"]

    @cached_property
    def seasons(self) -> list:
        return [ReadingSection(f"{self.url}#{urlencode({'lang': code})}", series=self)
                for code in self.languages]


class ReadingSection:
    """season_cls: the chapters of a title in one language."""

    are_movies = False

    def __init__(self, url, series=None, **_):
        self.source, page, fields = _split(url)
        self.url = url
        self.language = fields.get("lang", "")
        if not re.fullmatch(_LANGUAGE, self.language):
            raise ValueError(f"{self.source.label}: unknown language")
        self.series = series or ReadingTitle(page)

    @property
    def label(self) -> str:
        return language_label(self.language)

    @property
    def season_number(self) -> int:
        languages = self.series.languages
        return languages.index(self.language) + 1 if self.language in languages else 0

    @property
    def entries(self) -> list:
        """The module's chapter dicts, lowest number first."""
        page = self.series.url
        return _memoized(("chapters", page, self.language), lambda: self._load(page))

    @cached_property
    def episodes(self) -> list:
        return [ReadingChapter(self.chapter_url(entry), section=self, entry=entry)
                for entry in self.entries]

    def chapter_url(self, entry) -> str:
        # "n" for a chapter, "v" for a volume: the queue names it from the URL.
        return "%s#%s" % (self.series.url, urlencode(
            {"lang": self.language, "chapter": entry["id"],
             "n" if self.source.kind == "manga" else "v": entry["number"]}))

    @property
    def episode_count(self) -> int:
        return len(self.entries)

    def _load(self, page) -> list:
        listed = self.source.chapters(page, self.language) if self.source.chapters else [{"id": ""}]
        numbered, others, names = {}, [], set()
        for raw in listed or []:
            number, title = _number_text(raw.get("number")), str(raw.get("title") or "").strip()
            entry = {**raw, "id": str(raw.get("id") if raw.get("id") is not None else ""),
                     "number": number, "title": title}
            if re.fullmatch(_CHAPTER_NUMBER, number):
                # The same number twice is another upload of the same chapter.
                # shortcut: a site that restarts its numbering per volume would
                # need the volume in here and in the file name.
                numbered.setdefault(number, entry)
                continue
            # An extra: its title names the file, so there can be only one of it.
            title = " ".join(part for part in (number and str(raw["number"]).strip(), title) if part)
            if self.source.chapters:
                name = safe_name(title or "Oneshot").casefold()
                if name in names:
                    title = f"{title or 'Oneshot'} ({entry['id']})"
                names.add(name)
            others.append({**entry, "number": "", "title": title})
        return sorted(numbered.values(), key=lambda entry: (
            Decimal(re.match(_NUMBER, entry["number"]).group()), entry["number"])) + others


# "Chapter 012.5", "Ch.12v2", "c012", "Kapitel 12-13", "#12" -- and the "[de]"
# at the end that download() writes for every language but English.
_CHAPTER_IN_NAME_RE = re.compile(
    r"((?:^|[\s._\-(\[])(?:chapter|chap|ch|kapitel|kap|c|#)[\s._\-]*)"
    rf"({_CHAPTER_NUMBER})(?:v\d+)?(?![a-z0-9])", re.IGNORECASE)
_LANGUAGE_IN_NAME_RE = re.compile(rf"\[({_LANGUAGE})\]\s*$", re.IGNORECASE)


def files_in(folder, title) -> dict:
    """The comic or book files directly in *folder*, a folder of *title*:
    {name: path}, and {(chapter number, language): path} for what the name of a
    manga file says, whichever tool wrote it."""
    from .web.media_types import BOOK_ALL_EXTS, COMIC_EXTS
    manga = title.source.kind == "manga"
    found, numbers = {}, {}
    try:
        for entry in os.scandir(folder):
            stem, ext = os.path.splitext(entry.name)
            if ext.lower() not in (COMIC_EXTS if manga else BOOK_ALL_EXTS) or not entry.is_file():
                continue
            found[stem.casefold()] = Path(entry.path)
            # "Room #1 - Chapter 5" is chapter 5: the title does not count.
            for name in (os.path.basename(folder), title.title_cleaned):
                if stem.casefold().startswith(name.casefold()):
                    stem = stem[len(name):]
                    break
            chapter = _CHAPTER_IN_NAME_RE.search(stem) if manga else None
            if chapter:
                language = _LANGUAGE_IN_NAME_RE.search(stem)
                numbers.setdefault((_number_text(chapter.group(2)),
                                    language.group(1).lower() if language else "en"), Path(entry.path))
    except OSError:
        pass
    return {**numbers, **found}


def _folder_key(name) -> str:
    """Letters and digits, and "!", the one sign that tells titles apart."""
    return re.sub(r"[^\w!]|_", "", unicodedata.normalize("NFKC", name).casefold())


def existing_folder(root, title) -> Optional[Path]:
    """The folder of *root* that holds *title*, also if another tool spelled it
    a little differently or added the year."""
    name, similar = safe_name(title), None
    keys = {_folder_key(name), _folder_key(clean_title(title))} - {""}
    try:
        for entry in os.scandir(root):
            if entry.name == name:
                if entry.is_dir():
                    return Path(entry.path)
            elif similar is None and keys & {
                    _folder_key(entry.name),
                    _folder_key(re.sub(r"\((?:19|20)\d\d\)$", "", entry.name))} and entry.is_dir():
                similar = Path(entry.path)
    except OSError:
        pass
    return similar


class ReadingChapter:
    """episode_cls: one manga chapter, one volume or one whole book."""

    def __init__(self, url, selected_path=None, section=None, entry=None, **_):
        self.url = url
        self.selected_path = selected_path
        self._episode_path = None
        if section is None:
            self.source, page, fields = _split(url)
            section = ReadingSection(f"{page}#{urlencode({'lang': fields.get('lang', '')})}")
            # By its number if the id is gone: another upload took its place.
            number = fields.get("n") or fields.get("v")
            entry = (next((e for e in section.entries if e["id"] == fields.get("chapter")), None)
                     or next((e for e in section.entries if number and e["number"] == number), None))
            if entry is None:
                raise LookupError(f"{self.source.label} no longer lists this chapter")
        self.source = section.source
        self.season = section
        self.entry = entry

    @property
    def series(self) -> ReadingTitle:
        return self.season.series

    @property
    def episode_number(self) -> str:
        return self.entry["number"]

    @property
    def title_en(self) -> str:
        return self.entry["title"]

    title_de = title_en

    @property
    def stem(self) -> str:
        """The file name without its extension."""
        title, number, language = self.series.title_cleaned, self.entry["number"], self.season.language
        width = 3 if self.source.kind == "manga" else 2
        padded = re.sub(r"^\d+", lambda m: m.group().zfill(width), number)
        tag = f" [{language}]" if language != "en" else ""
        if self.source.kind == "manga":
            what = f"Chapter {padded}"
            if not number:
                # "Chapter 5 omake" must not read as chapter 5, see files_in().
                what = _CHAPTER_IN_NAME_RE.sub(r"\1(\2)", safe_name(self.entry["title"] or "Oneshot", 60, 70))
            return f"{title} - {what}{tag}"
        # " - " would read as "title - author" to the book scanner.
        name = f"{title} {padded}" if number else safe_name(self.entry["title"] or title)
        return name.replace(" - ", " – ") + (tag if len(self.series.languages) > 1 else "")

    @property
    def file_number_candidates(self) -> tuple:
        """What it may be called in the answer of :func:`files_in`. The name is
        the one Auto-Sync asks every episode for."""
        number = (self.entry["number"], self.season.language)
        return (self.stem.casefold(),) + ((number,) if self.entry["number"] else ())

    def find_in(self, files):
        """Its entry in a dict with the keys of :func:`files_in`, or None."""
        return next((files[key] for key in self.file_number_candidates if key in files), None)

    @cached_property
    def page_urls(self) -> list:
        def load():
            urls = [str(url).strip() for url in self.source.pages(self._for_module()) or []]
            if not urls:
                raise LookupError(f"{self.source.label}: this chapter has no pages")
            return urls
        return _memoized(("pages", self.url), load)

    def _for_module(self) -> dict:
        return {**self.entry, "title_url": self.series.url, "language": self.season.language}

    def download(self, cancel_event=None) -> bool:
        """Store the chapter below ``selected_path``. False: it is already there."""
        name = self.series.folder_title
        root = Path(self.selected_path)
        folder = (existing_folder(root, name) or root / safe_name(name)) if name else root
        present = self.find_in(files_in(folder, self.series))
        if present is not None:
            self._episode_path = present
            return False
        folder.mkdir(parents=True, exist_ok=True)
        if self.source.pages:
            target, write = folder / (self.stem + ".cbz"), self._write_cbz
        else:
            target, write = self._file_target(folder)
        part = target.with_name(target.name + ".part")
        try:
            with download_progress() as progress:
                write(part, cancel_event, progress)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
        self._episode_path = target
        return True

    def _write_cbz(self, part, cancel_event, progress):
        urls = self.page_urls
        with zipfile.ZipFile(part, "w", zipfile.ZIP_STORED) as archive, \
                ThreadPoolExecutor(_PAGE_THREADS, thread_name_prefix="reading-page") as pool:
            archive.writestr("ComicInfo.xml", self.comicinfo(len(urls)))
            # In portions: a long chapter does not fit into memory as a whole.
            for start in range(0, len(urls), _PAGE_THREADS * 2):
                batch = urls[start:start + _PAGE_THREADS * 2]
                pages = pool.map(lambda url: fetch_page(self.source, url, cancel_event), batch)
                for number, (data, media_type) in enumerate(pages, start + 1):
                    archive.writestr(f"{number:04d}{_IMAGE_EXTS[media_type]}", data)
                    progress(number, len(urls))

    def _file_target(self, folder):
        from .web.media_types import BOOK_EXTS
        spec = self.source.file(self._for_module()) or {}
        url = str(spec.get("url") or "")
        ext = "." + str(spec.get("ext") or Path(urlparse(url).path).suffix).lower().lstrip(".")
        if not url or ext not in BOOK_EXTS:
            raise LookupError(f"{self.source.label}: no readable file for this title ({ext})")

        def write(part, cancel_event, progress):
            with _open(self.source, url) as response, open(part, "wb") as out:
                total, done = int(response.headers.get("Content-Length") or 0), 0
                for chunk in response.iter_content(256 * 1024):
                    _check_cancelled(cancel_event)
                    if not done and chunk.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
                        raise ValueError(f"{self.source.label} sent a web page instead of the file")
                    out.write(chunk)
                    done += len(chunk)
                    progress(done, max(total, done))
            if not done or done < total:
                raise ConnectionError("the download ended early")
        return folder / (self.stem + ext), write

    def comicinfo(self, page_count) -> bytes:
        """ComicInfo.xml, what the library and every other comic reader go by."""
        title = self.series
        root = ET.Element("ComicInfo")
        for tag, value in (
            ("Title", self.entry["title"]),
            ("Series", title.title),
            ("Number", self.entry["number"]),
            ("Volume", self.entry.get("volume")),
            ("Summary", title.description),
            ("Year", title.release_year if title.release_year.isdigit() else ""),
            ("Writer", ", ".join(title.authors)),
            ("Penciller", ", ".join(title.artists or title.authors)),
            ("Genre", ", ".join(title.genres)),
            ("Web", title.url),
            ("PageCount", page_count),
            ("LanguageISO", self.season.language),
            ("Format", "Web Comic" if title.strip else ""),
            ("Manga", {True: "YesAndRightToLeft", False: "No"}.get(title.rtl, "")),
        ):
            # Control characters are not allowed in XML at all, not even escaped.
            text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str("" if value is None else value)).strip()
            if text:
                ET.SubElement(root, tag).text = text
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def _check_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("Download cancelled")


def _open(source, url):
    """A streamed GET with the source's headers. The address comes from a
    module, i.e. from a website: public addresses only."""
    if not url.lower().startswith(("https://", "http://")):
        raise ValueError(f"{source.label}: not a web address: {url[:80]}")
    with public_only():
        response = _http.get(url, headers={"User-Agent": DEFAULT_USER_AGENT, **source.headers},
                             timeout=30, stream=True)
    try:
        response.raise_for_status()
    except Exception:
        response.close()
        raise
    return response


def _image_type(data) -> Optional[str]:
    """The media type an image's first bytes state; None if it is no image."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    return None


def fetch_page(source, url, cancel_event=None, attempts=3):
    """(bytes, media type) of one page image."""
    for attempt in range(1, attempts + 1):
        _check_cancelled(cancel_event)
        try:
            data = bytearray()
            with _open(source, url) as response:
                for chunk in response.iter_content(256 * 1024):
                    data += chunk
                    if len(data) > _PAGE_MAX_BYTES:
                        raise ValueError("the image is too large")
            media_type = _image_type(data)
            if media_type is None:
                raise ValueError(f"{source.label} did not answer with an image")
            return bytes(data), media_type
        except Exception:
            if attempt == attempts:
                raise
            time.sleep(0.8 * attempt)
