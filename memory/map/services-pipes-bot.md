# services — scheduled pipes and the Telegram bot

last-verified: 2026-11-15 (4.48.0 pipe_runs.text v66, list_runs include_text, dedup stem/samples); 2026-11-02 (4.40.0 tg-deck-more: `_pick`, `extend`, `more`, `end_deck_keyboard`, `mr`); 2026-11-02 (4.39.0 tg-task-miniapp: task_deck/miniapp/miniapp_setup, deck keyboards); older passes condensed, see git history

Part of `app/services/*`; hub — [services.md](services.md). K4 4.13.0, K5 4.14.0/4.15.0.
`pipes.py` (:636) and `tg_bot.py` (:190) call `load_dotenv(ENV_PATH)` with `app.core.env_file.ENV_PATH` (repo root), not a cwd search.
**Language (english-i18n, 4.16.0):** the service strings of the brief and the buttons take their language from the setting, not from the request:
`tr(..., lang=server_lang())` (`en` only with an explicit `RECALL_UI_LANG=en`, `auto` → uk; `app/core/i18n.py:37`). Keys —
`telegram.brief.*` (`pipes.py:336-553`, `pipes_cards.py:43`, plural `tr_n("telegram.brief.hidden")` :350) and
`telegram.btn.*` (`brief_actions._t` :41). Content from Claude ("headline"), directions, entities stay uk. `brief_actions.FOOTER`
is no longer a constant: the module-level `__getattr__` (:50) returns `footer()` at the moment of reading; `_DONE_LABEL` is replaced by
`_done_label(action, lang)` (:56); `handle` fixes the language at the moment of the press (:96). `tg_bot.py` and the CLI are not translated.
Pipe files — `pipes/*.md` (`weekly-digest` Mon 9:00, `dropped-commitments` Mon 9:00, `open-questions` Mon-Fri 9:00):
frontmatter `schedule|tools|channel|budget_usd|skip_if_empty|max_tokens` + a prompt (the model writes only 1–2 "headline" lines;
the list/groups/links are assembled by code). History — `pipe_runs` (v50, `migrations.py:2085`); 4.48.0 v66 adds `pipe_runs.text` (`migrations.py:2533`): the brief exactly as delivered, written by `run_pipe` only when status is `ok` (`pipes.py:745-748`), else NULL.
`list_runs(..., include_text=False)` (`pipes.py:388`) drops `text` unless asked; the MCP tool `list_pipe_runs` takes `include_text`.
`commitments._tokens(text, stem=0)` (`:578`) cuts tokens to a prefix of `stem` letters; `dedup(..., stem=0, samples=15)` (`:674`) and the CLI `dedup --stem/--samples` are a measurement aid.

