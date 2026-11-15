"""Brief cards for Telegram (K5): the message is assembled by code, not by the model.

The owner on 15.10.2026 about the first live K4 brief: «a really huge wall of text that
I don't want to read», `**` visible literally. Hence:

- the text is HTML (`parse_mode=HTML`) with only the tags ``b``, ``i``, ``a``;
- tasks are grouped in blocks by ROOT direction (the ``categories.parent_id`` tree),
  a block has ≤ ``MAX_CARDS`` most urgent ones and a line "N more →" to ``/tasks?category_id=``;
- a card = what · who · due when · from where + a link to the recording with the task highlighted;
- Claude gives only 1-2 "headline" lines as plain text (``clean_headline``).

Privacy: every field is first masked and checked against stop words
(``pipes_privacy``) and only then truncated and escaped — truncation cannot
cut a phone number in half, and escaping does not hide a stop word from the check.

Blocks are separated by an empty line: ``tg_bot.split_text`` cuts exactly there, so no
part of the message breaks a tag.
"""
from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Optional

from app.core.i18n import server_lang, tr, tr_n
from app.db.connection import get_db_connection
from app.services import pipes_privacy

logger = logging.getLogger(__name__)

MAX_CARDS = 5
TASK_LEN = 160
META_LEN = 60

_TITLE_KEYS = ("weekly_digest", "dropped_commitments", "open_questions")
#: Digest bucket of approved tasks that need a push (rendered with the K5 rows).
_STUCK = "stuck"


def _t(key: str, **vars) -> str:
    """Service line of the brief in the language of the setting at assembly time."""
    return tr("telegram.brief." + key, lang=server_lang(), **vars)

#: Digest tasks: bucket → (marker, urgency rank).
_TASK_KINDS = {"overdue": ("🔴", 0), "this_week": ("🟡", 1), "no_date": ("⚪", 2)}


def _dm(iso: Any) -> str:
    s = str(iso or "")
    return f"{s[8:10]}.{s[5:7]}" if len(s) >= 10 else s


# ------------------------------------------------------------- privacy

class _Guard:
    """Field → mask → stop words → truncate → html.escape. Stop words are collected into ``leaked``."""

    def __init__(self, words: Iterable[str]):
        self.words = list(words)
        self.leaked: set[str] = set()

    def __call__(self, value: Any, limit: Optional[int] = None) -> str:
        s = " ".join(str(value).split()) if value is not None else ""
        s = pipes_privacy.mask(s)
        self.leaked.update(pipes_privacy.leaked_words(s, self.words))
        if limit and len(s) > limit:
            s = s[:limit - 1].rstrip() + "…"
        return html.escape(s, quote=False)


