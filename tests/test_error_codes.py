"""The error-code table covers every literal and every code built at runtime, and MCP errors
share one envelope."""
import ast
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

import mcp_server
from app.core.error_codes import ERROR_CODES, code_for_status, status_for

ROOT = Path(__file__).resolve().parent.parent
# `error_code=`/`"error_code":` plus the positional helpers `_err('CODE', ...)` and
# `_internal_error_response('CODE')` — a code passed by position must not slip past the scan.
_LITERAL = re.compile(
    r"""(?:error_code["']?\s*[:=]|\b_err\(|\b_internal_error_response\()\s*["']([A-Z][A-Z_]+)["']""")

C9_CODES = [
    "HOST_REJECTED", "ORIGIN_REJECTED", "JOB_FAILED", "JOB_CRASHED", "INVALID_ARGUMENT", "NOT_FOUND",
    "TOO_MANY_WAITERS", "MCP_READONLY", "SECRET_IN_ARGUMENT", "INVALID_ACTION", "PRIVATE",
    "MCP_VISUAL_OFF", "MCP_VISUAL_TEXT_ONLY", "PRIVACY_CHECK_FAILED", "AMBIGUOUS_SESSION",
    "APP_UNREACHABLE", "BAD_REQUEST", "UNAUTHORIZED", "FORBIDDEN", "CONFLICT", "RATE_LIMITED",
    "INTERNAL_ERROR", "UNAVAILABLE",
]


def _unknown_codes(text: str) -> set:
    return {c for c in _LITERAL.findall(text) if c not in ERROR_CODES}


def _sources():
    yield ROOT / "mcp_server.py"
    yield from sorted((ROOT / "app" / "blueprints").glob("*.py"))
    yield ROOT / "app" / "core" / "auth.py"
    yield ROOT / "app" / "core" / "approval_gate.py"


def test_every_literal_is_in_the_table():
    missing = {}
    for path in _sources():
        bad = _unknown_codes(path.read_text(encoding="utf-8"))
        if bad:
            missing[path.name] = sorted(bad)
    assert not missing


def test_scan_fires_on_unknown_code():
    assert _unknown_codes('{"error_code": "NOPE_X"}') == {"NOPE_X"}
    assert _unknown_codes("jsonify(error_code='NOPE_Y')") == {"NOPE_Y"}
    assert _unknown_codes('error_code="NOT_FOUND"') == set()
    assert _unknown_codes("return _err('NOPE_Z', 'mail.err.x', 400)") == {"NOPE_Z"}
    assert _unknown_codes("return _internal_error_response('NOPE_W')") == {"NOPE_W"}
    assert _unknown_codes("_err('INVALID_ADDRESS', 'k', 400)") == set()


def test_mail_error_codes_are_in_the_table():
    from app.services import mail_imap
    for code in (mail_imap.AUTH_FAILED, mail_imap.CONNECT_FAILED,
                 mail_imap.FOLDER_MISSING, mail_imap.PROTOCOL):
        assert code in ERROR_CODES, code
    for code in ("INVALID_ADDRESS", "NO_PASSWORD", "MAIL_POLLER_OFF",
                 "PRIVATE_CATEGORY_CHANGE", "DB_ERROR"):
        assert code in ERROR_CODES, code


def test_c9_codes_present():
    for code in C9_CODES:
        assert code in ERROR_CODES
    assert status_for("MCP_READONLY") == 403
    assert code_for_status(404) == "NOT_FOUND"
    assert code_for_status(500) == "INTERNAL_ERROR"


def test_table_does_not_pull_flask():
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys; import app.core.error_codes; "
         "print('flask' in sys.modules)"],
        cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.stdout.strip().splitlines()[-1] == "False", out.stderr
    src = (ROOT / "app" / "core" / "error_codes.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(from|import)\s+(app|flask)", src, re.M)


# --- codes built at runtime (N29): the `ast` scan below -------------------------------------
#
# A code slot is a `"error_code"` dict key, an `error_code=` keyword, or an assignment to
# `x["error_code"]` / `x.error_code`. Its value is resolved to the literals it draws from:
# a literal, `a if c else b`, `a or b`, a local or module name, a parameter (through every call
# of the function in the same module, and of a module-level function also through every call in
# another module that imports it, as `mod.fn(...)` or `from mod import fn`, so helpers such as
# `_err(code, ...)` or `retranscribe.error_body(code)` need no list), a module-level dict looked
# up by `[k]` or `.get(k, default)`, and `code_for_status(...)`. A parameter that is also the key
# of a module-level dict (`ERRORS[code]`) makes that dict's string keys codes too.
# Anything else must be listed in `_RUNTIME_SITES` by file, enclosing function and expression.
#
# Not codes, so not scanned: `last_error_code` (a DB data value of watched folders and mail
# accounts, stored, not answered), and the auth gate's `code` key (`HOST_REJECTED`,
# `ORIGIN_REJECTED`, `TG_INIT_DATA_INVALID`): the slot key is exactly `error_code`.