- **pipes.py** — `Cron.parse` (its own 5-field one, no croniter; local time; dom+dow both restricted → OR). `TOOLS` —
  a CLOSED registry of read functions (`weekly_digest|dropped_commitments|open_questions|mcp_actions`; any other key → `PipeError`).
  4.31.0 `mcp_actions_summary(db, now=)` (`:181`): last 24 h (`MCP_WINDOW_H`) of `mcp_actions` with `actor != 'ui'` grouped by tool/action + `refused`
  (decision != approved) + `items` = undoable events only while LAST for their task / chat+kind: task actions (`action_item_events`, `source='mcp'`),
  chat direction changes and chat disables (`tg_chat_events`, `source='mcp'`; enable is not offered). Each item carries `category_id` + `undo {kind task|chat, ref}`.
  `TOOLS` also has `task_proposals` -> `task_proposals_batch(db, now=)` (`:245`, tg-task-miniapp): the expiry pass (`commitments.expire_proposals`, the only place a proposal
  expires), then `task_deck.build_deck`; returns `{day,total,kinds,queued,hidden,expired,address}` (address = `miniapp.check_address()`), NO task items, `PrivacyError` -> `blocked`.
  Pipe `pipes/task-proposals.md` (daily 09:00, `budget_usd: 0`, `skip_if_empty`, no model). With `buttons`, `run_pipe` makes `deck_io` (:678-683); the render writes
  `deck_io["keyboard"]` (Open web_app button, or the chat fallback) which is appended to the keyboard (:705-708); a chat card on screen is then `_mark_card_seen` (:743,
  `task_deck.mark_seen(source='bot')`). `AFTER_DELIVER` (:285) is now EMPTY: the 3-day proposal clock starts in `mark_seen`, not on delivery of a summary.
  No table -> `reason`. Pipe file `pipes/mcp-actions.md` (daily 09:00, `tools: [mcp_actions]`, `budget_usd: 0`, `skip_if_empty`: code-built, no model).
  On demand: `POST /api/pipes/<name>/run` (`blueprints.md` § automation.py) runs `run_pipe(..., buttons=True, trigger='mcp')` as a `pipe_run` job.
  `parse_pipe`/`load_pipes` (an invalid one — skipped + warning). `run_pipe(pipe, db_path, deliver, …, buttons=False)` (`:414`)
  never throws: data → `pipes_privacy.filter_data` → `render_claude` (only the "headline", `HEADLINE_MAX_TOKENS=300`;
  the cost estimate BEFORE the call > `budget_usd`, no `ANTHROPIC_API_KEY` or a failure → `_PlainFallback`, cards without a "headline",
  `rendered_by='plain'`) → `pipes_cards.render` → a second check `leaked_words(html.unescape(text))` → `deliver`.
  Statuses `ok|skipped|blocked|error|running`. `not_collected` (a function with a `reason`, e.g. `open_questions` without an owner) —
  an explicit "not collected"; `skip_if_empty` does not fire if something is hidden or not collected. With `buttons`, `item_ids` are collected,
  `deliver(text, reply_markup=brief_actions.keyboard(ids))` (no buttons → `deliver(text)`); `deliver` must accept
  `reply_markup` (`tg_bot.send`). A failure BEFORE delivery → a short message to the bot (1st and last attempt); `blocked` →
  a message without data.
  `PipeScheduler(tick=30, buttons=False)` (`:547`): the first pass is `catchup` (one run for the latest moment ≤ now), then
  `schedule`; `_next_attempt` — `error`/a stuck `running` (`STALE_RUNNING`=30 min) do NOT close the moment, retry after
  `PIPES_RETRY_MINUTES` up to `PIPES_RETRY_MAX`; `manual` does not close the moment. CLI `python -m app.services.pipes list|run <name>`
  (run → stdout, `trigger='manual'`). `list_runs` is read by MCP.
