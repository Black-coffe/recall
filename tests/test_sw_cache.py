"""The service worker keeps no `/api/*` response in the browser cache (privacy-whole-1128 S3).

Static checks over `static/sw.js`: no fetch branch routes `/api/` to a cache, the CDN cache is its own,
and the version is bumped so `activate` deletes the old runtime cache holding stored API responses.
"""
from __future__ import annotations

import re
from pathlib import Path

SW = Path(__file__).resolve().parent.parent / "static" / "sw.js"


def _code() -> str:
    """sw.js without comments, so the changelog lines cannot satisfy or break a check."""
    src = SW.read_text(encoding="utf-8")
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", src)


def test_version_is_bumped():
    assert "const VERSION = 'recall-v105';" in SW.read_text(encoding="utf-8")


def test_no_api_cache_branch():
    code = _code()
    assert "RUNTIME_CACHE" not in code
    # the only `/api/` branch is the passthrough return (a bare `return;`, no respondWith)
    for line in (ln for ln in code.splitlines() if "'/api/'" in ln or '"/api/"' in ln):
        assert line.strip() == "if (url.pathname.startsWith('/api/')) return;", line


def test_api_navigation_is_not_stored():
    """A tab opened on an `/api/*` URL is a navigation: it must pass through before the
    network-first HTML branch, which stores what it fetches."""
    code = _code()
    fetch = code[code.index("addEventListener('fetch'"):]
    passthrough = "if (url.pathname.startsWith('/api/')) return;"
    assert passthrough in fetch
    assert fetch.index(passthrough) < fetch.index("req.mode === 'navigate'")


def test_cdn_has_its_own_cache():
    code = _code()
    assert re.search(r"const CDN_CACHE = `recall-cdn-\$\{VERSION\}`;", code)
    assert "cacheFirst(req, CDN_CACHE)" in code


def test_activate_keeps_only_current_caches():
    code = _code()
    body = code[code.index("addEventListener('activate'"):code.index("addEventListener('fetch'")]
    assert "k !== STATIC_CACHE && k !== CDN_CACHE" in body
    assert "caches.delete" in body


# ---- recording-save-cache-1202 S3: fresh UI code without Ctrl+Shift+R ----

def _block(code: str, head: str, nxt: str) -> str:
    start = code.index(head)
    return code[start:code.index(nxt, start)]


def test_static_is_network_first_with_cache_fallback():
    """`/static/*` asks the server first (revalidating the HTTP cache) and falls back to the cache
    only when the network fails; stale-while-revalidate served last session's code on F5."""
    code = _code()
    assert "staleWhileRevalidate" not in code
    fetch = code[code.index("addEventListener('fetch'"):]
    branch = fetch[fetch.index("url.pathname.startsWith('/static/')"):]
    branch = branch[:branch.index("return;")]
    assert "networkFirstStatic(req, STATIC_CACHE)" in branch
    helper = _block(code, "async function networkFirstStatic(", "\n}\n")
    assert "cache: 'no-cache'" in helper
    assert helper.index("fetch(") < helper.index("cache.match(req)")
    assert "cache.put(req" in helper


def test_install_activates_without_waiting():
    """A new worker takes over by itself; it no longer waits for a toast click."""
    code = _code()
    install = _block(code, "addEventListener('install'", "addEventListener('activate'")
    assert "self.skipWaiting()" in install
    # precache revalidates instead of copying a stale HTTP-cache entry
    assert "cache: 'no-cache'" in install
