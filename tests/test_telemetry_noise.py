"""Environment/third-party failures must stay out of the crash channel (see telemetry/classify.py)."""

import socket
import sqlite3
import sys
import types

import pytest

from mediaforge.telemetry.classify import (
    DNS_HINT, is_corrupt_source_stream, is_dns_failure, is_local_storage_error,
    is_not_a_defect, is_transport_failure, is_user_cancellation,
)


def test_browser_dns_failure_is_transport_and_dns():
    msg = "Page.goto: net::ERR_NAME_NOT_RESOLVED at https://s.to/serie/ted/staffel-1/episode-5"
    assert is_transport_failure(message=msg)
    assert is_dns_failure(msg)
    assert not is_dns_failure("Read timed out")


def test_db_locked_and_nfs_eagain_are_storage():
    assert is_local_storage_error(message="database is locked")
    assert is_local_storage_error(message="[Errno 11] Resource temporarily unavailable: '/mnt/storage/MEDIA/TV Series/Dune Prophecy'")


def test_german_upscale_cancel():
    assert is_user_cancellation(message="Upscaling abgebrochen.")
    assert not is_user_cancellation(message="Serie 'Abgebrochen' nicht gefunden")


def test_corrupt_source_and_other_noise():
    assert is_corrupt_source_stream("[in#0/mpegts] Packet corrupt (stream = 1, dts = 786449).")
    assert is_not_a_defect(message="[h264] FMO is not implemented. Update your FFmpeg version")
    assert is_not_a_defect(message="404 Client Error: Not Found for url: https://api.themoviedb.org/3/movie/76124")
    assert is_not_a_defect(message="[WinError 10038] Ein Vorgang bezog sich auf ein Objekt, das kein Socket ist")


def test_real_defects_still_reported():
    assert not is_not_a_defect(message="ffmpeg error: Unrecognized option 'foo'")
    assert not is_not_a_defect(message="404 Client Error: Not Found for url: https://example.org/api")
    assert not is_local_storage_error(message="KeyError: 'title'")


@pytest.fixture()
def sent(monkeypatch):
    """Everything the crash channel would submit, consent given."""
    from mediaforge.telemetry import events, hooks

    out = []
    monkeypatch.setattr(hooks, "get_client", lambda: types.SimpleNamespace(submit=out.append))
    monkeypatch.setattr(events.settings, "is_key_enabled", lambda key: True)
    return out


def _log_like_the_app(exc, text="[X] failed: %s"):
    """logger.error() inside the except block, through the real handler."""
    import logging

    from mediaforge.telemetry.hooks import _TelemetryLogHandler

    log = logging.Logger("probe")
    log.addHandler(_TelemetryLogHandler())
    try:
        raise exc
    except Exception as e:
        log.error(text, e)


# The operator's setup, a mistyped link or a title the site does not have.
NOT_OURS = [
    "Jellyfin fetch failed for Series: HTTP Error 401: Unauthorized",
    "Plex sections fetch failed: HTTP Error 401: Unauthorized",
    "Jellyfin URL oder API-Key nicht konfiguriert (MediaPlayer-Integration prüfen)",
    "Plex URL oder Token nicht konfiguriert (MediaPlayer-Integration prüfen)",
    "Unsupported URL: https://serienstream.to/serie",
    "Provider 'OneAnime' not available for movie: https://example.org/x",
    "'VOE' is not available for episode: https://example.org/x",
    "Das Modul für diese Quelle ist ausgeschaltet oder nicht mehr installiert.",
    "aniworld.to says this series does not exist (HTTP 404) — the URL may have changed",
    "database or disk is full",
    "[WinError 121] Das Zeitlimit für die Semaphore wurde erreicht: 'Z:\\\\Media\\\\Filme'",
    "Der ausgewählte Custom Path 'Z:\\Filme' ist nicht erreichbar oder kein Verzeichnis.",
]


@pytest.mark.parametrize("text", NOT_OURS)
def test_what_we_cannot_fix_is_not_reported(sent, text):
    _log_like_the_app(RuntimeError(text))
    assert sent == []


@pytest.mark.parametrize("text", [
    # resolve_provider() took the link, our own model did not.
    "Invalid Serienstream series URL: https://s.to/serie/x/y",
    # Not a refused key -- our request may be wrong.
    "Jellyfin fetch failed for Series: HTTP Error 400: Bad Request",
    "aniworld.to refused the request (HTTP 400)",
])
def test_what_may_be_our_fault_is_still_reported(sent, text):
    _log_like_the_app(RuntimeError(text))
    assert len(sent) == 1


def test_a_harmless_hoster_does_not_hide_the_real_error(sent):
    _log_like_the_app(
        AttributeError("'NoneType' object has no attribute 'group'"),
        "Episode x failed with every provider (OneAnime, VOE) — per-provider errors: "
        "OneAnime: 'OneAnime' is not available for episode: x; VOE: %s")
    assert len(sent) == 1


@pytest.mark.parametrize("error, reported", [
    ("Provider 'OneAnime' not available for movie: https://example.org/x", False),
    ("[WinError 121] Das Zeitlimit für die Semaphore wurde erreicht", False),
    ("VOE: no video source found in page", True),
    ("ffmpeg: Invalid data found when processing input", True),
])
def test_download_errors_follow_the_same_rule(monkeypatch, error, reported):
    from mediaforge.telemetry import events

    monkeypatch.setattr(events.settings, "is_key_enabled", lambda key: True)
    keys = [e["data_key"] for e in events.build_download_event(
        provider="VOE", media_type="movie", title="x", status="failed", error_message=error)]
    assert "downloads.titles" in keys
    assert ("downloads.errors" in keys) is reported


def test_sto_modal_picks_resolvable_mirror(monkeypatch):
    pytest.importorskip("niquests")
    from mediaforge.playwright import captcha

    def fake_getaddrinfo(host, port):
        if host == "s.to":
            raise socket.gaierror("nope")
        return [("x",)]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert captcha._resolvable_sto_host("https://s.to/serie/ted/staffel-2/episode-8") == "serienstream.to"

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a: (_ for _ in ()).throw(socket.gaierror("nope")))
    with pytest.raises(RuntimeError, match="DNS"):
        captcha._resolvable_sto_host("https://s.to/serie/ted/staffel-2/episode-8")


def test_db_locked_gets_a_hint():
    from mediaforge.web.db import _core

    class Conn:
        def execute(self, sql):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            pass

    with pytest.raises(sqlite3.OperationalError, match="database is locked.*network share"):
        _core._configure_connection(Conn())
