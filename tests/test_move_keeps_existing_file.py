"""Moving a finished download over an existing library file (track merge,
quality upgrade) across devices.

The chunked copy used to write into the destination directly: opening it
truncated the user's existing episode, and a failed or cancelled copy then
deleted it. The copy now goes into a part file that is swapped in at the end.
"""

import errno
import http.server
import shutil
import subprocess
import threading
import time

import pytest

from mediaforge.models.common import common


@pytest.fixture()
def cross_device(monkeypatch):
    """os.replace(src, dst) fails like a move across devices; part -> dst works."""
    real = common.os.replace

    def fake_replace(a, b):
        if not str(a).endswith(".mfpart"):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(a, b)

    monkeypatch.setattr(common.os, "replace", fake_replace)


def _files(tmp_path):
    src, dst = tmp_path / "new.mkv", tmp_path / "Episode.mkv"
    src.write_bytes(b"N" * 1000)
    dst.write_bytes(b"OLD-EPISODE")
    return src, dst


def test_failed_copy_keeps_the_existing_file(tmp_path, cross_device):
    src, dst = _files(tmp_path)

    class Broken:
        def is_set(self):
            raise OSError("NAS disconnected")

    with pytest.raises(OSError):
        common._move_with_progress(src, dst, cancel_event=Broken())
    assert dst.read_bytes() == b"OLD-EPISODE"
    assert not (tmp_path / "Episode.mkv.mfpart").exists()


def test_cancel_keeps_the_existing_file(tmp_path, cross_device):
    src, dst = _files(tmp_path)
    ev = threading.Event()
    ev.set()
    with pytest.raises(RuntimeError, match="Download cancelled"):
        common._move_with_progress(src, dst, cancel_event=ev)
    assert dst.read_bytes() == b"OLD-EPISODE"
    assert not src.exists()
    assert not (tmp_path / "Episode.mkv.mfpart").exists()


def test_copy_replaces_the_file_at_the_end(tmp_path, cross_device):
    src, dst = _files(tmp_path)
    common._move_with_progress(src, dst)
    assert dst.read_bytes() == b"N" * 1000
    assert not src.exists()


def test_same_device_move_overwrites_in_place(tmp_path):
    src, dst = _files(tmp_path)
    common._move_with_progress(src, dst)
    assert dst.read_bytes() == b"N" * 1000


# ---------------------------------------------------------------------------
# VeeV has a downloader of its own. It used to write straight into the library
# path: an existing episode was truncated at the start and deleted on failure.
# ---------------------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


def _make_video(path, *extra):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10:duration=1",
         "-f", "lavfi", "-i", "sine=duration=1", "-shortest", *extra, str(path)],
        check=True)


def _audio_langs(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream_tags=language", "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True).stdout
    return sorted(out.split())


class _VeevEpisode:
    provider_url = "https://veev.to/e/abc123"
    selected_provider = "VeeV"
    url = "https://example.invalid/episode-1"

    def __init__(self, library, language):
        self.selected_language = language
        self._base_folder = self._folder_path = library / "Show (2020)"
        self._file_name = "Show S01E001"
        self._episode_path = self._folder_path / "Show S01E001.mkv"

    @property
    def stream_url(self):
        raise AssertionError("the bare CDN link is useless without its cookies")


