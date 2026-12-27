"""The image proxy must re-check every redirect hop, not just the first URL.

`/api/img` guards its fetch twice: an allowlist decides which sites may be
fetched at all, and `stream_proxy.is_safe_url()` then refuses a name that
resolves to an internal address. Both only ever saw the URL the browser asked
for. The client libraries followed redirects silently, so an allowlisted CDN
answering `302 -> http://127.0.0.1:8080/...` or `-> 169.254.169.254` got the
proxy to fetch that and hand the body back to the browser -- cached under the
harmless-looking original URL.

`stream_proxy._CheckedRedirectHandler` already solved this for the stream
proxy. These tests pin the same rule for the image proxy, where the client has
no handler to hook into and the hops are walked by hand.
"""

import pytest

from mediaforge.web.routes import image_proxy


class _Resp:
    """The bit of a requests/curl_cffi response the fetch helper touches."""

    def __init__(self, status_code, headers=None, content=b"x"):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content
        self.ok = 200 <= status_code < 300

    def raise_for_status(self):
        assert self.ok


@pytest.fixture()
def fake_upstream(monkeypatch):
    """Script the upstream's answers and record which URLs were fetched.

    `_img_fetch_with_retries` imports its HTTP client *inside* the function, so
    patching an attribute on the route module would do nothing -- the real
    `requests.get` has to be replaced. curl_cffi is optional and may or may not
    be installed on the host, so it is forced to fail its import and the plain
    path is exercised either way.

    Patching the client rather than the helper is deliberate: the code walking
    the redirects is exactly the code under test.

    `requests.get` is a process-wide name, and daemon workers started by other
    tests (search prefetch, uptime probes) keep calling it. Such a call used to
    consume a scripted response and shift every later index, so this module
    failed with an IndexError depending on run order. Only calls from the test's
    own thread are scripted; anything else gets a neutral 503 and is ignored.
    """
    import sys
    import threading

    import requests

    def _install(responses):
        seen = []
        test_thread = threading.get_ident()

        def _fake_get(url, **kwargs):
            if threading.get_ident() != test_thread:
                return _Resp(503)
            seen.append(url)
            # Following redirects ourselves is the entire point; if the helper
            # ever hands that back to the client, the test is meaningless.
            assert kwargs.get("allow_redirects") is False, (
                "the fetch let the client follow redirects again"
            )
            return responses[len(seen) - 1]

        monkeypatch.setattr(requests, "get", _fake_get)
        monkeypatch.setitem(sys.modules, "curl_cffi", None)
        return seen

    return _install


def test_a_redirect_to_localhost_is_refused(fake_upstream, monkeypatch):
    seen = fake_upstream([
        _Resp(302, {"Location": "http://127.0.0.1:8080/secret"}),
        _Resp(200, {"Content-Type": "image/jpeg"}),
    ])

    with pytest.raises(PermissionError):
        image_proxy._img_fetch_with_retries("https://image.tmdb.org/t/p/w154/a.jpg")

    assert seen == ["https://image.tmdb.org/t/p/w154/a.jpg"], (
        "the forbidden target was fetched anyway"
    )


def test_a_redirect_to_link_local_metadata_is_refused(fake_upstream):
    """169.254.169.254 is the cloud metadata address -- the classic target."""
    fake_upstream([
        _Resp(302, {"Location": "http://169.254.169.254/latest/meta-data/"}),
    ])

    with pytest.raises(PermissionError):
        image_proxy._img_fetch_with_retries("https://image.tmdb.org/t/p/w154/a.jpg")


def test_a_refused_redirect_is_not_retried(fake_upstream):
    """The retry loop must not ask a hostile upstream the same question twice."""
    seen = fake_upstream([
        _Resp(302, {"Location": "http://127.0.0.1/x"}),
        _Resp(302, {"Location": "http://127.0.0.1/x"}),
    ])

    with pytest.raises(PermissionError):
        image_proxy._img_fetch_with_retries("https://image.tmdb.org/a.jpg")

    assert len(seen) == 1