_RUNTIME_SOURCES = (ROOT / "mcp_server.py", *sorted((ROOT / "app").rglob("*.py")))


def _class_sources():
    """Where exception classes and their constructions are looked up."""
    yield ROOT / "mcp_server.py"
    yield from sorted((ROOT / "app").rglob("*.py"))


class _Raised:
    """The codes a class (and its subclasses) is built with across the tree: the positional
    argument `index` or the keyword `kw`. `optional`: a call without it carries no code.
    `by_name`: the class name itself is a code when no code is passed (`WhisperUIException`)."""

    def __init__(self, cls, index=0, kw="code", optional=False, by_name=False):
        self.cls, self.index, self.kw, self.optional, self.by_name = cls, index, kw, optional, by_name


class _ErrorCodeAttr:
    """Any `error_code` attribute of an exception: `job_queue` keeps an UPPER_SNAKE one."""

    def __init__(self, *extra):
        self.extra = extra


# Classes in the tree that define an `error_code` attribute (`self.error_code = ...` or a
# class-level assignment), and how their value is built. `job_queue._runner` passes any of them
# through, so a new class must be pinned here (`test_error_code_attr_classes_are_pinned`).
_ERROR_CODE_CLASSES = {
    "ModelDownloadError": _Raised("ModelDownloadError"),
    "RetranscribeError": _Raised("RetranscribeError"),
    "TranscribeError": _Raised("TranscribeError"),
    "TranscriptAIError": _Raised("TranscriptAIError"),
    "WhisperUIException": _Raised("WhisperUIException", index=1, kw="error_code",
                                  optional=True, by_name=True),
}

_START_SESSION_CODES = (
    "RECORDING_DISABLED", "NO_STREAMS", "INVALID_ARGUMENT", "UNSUPPORTED_SOURCE_SPEC",
    "SESSION_LIMIT", "NOTIFY_UNAVAILABLE", "DEVICE_ACCESS_DENIED", "RECORDING_START_FAILED",
    "INTERNAL",
)

# A pass-through of a code some other slot already put in a body: any table code.
_ECHO = tuple(sorted(ERROR_CODES))

# Non-literal sites the resolver cannot follow: (file, enclosing function, expression) -> values.
_RUNTIME_SITES = {
    ("app/blueprints/mail.py", "_mail_error", "exc.code"): _Raised("MailError"),
    ("app/blueprints/mail.py", "_google_error", "exc.code"): _Raised("GoogleError"),
    # the JSON body of `_start_session` (its own refusals), read back by the call autoprompt
    ("app/blueprints/recording.py", "start_call_recording", "payload.get('error_code')"):
        _START_SESSION_CODES,
    ("app/blueprints/recording.py", "get_live_video", "e.code"): _Raised("LiveFramesError"),
    ("app/blueprints/recording.py", "get_live_frame", "e.code"): _Raised("LiveFramesError"),
    ("app/blueprints/recording.py", "get_live_frames", "e.code"): _Raised("LiveFramesError"),
    ("app/blueprints/system.py", "download_model", "e.code"): _Raised("ModelDownloadError"),
    ("app/blueprints/system.py", "models_download_job", "e.code"): _Raised("ModelDownloadError"),
    ("app/blueprints/transcription.py", "_timeline_error", "exc.code"): _Raised("TimelineError"),
    ("app/blueprints/transcription.py", "retranscribe_transcription", "e.code"):
        _Raised("RetranscribeError"),
    # the audit row echoes the code a response body already carried (scanned at its own site)
    ("app/core/audit_hooks.py", "_audit_after", "_error_code(response)"): _ECHO,
    # the class-name fallback: `job_queue` answers it only when UPPER_SNAKE (the `by_name` part of
    # the WhisperUIException pin checks those), any other name as JOB_FAILED
    ("app/core/exceptions.py", "__init__", "self.__class__.__name__"): ("JOB_FAILED",),
    ("app/services/approval_summaries.py", "_retranscribe_evict", "exc.code"):
        _Raised("RetranscribeError"),
    ("app/services/google_drive.py", "sync_account", "exc.code"): _Raised("GoogleError"),
    ("app/services/mail_sync.py", "_sync_google_account", "exc.code"): _Raised("GoogleError"),
    ("app/services/mail_sync.py", "sync_account", "exc.code"): _Raised("MailError"),
    # `self.error_code = code` in `__init__`: the codes the class is built with
    ("app/services/transcript_ai.py", "__init__", "super().__init__(message)"):
        _Raised("TranscriptAIError"),
    ("app/services/transcript_ai.py", "body", "self.code"): _Raised("TranscriptAIError"),
    ("app/services/transcription_run.py", "sync_body", "self.code"): _Raised("TranscribeError"),
    ("app/services/transcription_run.py", "async_body", "self.code"): _Raised("TranscribeError"),
    # a job's code: the one `_runner` stored (an exception's attribute or JOB_FAILED) ...
    ("app/services/job_queue.py", "_runner", "getattr(e, 'error_code', None)"): _ErrorCodeAttr(),
    ("app/services/job_queue.py", "to_dict", "self.error_code"): _ErrorCodeAttr("JOB_FAILED"),
    # ... or the same value read back from `jobs.meta_json` after a restart
    ("app/services/job_queue.py", "_load_finished", "error_code"): _ErrorCodeAttr("JOB_FAILED"),
}