- **pipes_cards.py** — the message is assembled by CODE; HTML (`parse_mode=HTML`) only `b|i|a`. `render(title, data, *, db_path,
  today, base_url, headline, missing, hidden, words, buttons)` (`:297`) → `(html, leaked_words)`; a non-empty `leaked` = do not send.
  Tasks in blocks by ROOT direction (`_Dirs`, without a direction → `_t("noDir")` = `telegram.brief.noDir`), ≤`MAX_CARDS=5` per block, the rest →
  `ще N →` to `{base}/tasks?category_id=`. A card: what · who · due · source; link `/transcript/<tid>?task=<id>`.
  Deck (tg-task-miniapp, :284-420): `deck_counts`, `deck_message(deck, undo_id=, setup_reason=)` (:333) -> `(html, markup, seen_id, leaked)` (chat form of one card, keys `telegram.deck.*`; with no pending card: `_deck_end_html` summary + `ba.end_deck_keyboard(day, deck["more"], undo_id)`, so the end message carries `«Ещё N»`),
  `_address` (:369, one `check_address` per message), `_open_markup` (:381: `ba.open_keyboard(url)` if the address is ok, else `ba.show_keyboard(day)`), `_deck_paras` (:400: ok -> counts + Open;
  not ok -> the first card in chat + the setup reason). The old `_proposals` block is gone; the weekly digest keeps `_proposal_stats` (:199, shown -> pressed). Sections: 📌 tasks, 🕳 dropped, ❓ questions, 💤 topics, ✏️ corrections, coverage.
  `_Guard` on EVERY field: mask (`pipes_privacy.mask`) → stop words → truncation → `html.escape`. `clean_headline` (≤2 lines).
  `link_base()` = `RECALL_PUBLIC_URL` → `RECALL_API_URL` → `127.0.0.1:5050`. Check — `scripts/check_brief_links.py`.
  With `buttons`, tasks and "dropped" are numbered `<b>N.</b>` (`_numbered`, ≤`brief_actions.MAX_ITEMS=33`), the `item_id`s are appended
  to `buttons` by number; a non-empty `buttons` → at the bottom in italics `brief_actions.footer()` (in the setting's language).
- **pipes_privacy.py** — a layer over `privacy.py`. `filter_data(data, *, db_path)` BEFORE rendering: an item with a stop word, from a private
  direction or with an undetermined source → dropped (fail closed; an unreadable `private.txt` → `PrivacyError` → `blocked`).
  `mask(text)` (IBAN, email, cards, phones, amounts with currency → `•••`), `leaked_words(text, words=None)`: a stop word that
  4.31.0: an item carrying its own `category_id` (the MCP summary) is hidden when that direction is private or the check failed (`:138-142`).
  A stop word that survived assembly → `blocked` (the word is not written even to history). `hidden_line(n)`. `scrub_text` is defined but
  `run_pipe` does not call it.
- **brief_actions.py** — the buttons "done / not relevant / postpone" under the brief. `keyboard(item_ids)` →
  `{inline_keyboard}` (a row per task; `None` if empty; `proposal_ids=` → `proposal_row` Yes/No instead of the task row; an undo that returns a
  row to `proposed` redraws Yes/No). Chat deck (:123-255): `k:<YYYYMMDD>:<id>:<ap|rj|pp|p1|p7|p30|sk|dn|cx|un|st|mr>` handled by `_handle_deck` (:218; decides via `task_deck.act/undo`,
  `source='bot'`; a day ≠ today -> `telegram.deck.stale`; `st` with id 0 sends the card to the chat; `mr` with id 0 (4.40.0) = `_deck_view(extend=True)` -> `task_deck.extend`, EDITS the message in place, nothing to show -> `telegram.deck.empty`; `ValueError('not_last')` -> `undo.notLast`), keyboards `open_keyboard(url)` (ONE `web_app`
  button), `show_keyboard`, `deck_keyboard`, `postpone_deck_keyboard`, `end_deck_keyboard(day, more, undo_id=)` (:172, replaced `undo_deck_keyboard`: «more N» row `telegram.deck.btn.more` only when `more > 0`, undo in its own row, `None` if both absent), `hidden_deck_keyboard` (a card a stop word reaches is replaced by a notice + skip). `callback_data` (≤64 B, stateless):
  `a:<n>:<id>:<done|cancelled|postpone:1|7|30|approve|reject>`, `p|b:<n>:<id>` (deadline/back), `u:<n>:<event>` (undo), `x`; 4.31.0 `m:<n>:t|c:<ref>` (undo a task event via `commitments.undo_action` / a chat event via
  `telegram_chats.undo_event`, `source='bot'`; `keyboard(item_ids, undo_items=)` appends one `undo_row` per MCP-summary item; refusals `undo.notLast|private|already|created|notFound`
  -> callback text). `pipes_cards._mcp` renders the block (`telegram.brief.mcp.*`), numbers continue after the task numbers.
  `handle(cq, *, db_path, transport)` (`:75`): chat ≠ `tg_bot._chat_id()` → `_t("noAccess", lang)` (`telegram.btn.noAccess`); the change ONLY via
  `commitments.apply_action/undo_action(source='bot', actor='tg:<id> @user')`; `LookupError|ValueError` → text in
  `answerCallbackQuery`. The row is looked up by NUMBER (`_row_number`), the base is the last keyboard in `_KEYBOARDS` (LRU 200;
  presses after the PC sleeps arrive in a batch), otherwise `msg.reply_markup`.
  `ButtonPoller(db_path, transport, backoff=10)` (`:176`) — daemon thread `brief-buttons`: `getUpdates` long-poll
  (`POLL_TIMEOUT=15` < `tg_bot.TIMEOUT=20`), `allowed_updates=["callback_query"]`, `offset` in memory; failure → pause.
  No webhook: a press made while the PC was asleep waits in Telegram ≤24 h. Started by `app.py`.
- **tg_bot.py** — Bot API (a separate bot, NOT the MTProto listener `telegram_listener.py`) on `urllib`. `send(text, *,
  parse_mode="HTML", reply_markup=None)` sends ONLY to `TELEGRAM_BOT_CHAT_ID` (the recipient is not a parameter); `reply_markup` — only on the
  LAST part; `split_text` cuts at 4096 on blank lines. `_call(method, params, transport=)` is also used by `brief_actions`.
  `whoami()` explicitly sets `allowed_updates=[message,my_chat_member,callback_query]` (Telegram remembers the button listener's filter).
  `BotError` without the token/URL; `is_configured()`; CLI `python -m app.services.tg_bot whoami`. `transport=` is replaced in tests.
  `get_me(token)` (:164) checks a not-yet-saved token (used by the connect page); `start_senders()` (:169) = private chats that sent `/start` (one `getUpdates`, `allowed_updates=[message]`), feeds chat discovery.
- **task_deck.py** (new, tg-task-miniapp) — the daily deck, table `task_deck` (v61: PK `(day,item_id)`, UNIQUE `(day,pos)`, `kind proposal|overdue|stuck`, `state pending|decided|skipped`, `decision`, `event_ids` JSON, `seen_at`, `decided_at`).
  `DECK_SIZE=10`, `LIVE_MAX=5`; `ACTIONS` per kind (proposal approve/reject/done — 4.50.0: `done` closes an already-done proposal in one `apply_action` step, no approve; live done/cancelled, all + `postpone:1|7|30` + `skip`). `build_deck(db, today=)`: the FIRST call of a day `_select`s (overdue by due date, then stuck by
  `decided_at` older than `commitments.STUCK_DAYS`, then `proposal_queue`; `pipes_privacy.filter_data` + a stop word in the quote drops a row) and `_freeze`s under `BEGIN IMMEDIATE`; later calls read the stored rows (`_view` :248: re-filter, `position`, `queued`, `more`, `hidden`, `summary`). 4.40.0: `_pick` (:140) is the ONE batch rule shared by `_select` and `_view` (≤`LIVE_MAX` live, then proposals up to `DECK_SIZE`, `exclude` = ids already in the day's deck, checks every queued row so `hidden` is stable); `more` = `len(_pick(...))` = what a press would add; `extra_hidden` is gone. `extend(db, today=)` (:322) = the "More" press: no-op while any card is pending or `more == 0`, else `_select(exclude=today's ids)` + `_append` (:295, `BEGIN IMMEDIATE`, refused if max `pos` moved or a card is pending again -> a double tap adds one batch); returns the `_view`.
  `act` (proposal + postpone = `approve` then `postpone`, the first undone if the second fails), `undo` (only if the card's last event is still the item's newest; `ValueError("not_last")`; older events reverted by `_revert_older`), `mark_seen` (`seen_at` once; proposal -> `commitments.mark_shown`),
  `preview` (masked quote by token overlap, no model). Every text is masked in `_card`.
- **miniapp.py** (new) — `verify_init_data(init_data, bot_token=, owner_id=)`: HMAC-SHA256 (key = HMAC("WebAppData", token)), retries without `signature`, `INIT_DATA_MAX_AGE_S=86400`; `InitDataError.code`
  `missing|malformed|bad_hash|expired|not_owner|not_configured`; `verify_from_env`; `miniapp_url()` = `RECALL_PUBLIC_URL`+`/tg/app`; `check_address(...)` -> `{ok,url,reason,step}` (reasons `no_bot|group_chat|no_public_url|not_https|local_address|unreachable`, steps 1 bot / 2 address / 3 probe of `/tg/app/ping` expecting `{"recall":"miniapp"}`).
- **miniapp_setup.py** (new) — onboarding backend for Settings -> Telegram cards: `tailscale_info()` (reads `tailscale status --json`, never runs `serve`), `steps(check, delivered=)` (step 3 stays red `no_test` until `deck_delivered`: a `task-proposals` run with status ok and trigger ≠ manual), `status(db)`,
  `find_chat/is_candidate` (candidates from `start_senders`, TTL 600 s), process flag `restart_needed` (set after a bot token or chat id is saved).
