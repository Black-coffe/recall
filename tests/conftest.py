"""Shared pytest fixtures."""
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
from urllib.parse import unquote

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Add the project root to sys.path so imports work
sys.path.insert(0, _ROOT)

# --- Isolation from the owner's live data (test-db-isolation-1128) ---------------------------------
# Set before any project import: config.py reads RECALL_DB / RECALL_RECORDING_DIR at class definition,
# and load_dotenv() does not override variables that are already set. Every test therefore runs on a
# temporary DB and recordings dir, and mcp_server talks to a dead port instead of the live app.
_SESSION_DIR = tempfile.mkdtemp(prefix="recall-tests-")
os.environ["RECALL_DB"] = os.path.join(_SESSION_DIR, "test.db")
os.environ["RECALL_RECORDING_DIR"] = os.path.join(_SESSION_DIR, "sessions")
os.environ["RECALL_API_URL"] = "http://127.0.0.1:9"
os.environ["RECALL_MCP_DEBUG_LOG"] = ""

_GUARD = "test isolation"
_LIVE_PORT = 5050
_LIVE_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}


def _norm(path) -> str:
    return os.path.normcase(os.path.realpath(path))


_LIVE_DB = _norm(os.path.join(_ROOT, "whisper_history.db"))
_LIVE_DB_FILES = {_LIVE_DB, _LIVE_DB + "-wal", _LIVE_DB + "-shm", _LIVE_DB + "-journal"}
_LIVE_DIRS = (_norm(os.path.join(_ROOT, "db_backups")), _norm(os.path.join(_ROOT, "recordings")))


# Every refusal is recorded: app code that catches the RuntimeError (best-effort `except Exception`)
# would otherwise hide it, so the session fails on any trip at the end (pytest_sessionfinish).
_TRIPS: list[str] = []


def _trip(message: str) -> RuntimeError:
    _TRIPS.append(message)
    return RuntimeError(message)


def _is_live_path(path) -> bool:
    p = _norm(path)
    return p in _LIVE_DB_FILES or any(p == d or p.startswith(d + os.sep) for d in _LIVE_DIRS)


def _sqlite_target(database, uri: bool):
    """The file a sqlite3.connect() call would open, or None for an in-memory/temp DB."""
    if isinstance(database, bytes):
        database = os.fsdecode(database)
    database = os.fspath(database)
    if uri and database.startswith("file:"):
        path = unquote(database[len("file:"):].split("?", 1)[0].split("#", 1)[0])
        if path.startswith("//"):          # file://host/path or file:///path
            path = path[2:]
            path = path[path.find("/"):] if "/" in path else ""
        if len(path) > 2 and path[0] == "/" and path[2] == ":":   # /E:/... on Windows
            path = path[1:]
        database = path
    if database in ("", ":memory:"):
        return None
    return database


_real_sqlite_connect = sqlite3.connect


def _guarded_sqlite_connect(database, *args, **kwargs):
    uri = kwargs.get("uri", args[6] if len(args) > 6 else False)
    target = _sqlite_target(database, bool(uri))
    if target is not None and _is_live_path(target):
        raise _trip(f"{_GUARD}: a test tried to open the owner's live data {target!r}; "
                    "use tmp_path or the session test DB (RECALL_DB)")
    return _real_sqlite_connect(database, *args, **kwargs)


sqlite3.connect = _guarded_sqlite_connect
sqlite3.dbapi2.connect = _guarded_sqlite_connect


def _check_address(address) -> None:
    if (isinstance(address, tuple) and len(address) >= 2 and address[1] == _LIVE_PORT
            and str(address[0]).lower() in _LIVE_HOSTS):
        raise _trip(f"{_GUARD}: a test tried to reach the live app at {address[0]}:{_LIVE_PORT}")


_real_socket_connect = socket.socket.connect
_real_socket_connect_ex = socket.socket.connect_ex


def _guarded_socket_connect(self, address):
    _check_address(address)
    return _real_socket_connect(self, address)


def _guarded_socket_connect_ex(self, address):
    _check_address(address)
    return _real_socket_connect_ex(self, address)


socket.socket.connect = _guarded_socket_connect
socket.socket.connect_ex = _guarded_socket_connect_ex