class _Module:
    def __init__(self, text: str, name: str):
        self.name = name
        dotted = name[:-3].replace("/", ".") if name.endswith(".py") else name
        self.dotted = dotted[:-len(".__init__")] if dotted.endswith(".__init__") else dotted
        self.tree = ast.parse(text)
        self.parent = {}
        self.module_aliases = {}   # local name -> dotted module (`import a.b as m`, `from a import b`)
        self.func_imports = {}     # local name -> (dotted module, function name)
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
            if isinstance(node, ast.Import):
                for al in node.names:
                    if al.asname:
                        self.module_aliases[al.asname] = al.name
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for al in node.names:
                    local = al.asname or al.name
                    self.module_aliases[local] = f"{node.module}.{al.name}"
                    self.func_imports[local] = (node.module, al.name)
        self.consts = {}
        for st in self.tree.body:
            targets = st.targets if isinstance(st, ast.Assign) else (
                [st.target] if isinstance(st, ast.AnnAssign) and st.value is not None else [])
            for t in targets:
                if isinstance(t, ast.Name):
                    self.consts.setdefault(t.id, []).append(st.value)

    def func_of(self, node):
        node = self.parent.get(node)
        while node is not None and not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            node = self.parent.get(node)
        return node

    def where(self, node) -> str:
        fn = self.func_of(node)
        return getattr(fn, "name", "<lambda>") if fn is not None else "<module>"


def _callee(call: ast.Call):
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None


def _slots(mod: _Module):
    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == "error_code":
                    yield v
        elif isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "error_code":
                    yield kw.value
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if (isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant)
                        and t.slice.value == "error_code") or (
                        isinstance(t, ast.Attribute) and t.attr == "error_code"):
                    yield node.value


