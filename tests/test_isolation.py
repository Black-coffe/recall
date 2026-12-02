"""Test isolation from the owner's live data (test-db-isolation-1128 S1).

The whole pytest session runs on a temporary DB and a temporary recordings dir set by
tests/conftest.py before any project import, and a session-wide guard makes a connection to the
live DB, its backups, the live recordings dir or the live app port fail loudly.

Imports config and mcp_server only, never app.py.
"""
from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import config
import mcp_server

ROOT = Path(config.__file__).resolve().parent
LIVE_DB = ROOT / "whisper_history.db"
LIVE_RECORDINGS = ROOT / "recordings" / "sessions"
GUARD = "test isolation"


def _norm(p) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def _inside(child, parent) -> bool:
    c, p = _norm(child), _norm(parent)
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


def _trips() -> list:
    """The guard's record of refusals (tests/conftest.py `_TRIPS`, via the patched connect)."""
    return sqlite3.connect.__globals__["_TRIPS"]


def _expect_refused(call):
    """`call()` must raise the guard's error; anything it opened by mistake is closed. An expected
    refusal is taken off the guard's record, so the session does not fail on it."""
    before = len(_trips())
    try:
        opened = call()
    except Exception as exc:  # noqa: BLE001 - the message decides, below
        assert GUARD in str(exc), f"raised, but not by the guard: {exc!r}"
        assert len(_trips()) == before + 1, "the refusal was not recorded"
        del _trips()[before:]
        return
    try:
        opened.close()
    except Exception:  # noqa: BLE001 - only cleanup of a wrongly opened handle
        pass
    pytest.fail("the guard did not refuse the call")


# ----------------------------------------------------------------- the seam


def test_database_is_in_the_session_temp_dir():
    db = Path(config.current_config.DATABASE)
    assert db.is_absolute(), db
    assert _norm(db) != _norm(LIVE_DB)
    assert _inside(db, tempfile.gettempdir()), db


def test_mcp_server_db_path_is_the_test_db():
    assert _norm(mcp_server.DB_PATH) == _norm(config.current_config.DATABASE)
    assert _norm(mcp_server.DB_PATH) != _norm(LIVE_DB)


def test_recording_dir_is_in_the_session_temp_dir():
    rec = Path(config.current_config.RECORDING_DIR)
    assert not _inside(rec, ROOT / "recordings"), rec
    assert _inside(rec, tempfile.gettempdir()), rec
    # one session dir holds both the DB and the recordings
    assert _norm(rec.parent) == _norm(Path(config.current_config.DATABASE).parent)


def test_testing_config_follows_the_seam():
    assert _norm(config.TestingConfig.DATABASE) == _norm(config.current_config.DATABASE)


def test_unset_seam_keeps_the_live_paths_absolute(tmp_path):
    """Production: with RECALL_DB/RECALL_RECORDING_DIR unset, a fresh Config opens the same live
    file as before, now as an absolute path independent of the working directory."""
    env = {k: v for k, v in os.environ.items() if k not in ("RECALL_DB", "RECALL_RECORDING_DIR")}
    code = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); import config; "
            "print(config.Config.DATABASE); print(config.Config.RECORDING_DIR); "
            "print(config.Config.DATABASE_BACKUP_FOLDER)")
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    database, recording_dir, backups = out.stdout.strip().splitlines()
    assert database == str(ROOT / "whisper_history.db")
    assert Path(recording_dir) == ROOT / "recordings" / "sessions"
    assert Path(backups) == ROOT / "db_backups"


# ----------------------------------------------------------------- the guard


def test_guard_refuses_the_live_db():
    _expect_refused(lambda: sqlite3.connect(str(LIVE_DB)))


def test_guard_refuses_the_live_db_in_other_spellings(monkeypatch):
    _expect_refused(lambda: sqlite3.connect(LIVE_DB))
    _expect_refused(lambda: sqlite3.connect(os.fsencode(str(LIVE_DB))))
    _expect_refused(lambda: sqlite3.dbapi2.connect(str(LIVE_DB)))
    _expect_refused(lambda: sqlite3.connect(str(LIVE_DB).upper()))
    _expect_refused(lambda: sqlite3.connect(f"file:{LIVE_DB.as_posix()}?mode=ro", uri=True))
    _expect_refused(lambda: sqlite3.connect(f"file:///{LIVE_DB.as_posix()}?mode=ro", uri=True))
    _expect_refused(lambda: sqlite3.connect(str(LIVE_DB) + "-wal"))
    _expect_refused(lambda: sqlite3.connect(str(LIVE_DB) + "-shm"))
    monkeypatch.chdir(ROOT)
    _expect_refused(lambda: sqlite3.connect("whisper_history.db"))


def test_guard_refuses_backups_and_live_recordings():
    # A probe dir that does not exist: without the guard sqlite fails to open, with another message.
    _expect_refused(lambda: sqlite3.connect(str(ROOT / "db_backups" / "__probe__" / "x.db")))
    _expect_refused(lambda: sqlite3.connect(str(ROOT / "recordings" / "__probe__" / "x.db")))


def test_guard_lets_temp_and_memory_dbs_through(tmp_path):
    sqlite3.connect(":memory:").close()
    sqlite3.connect(str(tmp_path / "ok.db")).close()
    sqlite3.connect(config.current_config.DATABASE).close()


def test_guard_refuses_the_live_app_port():
    for host, family in (("127.0.0.1", socket.AF_INET), ("localhost", socket.AF_INET),
                         ("::1", socket.AF_INET6)):
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(1)
        try:
            _expect_refused(lambda: s.connect((host, 5050)))
            _expect_refused(lambda: s.connect_ex((host, 5050)))
        finally:
            s.close()


def test_guard_refuses_the_live_session_store():
    from app.services.recording.session_store import SessionStore
    _expect_refused(lambda: SessionStore(LIVE_RECORDINGS))
