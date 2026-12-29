"""Opt-in browser checks of the comic reader: MEDIAFORGE_BROWSER_TESTS=1 pytest tests/test_comic_reader_browser.py.

Uses Patchright's Chromium, or MEDIAFORGE_TEST_BROWSER for a local executable.
The browser talks to the real app, through Flask's test client.
"""

import io
import os
import zipfile

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("MEDIAFORGE_BROWSER_TESTS") != "1",
    reason="opt-in browser tests",
)


def _comic(path, sizes, **info):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ComicInfo.xml", "<ComicInfo>%s</ComicInfo>" % "".join(
            "<%s>%s</%s>" % (k, v, k) for k, v in info.items()))
        for number, size in enumerate(sizes, 1):
            image = io.BytesIO()
            Image.new("RGB", size, (40 * number % 256, 90, 160)).save(image, "PNG")
            zf.writestr("%03d.png" % number, image.getvalue())


@pytest.fixture()
def shelf(app, as_user, tmp_path):
    """Opens the manga shelf: a strip of three chapters, a manga with one wide
    page and a second chapter that broke after it was listed."""
    from patchright.sync_api import sync_playwright

    from mediaforge.web import db
    from mediaforge.web.routes import library
    for number in (1, 2, 3):
        _comic(tmp_path / "Tower" / ("Tower %03d.cbz" % number), [(900, 1500), (900, 400), (900, 2100)] * 4,
               Series="Tower", Number=number, Manga="No", Format="Web Comic")
    for number in (1, 2):
        _comic(tmp_path / "Kaze" / ("Kaze %03d.cbz" % number),
               [(1600, 1000) if n == 4 else (700, 1000) for n in range(1, 9)],
               Series="Kaze", Number=number, Manga="YesAndRightToLeft")
    with app.app_context():
        location = db.add_custom_path("Pytest reader", str(tmp_path), media_kinds="manga")
        with library._lib_scan_lock:
            library._lib_do_scan_locked([("Pytest reader", location, tmp_path)], False)
    (tmp_path / "Kaze" / "Kaze 002.cbz").write_bytes(b"no archive any more")
    client = as_user("admin")

    def respond(route):
        request = route.request
        answer = client.open(request.url.split("mediaforge.test", 1)[1], method=request.method,
                             data=request.post_data_buffer, content_type=request.headers.get("content-type"))
        route.fulfill(status=answer.status_code, headers=dict(answer.headers), body=answer.get_data())
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=os.environ.get("MEDIAFORGE_TEST_BROWSER"))

        def visit(**device):
            page = browser.new_page(**{"viewport": {"width": 1600, "height": 900}, **device})
            page.route("**/*", respond)
            page.goto("http://mediaforge.test/library/manga")
            page.issues = {
                (series["series"], issue["number"]): issue
                for loc in client.get("/api/library?kind=manga").get_json()["locations"]
                for series in loc["comics"] for issue in series["issues"]}
            page.saved = lambda issue: client.get("/api/reading/get", query_string={"book": issue["key"]}).get_json()
            page.save = lambda issue, **at: client.post("/api/reading/save", json={
                "book": issue["key"], "kind": "comic", **at})
            return page
        yield visit
        browser.close()
    db.remove_custom_path(location)


def _open(page, series, number):
    issue = page.issues[(series, str(number))]
    page.evaluate("([i, title]) => openReader(i.path, i.ext, title, i.key)", [issue, "%s #%s" % (series, number)],
                  isolated_context=False)
    page.wait_for_selector("#readerStatus", state="hidden")
    page.wait_for_selector("#readerNextChapter:not([hidden])" if series == "Tower" else ".mfr-comic-img.is-ready")
    return issue


def _title(page, title):
    page.wait_for_function("title => document.getElementById('readerTitle').textContent === title", arg=title)


def _scroll(page, script):
    page.evaluate("() => { const host = document.getElementById('readerComic'); host.scrollTop = %s; }" % script)


