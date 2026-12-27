"""Reading a chapter of a manga source without downloading it.

The browser never talks to the source itself: it names a chapter and a page
number, the address of the image comes from the module that owns the source.
"""

from flask import Response, jsonify, request, session

from ...logger import get_logger
from ...reading_sources import ReadingChapter, fetch_page, reading_source_for
from ..age_gate import refuse_reading, refuse_source
from ..notifications import tr
from .image_proxy import _harden_image_response

logger = get_logger(__name__)


def chapter_label(chapter, lang) -> str:
    """"Kapitel 7.5" / "Chapter 7.5", plus the chapter's own title if it has one."""
    number = chapter.episode_number
    label = tr(lang, "Kapitel ", "Chapter ") + number if number else ""
    return " – ".join(part for part in (label, chapter.title_en) if part) or chapter.series.title


def _requested_chapter():
    """(chapter, None) or (None, the answer to send instead)."""
    url = request.args.get("url", "").strip()
    source = reading_source_for(url)
    if source is None or source.pages is None:
        return None, (jsonify({"ok": False, "error": "unknown chapter"}), 404)
    refused = refuse_source(url)
    if refused:
        return None, refused
    try:
        chapter = ReadingChapter(url)
        refused = refuse_reading(chapter.series)
        return (None, refused) if refused else (chapter, None)
    except Exception as exc:
        return None, _source_failed(source, exc)


def _source_failed(source, exc):
    # A warning, never an error: a site being down is no crash of this app.
    logger.warning("[Reading] %s: %s", source.label, exc)
    return jsonify({"ok": False, "error": f"{source.label}: {exc}"[:300]}), 502


def register_reading_source_routes(app):
    @app.route("/api/reading-source/pages")
    def api_reading_source_pages():
        """GET ?url=<chapter url>: what the reader needs to show the chapter."""
        chapter, refused = _requested_chapter()
        if refused:
            return refused
        lang = session.get("ui_language", "en")
        title, section = chapter.series, chapter.season
        try:
            count = len(chapter.page_urls)
            entries = section.entries
            name = title.title
        except Exception as exc:
            return _source_failed(chapter.source, exc)
        position = entries.index(chapter.entry)

        def neighbor(index):
            if not 0 <= index < len(entries):
                return None
            other = ReadingChapter(section.chapter_url(entries[index]), section=section, entry=entries[index])
            return {"url": other.url, "title": f"{name} – {chapter_label(other, lang)}"}

        return jsonify({
            "ok": True, "count": count, "strip": title.strip,
            # Unknown reads like a manga file without that note does: right to left.
            "rtl": title.rtl is not False,
            "title": f"{name} – {chapter_label(chapter, lang)}",
            "next": neighbor(position + 1), "prev": neighbor(position - 1),
        })

    @app.route("/api/reading-source/page")
    def api_reading_source_page():
        """GET ?url=<chapter url>&n=<0-based page>: that page's image."""
        chapter, refused = _requested_chapter()
        if refused:
            return refused
        try:
            urls = chapter.page_urls
            index = request.args.get("n", -1, type=int)
            if not 0 <= index < len(urls):
                return jsonify({"ok": False, "error": "no such page"}), 404
            # One attempt: the reader offers "try again" itself.
            data, media_type = fetch_page(chapter.source, urls[index], attempts=1)
        except Exception as exc:
            return _source_failed(chapter.source, exc)
        response = _harden_image_response(Response(data, mimetype=media_type))
        response.headers["Cache-Control"] = "private, max-age=86400"
        return response