def _href(url: str, label: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{label}</a>'


# --------------------------------------------------------------- directions

@dataclass
class _Dirs:
    """Where an item comes from and which direction it is in — in one pass over the DB."""
    cats: dict[int, tuple[str, Optional[int]]] = field(default_factory=dict)
    task: dict[int, tuple[Optional[int], Optional[int]]] = field(default_factory=dict)
    rec: dict[int, Optional[int]] = field(default_factory=dict)

    def root(self, cat_id: Optional[int]) -> Optional[int]:
        seen: set[int] = set()
        while cat_id is not None and cat_id in self.cats and cat_id not in seen:
            seen.add(cat_id)
            parent = self.cats[cat_id][1]
            if parent is None or parent not in self.cats:
                return cat_id
            cat_id = parent
        return None

    def name(self, cat_id: Optional[int]) -> str:
        return self.cats[cat_id][0] if cat_id in self.cats else _t("noDir")


def _load_dirs(db_path: str, task_ids: set[int], rec_ids: set[int]) -> _Dirs:
    d = _Dirs()
    with get_db_connection(db_path) as conn:
        d.cats = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT id, name, parent_id FROM categories")}
        if task_ids:
            q = ",".join("?" * len(task_ids))
            d.task = {r[0]: (r[1], r[2]) for r in conn.execute(
                "SELECT ai.id, ai.transcription_id, t.category_id FROM action_items ai "
                f"LEFT JOIN transcriptions t ON t.id = ai.transcription_id WHERE ai.id IN ({q})",
                sorted(task_ids))}
        if rec_ids:
            q = ",".join("?" * len(rec_ids))
            d.rec = {r[0]: r[1] for r in conn.execute(
                f"SELECT id, category_id FROM transcriptions WHERE id IN ({q})", sorted(rec_ids))}
    return d


# ----------------------------------------------------------------- cards

@dataclass
class _Card:
    root: Optional[int]
    leaf: Optional[int]
    sort: tuple
    html: str
    item_id: Optional[int] = None    # task → number and a row of buttons (K5 k5-task-buttons)


def _int(v: Any) -> Optional[int]:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _questions(items: list, d: _Dirs, g: _Guard, base: str) -> list[_Card]:
    out = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        tid = _int(it.get("transcription_id"))
        cat = d.rec.get(tid) if tid else None
        text = g(it.get("question"), TASK_LEN) or _t("noText")
        head = _href(f"{base}/transcript/{tid}", text) if tid else f"<b>{text}</b>"
        meta = []
        if it.get("silence_h") is not None:
            meta.append(f"🤐 {_t('silentHours', h=round(float(it['silence_h'])))}")
        if it.get("asked_by"):
            meta.append(f"👤 {g(it['asked_by'], META_LEN)}")
        if it.get("chat"):
            meta.append(f"💬 {g(it['chat'], META_LEN)}")
        link = str(it.get("link") or "")
        if link.startswith("https://t.me/"):
            meta.append(_href(link, _t("inTelegram")))
        root = d.root(cat)
        if cat is not None and cat != root:
            meta.append(f"📁 {g(d.name(cat), META_LEN)}")
        out.append(_Card(root, cat, (-float(it.get("silence_h") or 0), i),
                         f"• {head}" + ("\n   " + " · ".join(meta) if meta else "")))
    return out


def _numbered(c: _Card, buttons: Optional[list]) -> str:
    """A task with an id → "N." instead of "•" and its id in ``buttons`` (order = number)."""
    from app.services.brief_actions import MAX_ITEMS
    if buttons is None or c.item_id is None or len(buttons) >= MAX_ITEMS:
        return c.html
    buttons.append(c.item_id)
    return c.html.replace("• ", f"<b>{len(buttons)}.</b> ", 1)


def _blocks(title: str, cards: list[_Card], d: _Dirs, g: _Guard, base: str, *,
            more_link: bool, buttons: Optional[list] = None) -> list[str]:
    """Section → paragraphs: a heading and one block per root direction."""
    if not cards:
        return []
    groups: dict[Optional[int], list[_Card]] = {}
    for c in cards:
        groups.setdefault(c.root, []).append(c)
    order = sorted(groups, key=lambda r: (r is None, -len(groups[r]), d.name(r)))
    out = [f"<b>{title}</b> · {len(cards)}"]
    for root in order:
        group = sorted(groups[root], key=lambda c: c.sort)
        lines = [f"🏷 <b>{g(d.name(root), META_LEN)}</b>"]
        lines += [_numbered(c, buttons) for c in group[:MAX_CARDS]]
        rest = len(group) - MAX_CARDS
        if rest > 0:
            lines.append(_href(f"{base}/tasks?category_id={'none' if root is None else root}",
                               _t("more", n=rest)) if more_link else _t("moreInRecall", n=rest))
        out.append("\n".join(lines))
    return out


#: ``for_whom`` values the cards name (``third_party`` is never stored, ADR-056 Decision 2).
_FOR_WHOM = ("owner", "promised_to_owner", "unknown")


def _proposal_stats(st: dict) -> str:
    """The Ask 9 counter line: shown -> pressed, review days of the window, active."""
    return _t("proposals.stats", shown=int(st.get("shown") or 0),
              pressed=int(st.get("pressed") or 0), days=int(st.get("review_days") or 0),
              window=int(st.get("window_days") or 7), active=int(st.get("active") or 0))


def _stale(items: list, g: _Guard, base: str) -> list[str]:
    items = [it for it in items if isinstance(it, dict)]
    if not items:
        return []
    lines = [f"<b>{_t('stale')}</b> · {len(items)}"]
    for it in items[:MAX_CARDS]:
        name = g(it.get("canonical_name"), META_LEN)
        label = _href(f"{base}/entities/{_int(it['id'])}", name) if _int(it.get("id")) else name
        lines.append(f"• {label} · {_t('staleDays', days=it.get('days_silent', '?'))}")
    if len(items) > MAX_CARDS:
        lines.append(_t("moreInRecall", n=len(items) - MAX_CARDS))
    return ["\n".join(lines)]


def _corrections(items: list, g: _Guard, base: str) -> list[str]:
    items = [it for it in items if isinstance(it, dict)]
    if not items:
        return []
    lines = [f"<b>{_t('corrections')}</b> · {len(items)}"]
    for it in items[:MAX_CARDS]:
        name = g(it.get("target_name") or _t("recordWord"), META_LEN)
        tid = _int(it.get("target_id")) if it.get("target_type") == "transcription" else None
        label = _href(f"{base}/transcript/{tid}", name) if tid else f"<b>{name}</b>"
        lines.append(f"• {label}: {g(it.get('body'), TASK_LEN)}")
    if len(items) > MAX_CARDS:
        lines.append(_t("moreInRecall", n=len(items) - MAX_CARDS))
    return ["\n".join(lines)]


def _mcp_line(it: dict, g: _Guard) -> str:
    text = g(it.get("text"), TASK_LEN) or _t("noText")
    kind = it.get("kind")
    if kind == "task":
        from app.services.brief_actions import _done_label
        act = str(it.get("action") or "")
        return tr("telegram.brief.mcp.task", lang=server_lang(), text=text,
                  action=html.escape(_done_label(act) or act, quote=False))
    if kind == "chat_category":
        return tr("telegram.brief.mcp.chatCategory", lang=server_lang(), text=text,
                  old=g(it.get("old") or _t("noDir"), META_LEN),
                  new=g(it.get("new") or _t("noDir"), META_LEN))
    if kind == "chat_enabled":
        return tr("telegram.brief.mcp.chatDisabled", lang=server_lang(), text=text)
    return text


def _mcp(res: dict, g: _Guard, *, first: int, undo_items: Optional[list],
         titled: bool = True) -> list[str]:
    """Daily MCP summary → paragraphs: group lines, then numbered items (``first`` + 1 …).
    With ``undo_items`` (a list) the undoable items are appended as ``{n, kind, ref}``.
    ``titled=False`` drops the section title (the message title already is it)."""
    from app.services.brief_actions import MAX_ITEMS
    groups = [x for x in res.get("groups") or [] if isinstance(x, dict)]
    items = [x for x in res.get("items") or [] if isinstance(x, dict)]
    if not groups and not items:
        return []
    out = []
    total = _t('mcp.total', n=int(res.get('total') or 0))
    head = f"<b>{_t('mcp.title')}</b> · {total}" if titled else total
    lines = [head] + [f"• {g(x.get('tool'), META_LEN)} · {g(x.get('action'), META_LEN)}: "
                      f"{int(x.get('count') or 0)}" for x in groups]
    if res.get("refused"):
        lines.append(_t("mcp.refused", n=int(res["refused"])))
    out.append("\n".join(lines))
    if items:
        lines = [f"<b>{_t('mcp.undoable')}</b>"]
        for i, it in enumerate(items[:MAX_ITEMS]):
            n = first + i + 1
            lines.append(f"<b>{n}.</b> {_mcp_line(it, g)}")
            undo = it.get("undo")
            if undo_items is not None and isinstance(undo, dict) and undo.get("ref") is not None:
                undo_items.append({"n": n, "kind": undo.get("kind"), "ref": int(undo["ref"])})
        if len(items) > MAX_ITEMS:
            lines.append(_t("moreInRecall", n=len(items) - MAX_ITEMS))
        out.append("\n".join(lines))
    return out


# --------------------------------------------------------------- task deck

DECK_TASK_LEN = 300
DECK_QUOTE_LEN = 200


def _d(key: str, **vars) -> str:
    return tr("telegram.deck." + key, lang=server_lang(), **vars)


def deck_counts(res: dict, g: _Guard) -> str:
    """"10 cards: 6 new, 4 overdue" and "N more in the queue" for the deck summary."""
    kinds = res.get("kinds") or {}
    parts = [_d("part." + k, n=int(kinds[k])) for k in ("proposal", "overdue", "stuck")
             if kinds.get(k)]
    total = int(res.get("total") or 0)
    head = _d("counts", total=total, parts=", ".join(parts)) if total else _d("empty")
    queued = int(res.get("queued") or 0)
    return g(head + (f" · {_d('queued', queued=queued)}" if queued else ""))


def _deck_card_html(card: dict, idx: int, total: int, g: _Guard) -> str:
    lines = [f"<b>{g(_d('kind.' + card['kind']), META_LEN)}</b> · {idx}/{total}",
             f"<b>{g(card.get('task'), DECK_TASK_LEN) or _t('noText')}</b>"]
    cat = card.get("category")
    if cat and cat.get("path"):
        lines.append(f"📁 {g(cat['path'], META_LEN)}")
    src = card.get("source") or {}
    where = " · ".join(x for x in (g(src.get("name"), META_LEN), _dm(src.get("date"))) if x)
    if where:
        lines.append(f"{'💬' if src.get('type') == 'telegram' else '🎙'} {where}")
    due = card.get("due")
    if due:
        lines.append("📅 " + (_dm(due["date"]) if due.get("date") else g(due.get("raw"), META_LEN)))
    for q in card.get("preview") or []:
        lines.append(f"<i>«{g(q, DECK_QUOTE_LEN)}»</i>")
    return "\n".join(lines)


def _deck_end_html(deck: dict, g: _Guard) -> str:
    summ = deck.get("summary") or {}
    parts = [_d("endPart." + k, n=n) for k, n in summ.items() if n]
    queued = int(deck.get("queued") or 0)
    text = _d("end", total=int(deck.get("total") or 0), parts=", ".join(parts))
    if queued:
        text += "\n" + _d("queued", queued=queued)
    return g(text)


def deck_message(deck: dict, *, undo_id: Optional[int] = None,
                 setup_reason: Optional[str] = None) -> tuple[str, Optional[dict], Optional[int], list[str]]:
    """The chat form of the deck: -> (HTML, reply markup, id of the card on screen or None,
    stop words found). The first pending card, or the summary when none is left."""
    from app.services import brief_actions as ba, privacy
    g = _Guard(privacy.stop_words())
    day = str(deck["day"]).replace("-", "")
    pos, total = int(deck["position"]), int(deck["total"])
    if pos < total:
        card = deck["cards"][pos]
        text = _deck_card_html(card, pos + 1, total, g)
        markup = ba.deck_keyboard(day, card, undo_id=undo_id)
        seen: Optional[int] = card["item_id"]
    else:
        text = _deck_end_html(deck, g) if total else g(_d("empty"))
        markup = ba.end_deck_keyboard(day, int(deck.get("more") or 0), undo_id=undo_id)
        seen = None
    if setup_reason:
        text += "\n\n" + g(_d("setup." + setup_reason))
    return text, markup, seen, sorted(g.leaked)


def _task_counts(res: dict) -> list[tuple[str, int]]:
    """Digest / dropped sections as counts: tasks (overdue, this week, undated), stuck, dropped."""
    ids, n_tasks = set(), 0
    for kind in _TASK_KINDS:
        for it in res.get(kind) or []:
            iid = _int(it.get("id")) if isinstance(it, dict) else None
            if isinstance(it, dict) and (iid is None or iid not in ids):
                ids.add(iid)
                n_tasks += 1
    out = [(_t("tasks"), n_tasks), (_t("stuck"), len(res.get(_STUCK) or [])),
           (_t("dropped"), len(res.get("dropped") or []))]
    return [(label, n) for label, n in out if n]


def _address(deck: dict) -> dict:
    """The Mini App address check, once per message (a tool may have done it already)."""
    if not isinstance(deck.get("address"), dict):
        from app.services import miniapp
        try:
            deck["address"] = miniapp.check_address()
        except Exception as e:  # noqa: BLE001 - an unusable check means the chat fallback
            logger.warning("Mini App address check failed (%s)", type(e).__name__)
            deck["address"] = {"ok": False, "reason": "unreachable", "step": 3, "url": None}
    return deck["address"]


def _open_markup(deck: dict, today: date) -> dict:
    from app.services import brief_actions as ba, miniapp
    addr = _address(deck)
    url = miniapp.miniapp_url() or addr.get("url")
    if addr.get("ok") and url:
        return ba.open_keyboard(url)
    return ba.show_keyboard(today.strftime("%Y%m%d"))


def _count_paras(counts: list[tuple[str, int]], g: _Guard, base: str, today: date,
                 deck: Optional[dict]) -> list[str]:
    """Task sections of a digest: a count line each, a ``/tasks`` link, the Open button."""
    lines = [f"<b>{g(label)}</b> · {n}" for label, n in counts]
    lines.append(_href(f"{base}/tasks", html.escape(_d("tasksLink"), quote=False)))
    if deck is not None and "keyboard" not in deck:
        deck["keyboard"] = _open_markup(deck, today)
    return ["\n".join(lines)]


def _deck_paras(res: dict, g: _Guard, base: str, db_path: str, today: date,
                deck: Optional[dict]) -> list[str]:
    """The daily deck message: counts + Open button, or the first card + the setup line;
    then how many proposals the expiry pass hid, when any."""
    if res.get("reason"):
        return []
    expired = int(res.get("expired") or 0)
    tail = ([f"<i>{html.escape(_t('proposals.expired', n=expired), quote=False)}</i>"]
            if expired > 0 else [])
    if deck is None:
        return [deck_counts(res, g), *tail]
    addr = _address(deck)
    if addr.get("ok"):
        deck["keyboard"] = _open_markup(deck, today)
        return [deck_counts(res, g), *tail]
    from app.services import task_deck
    dk = task_deck.build_deck(db_path, today=today)
    text, markup, seen, leaked = deck_message(dk, setup_reason=addr.get("reason"))
    g.leaked.update(leaked)
    deck["keyboard"], deck["seen"] = markup, seen
    return [text, *tail]


# ------------------------------------------------------------------ render

_MD = re.compile(r"(\*\*|__|`+|~~)")
_LEAD = re.compile(r"^\s*(?:#{1,6}\s*|[-*•]\s+|\d+[.)]\s+|>\s*)")


def clean_headline(text: str, *, max_lines: int = 2, max_len: int = 300) -> str:
    """"Headline" from Claude: plain text, ≤2 lines — the model's markup is stripped by code."""
    lines = []
    for line in (text or "").splitlines():
        line = _LEAD.sub("", _MD.sub("", line)).strip().strip("*_").strip()
        if line:
            lines.append(line if len(line) <= max_len else line[:max_len - 1].rstrip() + "…")
        if len(lines) >= max_lines:
            break
    return "\n".join(lines)


def link_base() -> str:
    """Base of Recall links in cards: ``RECALL_PUBLIC_URL`` (an address visible from the phone —
    the owner has Tailscale), otherwise ``RECALL_API_URL``. Owner on 15.10.2026: «Links in the new cards
    of the brief lead to the Recall address on this computer, so they will not open from the phone.»"""
    from app.core import settings as _settings
    return (_settings.env("RECALL_PUBLIC_URL").strip() or _settings.env("RECALL_API_URL").strip()
            or "http://127.0.0.1:5050").rstrip("/")


def title_for(tools: Iterable[str]) -> str:
    return " + ".join(_t("title." + t) if t in _TITLE_KEYS
                      else _t("mcp.title") if t == "mcp_actions"
                      else _t("proposals.title") if t == "task_proposals" else t for t in tools)


def render(title: str, data: dict, *, db_path: str, today: date, base_url: Optional[str] = None,
           headline: Optional[str] = None, missing: Iterable[str] = (), hidden: int = 0,
           words: Optional[Iterable[str]] = None,
           buttons: Optional[list] = None,
           undo_items: Optional[list] = None,
           proposals: Optional[list] = None,
           deck: Optional[dict] = None) -> tuple[str, list[str]]:
    """→ (message HTML, stop words that occurred in fields). A non-empty list = do not send.

    ``words`` is the stop list (default ``privacy.stop_words()``; ``PrivacyError``
    propagates out). ``buttons`` (a list, K5): the tasks of the report and "missed" are numbered
    "1.", "2."…, their ids are appended there in number order (→ ``brief_actions.keyboard``),
    and at the bottom a line appears saying the buttons work only with the PC on.
    ``undo_items`` (a list): the MCP summary's undoable items, numbered after the tasks,
    are appended as ``{n, kind, ref}`` (→ ``brief_actions.keyboard(..., undo_items)``).
    ``proposals`` (a list): the ids of the task-proposal cards numbered in ``buttons``
    (→ ``keyboard(..., proposal_ids=)`` Yes / No rows, and the ids marked shown after delivery).
    ``deck`` (a dict, in/out): given, the task deck goes out as a chat card (address not usable)
    or with the Open button; the tool's ``address`` is read from it (or checked once) and the
    reply markup is written to ``deck["keyboard"]``, the card on screen to ``deck["seen"]``.
    Task lists of the digest never go out: one count line per section, a ``/tasks`` link."""
    from app.services import privacy
    g = _Guard(privacy.stop_words() if words is None else words)
    base = (base_url or link_base()).rstrip("/")
    lists = {(tool, key): v for tool, res in data.items() if isinstance(res, dict)
             for key, v in res.items() if isinstance(v, list)}
    task_ids = {_int(it.get("id")) for (_, key), v in lists.items()
                if key in (*_TASK_KINDS, "dropped", _STUCK) for it in v if isinstance(it, dict)}
    task_ids.discard(None)
    rec_ids = {_int(it.get("transcription_id")) for (_, key), v in lists.items()
               if key == "questions" for it in v if isinstance(it, dict)}
    rec_ids.discard(None)
    d = _load_dirs(db_path, task_ids, rec_ids)

    paras = [f"<b>{g(title)}</b> · {today.strftime('%d.%m')}"]
    if headline:
        paras.append("💡 " + "\n".join(g(line) for line in headline.splitlines()))
    miss = [g(m) for m in missing]
    if miss:
        paras.append("\n".join(miss))
    body: list[str] = []
    mcp: list[dict] = []
    for tool, res in data.items():
        if not isinstance(res, dict):
            continue
        if "groups" in res and "items" in res:
            mcp.append(res)
            continue
        if "kinds" in res and "queued" in res:
            body += _deck_paras(res, g, base, db_path, today, deck)
            continue
        counts = _task_counts(res)
        if counts:
            body += _count_paras(counts, g, base, today, deck)
        body += _blocks(_t("questions"),
                        _questions(res.get("questions") or [], d, g, base), d, g, base,
                        more_link=False)
        body += _stale(res.get("stale_topics") or [], g, base)
        body += _corrections(res.get("corrections") or [], g, base)
        cov = res.get("coverage")
        if isinstance(cov, dict) and cov.get("total"):
            body.append(f"<i>{_t('coverage', dated=cov.get('dated', 0), total=cov['total'])}</i>")
        st = res.get("proposals")
        if isinstance(st, dict) and "shown" in st:
            # Shown even at zeros: the counter exists from the first day (Ask 9).
            body.append(f"<i>{html.escape(_proposal_stats(st), quote=False)}</i>")
    for res in mcp:          # after the tasks: undo numbers continue the task numbers
        first = len(buttons or []) + len(undo_items or [])
        body += _mcp(res, g, first=first, undo_items=undo_items,
                     titled=title != _t("mcp.title"))
    paras += body or [_t("nothingNew")]
    if hidden:
        paras.append(g(tr_n("telegram.brief.hidden", hidden, lang=server_lang())))
    if buttons or undo_items:
        from app.services.brief_actions import footer
        paras.append(f"<i>{html.escape(footer(), quote=False)}</i>")
    return "\n\n".join(paras), sorted(g.leaked)


def __getattr__(name: str):
    if name == "NO_DIR":          # compatibility: the "no direction" name depends on the language
        return _t("noDir")
    raise AttributeError(name)
