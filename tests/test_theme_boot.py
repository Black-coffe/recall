"""static/js/recall/theme.js: the no-flash theme resolver, driven through node."""
import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
THEME = ROOT / "static" / "js" / "recall" / "theme.js"
SHELL = ROOT / "templates" / "shell.html"

# argv: [theme.js path, JSON {stored, systemDark, toggles}]
_RUN = r"""
const cfg = JSON.parse(process.argv[2]);
const store = {};
if (cfg.stored !== null) store['recall-theme'] = cfg.stored;
const mqListeners = [];
const mq = {
  matches: !!cfg.systemDark,
  addEventListener: function (t, fn) { mqListeners.push(fn); },
  addListener: function (fn) { mqListeners.push(fn); },
};
const button = { attrs: {}, dataset: {}, title: '',
  setAttribute: function (k, v) { this.attrs[k] = String(v); } };
globalThis.window = globalThis;
globalThis.localStorage = {
  getItem: function (k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
  setItem: function (k, v) { store[k] = String(v); },
};
globalThis.matchMedia = function () { return mq; };
globalThis.document = {
  documentElement: { dataset: {} },
  getElementById: function (id) { return id === 'rcThemeToggle' ? button : null; },
};
let api = require(process.argv[1]);
if (!api || !api.resolve) api = globalThis.RecallTheme;
const out = { boot: document.documentElement.dataset.theme, cycle: [] };
for (let i = 0; i < (cfg.toggles || 0); i++) {
  api.toggle();
  out.cycle.push({ mode: store['recall-theme'], theme: document.documentElement.dataset.theme,
                   pressed: button.attrs['aria-pressed'] });
}
if (cfg.flipSystem) {
  mq.matches = !mq.matches;
  mqListeners.forEach(function (fn) { fn({ matches: mq.matches }); });
  out.afterFlip = document.documentElement.dataset.theme;
}
out.resolve = {
  nullDark: api.resolve(null, true), nullLight: api.resolve(null, false),
  darkLight: api.resolve('dark', false), lightDark: api.resolve('light', true),
  systemLight: api.resolve('system', false), junkDark: api.resolve('junk', true),
};
console.log(JSON.stringify(out));
"""


def _run(stored, system_dark, toggles=0, flip_system=False):
    node = shutil.which("node")
    assert node, "node is required to test theme.js"
    assert THEME.exists(), "theme.js not found: the no-flash theme resolver is missing"
    cfg = json.dumps({"stored": stored, "systemDark": system_dark, "toggles": toggles,
                      "flipSystem": flip_system})
    out = subprocess.run([node, "-e", _RUN, str(THEME), cfg], capture_output=True, text=True,
                         encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_resolve_rules():
    r = _run(None, False)["resolve"]
    assert r["nullDark"] == "dark", (
        "resolve(null, true) returned %r, expected 'dark' (system preference ignored)" % r["nullDark"])
    assert r["nullLight"] == "light"
    assert r["darkLight"] == "dark"
    assert r["lightDark"] == "light"
    assert r["systemLight"] == "light"
    assert r["junkDark"] == "dark"


def test_boot_stored_dark_wins_over_light_system():
    assert _run("dark", False)["boot"] == "dark"


def test_boot_stored_light_wins_over_dark_system():
    assert _run("light", True)["boot"] == "light"


def test_boot_nothing_stored_follows_dark_system():
    assert _run(None, True)["boot"] == "dark"


def test_boot_stored_system_follows_light_system():
    assert _run("system", False)["boot"] == "light"


def test_toggle_cycles_system_light_dark_system():
    out = _run(None, True, toggles=3)
    assert [c["mode"] for c in out["cycle"]] == ["light", "dark", "system"]
    assert [c["theme"] for c in out["cycle"]] == ["light", "dark", "dark"]
    assert [c["pressed"] for c in out["cycle"]] == ["false", "true", "true"]


def test_system_change_reapplies_only_in_system_mode():
    assert _run("system", False, flip_system=True)["afterFlip"] == "dark"
    assert _run("light", False, flip_system=True)["afterFlip"] == "light"


def test_theme_script_is_first_in_head_before_stylesheet():
    html = SHELL.read_text(encoding="utf-8")
    head = html.split("</head>", 1)[0]
    m = re.search(r"<script\b[^>]*>", head)
    assert m, "no script in <head>"
    tag = m.group(0)
    assert "js/recall/theme.js" in tag, "first <head> script is not theme.js"
    assert "defer" not in tag and "async" not in tag, "theme.js must be blocking"
    css = head.find("css/recall.css")
    assert css != -1 and m.start() < css, "theme.js must come before the recall.css link"