class _Scan:
    """Resolves every code slot of the given modules; collects codes and unresolved sites."""

    def __init__(self, listed: dict, class_modules, error_code_classes: dict):
        self.listed = listed
        self.class_modules = list(class_modules)
        self.error_code_classes = error_code_classes
        self.used = set()
        self.found = {}       # (file, line) -> codes
        self.uncovered = []   # (file, line, function, expression)
        self._spec_cache = {}
        self._calls = None

    def calls_named(self, name: str) -> list:
        """(module, call) for every call whose callee is `name`, across the class modules."""
        if self._calls is None:
            self._calls = {}
            for m in self.class_modules:
                for c in ast.walk(m.tree):
                    if isinstance(c, ast.Call) and _callee(c):
                        self._calls.setdefault(_callee(c), []).append((m, c))
        return self._calls.get(name, [])

    def callers(self, mod: _Module, fn) -> list:
        """The calls of `fn`: in its own module by name; in another module only when that module
        imports `fn` from `mod` (`mod.fn(...)` or `from mod import fn`)."""
        out = [(mod, c) for c in ast.walk(mod.tree)
               if isinstance(c, ast.Call) and _callee(c) == fn.name]
        if not isinstance(mod.parent.get(fn), ast.Module):
            return out
        for other, c in self.calls_named(fn.name):
            if other is mod:
                continue
            f = c.func
            if isinstance(f, ast.Attribute):
                ok = (isinstance(f.value, ast.Name)
                      and other.module_aliases.get(f.value.id) == mod.dotted)
            else:
                ok = other.func_imports.get(f.id) == (mod.dotted, fn.name)
            if ok:
                out.append((other, c))
        return out

    def dict_keys(self, mod: _Module, fn, param: str) -> set:
        """String keys of a module-level dict that `fn` indexes by `param` (`D[p]`, `D.get(p)`)."""
        out = set()
        for n in ast.walk(fn):
            table, key = None, None
            if isinstance(n, ast.Subscript):
                table, key = n.value, n.slice
            elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                  and n.func.attr == "get" and n.args):
                table, key = n.func.value, n.args[0]
            if not (isinstance(key, ast.Name) and key.id == param
                    and isinstance(table, ast.Name) and table.id in mod.consts):
                continue
            for d in mod.consts[table.id]:
                if isinstance(d, ast.Dict):
                    keys = {k.value for k in d.keys
                            if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                    self.found.setdefault((mod.name, d.lineno), set()).update(keys)
                    out |= keys
        return out

    def module(self, mod: _Module):
        for slot in _slots(mod):
            self.found.setdefault((mod.name, slot.lineno), set()).update(
                self.resolve(mod, slot, frozenset()))

    def problems(self) -> list:
        out = [f"{f}:{line} {fn}: `{expr}` is not resolvable and not in _RUNTIME_SITES"
               for f, line, fn, expr in self.uncovered]
        out += [f"{f}:{line}: {code} is not in ERROR_CODES"
                for (f, line), codes in sorted(self.found.items())
                for code in sorted(codes - set(ERROR_CODES))]
        return out

    def unresolved(self, mod: _Module, node) -> set:
        key = (mod.name, mod.where(node), ast.unparse(node))
        if key in self.listed:
            self.used.add(key)
            return self.values(self.listed[key])
        self.uncovered.append((mod.name, node.lineno, key[1], key[2]))
        return set()

    def values(self, spec) -> set:
        if isinstance(spec, tuple):
            return set(spec)
        if id(spec) not in self._spec_cache:
            self._spec_cache[id(spec)] = set()  # a cycle contributes nothing new
            if isinstance(spec, _ErrorCodeAttr):
                out = set(spec.extra)
                for sub in self.error_code_classes.values():
                    out |= self.values(sub)
            else:
                out = self.raised(spec)
            self._spec_cache[id(spec)] = out
        return self._spec_cache[id(spec)]

    def raised(self, spec: _Raised) -> set:
        names, bases = {spec.cls}, {}
        for mod in self.class_modules:
            for node in ast.walk(mod.tree):
                if isinstance(node, ast.ClassDef):
                    bases[node.name] = {b.id if isinstance(b, ast.Name) else getattr(b, "attr", "")
                                        for b in node.bases}
        grew = True
        while grew:
            more = {c for c, bs in bases.items() if bs & names} - names
            names |= more
            grew = bool(more)
        out = set()
        if spec.by_name:
            from app.services.job_queue import _ERROR_CODE_RE
            out |= {n for n in names if _ERROR_CODE_RE.match(n)}
        for mod in self.class_modules:
            for call in ast.walk(mod.tree):
                if not (isinstance(call, ast.Call) and _callee(call) in names):
                    continue
                arg = next((kw.value for kw in call.keywords if kw.arg == spec.kw), None)
                if arg is None and spec.index < len(call.args):
                    arg = call.args[spec.index]
                if arg is not None and not any(
                        isinstance(a, ast.Starred) for a in call.args[:spec.index + 1]):
                    codes = self.resolve(mod, arg, frozenset())
                    self.found.setdefault((mod.name, call.lineno), set()).update(codes)
                    out |= codes
                elif not spec.optional:
                    out |= self.unresolved(mod, call)
        return out

    def resolve(self, mod: _Module, node, seen) -> set:
        if id(node) in seen:
            return set()
        seen = seen | {id(node)}

        def r(n):
            return self.resolve(mod, n, seen)
        if isinstance(node, ast.Constant):
            if node.value is None:
                return set()
            if isinstance(node.value, str):
                return {node.value}
        elif isinstance(node, ast.IfExp):
            return r(node.body) | r(node.orelse)
        elif isinstance(node, ast.BoolOp):
            return set().union(*(r(v) for v in node.values))
        elif isinstance(node, ast.Name):
            return self.name(mod, node, seen)
        elif isinstance(node, ast.Call) and _callee(node) == "code_for_status":
            return {code_for_status(s) for s in range(400, 600)}
        elif isinstance(node, (ast.Subscript, ast.Call)):
            table, default = None, None
            if isinstance(node, ast.Subscript):
                table = node.value
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                table = node.func.value
                default = node.args[1] if len(node.args) > 1 else None
            if isinstance(table, ast.Name) and table.id in mod.consts and all(
                    isinstance(v, ast.Dict) for v in mod.consts[table.id]):
                out = set() if default is None else r(default)
                for d in mod.consts[table.id]:
                    for v in d.values:
                        out |= r(v)
                return out
        return self.unresolved(mod, node)

    def name(self, mod: _Module, node: ast.Name, seen) -> set:
        fn = mod.func_of(node)
        while fn is not None:
            a = fn.args
            if node.id in [p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)]:
                if isinstance(fn, ast.Lambda):
                    return self.unresolved(mod, node)
                return self.param(mod, fn, node, seen)
            binds = [n for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == node.id
                     and isinstance(n.ctx, ast.Store)]
            if binds:
                out = set()
                for b in binds:
                    st = mod.parent[b]
                    if (isinstance(st, ast.Assign) and b in st.targets) or (
                            isinstance(st, ast.AnnAssign) and st.value is not None):
                        out |= self.resolve(mod, st.value, seen)
                    else:  # a tuple unpack, a loop or `as` target
                        out |= self.unresolved(mod, node)
                return out
            fn = mod.func_of(fn)
        if node.id in mod.consts:
            return set().union(*(self.resolve(mod, v, seen) for v in mod.consts[node.id]))
        return self.unresolved(mod, node)

    def param(self, mod: _Module, fn, node: ast.Name, seen) -> set:
        a = fn.args
        positional = [p.arg for p in (*a.posonlyargs, *a.args)]
        method = bool(positional) and positional[0] in ("self", "cls")
        calls = self.callers(mod, fn)
        keys = self.dict_keys(mod, fn, node.id)
        if not calls:
            return keys | self.unresolved(mod, node)
        defaults = dict(zip(positional[::-1], a.defaults[::-1]))
        defaults.update({p.arg: d for p, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None})
        out = set(keys)
        for cmod, call in calls:
            arg = next((kw.value for kw in call.keywords if kw.arg == node.id), None)
            if arg is None and node.id in positional:
                i = positional.index(node.id) - (
                    1 if method and isinstance(call.func, ast.Attribute) else 0)
                if any(isinstance(x, ast.Starred) for x in call.args[:i + 1]):
                    out |= self.unresolved(cmod, call)
                    continue
                if i < len(call.args):
                    arg = call.args[i]
            if arg is None and node.id in defaults:  # the default lives in the function's module
                out |= self.resolve(mod, defaults[node.id], seen)
                continue
            if arg is None:
                out |= self.unresolved(cmod, call)
                continue
            codes = self.resolve(cmod, arg, seen)
            if cmod is not mod:  # name the caller's line too, not only the helper's slot
                self.found.setdefault((cmod.name, call.lineno), set()).update(codes)
            out |= codes
        return out


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


