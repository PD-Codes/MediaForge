"""Opt-in browser test: dismissed Dev Info banners leave nothing behind on the home page."""

import os
from pathlib import Path

import pytest

from mediaforge.web import db

STATIC = Path(__file__).resolve().parents[1] / "src/mediaforge/web/static"
pytestmark = pytest.mark.skipif(
    os.environ.get("MEDIAFORGE_BROWSER_TESTS") != "1", reason="opt-in browser tests",
)


def test_dismissed_banners_leave_no_gap_and_do_not_flash(as_user):
    from patchright.sync_api import sync_playwright

    db.replace_devinfo_posts([{"id": i, "title": i, "type": "warning"} for i in ("a", "b")])
    try:
        html = as_user("user").get("/").get_data(as_text=True)
    finally:
        db.replace_devinfo_posts([])

    # Hiding has to happen before the rest of the page is parsed and painted.
    assert html.index("devinfo_banner.js") < html.index('<div class="container">')

    def respond(route):
        path = route.request.url.split("mediaforge.test", 1)[-1].split("?", 1)[0]
        if path == "/":
            route.fulfill(content_type="text/html", body=html)
        elif path == "/static/devinfo_banner.js" or path.endswith(".css"):
            route.fulfill(path=STATIC / path.rsplit("/", 1)[-1])
        else:
            route.fulfill(status=404, body="")

    content_top = "document.querySelector('.main-content > .container').getBoundingClientRect().top"
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True, executable_path=os.environ.get("MEDIAFORGE_TEST_BROWSER"),
            timeout=15000,
        )
        page = browser.new_page()
        page.route("**/*", respond)
        page.goto("http://mediaforge.test/")
        page.locator(".devinfo-warning-dismiss:visible").first.click()
        assert page.locator(".devinfo-warning-banner:visible").count() == 1
        page.locator(".devinfo-warning-dismiss:visible").first.click()
        assert page.evaluate(content_top) == 0
        page.reload()
        assert page.evaluate(content_top) == 0
        browser.close()
