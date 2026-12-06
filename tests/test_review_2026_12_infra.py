"""Regression tests for the 2026-12-05 review's infrastructure findings:
the pre-upgrade backup, the SDE download's temp file, the launcher's
health probe and the update check's feed parsing. Nothing here touches
the network — the HTTP in it is a MockTransport or a loopback stub."""

import http.server
import json
import os
import socket
import sqlite3
import threading
import time

import httpx
import pytest

from magoo import config, desktop, sdeimport, store, update


# ---------------------------------------------------------------------------
# store._backup_before_migrating: a failed backup leaves nothing behind
# ---------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "state.sqlite")
    c = sqlite3.connect(tmp_path / "state.sqlite")
    c.row_factory = sqlite3.Row
    yield c
    c.close()


class _FailingBackup:
    """A connection whose backup() dies the way a full disk does; all
    else is the real connection."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def backup(self, target):
        raise sqlite3.OperationalError("database or disk is full")


def _old_database(db):
    """A database with real data that predates the current schema."""
    store.ensure_schema(db)
    db.execute(
        "INSERT INTO pipeline (name, final_product_type_id, "
        "output_qty_per_run) VALUES ('canary', 42, 1)"
    )
    db.execute("PRAGMA user_version = 0")
    db.commit()


def _pipelines(path):
    c = sqlite3.connect(path)
    try:
        return [r[0] for r in c.execute("SELECT name FROM pipeline")]
    finally:
        c.close()


def test_a_failed_backup_leaves_no_file_and_the_next_start_snapshots(
    db, tmp_path
):
    """A backup that fails (disk full) must not leave an empty
    magoo-pre-*.sqlite: the next start took it for 'already snapshotted'
    and ran the one-way migration with no backup (review 2026-12-05)."""
    _old_database(db)
    backups = tmp_path / "backups"
    dest = backups / f"magoo-pre-{store.__version__}-s0.sqlite"

    store._backup_before_migrating(_FailingBackup(db))  # logged, not raised

    assert not dest.exists()
    assert list(backups.iterdir()) == [], "no temp or partial file is left"

    store._backup_before_migrating(db)  # the restart, disk freed

    assert _pipelines(dest) == ["canary"]
    assert [p.name for p in backups.iterdir()] == [dest.name]


def test_an_empty_backup_from_an_older_build_is_replaced(db, tmp_path):
    """Builds before the fix left a 0-byte file when the backup failed;
    it is not a snapshot and must not suppress the real one."""
    _old_database(db)
    backups = tmp_path / "backups"
    backups.mkdir()
    dest = backups / f"magoo-pre-{store.__version__}-s0.sqlite"
    dest.write_bytes(b"")

    store._backup_before_migrating(db)

    assert _pipelines(dest) == ["canary"]


def test_a_stale_partial_temp_from_a_killed_backup_is_not_reused(
    db, tmp_path
):
    """A process killed mid-backup cannot clean up; its partial temp file
    is cleared before the next backup instead of being opened as the
    target."""
    _old_database(db)
    backups = tmp_path / "backups"
    backups.mkdir()
    dest = backups / f"magoo-pre-{store.__version__}-s0.sqlite"
    (backups / (dest.name + ".tmp")).write_bytes(b"not a database" * 100)

    store._backup_before_migrating(db)

    assert _pipelines(dest) == ["canary"]
    assert [p.name for p in backups.iterdir()] == [dest.name]


def test_a_whole_backup_is_still_never_overwritten(db, tmp_path):
    _old_database(db)
    store._backup_before_migrating(db)
    dest = tmp_path / "backups" / f"magoo-pre-{store.__version__}-s0.sqlite"
    db.execute("UPDATE pipeline SET name = 'changed'")
    db.commit()

    store._backup_before_migrating(db)

    assert _pipelines(dest) == ["canary"]


# ---------------------------------------------------------------------------
# sdeimport.download_sde_zip: an interrupted download cleans up its .part
# ---------------------------------------------------------------------------


@pytest.fixture
def cache(tmp_path, monkeypatch):
    path = tmp_path / "sde"
    path.mkdir()
    monkeypatch.setattr(config, "SDE_CACHE_DIR", path)
    monkeypatch.setattr(
        config, "SDE_ZIP_URL_TEMPLATE", "https://sde.invalid/{build}.zip"
    )
    return path


class _DroppedStream(httpx.SyncByteStream):
    def __iter__(self):
        yield b"x" * 1024
        raise httpx.ReadTimeout("stalled")


def test_an_interrupted_download_removes_its_part_file(cache):
    """A timeout mid-body used to leave the ~100 MB per-process .part in
    the cache for good (review 2026-12-05)."""
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, stream=_DroppedStream())
    )
    with httpx.Client(transport=transport) as client:
        with pytest.raises(httpx.ReadTimeout):
            sdeimport.download_sde_zip(client, 123456)
    assert list(cache.iterdir()) == []


def test_a_raising_progress_callback_removes_the_part_file(cache):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"x" * 4096)
    )

    def progress(_event):
        raise KeyboardInterrupt

    with httpx.Client(transport=transport) as client:
        with pytest.raises(KeyboardInterrupt):
            sdeimport.download_sde_zip(client, 123456, progress=progress)
    assert list(cache.iterdir()) == []


def _aged(path, seconds):
    path.write_bytes(b"x")
    then = time.time() - seconds
    os.utime(path, (then, then))
    return path


def test_a_download_sweeps_parts_abandoned_by_killed_processes(cache):
    """A killed process cannot remove its own .part and no later download
    reuses the name; an old one goes, a fresh one (another process's
    download in flight) stays."""
    old = _aged(cache / "eve-online-static-data-111-jsonl.4242.part", 7200)
    fresh = _aged(cache / "eve-online-static-data-222-jsonl.4243.part", 60)
    other = _aged(cache / "notes.part", 7200)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"zip bytes")
    )
    with httpx.Client(transport=transport) as client:
        dest = sdeimport.download_sde_zip(client, 123456)

    assert dest.read_bytes() == b"zip bytes"
    assert not old.exists()
    assert fresh.exists() and other.exists()


def test_the_cache_prune_sweeps_abandoned_parts_too(cache):
    old = _aged(cache / "eve-online-static-data-111-jsonl.4242.part", 7200)
    fresh = _aged(cache / "eve-online-static-data-222-jsonl.4243.part", 60)

    sdeimport._prune_sde_cache(123456)

    assert not old.exists()
    assert fresh.exists()


# ---------------------------------------------------------------------------
# desktop.probe_health: never through a proxy
# ---------------------------------------------------------------------------


class _Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"app": "magoo"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Loopback6(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _loopback_stubs():
    """The stub on 127.0.0.1 and, where the platform has it, on ::1 at
    the same port — "localhost" may resolve to either first. Loopback
    only: a wildcard bind would listen on every interface of the machine
    running the tests."""
    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Health)]
    try:
        servers.append(
            _Loopback6(("::1", servers[0].server_address[1]), _Health)
        )
    except OSError:
        pass  # no IPv6 loopback, or the port is taken there
    return servers


def test_health_probe_ignores_a_configured_proxy(monkeypatch):
    """With HTTP_PROXY set and no loopback bypass, the default urllib
    opener sent the probe to the proxy and the launcher never saw its own
    server (review 2026-12-05). The proxy here is a closed loopback port,
    so a probe that used it would come back None."""
    servers = _loopback_stubs()
    threads = [
        threading.Thread(target=s.serve_forever, daemon=True) for s in servers
    ]
    for thread in threads:
        thread.start()
    try:
        for name in ("NO_PROXY", "no_proxy", "http_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        # urllib caches its default opener; drop it so the pre-fix code
        # would have picked the proxy up rather than a stale opener.
        monkeypatch.setattr(desktop.urllib.request, "_opener", None)

        port = servers[0].server_address[1]
        assert desktop.probe_health(port, timeout=5) == {"app": "magoo"}
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)


# ---------------------------------------------------------------------------
# update.fetch_latest: the highest version in the feed, not the first
# ---------------------------------------------------------------------------


def _feed(*titles):
    entries = "".join(
        f'  <entry><id>x</id><title>{t}</title><link href="https://e/"/></entry>\n'
        for t in titles
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        "  <title>Release notes from magoo</title>\n" + entries + "</feed>"
    )


def _fetch(monkeypatch, body):
    monkeypatch.setattr(config, "GITHUB_REPO", "someone/magoo")

    class Resp:
        headers = {"ETag": "W/abc"}

        def read(self, _n=None):
            return body.encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        update.urllib.request, "urlopen", lambda req, timeout=None: Resp()
    )
    return update.fetch_latest()


@pytest.mark.parametrize(
    "titles, expected",
    [
        # An older version listed first (the feed is ordered by commit
        # date): the numeric maximum wins, not feed position.
        (("v1.30.1", "v1.31.0", "v1.30.0"), "1.31.0"),
        # Numeric, not string, ordering.
        (("v1.9.0", "v1.10.0"), "1.10.0"),
        # A newest entry whose title is not a bare version used to be
        # skipped in favour of the older entry below it.
        (("Magoo v1.32.0", "v1.31.0"), "1.32.0"),
        # Different lengths compare padded: 1.31 is not above 1.31.1.
        (("v1.31", "v1.31.1"), "1.31.1"),
        (("1.21.0", "v1.19"), "1.21.0"),
        (("v2",), "2"),
        # A version glued to a suffix is a pre-release, never the newest
        # release: the old bare-title rule skipped it and so does this.
        (("v1.32.0-rc1", "v1.31.0"), "1.31.0"),
        (("v1.32.0rc1", "v1.32.0-beta.2", "v1.31.0"), "1.31.0"),
        (("v1.32.0-rc1",), None),
        # Punctuation after the version is not a suffix.
        (("Released v1.32.0.", "v1.31.0"), "1.32.0"),
        (("Magoo v1.32.0 - Alchemy for Profit",), "1.32.0"),
        # The feed's own <title> and a versionless entry name nothing.
        (("Nightly build", "Notes"), None),
        ((), None),
    ],
)
def test_fetch_latest_returns_the_highest_version_in_the_feed(
    monkeypatch, titles, expected
):
    assert _fetch(monkeypatch, _feed(*titles)) == (expected, "W/abc")


def test_a_feed_cut_off_mid_entry_still_parses(monkeypatch):
    """fetch_latest reads at most 200 kB, so the last entry can be cut."""
    body = _feed("v1.30.0", "v1.31.0")
    cut = body[: body.rindex("</title>") + len("</title>")]
    assert _fetch(monkeypatch, cut) == ("1.31.0", "W/abc")