def _guard_session_store() -> None:
    """The recordings session store refuses the live recordings dir (the 2026-11-17 finalize)."""
    from app.services.recording import session_store

    real_init = session_store.SessionStore.__init__

    def guarded_init(self, base_dir, *args, **kwargs):
        if _is_live_path(base_dir):
            raise _trip(f"{_GUARD}: a test tried to open the live recordings dir {base_dir!s}")
        return real_init(self, base_dir, *args, **kwargs)

    session_store.SessionStore.__init__ = guarded_init


import pytest


def pytest_sessionfinish(session, exitstatus):
    if _TRIPS and not session.config.getoption("collectonly"):
        lines = [f"{_GUARD}: {len(_TRIPS)} attempt(s) to reach live data:", *sorted(set(_TRIPS))]
        sys.stderr.write("\n" + "\n".join(lines) + "\n")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_unconfigure(config):
    shutil.rmtree(_SESSION_DIR, ignore_errors=True)


# No test builds the recorder: an app.py imported by a test would otherwise run boot recovery on the
# live recordings/sessions/ and finalize the owner's call (2026-11-17, recording-recovery-live-guard).
# Set at import, before any test module imports config/app.py; the fixture below re-asserts it per test.
os.environ["RECORDING_ENABLED"] = "0"
_guard_session_store()


@pytest.fixture(autouse=True)
def _recorder_off(monkeypatch):
    """RECORDING_ENABLED=0 in every test, even after a test cleared the environment."""
    monkeypatch.setenv("RECORDING_ENABLED", "0")


@pytest.fixture(autouse=True)
def _ui_lang_auto(monkeypatch):
    """Interface language in tests — auto (→ Ukrainian), regardless of the owner's .env."""
    monkeypatch.setenv("RECALL_UI_LANG", "auto")


@pytest.fixture(autouse=True)
def _no_owner_api_key(monkeypatch):
    """No test sees the owner's ANTHROPIC_API_KEY. `import config` runs load_dotenv(.env) once at
    module level, so it is imported first and the key is dropped after; otherwise any test importing
    app.py/config leaks it and queued enrichment jobs call the live API. Tests needing a key set one."""
    import config  # noqa: F401 - trigger the one-time .env load before the key is removed
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _memory_keyring():
    """In-memory keyring: no test touches the real OS credential store."""
    import keyring
    import keyring.backend
    import keyring.errors

    class MemoryKeyring(keyring.backend.KeyringBackend):
        priority = 1

        def __init__(self):
            super().__init__()
            self._data = {}

        def get_password(self, service, username):
            return self._data.get((service, username))

        def set_password(self, service, username, password):
            self._data[(service, username)] = password

        def delete_password(self, service, username):
            if (service, username) not in self._data:
                raise keyring.errors.PasswordDeleteError("not found")
            del self._data[(service, username)]

    previous = keyring.get_keyring()
    keyring.set_keyring(MemoryKeyring())
    try:
        yield
    finally:
        keyring.set_keyring(previous)


class _DialogRecorder:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def __call__(self, title, text):
        self.calls.append((title, text))
        return self.answer


@pytest.fixture(autouse=True)
def dialog_stub(monkeypatch):
    """No test shows a window: the approval dialog answers No and records its calls."""
    from app.services import approvals
    stub = _DialogRecorder(approvals.IDNO)
    monkeypatch.setattr(approvals, "_show_dialog", stub)
    return stub


@pytest.fixture
def approve_dialogs(monkeypatch):
    """Opt-in: the approval dialog answers Yes (requested after dialog_stub, so it wins)."""
    from app.services import approvals
    stub = _DialogRecorder(approvals.IDYES)
    monkeypatch.setattr(approvals, "_show_dialog", stub)
    return stub


class _NoticeRecorder:
    """Stands in for start_notice.notify_start: answers ``shown`` and records each call's kwargs."""

    def __init__(self):
        self.shown = True
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return self.shown


@pytest.fixture(autouse=True)
def notice_stub(monkeypatch, request):
    """No test posts a real toast: an agent-class start sees the notice as shown. After each test
    every duration timer is cancelled and the stopping registry is cleared. tests/test_start_notice.py
    keeps the real notify_start (it stubs the posting layer itself), so the gate is tested, not the stub."""
    from app.services.recording import start_notice, stop_control
    stub = _NoticeRecorder()
    if request.module.__name__.rpartition(".")[2] != "test_start_notice":
        monkeypatch.setattr(start_notice, "notify_start", stub)
    yield stub
    stop_control.reset()


@pytest.fixture
def notice_down(notice_stub):
    """Opt-in: the start toast cannot be shown (no visible desktop)."""
    notice_stub.shown = False
    return notice_stub
