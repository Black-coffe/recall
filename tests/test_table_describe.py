"""Tests for the NL description of table sheets (Phase 16C).

Lightweight - text_polishing is imported without anthropic (the client is lazy). We check
the graceful branch (empty input → no API call). The happy path needs a key
and is checked manually.
"""
from app.services import text_polishing as tp


def test_describe_sheets_empty_returns_empty():
    res = tp.describe_sheets([])
    assert res["descriptions"] == []
    assert res["input_tokens"] == 0


def test_describe_sheets_none_returns_empty():
    res = tp.describe_sheets(None)
    assert res["descriptions"] == []


def test_describe_tabular_masks_secrets_before_claude(monkeypatch):
    """Sheet previews and names sent to Claude carry no password or API key (tabular-secret-mask)."""
    from app.services import document_ingest
    from app.services.screen_secrets import MASK

    key = "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    rows1 = ["| Name | Value |", "| --- | --- |"] + [f"| item{i} | {i * 10} |" for i in range(1, 4)]
    rows1.append("| password: Hunter2SuperSecret | x |")
    rows2 = ["| Service | Key |", "| --- | --- |", f"| anthropic | {key} |", "| plain | 42 |"]
    rows3 = ["| Login | Password | Note |", "| --- | --- | --- |",
             "| ivan | Summer2024 | main |", "| olena | qwerty | spare |"]
    parsed = {
        "doc_type": "xlsx",
        "blocks": [
            {"section": "Accounts", "page": 1, "rows": 5, "cols": 2, "text": "\n".join(rows1)},
            {"section": f"Keys {key}", "page": 2, "rows": 2, "cols": 2, "text": "\n".join(rows2)},
            {"section": "Logins", "page": 3, "rows": 2, "cols": 3, "text": "\n".join(rows3)},
        ],
        "text": "",
    }
    sent = []

    def fake_describe(sheets, *a, **k):
        sent.extend(sheets)
        return {"descriptions": ["first sheet", "second sheet", "third sheet"]}

    monkeypatch.setattr(document_ingest.text_polishing, "is_available", lambda: True)
    monkeypatch.setattr(document_ingest.text_polishing, "describe_sheets", fake_describe)

    assert document_ingest.describe_tabular(parsed, db_path="unused.db") == 3
    blob = "\n".join(f"{s['name']}\n{s['preview']}" for s in sent)
    assert "Hunter2SuperSecret" not in blob, "password reached Claude"
    assert key not in blob, "API key reached Claude"
    assert "Summer2024" not in blob and "qwerty" not in blob, "a Password column reached Claude"
    assert MASK in blob
    assert "item3" in blob and "plain" in blob and "ivan" in blob and "main" in blob, "ordinary cells must still be sent"
    assert "first sheet" in parsed["blocks"][0]["text"]


import pytest


@pytest.mark.parametrize("table", [
    "| Login | Passwords |\n| --- | --- |\n| ivan | qwerty |",
    "| Логін | Пароли |\n| --- | --- |\n| ivan | qwerty |",
    "| Логін | Паролі |\n| --- | --- |\n| ivan | qwerty |",
    "| Login | Pass |\n| --- | --- |\n| ivan | qwerty |",
    "| Login | user_password |\n| --- | --- |\n| ivan | qwerty |",
    "| Service | access_token |\n| --- | --- |\n| crm | qwerty |",
    "| App | client_secret |\n| --- | --- |\n| crm | qwerty |",
    "| Accounts 2026 | |\n| --- | --- |\n| Login | Password |\n| ivan | qwerty |",
    "| Field | Value |\n| --- | --- |\n| Пароль | qwerty |\n| Host | db1 |",
    "| Field | Value |\n| --- | --- |\n| PIN | qwerty |",
], ids=["plural-en", "plural-ru", "plural-uk", "pass", "snake", "access-token", "client-secret",
        "title-row", "label-value", "pin-label"])
