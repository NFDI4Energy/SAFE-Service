"""
Per-session results root for the SAFE service.

Why: the original service keeps ALL uploads, metadata, configs and synthetic results in one
global results/ folder and synthesizes *every* CSV found there.  As soon as two people use
the service (e.g. embedded in CKAN) they would see / process / delete each other's data.

How: every /api/ request is bound (see api.py middleware) to results/sessions/<session-id>/.
results_root() returns that folder, so existing code only has to ask results_root() instead
of computing a fixed path.
"""
import contextvars
import os
import re
import shutil
import threading
import time
import uuid

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_RESULTS = os.environ.get("SAFE_RESULTS_DIR", os.path.join(PROJECT_ROOT, "results"))
SESSIONS_DIR = os.path.join(BASE_RESULTS, "sessions")
SESSION_TTL = int(os.environ.get("SAFE_SESSION_TTL_SECONDS", "3600"))

_SID = re.compile(r"^[0-9a-f]{32}$")
_root = contextvars.ContextVar("safe_results_root", default=None)


def new_session_id() -> str:
    return uuid.uuid4().hex


def is_valid_session_id(sid) -> bool:
    return bool(sid) and bool(_SID.match(sid))


def session_exists(sid) -> bool:
    """True only for sessions this server issued (and that were not purged/cleared)."""
    return is_valid_session_id(sid) and os.path.isdir(os.path.join(SESSIONS_DIR, sid))


def create_session() -> str:
    sid = new_session_id()
    os.makedirs(os.path.join(SESSIONS_DIR, sid), exist_ok=True)
    return sid


def results_root() -> str:
    """Results folder of the current request (global folder outside a request, e.g. CLI use)."""
    return _root.get() or BASE_RESULTS


def bind_session(sid: str):
    """Make results_root() point at this session's folder. Returns a token for unbind_session()."""
    path = os.path.join(SESSIONS_DIR, sid)
    if os.path.isdir(path):
        os.utime(path, None)  # keep-alive for the TTL purge
    return _root.set(path)


def unbind_session(token) -> None:
    _root.reset(token)


def clear_current_session() -> bool:
    """Delete the current session's folder. Refuses to touch anything outside sessions/."""
    root = _root.get()
    if not root or os.path.dirname(root) != SESSIONS_DIR:
        return False
    shutil.rmtree(root, ignore_errors=True)
    return True


class SessionPath(os.PathLike):
    """A path under results/ that is resolved against the *current* session on every use.

    Lets api.py keep its module-level constants (_UPLOADED_DATA_DIR, ...) unchanged in usage.
    """

    def __init__(self, *parts):
        self._parts = parts

    def __fspath__(self):
        return os.path.join(results_root(), *self._parts)

    def __str__(self):
        return self.__fspath__()

    __repr__ = __str__


def _newest_mtime(path: str) -> float:
    newest = os.path.getmtime(path)
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(dirpath, name)))
            except OSError:
                pass
    return newest


def purge_expired(now=None) -> int:
    """Remove session folders that were not touched for SESSION_TTL seconds."""
    now = now or time.time()
    removed = 0
    if not os.path.isdir(SESSIONS_DIR):
        return 0
    for name in os.listdir(SESSIONS_DIR):
        path = os.path.join(SESSIONS_DIR, name)
        try:
            if os.path.isdir(path) and now - _newest_mtime(path) > SESSION_TTL:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed


def start_purge_thread(interval: int = 600) -> None:
    def loop():
        while True:
            time.sleep(interval)
            purge_expired()

    threading.Thread(target=loop, name="safe-session-purge", daemon=True).start()
