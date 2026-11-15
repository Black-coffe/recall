# ADR-062: Telegram document pictures go to Claude from open groups and channels only; private chats and private directions stay local

- Status: accepted
- Date: 2026-11-12, revised 2026-11-13 (spec tg-private-pictures-local)
- Spec: docs/specs/doc-visuals, docs/specs/tg-private-pictures-local

## Context
The doc-visuals plan (`## Plan deltas`, coverage check, 12.11.2026) let masked pictures from every monitored
Telegram chat go to Claude, on the premise that "today's enrichment already sends text from every monitored chat,
private directions included, to Claude".

That premise was wrong about the path. `app/services/enrichment.py:538` skips Telegram records entirely
(`telegram_embed_only`, a cost decision: a Claude card on a one-line chat message is useless). Telegram text reaches
Claude by another path: `tg_tasks` extracts tasks from threads a local model selected first, with no per-chat privacy
rule (`tg_entities` makes no Claude call). Since 4.47.0, `parse_doc_media` sends two kinds of document content from
every chat, private ones included: sheet previews of xlsx/csv (`describe_tabular`, secrets masked since 4.47.1) and
whole document pictures (secrets painted out). The one-off pass of 13.11.2026 had already described pictures of
some Telegram records through Claude before this revision; they cannot be unsent.

## Options
- Keep Claude for every Telegram chat and only correct the reasoning. Rejected: private chats hold the most
  sensitive files and nothing filtered them.
- Local model for every Telegram picture. Rejected: lower quality in work groups, and against the owner's
  "Telegram like a manual upload".
- Groups and channels with Claude, private chats local only. Chosen by the owner, 13.11.2026.

## Decision
A picture of a document from a private chat (`tg_monitored_chats.chat_type = 'user'`) is described by the local model
only, in live ingest and in `doc_visuals_pass`. So is a picture from any chat filed under a private direction
(`RECALL_PRIVATE_CATEGORIES` with its descendants, `privacy.private_category_ids`), the owner's second pick of
13.11.2026: two groups sat there. Any positive Telegram id is private whatever type its row carries (only users
have positive ids); no id or a failed lookup is private (fail closed). Groups and channels keep Claude, masked as
before. For any record, `mail_enrich = 0` still keeps it local. The rule lives in `telegram.pictures_allow_claude`.
Sheet previews (`describe_tabular`) are not covered by this rule: they go to Claude from every chat, masked; the
owner did not ask to change that.

## Consequences
Private-chat pictures get the weaker local descriptions and wait while a recording runs. A picture whose hash is
already cached reuses its description without a new send, whichever backend made it.

## Invariants created
- Every Telegram picture decision goes through `telegram.pictures_allow_claude`; a new caller does not re-derive it.
- Private directions (`privacy.private_category_ids`) now also gate Telegram picture egress to Claude, not only
  MCP and pipes.

## Revisit when
`tg_tasks` or `describe_tabular` get a privacy rule: then pictures, sheets and text should follow the same one.