@pytest.fixture()
def veev(app, tmp_path, monkeypatch):
    """A local VeeV CDN. Yields (library, temp dir, state); state["on_chunk"]
    runs for every request of the actual transfer."""
    from mediaforge.extractors.provider import veev as extractor

    source = tmp_path / "source.mp4"
    _make_video(source)
    # Padding (an MP4 "free" box) makes the transfer span several ranges.
    pad = 22 * 1024 * 1024
    body = source.read_bytes() + pad.to_bytes(4, "big") + b"free" + bytes(pad - 8)
    state = {"requests": 0, "on_chunk": lambda handler: None}

    class _CDN(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state["requests"] += 1
            first, last = map(int, self.headers["Range"].split("=")[1].split("-"))
            if last and state["on_chunk"](self):
                return
            part = body[first:last + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {first}-{last}/{len(body)}")
            self.send_header("Content-Length", str(len(part)))
            self.end_headers()
            try:
                self.wfile.write(part)
            except OSError:
                pass   # client canceled

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CDN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(extractor, "_extract_veev_details", lambda url: (
        f"http://127.0.0.1:{server.server_port}/v", [], "UA"))
    real_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: real_sleep(min(s, 0.02)))
    temp = tmp_path / "temp"
    monkeypatch.setattr(common, "_MEDIAFORGE_TEMP_DIR", temp)
    library = tmp_path / "library"
    library.mkdir()
    yield library, temp, state
    server.shutdown()
    server.server_close()


@needs_ffmpeg
def test_veev_download_of_a_new_episode_lands_in_the_library(veev):
    library, temp, state = veev
    episode = _VeevEpisode(library, "German Dub")

    assert common.download(episode) is True
    assert [p for p in library.rglob("*") if p.is_file()] == [episode._episode_path]
    assert _audio_langs(episode._episode_path) == ["deu"]
    assert state["requests"] == 4   # size probe + three ranges
    assert list(temp.iterdir()) == []

    # Already there with every wanted track: nothing is fetched again.
    before = episode._episode_path.read_bytes()
    assert common.download(_VeevEpisode(library, "German Dub")) is False
    assert state["requests"] == 4
    assert episode._episode_path.read_bytes() == before


@needs_ffmpeg
@pytest.mark.parametrize("cancelled", [False, True], ids=["failed", "cancelled"])
@pytest.mark.parametrize("exists", [True, False], ids=["existing", "new"])
def test_veev_failure_never_touches_the_library(veev, cancelled, exists):
    library, temp, state = veev
    episode = _VeevEpisode(library, "English Dub")
    if exists:
        episode._folder_path.mkdir()
        _make_video(episode._episode_path, "-metadata:s:a:0", "language=deu")
        before = episode._episode_path.read_bytes()
    cancel = threading.Event()
    in_temp = []

    def on_chunk(handler):
        in_temp.append(any(temp.glob("*")))
        if cancelled:
            cancel.set()
            return False
        handler.send_error(500)
        return True

    state["on_chunk"] = on_chunk
    with pytest.raises(Exception, match="Download cancelled" if cancelled else "HTTP 500"):
        common.download(episode, cancel_event=cancel)

    if exists:
        assert episode._episode_path.read_bytes() == before
    assert [p for p in library.rglob("*") if p.is_file()] == \
        ([episode._episode_path] if exists else [])
    assert in_temp and all(in_temp)
    assert list(temp.iterdir()) == []


@needs_ffmpeg
def test_second_language_from_veev_is_added_to_the_first_file(veev):
    library, temp, _state = veev
    episode = _VeevEpisode(library, "English Dub")
    episode._force_track_merge = True
    episode._folder_path.mkdir()
    _make_video(episode._episode_path, "-metadata:s:a:0", "language=deu")

    assert common.download(episode) is True
    assert _audio_langs(episode._episode_path) == ["deu", "eng"]
    assert list(temp.iterdir()) == []


# ---------------------------------------------------------------------------
# Cleaning up after a language upgrade: only old copies of the same episode go
# ---------------------------------------------------------------------------

def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_upgrade_deletes_only_copies_of_the_same_episode(tmp_path):
    from mediaforge.web.queue_worker import _delete_replaced_files

    new = _touch(tmp_path / "german-dub/Naruto (2002)/Season 01/Naruto S01E005.mkv")
    old = [
        _touch(tmp_path / "german-sub/Naruto (2002)/Season 01/Naruto S01E005.mkv"),
        _touch(new.with_name("Naruto S01E05 German Sub.mkv")),
    ]
    foreign = [
        _touch(tmp_path / "german-sub/Naruto Shippuden (2007)/Season 01/Naruto Shippuden S01E005.mkv"),
        _touch(tmp_path / "german-sub/Naruto (2002)/Season 01/Naruto S01E006.mkv"),
        _touch(tmp_path / "german-sub/Naruto (2002)/Season 01/Naruto Special.mkv"),
        _touch(tmp_path / "other/german-sub/Naruto (2002)/Season 01/Naruto S01E005.mkv"),
    ]

    _delete_replaced_files([str(p) for p in old + foreign + [new]], str(new), "ep")

    assert new.exists()
    assert [p for p in old if p.exists()] == []
    assert [p for p in foreign if not p.exists()] == []


def test_an_old_copy_may_carry_the_other_numbering(tmp_path):
    """Switching AniWorld to absolute numbering renames only new downloads."""
    from mediaforge.web.queue_worker import _delete_replaced_files

    season = tmp_path / "One Piece" / "Season 02"
    new, old, other = (_touch(season / ("One Piece %s.mkv" % n))
                       for n in ("S02E062", "S02E001", "S02E002"))
    _delete_replaced_files([str(old), str(other)], str(new), "ep", ((2, 62), (2, 1)))
    assert (new.exists(), old.exists(), other.exists()) == (True, False, True)