def test_an_ordinary_redirect_is_still_followed(fake_upstream):
    """A CDN handing off to its regional edge has to keep working."""
    ok = _Resp(200, {"Content-Type": "image/jpeg"}, b"jpegbytes")
    seen = fake_upstream([
        _Resp(302, {"Location": "https://image.tmdb.org/edge/a.jpg"}),
        ok,
    ])

    resp = image_proxy._img_fetch_with_retries("https://image.tmdb.org/t/p/w154/a.jpg")

    assert resp is ok
    assert seen == ["https://image.tmdb.org/t/p/w154/a.jpg",
                    "https://image.tmdb.org/edge/a.jpg"]


def test_a_relative_redirect_resolves_against_the_hop_it_came_from(fake_upstream):
    """Relative Location headers are legal and common.

    Resolving against the original URL instead of the current hop would build
    the wrong address -- and an address nobody checked.
    """
    ok = _Resp(200, {"Content-Type": "image/jpeg"})
    seen = fake_upstream([
        _Resp(302, {"Location": "https://image.tmdb.org/a/b.jpg"}),
        _Resp(302, {"Location": "../c/d.jpg"}),
        ok,
    ])

    image_proxy._img_fetch_with_retries("https://image.tmdb.org/t/p/w154/a.jpg")

    # Relative to the SECOND hop (/a/b.jpg), not to the original /t/p/w154/.
    assert seen[-1] == "https://image.tmdb.org/c/d.jpg"


def test_a_redirect_loop_ends(fake_upstream):
    """Without a hop cap this walks forever on a self-referencing upstream."""
    fake_upstream([_Resp(302, {"Location": "https://image.tmdb.org/loop"})] * 50)

    with pytest.raises(PermissionError):
        image_proxy._img_fetch_with_retries("https://image.tmdb.org/loop")


# ---------------------------------------------------------------------------
# Which URLs may be fetched, and what may be delivered
# ---------------------------------------------------------------------------

_POSTER = "https://image.tmdb.org/t/p/w154/%s"


@pytest.fixture()
def public_dns(monkeypatch):
    """Every name counts as public, so no test here depends on real DNS."""
    from mediaforge.web import stream_proxy
    monkeypatch.setattr(stream_proxy, "is_safe_url", lambda url: True)


def _get(client, url):
    return client.get("/api/img", query_string={"url": url})


@pytest.mark.parametrize("url", [
    "https://image.tmdb.org:x@evil.example/a.svg",
    "https://image.tmdb.org@evil.example/a.jpg",
    "https://user:pw@image.tmdb.org/a.jpg",
    "https://evil.example\\@image.tmdb.org/a.jpg",
    "https://evil.example\\.hanime.tv/a.jpg",
    "https://image.tmdb.org.evil.example/a.jpg",
    "http://image.tmdb.org:x@192.168.1.10/snapshot.jpg",
    "file://image.tmdb.org/etc/passwd",
    "https://[image.tmdb.org/a.jpg",
])
def test_disguised_hosts_are_refused_by_route_and_precache(
        url, as_user, fake_upstream, public_dns):
    seen = fake_upstream([_Resp(200, {"Content-Type": "image/jpeg"})] * 2)
    # A cached copy must not be a way around the host check either.
    image_proxy._write_cache_file(image_proxy._img_cache_path(url), b"cached")

    assert _get(as_user("user"), url).status_code == 403
    image_proxy._img_cache_path(url).unlink()
    image_proxy._precache_image_bg(url)

    assert seen == []
    assert image_proxy._img_cache_path_any(url) is None


@pytest.mark.parametrize("url", [
    _POSTER % "a.jpg",
    "https://IMAGE.tmdb.org:443/a.jpg",
    "https://www.filmpalast.to/files/a.jpg",
    "https://cdn.hanime.tv/a.jpg",
])
def test_ordinary_poster_hosts_stay_allowed(url):
    assert image_proxy._image_host_allowed(url)