_TREE = {}


def _tree_module(path: Path) -> _Module:
    if path not in _TREE:
        _TREE[path] = _Module(path.read_text(encoding="utf-8"), _rel(path))
    return _TREE[path]


def _tree_scan() -> _Scan:
    scan = _Scan(_RUNTIME_SITES, (_tree_module(p) for p in _class_sources()), _ERROR_CODE_CLASSES)
    for path in _RUNTIME_SOURCES:
        scan.module(_tree_module(path))
    return scan


def _text_scan(src, listed=None, classes=None) -> list:
    """`src`: one module's text (named `x.py`) or {file name: text} for several modules."""
    mods = [_Module(t, n) for n, t in ({"x.py": src} if isinstance(src, str) else src).items()]
    scan = _Scan(listed or {}, mods, classes or {})
    for mod in mods:
        scan.module(mod)
    return scan.problems()


def test_runtime_codes_are_in_the_table():
    scan = _tree_scan()
    assert scan.problems() == []
    assert set(_RUNTIME_SOURCES) >= set(_sources())


def test_listed_runtime_sites_still_exist():
    scan = _tree_scan()
    for spec in _ERROR_CODE_CLASSES.values():
        scan.values(spec)
    stale = sorted(set(_RUNTIME_SITES) - scan.used)
    assert stale == [], f"listed in _RUNTIME_SITES but gone from the source: {stale}"


