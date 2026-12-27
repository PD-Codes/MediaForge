"""Opt-in browser tests: closing a Dev Info banner, reading an "important" notice by keyboard."""

import os
from pathlib import Path

import pytest

from mediaforge.web import db

STATIC = Path(__file__).resolve().parents[1] / "src/mediaforge/web/static"
pytestmark = pytest.mark.skipif(
    os.environ.get("MEDIAFORGE_BROWSER_TESTS") != "1", reason="opt-in browser tests",
)
CONTENT_TOP = "document.querySelector('.main-content > .container').getBoundingClientRect().top"


@pytest.fixture()
def home(as_user):
    """A browser on the real home page; only the Dev Info scripts are served."""
    from patchright.sync_api import sync_playwright

    client = as_user("user")

    def respond(route):
        path = route.request.url.split("mediaforge.test", 1)[-1].split("?", 1)[0]
        if path == "/" or path == "/devinfos":
            route.fulfill(content_type="text/html", body=client.get(path).get_data(as_text=True))
        elif path.startswith("/api/devinfos/"):
            answer = client.open(path, method=route.request.method)
            route.fulfill(status=answer.status_code, json=answer.json)
        elif path.startswith("/static/devinfo_") or path.endswith(".css"):
            route.fulfill(path=STATIC / path.rsplit("/", 1)[-1])
        else:
            route.fulfill(status=404, body="")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True, executable_path=os.environ.get("MEDIAFORGE_TEST_BROWSER"),
            timeout=15000,
        )
        page = browser.new_page(viewport={"width": 1280, "height": 600})
        page.route("**/*", respond)
        yield page
        browser.close()
    db.replace_devinfo_posts([])


def test_closed_banners_are_gone_for_good(home):
    db.replace_devinfo_posts([{"id": i, "title": i, "type": "warning"} for i in ("a", "b")])
    home.goto("http://mediaforge.test/")
    home.locator(".devinfo-warning-dismiss").first.click()
    assert home.locator(".devinfo-warning-banner").count() == 1
    with home.expect_response("**/read"):
        home.locator(".devinfo-warning-dismiss").first.click()
    assert home.evaluate(CONTENT_TOP) == 0
    home.evaluate("localStorage.clear()")
    home.reload()
    assert home.locator(".devinfo-warning-banner").count() == 0
    assert home.evaluate(CONTENT_TOP) == 0


def test_a_banner_closed_before_the_update_does_not_come_back(home):
    db.replace_devinfo_posts([{"id": "old", "title": "old", "type": "warning"}])
    home.goto("http://mediaforge.test/devinfos")
    home.evaluate("localStorage.setItem('mediaforge_dismissed_devinfo_warnings', '[\"old\"]')")
    with home.expect_response("**/read"):
        home.goto("http://mediaforge.test/")
    assert home.locator(".devinfo-warning-banner").count() == 0


def test_a_long_important_notice_can_be_read_by_keyboard(home):
    body = "[Guide](https://example.org/)\n\n" + "Please read this carefully.\n\n" * 60
    db.replace_devinfo_posts([{"id": "imp", "title": "imp", "type": "important", "body": body}])
    home.goto("http://mediaforge.test/")
    home.keyboard.press("PageDown")
    home.wait_for_function("document.querySelector('.devinfo-important-scroll').scrollTop > 100")
    focus = "document.activeElement.tagName + '.' + document.activeElement.className"
    seen = []
    for _ in range(3):
        home.keyboard.press("Tab")
        seen.append(home.evaluate(focus))
    assert seen == ["A.", "BUTTON.devinfo-important-btn", "DIV.devinfo-important-scroll"]
    home.keyboard.press("Shift+Tab")
    assert home.evaluate(focus) == "BUTTON.devinfo-important-btn"