def test_module_hosts_stay_allowed(monkeypatch):
    monkeypatch.setattr(image_proxy, "_module_item_enabled", lambda item_id: True)
    monkeypatch.setitem(image_proxy._EXTRA_IMAGE_HOSTS, "m", {
        "hosts": frozenset({"cdn.mod.example"}), "domains": frozenset({"site.example"})})
    assert image_proxy._image_host_allowed("https://cdn.mod.example/a.jpg")
    assert image_proxy._image_host_allowed("https://img1.site.example:8443/a.jpg")
    assert not image_proxy._image_host_allowed("https://site.example@evil.example/a.jpg")


def test_precache_does_not_fetch_an_allowed_name_on_a_private_address(
        fake_upstream, monkeypatch):
    from mediaforge.web import stream_proxy
    monkeypatch.setattr(stream_proxy, "is_safe_url", lambda url: False)
    seen = fake_upstream([_Resp(200, {"Content-Type": "image/jpeg"})])
    image_proxy._precache_image_bg(_POSTER % "private.jpg")
    assert seen == []


@pytest.mark.parametrize("content_type", [
    "image/svg+xml", "IMAGE/SVG+XML; charset=utf-8", "text/html",
    "image/png, text/html",
])
def test_documents_are_neither_delivered_nor_cached(
        content_type, as_user, fake_upstream, public_dns):
    url = _POSTER % "doc"
    fake_upstream([_Resp(200, {"Content-Type": content_type}, b"<svg/>")] * 2)
    resp = _get(as_user("user"), url)
    assert resp.status_code == 400
    assert b"<svg" not in resp.data
    image_proxy._precache_image_bg(url)
    assert image_proxy._img_cache_path_any(url) is None


@pytest.mark.parametrize("upstream_type, delivered", [
    ("image/jpeg", "image/jpeg"), ("image/jpg", "image/jpeg"),
    ("Image/PNG; charset=binary", "image/png"), ("image/webp", "image/webp"),
    ("image/gif", "image/gif"), ("image/avif", "image/avif"), (None, "image/jpeg"),
])
def test_raster_images_are_delivered_locked_down(
        upstream_type, delivered, as_user, fake_upstream, public_dns):
    url = _POSTER % ("ok-%s" % (upstream_type or "none").replace("/", "-"))
    seen = fake_upstream([_Resp(
        200, {"Content-Type": upstream_type} if upstream_type else {}, b"pixels")])
    client = as_user("user")
    # First from the source, then from the disk cache.
    for _ in range(2):
        resp = _get(client, url)
        assert resp.status_code == 200
        assert resp.data == b"pixels"
        assert resp.mimetype == delivered
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["Content-Security-Policy"] == "default-src 'none'; sandbox"
        assert "max-age=604800" in resp.headers["Cache-Control"]
    assert len(seen) == 1


@pytest.mark.parametrize("with_curl", [True, False])
def test_a_name_that_turns_private_after_the_check_is_not_connected(
        with_curl, public_dns, monkeypatch):
    """The check saw a public address, the connection gets a private one."""
    import http.server
    import socket
    import sys
    import threading
    import urllib.request

    from mediaforge import netguard

    if with_curl:
        pytest.importorskip("curl_cffi")
    else:
        monkeypatch.setitem(sys.modules, "curl_cffi", None)
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    hits = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"png")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
    url = "http://image.tmdb.org:%d/a.png" % port
    try:
        with pytest.raises(Exception):
            image_proxy._img_fetch_with_retries(url)
        assert hits == []
        # Same request with the address accepted: the fetch itself works.
        monkeypatch.setattr(netguard, "forbidden_ip", lambda addr: False)
        assert image_proxy._img_fetch_with_retries(url).content == b"png"
        assert hits == ["/a.png"]
    finally:
        server.shutdown()
        server.server_close()
