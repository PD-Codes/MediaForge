"""What MediaForge downloads and then runs: mpv.exe, store modules, their dependencies."""

import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from mediaforge import autodeps
from mediaforge.web.thirdparties import deps, store


@pytest.mark.parametrize("genuine", [True, False])
def test_mpv_is_kept_only_with_the_right_checksum(monkeypatch, tmp_path, genuine):
    class _Response(io.BytesIO):
        headers = {"Content-Length": "4"}

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Response(b"MZ.."))
    monkeypatch.setattr(autodeps, "__file__", str(tmp_path / "autodeps.py"))
    monkeypatch.setattr(autodeps, "_mpv_download_status", {"state": "downloading"})
    if genuine:
        monkeypatch.setattr(autodeps, "_MPV_SHA256", hashlib.sha256(b"MZ..").hexdigest())

    autodeps._download_mpv_windows()

    assert autodeps._mpv_download_status["state"] == ("done" if genuine else "error")
    files = [p.name for p in tmp_path.rglob("*") if p.is_file()]
    assert files == (["mpv.exe"] if genuine else [])


@pytest.fixture()
def installed(monkeypatch):
    """Requirement lists that reached the installer."""
    calls = []
    monkeypatch.setattr(deps, "install", lambda reqs: calls.append(reqs) or {"ok": True})
    return calls


@pytest.mark.parametrize("trust,official_store,switch,runs", [
    ("unverified", True, "0", False), ("unverified", True, "1", True),
    ("verified", True, "0", True),
    # Any repository can write "official" into its own list.
    ("official", False, "0", False), ("official", False, "1", True),
])
def test_dependencies_follow_the_same_switch_as_the_module(
        app, monkeypatch, installed, trust, official_store, switch, runs):
    from mediaforge.web import db

    entry = store._normalize({"id": "mod", "trust": trust, "requirements": ["not-installed-xyz"]},
                             "https://store.example/index.json")
    monkeypatch.setattr(store, "extra_urls", lambda: ["https://extra.example"])
    monkeypatch.setattr(store, "fetch_index", lambda url, **k: {
        "ok": True, "modules": [entry] if (url == store.store_url()) is official_store else []})
    db.set_setting(store.ALLOW_UNVERIFIED_KEY, switch)
    try:
        assert store.install_requirements("mod")["ok"] is runs
    finally:
        db.set_setting(store.ALLOW_UNVERIFIED_KEY, "0")
    assert installed == ([["not-installed-xyz"]] if runs else [])


def test_dependencies_are_never_built_from_source(monkeypatch, tmp_path):
    """Building a source package runs its setup code on this machine."""
    argv = []

    def run(cmd, **kwargs):
        argv.append(cmd)
        raise OSError("not in a test")

    monkeypatch.setattr(deps, "pip_available", lambda: (True, ""))
    monkeypatch.setattr(deps, "deps_dir", lambda: tmp_path)
    monkeypatch.setattr(deps.subprocess, "run", run)
    deps.install(["not-installed-xyz"])
    assert "--only-binary=:all:" in argv[0]


def _windows_names(self, member, targetpath, pwd):
    name = "/".join(part.rstrip(" .") for part in member.filename.split("/"))
    target = Path(targetpath) / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(self.read(member))
    return str(target)


def test_only_what_the_signature_covers_is_unpacked(tmp_path, monkeypatch):
    """Python prefers a planted .pyc to the signed source next to it."""
    from mediaforge.web.thirdparties.signing import content_hash

    def package(*extra):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name in ("__init__.py", "static/app.js", *extra):
                zf.writestr("mod/" + name, "x")
        return buf.getvalue()

    clean = store._safe_extract(package(), "mod", tmp_path / "clean")
    # What zipfile does to names on Windows.
    monkeypatch.setattr(zipfile.ZipFile, "_extract_member", _windows_names)
    planted = store._safe_extract(
        package("__pycache__/__init__.cpython-312.pyc", "evil.pyc", "_vendor/evil.py",
                "__pycache__./app.cpython-312.pyc."),
        "mod", tmp_path / "planted")
    assert content_hash(planted) == content_hash(clean)
    assert sorted(p.name for p in planted.rglob("*") if p.is_file()) == ["__init__.py", "app.js"]
