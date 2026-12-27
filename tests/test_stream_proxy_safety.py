"""Stream proxy: the connect-time address check and the streamed body.

* The SSRF check used to resolve the host once and the connection resolved it
  again, so a host could pass with a public address and then be connected at a
  private one (DNS rebinding). The connection now vets the addresses it
  actually connects to.
* Segments used to be read whole before the first byte went out; they are now
  passed through in chunks with the same overall size limit.
"""

import io
from unittest.mock import Mock

import pytest

from mediaforge.web import stream_proxy as sp
from mediaforge.web.routes import stream


@pytest.mark.parametrize("route", ["start-source", "start-proxy"])
def test_stream_resolution_errors_use_public_messages(route, as_user, monkeypatch):
    resolve = Mock(side_effect=[
        stream.AniworldVerificationRequired("internal verification detail"),
        RuntimeError("internal provider detail"),
    ])
    monkeypatch.setattr(stream, "resolve_provider", resolve)
    client = as_user("user")
    url = f"/api/stream/{route}"
    body = {"episode_url": "https://aniworld.to/example"}

    response = client.post(url, json=body)
    assert response.status_code == 409
    assert response.json == {"error": "Complete verification in AniWorld's player.",
                             "code": "aniworld_verification"}

    response = client.post(url, json=body)
    assert response.status_code == 502
    assert response.json == {"error": "Stream konnte nicht aufgelöst werden"}


@pytest.mark.parametrize("host", ["127.0.0.1", "10.0.0.5", "192.168.1.2", "::1"])
def test_connection_to_a_private_address_is_refused(host):
    with pytest.raises(OSError):
        sp._safe_create_connection((host, 80), timeout=1)


def test_rebinding_host_is_refused_at_connect_time(monkeypatch):
    # The pre-check saw a public address; the resolver now answers loopback.
    monkeypatch.setattr(sp.socket, "getaddrinfo",
                        lambda *a, **k: [(sp.socket.AF_INET, sp.socket.SOCK_STREAM, 6, "",
                                          ("127.0.0.1", 80))])
    with pytest.raises(OSError):
        sp._safe_create_connection(("rebind.example", 80), timeout=1)


def test_private_urls_are_not_safe():
    sp._safe_hosts.clear()
    assert not sp.is_safe_url("http://127.0.0.1/x.m3u8")
    assert not sp.is_safe_url("file:///etc/passwd")


class _Body(io.BytesIO):
    closed_by_proxy = False

    def close(self):
        self.closed_by_proxy = True
        super().close()


def test_body_is_streamed_in_chunks_and_closed():
    payload = b"x" * (sp.STREAM_CHUNK * 3 + 10)
    body = _Body(payload)
    first = body.read(sp.STREAM_CHUNK)
    chunks = list(sp.iter_body(body, first))
    assert b"".join(chunks) == payload
    assert len(chunks) == 4
    assert body.closed_by_proxy


def test_body_is_cut_at_the_size_limit(monkeypatch):
    monkeypatch.setattr(sp, "MAX_PROXY_BYTES", sp.STREAM_CHUNK * 2)
    body = _Body(b"y" * (sp.STREAM_CHUNK * 5))
    out = b"".join(sp.iter_body(body))
    assert len(out) <= sp.STREAM_CHUNK * 2
    assert body.closed_by_proxy


# ---------------------------------------------------------------------------
# The /api/proxy route, against a real local upstream
# ---------------------------------------------------------------------------

_MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="de",URI="{other}/audio.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="de",URI="subs.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="a",SUBTITLES="s"
video/720.m3u8?t=1&x=%C3%A4
"""
_VARIANT = """#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="{other}/key",IV=0x1
#EXT-X-MAP:URI="init.mp4",BYTERANGE="4@0"
#EXTINF:4,
#EXT-X-BYTERANGE:4@4
{other}/seg.ts
#EXT-X-ENDLIST
"""


@pytest.fixture()
def upstream(monkeypatch):
    """Two origins serving `pages` ({path: (content type, body)}), reachable
    although they are local; every other private address stays forbidden."""
    import http.server
    import threading
    import urllib.request
    from types import SimpleNamespace

    pages, hits = {}, []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            hits.append((self.headers["Host"], path, self.headers.get("Referer")))
            ctype, body = pages[path]
            rng = self.headers.get("Range")
            if rng:
                start, end = (int(n) for n in rng[len("bytes="):].split("-"))
                total, body = len(body), body[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            else:
                self.send_response(200)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler) for _ in range(2)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    real_forbidden = sp._forbidden_ip
    monkeypatch.setattr(sp, "_forbidden_ip",
                        lambda a: a not in ("127.0.0.1", "::1") and real_forbidden(a))
    monkeypatch.setattr(sp, "_safe_hosts", {})
    monkeypatch.setattr(sp, "_proxy_opener", urllib.request.build_opener(
        urllib.request.ProxyHandler({}), sp._CheckedRedirectHandler,
        sp._SafeHTTPHandler, sp._SafeHTTPSHandler))
    yield SimpleNamespace(
        pages=pages, hits=hits,
        first=f"http://127.0.0.1:{servers[0].server_address[1]}",
        second=f"http://localhost:{servers[1].server_address[1]}")
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def play(monkeypatch):
    """Start proxied playback of a stream URL the way the player does."""
    from types import SimpleNamespace

    def _play(client, stream_url):
        episode = SimpleNamespace(stream_url=stream_url,
                                  stream_headers={"Referer": "https://hoster.example/"})
        monkeypatch.setattr(stream, "resolve_provider", lambda url: SimpleNamespace(
            name="Test", episode_cls=lambda **kwargs: episode))
        response = client.post("/api/stream/start-proxy", json={"episode_url": "https://x.example/1"})
        assert response.status_code == 200
        return response.json

    return _play


def _assert_locked_down(response):
    assert response.headers["Content-Security-Policy"] == "sandbox"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def _links(playlist):
    """Every link of a rewritten playlist: URI attributes and plain lines."""
    import re
    return re.findall(r'URI="([^"]*)"', playlist) + [
        line for line in playlist.splitlines() if line and not line.startswith("#")]


def test_a_whole_stream_across_two_hosts_plays(upstream, play, as_user):
    pages, other = upstream.pages, upstream.second
    pages["/hls/master.m3u8"] = ("application/x-mpegURL", _MASTER.format(other=other).encode())
    pages["/hls/video/720.m3u8"] = ("text/plain", _VARIANT.format(other=other).encode())
    pages["/audio.m3u8"] = ("audio/mpegurl", b"#EXTM3U\n#EXTINF:4,\n/audio.aac\n")
    pages["/hls/subs.m3u8"] = (None, b"#EXTM3U\n#EXTINF:4,\nsubs.vtt\n")
    pages["/hls/subs.vtt"] = ("text/vtt; charset=utf-8", b"WEBVTT")
    pages["/key"] = ("application/octet-stream", b"k" * 16)
    pages["/hls/video/init.mp4"] = ("video/mp4", b"initREST")
    pages["/seg.ts"] = ("image/jpeg", b"headBODYtail")  # segments disguised as images are common
    pages["/audio.aac"] = ("audio/aac", b"aac")
    client = as_user("user")

    def get(link, **headers):
        response = client.get(link, headers=headers)
        assert response.status_code == (206 if headers else 200)
        _assert_locked_down(response)
        return response

    started = play(client, upstream.first + "/hls/master.m3u8")
    assert started["hls"]
    master = get(started["playlist_url"])
    assert master.mimetype == "application/vnd.apple.mpegurl"
    audio, subs, variant = _links(master.text)
    key, init, segment = _links(get(variant).text)

    assert get(key).data == b"k" * 16
    part = get(init, Range="bytes=0-3")
    assert (part.data, part.mimetype) == (b"init", "video/mp4")
    assert part.headers["Content-Range"] == "bytes 0-3/8"
    part = get(segment, Range="bytes=4-7")
    assert (part.data, part.mimetype) == (b"BODY", "application/octet-stream")
    assert get(_links(get(audio).text)[0]).mimetype == "audio/aac"
    assert get(_links(get(subs).text)[0]).mimetype == "text/vtt"

    assert len({host for host, _, _ in upstream.hits}) == 2
    assert {referer for _, _, referer in upstream.hits} == {"https://hoster.example/"}


def test_only_links_the_server_handed_out_are_fetched(upstream, play, as_user):
    upstream.pages["/a.m3u8"] = upstream.pages["/x.html"] = ("text/html", b"#EXTM3U\n")
    client = as_user("user")
    first, second = (play(client, upstream.first + "/a.m3u8") for _ in range(2))
    token, evil = first["token"], sp.b64e(upstream.first + "/x.html")
    sig, good = first["playlist_url"].split("/")[-2:]
    other_sig = second["playlist_url"].split("/")[-2]

    for link in (f"{evil}", f"{sig}/{evil}", f"{'0' * 32}/{good}", f"ä/{good}", f"{other_sig}/{good}"):
        response = client.get(f"/api/proxy/{token}/r/{link}")
        assert response.status_code in (403, 404), link
    assert upstream.hits == []
    _assert_locked_down(response)
    assert client.get(first["playlist_url"]).status_code == 200


def test_a_session_belongs_to_the_account_that_started_it(upstream, play, as_user):
    upstream.pages["/a.m3u8"] = ("application/x-mpegurl", b"#EXTM3U\n")
    started = play(as_user("user"), upstream.first + "/a.m3u8")

    other = as_user("admin")
    assert other.get(started["playlist_url"]).status_code == 404
    other.post("/api/stream/close-proxy", json={"token": started["token"]})
    assert upstream.hits == []

    owner = as_user("user")
    assert owner.get(started["playlist_url"]).status_code == 200
    owner.post("/api/stream/close-proxy", json={"token": started["token"]})
    assert owner.get(started["playlist_url"]).status_code == 404


@pytest.mark.parametrize("upstream_type, delivered", [
    ("text/html; charset=utf-8", "application/octet-stream"),
    ("IMAGE/SVG+XML", "application/octet-stream"),
    ("application/xhtml+xml", "application/octet-stream"),
    ("video/mp4, text/html", "application/octet-stream"),
    ("Video/MP2T", "video/mp2t"),
    ("audio/mp4", "audio/mp4"),
    (None, "video/mp2t"),
])
def test_documents_lose_their_type(upstream_type, delivered, upstream, play, as_user):
    upstream.pages["/a.m3u8"] = (upstream_type, b"<script>alert(1)</script>")
    client = as_user("user")
    response = client.get(play(client, upstream.first + "/a.m3u8")["playlist_url"])
    assert response.headers["Content-Type"] == delivered
    _assert_locked_down(response)


def test_a_playlist_cannot_point_the_proxy_at_a_private_address(upstream, play, as_user):
    upstream.pages["/a.m3u8"] = (None, b"#EXTM3U\n#EXTINF:4,\nhttp://192.168.1.10/seg.ts\n")
    client = as_user("user")
    playlist = client.get(play(client, upstream.first + "/a.m3u8")["playlist_url"]).text
    response = client.get(_links(playlist)[0])
    assert response.status_code == 403
    _assert_locked_down(response)