def test_mask_preview_neighbour_forms(table):
    from app.services import document_ingest
    out = document_ingest._mask_preview(table)
    assert "qwerty" not in out, out
    assert "ivan" in out or "crm" in out or "Field" in out


@pytest.mark.parametrize("table", [
    "| Keyboard | Spinning |\n| --- | --- |\n| logi | yes |",
    "| Pinterest | Monkey |\n| --- | --- |\n| logi | yes |",
    "| Passage | Compass |\n| --- | --- |\n| logi | yes |",
])
def test_mask_preview_leaves_harmless_columns(table):
    from app.services import document_ingest
    out = document_ingest._mask_preview(table)
    assert "logi" in out and "yes" in out, out


@pytest.mark.parametrize("header,value", [
    ("Password", "Password1"),
    ("Пароль", "secret123"),
    ("Token", "tokenABC777"),
    ("Card PIN", "4821"),
    ("SSH key", "AAAAB3Nza"),
    ("PIN-код", "4822"),
    ("DB pwd", "hunter"),
    ("Ключ доступа", "hunter"),
    ("API key (prod)", "hunter"),
], ids=["stem-value-en", "stem-value-ru", "stem-value-token", "card-pin", "ssh-key", "pin-kod",
        "db-pwd", "klyuch-dostupa", "api-key-prod"])
def test_mask_preview_secret_column_masks_every_value(header, value):
    from app.services import document_ingest
    out = document_ingest._mask_preview(f"| Name | {header} |\n| --- | --- |\n| item | {value} |")
    assert value not in out, out
    assert "item" in out


# Frozen case set of rounds 1-3 (tabular-secret-mask round 4): every header form under which a
# value must be masked, every label-value shape, and the harmless headers that must stay.
_SECRET_HEADERS = [
    "Passwords", "Пароли", "Паролі", "Pass", "user_password", "access_token", "client_secret",
    "Password", "Пароль", "Token", "Card PIN", "SSH key", "PIN-код", "DB pwd", "Ключ доступа",
    "API key (prod)", "AccessKey", "AuthKey", "PrivateKey", "пінкод", "Пинкод", "Keys", "API keys",
    "Ключи", "PINs",
]


@pytest.mark.parametrize("header", _SECRET_HEADERS)
def test_mask_preview_frozen_secret_headers(header):
    from app.services import document_ingest
    out = document_ingest._mask_preview(f"| Name | {header} |\n| --- | --- |\n| item | Password1 |")
    assert "Password1" not in out, out
    assert "item" in out


@pytest.mark.parametrize("table,values", [
    ("| Login | ivan |\n| Password | Hunter2zz |\n| API key | abcd1234zz |", ["Hunter2zz", "abcd1234zz"]),
    ("| Name | PrivateKey | Пинкод |\n| --- | --- | --- |\n| item | MIIEvQzz | 4821 |", ["MIIEvQzz", "4821"]),
    ("| Accounts 2026 | |\n| --- | --- |\n| Login | Password |\n| ivan | qwerty |", ["qwerty"]),
    ("| Field | Value |\n| --- | --- |\n| Пароль | qwerty |\n| Host | db1 |", ["qwerty"]),
    ("| Field | Value |\n| --- | --- |\n| PIN | qwerty |", ["qwerty"]),
], ids=["two-labels", "joined-compounds", "title-row", "label-value-ru", "pin-label"])
def test_mask_preview_frozen_shapes(table, values):
    from app.services import document_ingest
    out = document_ingest._mask_preview(table)
    for v in values:
        assert v not in out, out


@pytest.mark.parametrize("header", ["Keyboard", "Spinning", "Pinterest", "Compass", "Passage",
                                    "Monkey", "Monkeys", "Keynote", "Turnkey"])
def test_mask_preview_frozen_harmless_headers(header):
    from app.services import document_ingest
    out = document_ingest._mask_preview(f"| Name | {header} |\n| --- | --- |\n| item | yes |")
    assert "yes" in out, out