def _idle(page):
    return page.evaluate("() => document.getElementById('readerShell').classList.contains('is-idle')")


def test_a_strip_leads_into_the_next_chapter(shelf):
    page = shelf()
    issue = _open(page, "Tower", 1)
    # 900 pixels as drawn, twelve pages below the header, and a card behind them.
    assert page.evaluate("() => { const s = document.querySelector('.mfr-comic-strip');"
                         " return [s.firstChild.offsetWidth, s.offsetHeight - 56]; }") == [900, 16000]
    assert page.locator("#readerProgressLabel").text_content() == "0%"
    _scroll(page, "host.scrollHeight")
    _title(page, "Tower #2")
    assert page.saved(issue)["finished"]
    page.evaluate("() => closeReader()", isolated_context=False)
    # Looking into a finished one starts at the top and leaves it finished.
    _open(page, "Tower", 1)
    assert page.evaluate("() => document.getElementById('readerComic').scrollTop") == 0
    page.evaluate("() => closeReader()", isolated_context=False)
    page.wait_for_timeout(300)
    assert page.saved(issue)["finished"]


def test_a_strip_comes_back_to_the_place_and_not_to_the_page(shelf):
    page = shelf()
    issue = _open(page, "Tower", 3)
    _scroll(page, "56 + 1500 + 400 + 1050")
    page.wait_for_function("() => document.getElementById('readerProgressLabel').textContent === '20%'")
    page.evaluate("() => closeReader()", isolated_context=False)
    page.wait_for_timeout(300)
    assert page.saved(issue)["location"] == "3.50"
    _open(page, "Tower", 3)
    assert abs(page.evaluate("() => document.getElementById('readerComic').scrollTop") - 3006) <= 2
    # The layout that is on already changes nothing.
    page.evaluate("() => document.querySelector('[data-comic-spread=strip]').click()")
    assert abs(page.evaluate("() => document.getElementById('readerComic').scrollTop") - 3006) <= 2


def test_the_last_pages_of_a_finished_comic_are_still_to_be_read(shelf):
    page = shelf()
    issue = page.issues[("Tower", "2")]
    page.save(issue, location="12.20", percent=98.4)        # finished from 98 on
    assert page.saved(issue)["finished"]
    _open(page, "Tower", 2)
    assert page.evaluate("() => document.getElementById('readerComic').scrollTop") > 14000


def test_a_drawing_across_two_pages_stands_alone(shelf):
    page = shelf()
    _open(page, "Kaze", 1)
    seen = []
    for _ in range(5):
        seen.append(page.evaluate(
            "() => [...document.querySelectorAll('.mfr-comic-img')].map(img => +img.dataset.page + 1)"))
        page.keyboard.press("ArrowLeft")       # onwards, it is read from right to left
        page.wait_for_timeout(50)
    assert seen == [[1], [2, 3], [4], [5, 6], [7, 8]]


def test_a_finger_always_gets_to_the_bars(shelf):
    page = shelf(viewport={"width": 1024, "height": 768}, has_touch=True)
    _open(page, "Kaze", 1)
    # Buttons that are used stay, or the next tap would turn the page back.
    for _ in range(4):
        page.locator("#readerPrevBtn").tap(timeout=2000)    # onwards, it is read from right to left
        page.wait_for_timeout(900)
    page.wait_for_function("() => document.getElementById('readerShell').classList.contains('is-idle')")
    # The next chapter cannot be read: there has to be a way out.
    while page.locator("#readerStatus").is_hidden():
        page.touchscreen.tap(100, 400)
        page.wait_for_timeout(200)
    page.wait_for_selector("#readerStatus.is-error")
    assert not _idle(page)
    page.wait_for_timeout(3000)
    assert not _idle(page)
    page.locator("#readerClose").tap(timeout=2000)
    assert not page.locator("#readerOverlay").is_visible()
