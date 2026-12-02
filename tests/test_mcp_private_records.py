"""privacy-whole-1128 S2: records of a private direction do not exist for MCP read tools.

A private record = a record in a private direction (``RECALL_PRIVATE_CATEGORIES`` with
descendants) or a record whose text (summary included) has a ``private.txt`` stop word. Three
records share the word «кошторис»: PUBMARK (public), PRVMARK (direction «Особисте»), STPMARK
(public direction, a stop word only in its summary). Every R tool of ``_TOOL_CLASS`` is either
driven here and must not return a PRVMARK/STPMARK string, or listed below with the reason it
carries no record text. Proxy tools filtered by app.py run against the real blueprint through
a Flask test client without the UI token (a non-UI caller); the UI token still sees all three.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

import pytest
from flask import Flask

import mcp_server as m
from app.core import auth
from app.db.migrations import init_database
from app.services import privacy

PRIVATE_CAT = 2          # «Особисте» from the migrations (in the default private list)
PUBLIC_CAT = 5           # «Фріланс»
STOP_WORD = "Петренко"
HIDDEN = ("PRVMARK", "STPMARK")


def _chat(mark):
    """The STPMARK chat is private by a stop word in its title, the PRVMARK one by its direction."""
    return f"{mark} чат" + (f" {STOP_WORD}" if mark == "STPMARK" else "")


def _ins(conn, table, **cols):
    return conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        list(cols.values())).lastrowid


@pytest.fixture
def world(tmp_path, monkeypatch):
    path = str(tmp_path / "r.db")
    init_database(path)
    (tmp_path / "private.txt").write_text(STOP_WORD + "\n", encoding="utf-8")
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(tmp_path / "private.txt"))
    monkeypatch.delenv("RECALL_PRIVATE_CATEGORIES", raising=False)
    monkeypatch.setenv("RECALL_MCP_VISUAL", "images")
    monkeypatch.setattr(m, "DB_PATH", path)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    conn = sqlite3.connect(path)
    ids, ents = {}, {}
    specs = (("PUBMARK", PUBLIC_CAT, None), ("PRVMARK", PRIVATE_CAT, None),
             ("STPMARK", PUBLIC_CAT, json.dumps({"summary": f"розмова з {STOP_WORD}"})))
    for n, (mark, cat, summary) in enumerate(specs):
        tid = _ins(conn, "transcriptions", source_type="telegram", source_name=f"{mark}.mp3",
                   title=f"{mark} зустріч", transcript_text=f"{mark} кошторис проєкту",
                   category_id=cat, summary_json=summary, meeting_date="2026-11-20",
                   tg_chat_id=-100 - n, tg_chat_title=f"{mark} чат", tg_sender=f"{mark} автор",
                   source_url=None)
        ids[mark] = tid
        _ins(conn, "chunks", transcription_id=tid, chunk_index=0, speaker="S1",
             text=f"{mark} кошторис проєкту")
        _ins(conn, "comments", target_type="transcription", target_id=tid, body=f"{mark} коментар",
             kind="correction", source="ui")
        _ins(conn, "action_items", transcription_id=tid, task=f"{mark} задача", owner_name="Олена",
             status="open", due_date=tomorrow, due="завтра")
        eid = _ins(conn, "entities", type="project", canonical_name=f"{mark}proj",
                   normalized_name=f"{mark.lower()}proj", mention_count=3, meeting_count=1)
        ents[mark] = eid
        _ins(conn, "meeting_entities", transcription_id=tid, entity_id=eid, mention_count=3, salience=0.9)
        _ins(conn, "segment_bookmarks", transcription_id=tid, segment_index=0, segment_start=0,
             note=f"{mark} закладка")
        _ins(conn, "tg_monitored_chats", chat_id=-100 - n, title=_chat(mark), enabled=1,
             category_id=cat)
    conn.commit()
    conn.close()
    return {"db": path, "ids": ids, "ents": ents, "tmp": tmp_path}


@pytest.fixture
def app_client(world, monkeypatch):
    from app.blueprints.memory import memory_bp
    from app.blueprints.research import research_bp
    from app.blueprints.speakers import speakers_bp
    from app.blueprints.transcription import transcription_bp
    app = Flask(__name__)
    for bp in (memory_bp, research_bp, speakers_bp, transcription_bp):
        app.register_blueprint(bp)
    app.config.update(TESTING=True, DATABASE=world["db"])
    return app.test_client()


@pytest.fixture
def api(world, app_client, monkeypatch):
    """`_api` of the MCP server: app-filtered routes go to the real blueprints (no UI token),
    everything else answers from `canned` (what a non-filtering app.py would return)."""
    canned: dict = {}
    real = ("/api/memory/search", "/api/memory/ask", "/api/history", "/api/research/preview",
            "/api/speakers/stats")

    def fake(method, path, *, params=None, body=None, **_kw):
        if path in real:
            if method == "GET":
                r = app_client.get(path, query_string=params)
            else:
                r = app_client.post(path, json=body)
            return r.get_json()
        for key, val in canned.items():
            if path.startswith(key):
                return json.loads(json.dumps(val))
        return {"error": f"unexpected {path}"}
    monkeypatch.setattr(m, "_api", fake)
    fake.canned = canned
    return fake


@pytest.fixture
def search_stub(world, monkeypatch):
    """retrieval.search returns one chunk of each record (the vector/FTS stack is not under test)."""
    from app.services import rag, retrieval

    def chunks():
        return [{"transcription_id": tid, "chunk_id": tid, "text": f"{mark} кошторис",
                 "display_name": f"{mark} зустріч", "source_type": "recording", "speaker": "S1"}
                for mark, tid in world["ids"].items()]
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: {"chunks": chunks(), "vector_available": True})
    monkeypatch.setattr(retrieval, "attach_thread_context", lambda db, ch: ch)
    monkeypatch.setattr(retrieval, "attach_comments", lambda db, ch: [])

    class _Block:
        type, text = "text", "відповідь"

    class _Result:
        content, model = [_Block()], "fake"
        usage = type("U", (), {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0})()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(rag.text_polishing, "_get_client", lambda: object())
    monkeypatch.setattr(rag.text_polishing, "_stream_with_retry", lambda *a, **k: _Result())


def _dump(out) -> str:
    return json.dumps(out, ensure_ascii=False, default=str)


def _rows(world, **extra):
    """One row per record, as a non-filtering service or app.py would return them."""
    return [{"transcription_id": tid, "title": f"{mark} зустріч", **extra}
            for mark, tid in world["ids"].items()]


# ---------------------------------------------------------------- the privacy core

def test_stop_word_only_in_summary_makes_record_private(world):
    ids = world["ids"]
    assert privacy.private_records(world["db"], ids.values()) == {ids["PRVMARK"], ids["STPMARK"]}


def test_stop_word_scan_covers_sender_summary_and_segments(world):
    conn = sqlite3.connect(world["db"])
    a = _ins(conn, "transcriptions", source_type="telegram", source_name="tg", transcript_text="так",
             tg_sender=f"{STOP_WORD} І.")
    # segments stored with ASCII escapes, as transcription_run writes them
    b = _ins(conn, "transcriptions", source_type="recording", source_name="r", transcript_text="так",
             segments=json.dumps([{"speaker": STOP_WORD, "text": "так"}]))
    conn.commit()
    conn.close()
    assert privacy.private_records(world["db"], [a, b]) == {a, b}


# ---------------------------------------------------------------- the tools, one by one

def _calls(world, api):
    """R tool -> a call that would return all three records if nothing filtered."""
    ids, ents = world["ids"], world["ents"]
    pub = ids["PUBMARK"]
    api.canned.update({
        "/api/speakers/1/samples": {"samples": [{"transcription_id": tid, "text": f"{mk} фраза"}
                                                for mk, tid in ids.items()]},
        "/api/speakers": {"speakers": [{"id": 1, "name": "Олена"}], "total": 1},
        "/api/telegram/coverage": {"success": True, "chats": [
            {"chat_id": -100 - n, "title": _chat(mk), "category_id": cat}
            for n, (mk, cat) in enumerate((("PUBMARK", PUBLIC_CAT), ("PRVMARK", PRIVATE_CAT),
                                           ("STPMARK", PUBLIC_CAT)))]},
        "/api/audio/downloads": {"downloads": [{"id": n, "title": f"{mk} аудіо", "transcription_id": tid}
                                               for n, (mk, tid) in enumerate(ids.items())]},
        "/api/copilot/sessions": {"sessions": [{"id": n, "transcription_id": tid, "title": f"{mk} сесія"}
                                               for n, (mk, tid) in enumerate(ids.items())]},
        f"/api/transcription/{pub}/bookmarks": {"bookmarks": [{"note": "PUBMARK закладка"}]},
        f"/api/history/{pub}/versions": {"success": True, "versions": [{"id": 1, "model": "PUBMARK"}]},
        f"/api/memory/transcriptions/{pub}/suggest-category": {"success": True, "suggestion": None,
                                                               "reason": "PUBMARK"},
    })
    return {
        "search_archive": lambda: m.search_archive("кошторис"),
        "ask_archive": lambda: m.ask_archive("кошторис?"),
        "search_history": lambda: m.search_history(per_page=50),
        "research_preview": lambda: m.research_preview(q="кошторис"),
        "research_export": lambda: m.research_export("кошторис"),
        "grep_archive": lambda: m.grep_archive("кошторис"),
        "list_recent": lambda: m.list_recent(),
        "list_comments": lambda: m.list_comments(),
        "list_action_items": lambda: m.list_action_items(window="all"),
        "list_entities": lambda: m.list_entities(),
        "get_entity": lambda: [m.get_entity(e) for e in ents.values()],
        "list_stale_topics": lambda: m.list_stale_topics(days=0, min_meetings=1),
        "list_dropped_commitments": lambda: m.list_dropped_commitments(),
        "weekly_digest": lambda: m.weekly_digest(days_back=3650),
        "list_open_questions": lambda: m.list_open_questions(),
        "get_chat_context": lambda: [m.get_chat_context(-100 - n) for n in range(3)],
        "telegram_coverage": lambda: m.telegram_coverage(),
        "list_speakers": lambda: m.list_speakers(samples_for=[1]),
        "get_speaker_stats": lambda: m.get_speaker_stats(),
        "list_audio_library": lambda: m.list_audio_library(),
        "get_copilot_timeline": lambda: m.get_copilot_timeline(),
        # addressed by id: a private id answers as a missing one, the public one comes through
        "get_transcript": lambda: [m.get_transcript(t) for t in ids.values()],
        "get_original_file": lambda: [m.get_original_file(t) for t in ids.values()],
        "list_bookmarks": lambda: [m.list_bookmarks(t) for t in ids.values()],
        "suggest_category": lambda: [m.suggest_category(t) for t in ids.values()],
        "transcript_versions": lambda: [m.transcript_versions(t) for t in ids.values()],
        "transcript_suggest_meta": lambda: [m.transcript_suggest_meta(t) for t in ids.values()],
    }


#: R tools that return no text of an archive record, with the reason.
NO_RECORD_TEXT = {
    "list_categories": "direction names and counts only",
    "get_archive_stats": "counts only",
    "get_speaker_timeline": "per-day counts of one voice",
    "list_saved_searches": "the owner's own saved queries",
    "get_job_status": "job states, ids and error codes",
    "get_active_recording": "the live recording state",
    "copilot_availability": "system state",
    "list_mcp_actions": "the request audit (paths, decisions)",
    "wait_for": "recording/import events, live (no direction yet)",
    "telegram_status": "listener state",
    "email_status": "mailbox connection state",
    "system_status": "system state",
    "list_whisper_models": "installed models",
    "get_youtube_info": "YouTube metadata, not the archive",
    "telegram_repair_preview": "message ids only",
    "automation_status": "schedules and pollers",
    "recording_devices": "audio devices",
    "list_watched_folders": "folder paths and counts, never file names or text",
}
#: R tools whose own filter already stands and is tested elsewhere.
FILTERED_ELSEWHERE = {
    "get_visual_timeline": "test_mcp_visual_privacy",
    "get_frame": "test_mcp_visual_privacy",
    "get_frames_for_text": "test_mcp_visual_privacy",
    "search_visual": "test_mcp_visual_privacy",
    "list_calendar_events": "privacy.filter_events (test_calendar_ics)",
    "get_meeting_brief": "pipes_privacy.filter_data on the server (test_meeting_brief)",
    "list_pipe_runs": "pipes_privacy blocks a private brief before it is stored (test_pipes_privacy)",
    "telegram_chats": "privacy.filter_chats on the server (test_telegram_chats)",
    "research_summary": "S1: research.summarize_stream sends no private record to Claude "
                        "(test_privacy_cloud)",
}
#: Live call tools: a recording has no direction until it is saved (out of scope).
LIVE = {"get_live_transcript", "get_live_copilot", "ask_live", "get_live_video", "get_live_frames",
        "live_missed"}


def test_every_read_tool_is_covered(world, api):
    read = {n for n, e in m._TOOL_CLASS.items() if e["class"] == "R"}
    covered = set(_calls(world, api)) | set(NO_RECORD_TEXT) | set(FILTERED_ELSEWHERE) | LIVE
    assert read - covered == set(), "an R tool nobody checked for private records"
    assert covered - read == set()


def _services(world, monkeypatch):
    """Service results that would name every record (their own SQL is not under test)."""
    from app.services import commitments, tg_chat_context, tg_questions
    ids = world["ids"]
    monkeypatch.setattr(commitments, "dropped_commitments", lambda *a, **k: [
        {"id": n, "task": f"{mk} задача", "transcription_id": tid} for n, (mk, tid) in enumerate(ids.items())])
    monkeypatch.setattr(tg_questions, "open_questions", lambda *a, **k: {
        "questions": _rows(world), "skipped_group": 0})
    marks = {-100: "PUBMARK", -101: "PRVMARK", -102: "STPMARK"}
    monkeypatch.setattr(tg_chat_context, "get_context", lambda db, cid: {
        "chat_id": cid, "title": _chat(marks[cid]), "summary": marks[cid]})


@pytest.mark.parametrize("tool", sorted(
    ["search_archive", "ask_archive", "search_history", "research_preview", "research_export",
     "grep_archive", "list_recent", "list_comments", "list_action_items", "list_entities", "get_entity",
     "list_stale_topics", "list_dropped_commitments", "weekly_digest", "list_open_questions",
     "get_chat_context", "telegram_coverage", "list_speakers", "get_speaker_stats",
     "list_audio_library", "get_copilot_timeline", "get_transcript", "get_original_file",
     "list_bookmarks", "suggest_category", "transcript_versions", "transcript_suggest_meta"]))
def test_read_tool_drops_private_records(world, api, search_stub, monkeypatch, tool):
    _services(world, monkeypatch)
    out = _dump(_calls(world, api)[tool]())
    for mark in HIDDEN:
        assert mark not in out, f"{tool} gave out {mark}"


@pytest.mark.parametrize("tool", [
    "search_archive", "ask_archive", "search_history", "research_preview", "research_export",
    "grep_archive", "list_recent", "list_comments", "list_action_items", "list_entities", "get_entity",
    "list_stale_topics", "list_dropped_commitments", "weekly_digest", "list_open_questions",
    "get_chat_context", "telegram_coverage", "list_speakers", "get_speaker_stats",
    "list_audio_library", "get_copilot_timeline", "get_transcript", "list_bookmarks",
    "transcript_versions"])
def test_read_tool_still_returns_the_public_record(world, api, search_stub, monkeypatch, tool):
    _services(world, monkeypatch)
    assert "PUBMARK" in _dump(_calls(world, api)[tool]())


@pytest.mark.parametrize("fetch", ["get_transcript", "get_original_file"])
def test_private_id_answers_exactly_as_a_missing_one(world, fetch):
    tool = getattr(m, fetch)
    for mark in HIDDEN:
        tid = world["ids"][mark]
        got = tool(tid)
        conn = sqlite3.connect(world["db"])
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DELETE FROM transcriptions WHERE id = ?", (tid,))
        conn.commit()
        conn.close()
        assert got == tool(tid)


def test_private_record_reclassified_at_once(world):
    pub = world["ids"]["PUBMARK"]
    assert "PUBMARK" in _dump(m.get_transcript(pub))
    conn = sqlite3.connect(world["db"])
    conn.execute("UPDATE transcriptions SET category_id = ? WHERE id = ?", (PRIVATE_CAT, pub))
    conn.commit()
    conn.close()
    assert m.get_transcript(pub)["error_code"] == "NOT_FOUND"


def test_failed_check_hides_everything(world, api, monkeypatch):
    (world["tmp"] / "private.txt").write_bytes(b"\xff\xfe\xfa bad")
    for call in (lambda: m.list_recent(), lambda: m.grep_archive("кошторис"),
                 lambda: m.list_action_items(window="all"), lambda: m.list_comments()):
        assert "PUBMARK" not in _dump(call())
    assert m.get_transcript(world["ids"]["PUBMARK"])["error_code"] == "NOT_FOUND"


# ---------------------------------------------------------------- the UI still sees everything

UI = {auth.UI_TOKEN_HEADER: auth.ui_token()}


def test_ui_history_still_lists_private_records(world, app_client):
    items = app_client.get("/api/history?per_page=50", headers=UI).get_json()["transcriptions"]
    assert {i["id"] for i in items} == set(world["ids"].values())


def test_ui_search_still_finds_private_records(world, app_client, search_stub):
    chunks = app_client.get("/api/memory/search?q=кошторис", headers=UI).get_json()["chunks"]
    assert {c["transcription_id"] for c in chunks} == set(world["ids"].values())


def test_ui_research_preview_still_counts_private_records(world, app_client):
    res = app_client.get("/api/research/preview?q=кошторис", headers=UI).get_json()
    assert {s["id"] for s in res["sample"]} == set(world["ids"].values())


def test_ui_speaker_stats_still_name_private_senders(world, app_client):
    names = {s["name"] for s in app_client.get("/api/speakers/stats", headers=UI).get_json()["tg_senders"]}
    assert {"PRVMARK автор", "PUBMARK автор"} <= names


def test_non_ui_history_total_excludes_private_direction(world, app_client):
    res = app_client.get("/api/history?per_page=50").get_json()
    assert [i["id"] for i in res["transcriptions"]] == [world["ids"]["PUBMARK"]]


def test_non_ui_search_fails_closed(world, app_client, search_stub):
    (world["tmp"] / "private.txt").write_bytes(b"\xff\xfe\xfa bad")
    res = app_client.get("/api/memory/search?q=кошторис").get_json()
    assert res["chunks"] == [] and res["privacy_check_failed"] is True


# ---------------------------------------------------------------- review round 1

def test_dropped_commitments_real_service_drops_private_records(world):
    """The real `commitments.dropped_commitments` (not a stub): an old open task of a private record
    is absent from `list_dropped_commitments` and from the `dropped` bucket of `weekly_digest`."""
    old = (date.today() - timedelta(days=30)).isoformat()
    conn = sqlite3.connect(world["db"])
    for mark, cat in (("PUBMARK", PUBLIC_CAT), ("PRVMARK", PRIVATE_CAT)):
        tid = _ins(conn, "transcriptions", source_type="telegram", source_name=f"{mark}2.mp3",
                   transcript_text=f"{mark}2 archicad ендавмент", category_id=cat, meeting_date=old)
        _ins(conn, "chunks", transcription_id=tid, chunk_index=0, text=f"{mark}2 archicad ендавмент")
        _ins(conn, "action_items", transcription_id=tid, task=f"{mark}2 archicad ендавмент",
             status="open")
    conn.commit()
    conn.close()
    dropped = _dump(m.list_dropped_commitments(days=60))
    digest = _dump(m.weekly_digest(days_back=60)["dropped"])
    assert "PUBMARK2" in dropped and "PUBMARK2" in digest
    assert "PRVMARK" not in dropped and "PRVMARK" not in digest


class _Resp:
    """An httpx-like view of a Flask test response, for `mcp_server._handle_resp`."""

    def __init__(self, r):
        self.status_code, self.text, self._r = r.status_code, r.get_data(as_text=True), r

    def json(self):
        data = self._r.get_json(silent=True)
        if data is None:
            raise ValueError("not json")
        return data


@pytest.fixture
def real_api(world, app_client, monkeypatch):
    """`_api` answering from the real blueprints without the UI token, through `_handle_resp`."""
    def fake(method, path, *, params=None, body=None, **_kw):
        r = app_client.open(path, method=method, query_string=params, json=body)
        return m._handle_resp(_Resp(r))
    monkeypatch.setattr(m, "_api", fake)
    return fake


MISSING = 987654


def _forget(world, tid):
    conn = sqlite3.connect(world["db"])
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM transcriptions WHERE id = ?", (tid,))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("call", [
    lambda tid: m.get_visual_timeline(tid),
    lambda tid: m.get_frame(tid, t=1),
    lambda tid: m.get_frame(tid, from_sec=0, to_sec=5),
    lambda tid: m.get_frames_for_text(tid, query="так"),
    lambda tid: m.transcript_versions(tid),
    lambda tid: m.transcript_versions(tid, version_id=1),
    lambda tid: m.transcript_suggest_meta(tid),
], ids=["timeline", "frame_t", "frame_range", "frames_for_text", "versions", "version",
        "suggest_meta"])
@pytest.mark.parametrize("mark", HIDDEN)
def test_private_id_answers_as_missing_one_through_the_route(world, real_api, call, mark):
    tid = world["ids"][mark]
    got = call(tid)
    _forget(world, tid)
    assert got == call(tid)


def _comment(conn, target_type, target_id=0, target_key=None, mark="PRVMARK"):
    return _ins(conn, "comments", target_type=target_type, target_id=target_id, target_key=target_key,
                body=f"{mark} про ціль {target_type}", kind="note", source="ui")


@pytest.fixture
def bound_comments(world):
    """One comment per target type that speaks about a private record or a hidden thing."""
    ids, ents = world["ids"], world["ents"]
    conn = sqlite3.connect(world["db"])
    conn.row_factory = sqlite3.Row
    prv = ids["PRVMARK"]
    task = conn.execute("SELECT id FROM action_items WHERE transcription_id = ?", (prv,)).fetchone()[0]
    thread = _ins(conn, "tg_threads", chat_id=-101, label="нитка")
    conn.execute("UPDATE transcriptions SET tg_thread_id = ? WHERE id = ?", (thread, prv))
    conn.execute("UPDATE transcriptions SET file_path = ? WHERE id = ?", ("E:/a/prv.mp3", prv))
    audio = _ins(conn, "audio_downloads", youtube_url="", youtube_id="rec_prv", title="аудіо", file_path="E:/a/prv.mp3",
                 recording_session_id="rec_prv")
    made = {
        "action_item": _comment(conn, "action_item", task),
        "tg_thread": _comment(conn, "tg_thread", thread),
        "audio_download": _comment(conn, "audio_download", audio),
        "entity": _comment(conn, "entity", ents["PRVMARK"]),
        "category": _comment(conn, "category", PRIVATE_CAT),
        "recording_session": _comment(conn, "recording_session", 0, "rec_prv"),
        "unknown": _comment(conn, "hologram", 1),
        "public": _comment(conn, "category", PUBLIC_CAT, mark="PUBMARK"),
    }
    conn.commit()
    conn.close()
    return made


def test_list_comments_hides_comments_bound_to_private_targets(world, bound_comments):
    out = _dump(m.list_comments(limit=200))
    assert "PUBMARK про ціль category" in out
    assert "PRVMARK" not in out


def test_non_ui_search_drops_comment_chunks_about_private_targets(world, app_client, bound_comments,
                                                                  monkeypatch):
    from app.services import retrieval
    conn = sqlite3.connect(world["db"])
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT id, target_type, target_id, target_key, body FROM comments "
                        "WHERE id IN (%s)" % ",".join("?" * len(bound_comments)),
                        list(bound_comments.values())).fetchall()
    conn.close()
    chunks = [{"chunk_id": -r["id"], "comment_id": r["id"], "source_type": "comment",
               "target_type": r["target_type"], "target_id": r["target_id"],
               "target_key": r["target_key"], "transcription_id": None, "text": r["body"]}
              for r in rows]
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: {"chunks": chunks, "vector_available": True})
    got = app_client.get("/api/memory/search?q=ціль").get_json()["chunks"]
    assert [c["comment_id"] for c in got] == [bound_comments["public"]]
    ui = app_client.get("/api/memory/search?q=ціль", headers=UI).get_json()["chunks"]
    assert len(ui) == len(chunks)


def test_list_recent_drops_private_attachment_of_a_public_email(world):
    conn = sqlite3.connect(world["db"])
    email = _ins(conn, "transcriptions", source_type="email", source_name="лист",
                 transcript_text="PUBMARK лист", category_id=PUBLIC_CAT, mail_subject="PUBMARK тема")
    _ins(conn, "mail_attachments", email_tid=email, document_tid=world["ids"]["PRVMARK"],
         filename="PRVMARK.pdf")
    _ins(conn, "mail_attachments", email_tid=email, document_tid=world["ids"]["PUBMARK"],
         filename="PUBMARK.pdf")
    conn.commit()
    conn.close()
    out = _dump(m.list_recent(source_type="email"))
    assert "PUBMARK.pdf" in out and "PRVMARK" not in out


# ---------------------------------------------------------------- gaps from the 2026-12-02 security review

def test_audio_library_drops_an_untranscribed_row_of_a_private_direction(world, api):
    """A recording saved into a private direction has no transcript yet: its direction decides.
    Rows are shaped as the route sends them (`category_id` = transcript direction or own)."""
    api.canned["/api/audio/downloads"] = {"downloads": [
        {"id": 1, "title": "PRVMARK own", "transcription_id": None, "category_id": PRIVATE_CAT},
        {"id": 2, "title": f"PUBMARK {STOP_WORD}", "transcription_id": None, "category_id": PUBLIC_CAT},
        {"id": 3, "title": "PUBMARK own", "transcription_id": None, "category_id": PUBLIC_CAT},
        {"id": 4, "title": "PUBMARK bare", "transcription_id": None, "category_id": None},
        {"id": 5, "title": "PUBMARK odd", "transcription_id": None, "category_id": "slug"},
    ]}
    out = m.list_audio_library()
    assert [r["id"] for r in out["items"]] == [3, 4]


def test_audio_library_hides_all_when_the_direction_check_fails(world, api, monkeypatch):
    api.canned["/api/audio/downloads"] = {"downloads": [
        {"id": 3, "title": "PUBMARK own", "transcription_id": None, "category_id": PUBLIC_CAT}]}

    def boom(_conn):
        raise RuntimeError("db gone")
    monkeypatch.setattr(privacy, "private_category_ids", boom)
    assert m.list_audio_library()["items"] == []


def _session(world, tid, cat):
    conn = sqlite3.connect(world["db"])
    sid = _ins(conn, "copilot_sessions", transcription_id=tid, category_id=cat)
    conn.commit()
    conn.close()
    return sid


def test_copilot_timeline_by_public_record_hides_a_session_of_a_private_direction(world, api):
    pub = world["ids"]["PUBMARK"]
    sid = _session(world, pub, PRIVATE_CAT)
    api.canned[f"/api/copilot/by-transcription/{pub}"] = {
        "ok": True, "found": True, "timeline": {"session": {"id": sid}, "events": [{"text": "PRVMARK подія"}]}}
    out = m.get_copilot_timeline(transcription_id=pub)
    assert out == {"success": True, "found": False}
    assert m.get_copilot_timeline(transcription_id=pub, format="md") == {"success": True, "found": False}


def test_copilot_timeline_by_public_record_keeps_a_public_session(world, api):
    pub = world["ids"]["PUBMARK"]
    sid = _session(world, pub, PUBLIC_CAT)
    api.canned[f"/api/copilot/by-transcription/{pub}"] = {
        "ok": True, "found": True, "timeline": {"session": {"id": sid}, "events": [{"text": "PUBMARK подія"}]}}
    out = m.get_copilot_timeline(transcription_id=pub)
    assert out["found"] is True and out["copilot_session_id"] == sid