def test_listed_runtime_values_are_in_the_table():
    scan = _tree_scan()
    for key, spec in _RUNTIME_SITES.items():
        codes = scan.values(spec)
        assert codes, key
        assert codes <= set(ERROR_CODES), (key, sorted(codes - set(ERROR_CODES)))
    assert scan.problems() == []


def test_error_code_attr_classes_are_pinned():
    """`job_queue` passes through any UPPER_SNAKE `error_code` attribute: every class that
    defines one is pinned, and the codes it is built with are in the table."""
    defined = set()
    for path in _class_sources():
        for node in ast.walk(_tree_module(path).tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for st in ast.walk(node):
                targets = st.targets if isinstance(st, ast.Assign) else []
                if any((isinstance(t, ast.Attribute) and t.attr == "error_code"
                        and isinstance(t.value, ast.Name) and t.value.id == "self")
                       or (isinstance(t, ast.Name) and t.id == "error_code" and st in node.body)
                       for t in targets):
                    defined.add(node.name)
    assert defined == set(_ERROR_CODE_CLASSES)
    scan = _tree_scan()
    for name, spec in _ERROR_CODE_CLASSES.items():
        codes = scan.values(spec)
        assert codes <= set(ERROR_CODES), (name, sorted(codes - set(ERROR_CODES)))
    assert scan.problems() == []


def test_code_for_status_answers_a_table_code():
    for status in range(400, 600):
        assert code_for_status(status) in ERROR_CODES, status


def test_runtime_scan_fires():
    # an f-string or a concatenation is never resolvable
    assert _text_scan('def f(x):\n    return {"error_code": f"E_{x}"}\n') == [
        'x.py:2 f: `f\'E_{x}\'` is not resolvable and not in _RUNTIME_SITES']
    assert _text_scan('def f(x):\n    return dict(error_code="E_" + x)\n')
    # a variable fed from a mapping that holds an unknown code
    src = ('_M = {"a": "NOT_FOUND", "b": "NOPE_M"}\n'
           'def f(k):\n    code = _M.get(k)\n    return {"error_code": code}\n')
    assert _text_scan(src) == ["x.py:4: NOPE_M is not in ERROR_CODES"]
    # an attribute pass-through from an unlisted class, then listed with a class building NOPE_B
    src = ('class BoomError(Exception):\n    pass\n'
           'def g():\n    raise BoomError("NOPE_B")\n'
           'def f(exc):\n    return jsonify(error_code=exc.code)\n')
    assert _text_scan(src) == ["x.py:6 f: `exc.code` is not resolvable and not in _RUNTIME_SITES"]
    listed = {("x.py", "f", "exc.code"): _Raised("BoomError")}
    assert "x.py:4: NOPE_B is not in ERROR_CODES" in _text_scan(src, listed)
    # a helper's parameter is followed to its callers
    src = ('def _err(code, key):\n    return {"error_code": code}\n'
           'def f():\n    return _err("NOPE_H", "k")\n')
    assert _text_scan(src) == ["x.py:2: NOPE_H is not in ERROR_CODES"]


def _mutated_tree_problems(path: str, change) -> list:
    """The tree scan with one real file's text replaced by `change(text)`."""
    target = ROOT / path
    text = change(target.read_text(encoding="utf-8"))
    assert text != target.read_text(encoding="utf-8"), path
    mods = {p: (_Module(text, path) if p == target else _tree_module(p)) for p in _class_sources()}
    scan = _Scan(_RUNTIME_SITES, mods.values(), _ERROR_CODE_CLASSES)
    for p in _RUNTIME_SOURCES:
        scan.module(mods[p])
    return scan.problems()


_APPEND_CONCAT = "\n\ndef _mut(x):\n    return _retranscribe_error('E_' + x)\n"
_APPEND_UNKNOWN = "\n\ndef _mut():\n    return _retranscribe_error('NOPE_R')\n"
_APPEND_FSTRING = "\n\ndef _mut(x):\n    return {'error_code': f'E_{x}'}\n"


@pytest.mark.parametrize("path,change,expected", [
    ("app/blueprints/transcription.py", lambda t: t + _APPEND_CONCAT,
     "_mut: `'E_' + x` is not resolvable"),
    ("app/blueprints/transcription.py", lambda t: t + _APPEND_UNKNOWN,
     ": NOPE_R is not in ERROR_CODES"),
    ("app/services/retranscribe.py",
     lambda t: t.replace("    'NO_MEDIA': (404,", "    'NOPE_K': (404, 'x'),\n    'NO_MEDIA': (404,", 1),
     "app/services/retranscribe.py:"),
    ("app/services/video_analysis.py", lambda t: t + _APPEND_FSTRING,
     "_mut: `f'E_{x}'` is not resolvable"),
], ids=["concat-through-helper", "unknown-through-helper", "unknown-errors-key",
        "fstring-in-service"])
def test_tree_scan_fires_on_mutation(path, change, expected):
    problems = _mutated_tree_problems(path, change)
    hits = [p for p in problems if p.startswith(path) and expected in p]
    assert hits, problems
    if path == "app/services/retranscribe.py":
        assert any("NOPE_K is not in ERROR_CODES" in p for p in hits), problems


def test_runtime_scan_follows_imported_helper():
    """A helper's parameter is followed to callers in another module that import it, and a
    module dict indexed by it contributes its keys."""
    lib = ('ERRORS = {"NOT_FOUND": 404, "NOPE_D": 409}\n'
           'def error_body(code):\n    status = ERRORS[code]\n'
           '    return status, {"error_code": code}\n')
    by_attr = 'from app import lib\ndef f():\n    return lib.error_body("NOPE_A")\n'
    by_name = 'from app.lib import error_body\ndef f():\n    return error_body("NOPE_N")\n'
    other = 'def error_body(code):\n    return code\ndef g():\n    return error_body("NOPE_O")\n'
    out = _text_scan({"app/lib.py": lib, "app/a.py": by_attr, "app/b.py": by_name,
                      "app/c.py": other})
    assert "app/lib.py:1: NOPE_D is not in ERROR_CODES" in out
    assert "app/a.py:3: NOPE_A is not in ERROR_CODES" in out
    assert "app/b.py:3: NOPE_N is not in ERROR_CODES" in out
    # a same-named function in a module that does not import it is not a caller
    assert not any("NOPE_O" in p for p in out)


def test_runtime_scan_passes_known_codes():
    src = ('_M = {"failed": "JOB_FAILED"}\n'
           'def _err(code, key, status=400):\n    return {"error_code": code}, status\n'
           'def f(s, k):\n'
           '    a = {"error_code": "NOT_FOUND"}\n'
           '    b = _err("CONFLICT", "k", 409)\n'
           '    c = {"error_code": _M.get(k) or "BAD_REQUEST"}\n'
           '    d = {"error_code": code_for_status(s)}\n'
           '    e = {"last_error_code": s.code, "code": s.code}\n'  # not codes: not scanned
           '    return a, b, c, d, e\n')
    assert _text_scan(src) == []


def _mock(monkeypatch, handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(mcp_server.httpx, "request",
                        lambda method, url, **kw: client.request(
                            method, url, params=kw.get("params"), json=kw.get("json"),
                            headers=kw.get("headers")))


def test_http_404_json(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(
        404, json={"success": False, "error": "x", "error_code": "NOT_FOUND"}))
    res = mcp_server._api("GET", "/api/x")
    assert res["ok"] is False and res["error_code"] == "NOT_FOUND"
    assert res["status_code"] == 404 and res["success"] is False and res["error"] == "x"


def test_http_500_html_has_no_body_text(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(500, text="<html>Traceback secret/path</html>"))
    res = mcp_server._api("GET", "/api/x")
    assert res["ok"] is False and res["error_code"] == "INTERNAL_ERROR"
    assert res["status_code"] == 500
    assert "Traceback" not in str(res) and "secret" not in str(res)


def test_http_json_error_without_code_gets_status_code(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(409, json={"error": "busy"}))
    res = mcp_server._api("GET", "/api/x")
    assert res["error_code"] == "CONFLICT" and res["error"] == "busy"


def test_connection_error(monkeypatch):
    def boom(r):
        raise httpx.ConnectError("down")
    _mock(monkeypatch, boom)
    res = mcp_server._api("GET", "/api/x")
    assert res["ok"] is False and res["error_code"] == "APP_UNREACHABLE"


def test_success_unchanged(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(200, json={"a": 1, "success": True}))
    assert mcp_server._api("GET", "/api/x") == {"a": 1, "success": True}


def test_mcp_side_errors_use_envelope(monkeypatch):
    monkeypatch.setattr(mcp_server, "_WRITE_DISABLED", True)
    ro = mcp_server._api("POST", "/api/x", write=True)
    assert ro["ok"] is False and ro["error_code"] == "MCP_READONLY"
    inv = mcp_server._invalid_action("bad")
    assert inv["ok"] is False and inv["error_code"] == "INVALID_ACTION"
    amb = mcp_server._ambiguity_payload([{"session_id": "a"}, {"session_id": "b"}])
    assert amb["ok"] is False and amb["error_code"] == "AMBIGUOUS_SESSION" and amb["error"]
    monkeypatch.setattr(mcp_server._privacy, "visual_mode", lambda: "off")
    vis = mcp_server._visual_refusal(None)
    assert vis["ok"] is False and vis["error_code"] == "MCP_VISUAL_OFF"


def test_direct_db_not_found_envelope(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "t.db"
    sqlite3.connect(db).executescript(
        "CREATE TABLE entities (id INTEGER PRIMARY KEY, name TEXT);")
    monkeypatch.setattr(mcp_server, "DB_PATH", str(db))
    res = mcp_server.get_entity.fn(999) if hasattr(mcp_server.get_entity, "fn") else mcp_server.get_entity(999)
    assert res["ok"] is False and res["error_code"] == "NOT_FOUND"


def test_get_job_status_failed_job_is_generic(monkeypatch):
    job = {"id": "j1", "state": "failed", "error": "Job failed", "error_code": "JOB_FAILED"}
    _mock(monkeypatch, lambda r: httpx.Response(200, json=job))
    fn = getattr(mcp_server.get_job_status, "fn", mcp_server.get_job_status)
    res = fn("j1")
    assert res["error"] == "Job failed" and res["error_code"] == "JOB_FAILED"


# --- the catch-all: an unhandled tool exception is the envelope, not raw text -------------

def _call(mod, name: str, args: dict):
    import asyncio
    from fastmcp import Client

    async def go():
        async with Client(mod.mcp) as c:
            return await c.call_tool(name, args, raise_on_error=False)
    return asyncio.run(go())


def test_uncaught_tool_exception_is_enveloped_without_raw_text(tmp_path, monkeypatch):
    from tests.test_mcp_registry import load_mcp_copy
    mod = load_mcp_copy()
    import sqlite3
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()  # a DB without tables: `no such table: transcriptions`
    monkeypatch.setattr(mod, "DB_PATH", str(db))
    for name, args in (("get_transcript", {"transcription_id": 1}), ("list_recent", {})):
        res = _call(mod, name, args)
        body = res.structured_content
        assert body["ok"] is False and body["error_code"] == "INTERNAL_ERROR", (name, body)
        text = str(body) + "".join(getattr(c, "text", "") for c in (res.content or []))
        assert "no such table" not in text and "transcriptions" not in text, (name, text)


@pytest.mark.parametrize("name,args", [
    ("list_categories", {}), ("list_entities", {}), ("list_dropped_commitments", {}),
])
def test_list_returning_tool_failure_is_the_envelope(tmp_path, monkeypatch, name, args):
    """A tool with a `{"result": [...]}` output schema still answers the envelope, not
    "Output validation error", and names the real exception type, not ToolError."""
    from tests.test_mcp_registry import load_mcp_copy
    mod = load_mcp_copy()
    import sqlite3
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    monkeypatch.setattr(mod, "DB_PATH", str(db))
    res = _call(mod, name, args)
    body = res.structured_content
    assert res.is_error is True
    assert body["ok"] is False and body["error_code"] == "INTERNAL_ERROR", (name, body)
    assert "OperationalError" in body["error"] and "ToolError" not in body["error"]
    text = "".join(getattr(c, "text", "") for c in (res.content or []))
    assert "Output validation" not in text and "no such table" not in text


def test_list_returning_tool_bad_argument_is_invalid_argument():
    from tests.test_mcp_registry import load_mcp_copy
    mod = load_mcp_copy()
    res = _call(mod, "list_entities", {"limit": "many"})
    body = res.structured_content
    assert body["ok"] is False and body["error_code"] == "INVALID_ARGUMENT", body


def test_bad_argument_type_is_invalid_argument():
    from tests.test_mcp_registry import load_mcp_copy
    mod = load_mcp_copy()
    res = _call(mod, "get_transcript", {"transcription_id": "not-a-number"})
    body = res.structured_content
    assert body["ok"] is False and body["error_code"] == "INVALID_ARGUMENT"
    assert "transcription_id" in body["error"]


def test_research_export_filter_error_is_enveloped(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "t.db"
    sqlite3.connect(db).close()
    monkeypatch.setattr(mcp_server, "DB_PATH", str(db))
    fn = getattr(mcp_server.research_export, "fn", mcp_server.research_export)
    res = fn("term", since="вчора")
    assert isinstance(res, dict) and res["ok"] is False
    assert res["error_code"] == "INVALID_ARGUMENT"
