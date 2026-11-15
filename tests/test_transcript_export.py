"""`POST /api/export/<fmt>` with the payload the SPA actually sends.

Spec `transcript-export-txt`. The SPA posts the whole record, whose text field is
`transcript_text`, not `text`; on a record without speaker labels txt/md/docx/pdf
came out empty. The route is exercised through a separate Flask app with
`transcription_bp`; the live `whisper_history.db` is not opened.
"""
import io

import pytest
from flask import Flask

from app.blueprints.transcription import transcription_bp
from app.db.migrations import init_database

TEXT = "Обговорили кошторис Барселони і терміни"
SEGMENTS = [
    {"start": 0.0, "end": 2.0, "text": "Обговорили кошторис Барселони"},
    {"start": 2.0, "end": 4.0, "text": "і терміни"},
]


@pytest.fixture
def client(tmp_path):
    db = str(tmp_path / "export.db")
    init_database(db)
    app = Flask(__name__)
    app.register_blueprint(transcription_bp)
    app.config["TESTING"] = True
    app.config["DATABASE"] = db
    exports = tmp_path / "transcripts"
    exports.mkdir()
    app.config["TRANSCRIPTS_FOLDER"] = str(exports)
    return app.test_client()


def _spa_record(**extra):
    rec = {"id": None, "source_name": "call.mp4", "transcript_text": TEXT,
           "segments": SEGMENTS, "speakers": []}
    rec.update(extra)
    return rec


def test_txt_export_without_speakers_uses_transcript_text(client):
    resp = client.post("/api/export/txt", json=_spa_record())
    assert resp.status_code == 200
    assert TEXT in resp.data.decode("utf-8")


def test_md_export_without_speakers_uses_transcript_text(client):
    resp = client.post("/api/export/md", json=_spa_record())
    assert resp.status_code == 200
    assert TEXT in resp.data.decode("utf-8")


def test_docx_export_without_speakers_uses_transcript_text(client):
    docx = pytest.importorskip("docx")
    resp = client.post("/api/export/docx", json=_spa_record())
    assert resp.status_code == 200
    paragraphs = [p.text for p in docx.Document(io.BytesIO(resp.data)).paragraphs]
    assert TEXT in paragraphs


def test_pdf_export_without_speakers_has_text(client):
    pytest.importorskip("reportlab")
    fitz = pytest.importorskip("fitz")
    resp = client.post("/api/export/pdf", json=_spa_record())
    assert resp.status_code == 200
    with fitz.open(stream=resp.data, filetype="pdf") as pdf:
        body = " ".join(page.get_text() for page in pdf)
    assert "кошторис Барселони" in " ".join(body.split())


def test_explicit_text_wins_over_transcript_text(client):
    resp = client.post("/api/export/txt", json=_spa_record(text="Поліпшений текст"))
    body = resp.data.decode("utf-8")
    assert "Поліпшений текст" in body
    assert TEXT not in body


def test_speaker_segments_still_grouped(client):
    segs = [dict(s, speaker="SPEAKER_00") for s in SEGMENTS]
    resp = client.post("/api/export/txt", json=_spa_record(
        segments=segs, speakers=[{"raw_label": "SPEAKER_00", "name": "Іван"}]))
    assert "Іван: Обговорили кошторис Барселони і терміни" in resp.data.decode("utf-8")
