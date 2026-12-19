# devin-telegram-notify

Telegram notifications when [Devin](https://devin.ai) — the AI coding agent — finishes a turn. Powered by Devin's `Stop` hook (end-of-turn event); requires Devin installed with hooks support.

## How it works

Two complementary mechanisms:

1. **Stop hook** — registered in the Devin user config, runs `python notify.py` at the end of every agent turn. Instant — but **Devin does not fire it for child sessions** (created via "New child session").
2. **Watcher daemon** (`watch.py`) — polls Devin's `sessions.db` every ~3 seconds and detects finished turns directly in `message_nodes`: a turn is finished when the newest assistant message has no tool calls and non-empty text. This covers **child sessions**, which the hook never sees.

Both paths share anti-spam state (`min_interval_seconds` per session), so a turn seen by both produces exactly one notification — the hook is simply faster. Hidden internal sessions (title generation, child-task summaries) are filtered out in both paths by the `hidden` flag. Subagent transcripts are filtered out too: they live in side branches of the session's `message_nodes` graph, so their final assistant messages look like ordinary turn endings but never join the `main_chain_id` chain — only main-chain finals (the user-visible conversation) produce notifications.

The agent's answer text can be delivered with the notification in three modes: `status_only` (nothing), `preview` (first ~400 chars inline, the default) or `full_text` (as a `.txt` file or inline) — see *Settings panel* below. The default is deliberately not the full text: answers may contain code, paths and occasionally secrets, and Telegram chats are not end-to-end encrypted. Independently of the mode, a redaction pass masks common token/key patterns before sending. The hook takes the answer text from the payload's `last_assistant_message` field; the watcher reads it from the final node.

Details: `notify.py` reads the hook payload from stdin and sends a message via the Telegram Bot API. The chat title is looked up in the Devin Desktop `sessions.db` (read-only): among sessions with the same working directory, the freshest one by `last_activity_at` is picked — almost always the session whose turn just ended. The watcher knows the exact session row, so its titles are always correct. Settings live in `config.json` in the user-data directory (`%APPDATA%\devin-telegram-notify\` or `~/.config/devin-telegram-notify/`).

## Files

| File | Purpose |
|------|---------|
| `notify.py` | Notification sender script (Stop hook) |
| `watch.py` | Watcher daemon — polls `sessions.db`, covers child sessions, serves the Telegram settings panel |
| `acp_bridge.py` | Persistent ACP client (`devin acp --process-model daemon`): JSON-RPC transport, event demux, permission routing |
| `chatdb.py` | Read-only `sessions.db` layer: project grouping, main-chain walking, history rendering |
| `chat_control.py` | Telegram chat-control UI: folders → chats → view/write/cancel, permissions, audit, lockdown |
| `migrate_daemon_mode.py` | One-key migration of Devin config to `process_model=daemon` (and rollback) |
| `ensure_watcher.py` | SessionStart hook — spawns the watcher if not running |
| `install.py` / `uninstall.py` | Surgical hook installer/uninstaller for the manual path |
| `setup_wizard.py` | Interactive bot token + chat_id setup |
| `setup_chat_id.py` | Legacy one-shot chat_id helper (wizard does this now) |
| `hooks.json` + `.devin-plugin/plugin.json` | Plugin wrapper for `devin plugins install` |
| `install-autostart.ps1` | Optional Startup-folder optimization (not needed with SessionStart hook) |
| `config.example.json` | Template showing all available settings |

User data lives outside the repo — `%APPDATA%\devin-telegram-notify\` or `~/.config/devin-telegram-notify/`:

| File | Purpose |
|------|---------|
| `config.json` | Bot token, chat_id, settings |
| `notify.log` | Delivery/error log, rotated at 1 MB |
| `.last-notify.json` | Anti-spam state |
| `.watch-state.json` | Watcher watermark/dedupe state |
| `hook-debug.jsonl` | Hook payload/env dump — only when `debug_payload` is `true` |

## Setup

Requires Python 3.8+ on PATH (`python` or `python3`). Three installation paths:

### Option A — Devin plugin (recommended)

```bash
devin plugins install godofphonk/devin-telegram-notify
```

The plugin's `hooks.json` registers both hooks automatically — no manual Devin config editing. Updates: `devin plugins update devin-telegram-notify`. Removal: `devin plugins remove devin-telegram-notify`. The plugin loads in local sessions only (CLI and Devin Desktop).

Then once, to configure the bot:

```bash
python <plugin-folder>/setup_wizard.py
```

(For `--local` installs the folder is your clone; for cloud-manifest installs find it under `devin plugins info devin-telegram-notify`.)

Note: plugin hooks are currently *best effort* in Devin. If they don't fire in your build, use Option B — both can coexist, anti-spam dedupes them.

### Option B — installer script (manual fallback)

```bash
git clone https://github.com/godofphonk/devin-telegram-notify
cd devin-telegram-notify
python install.py
python setup_wizard.py
```

`install.py` surgically merges the `Stop` and `SessionStart` hooks into your Devin user config (`%APPDATA%\devin\config.json` on Windows, `~/.config/devin/config.json` on Linux/macOS) **without touching existing hooks or permissions**, backs up the config first, and starts the watcher. It's idempotent. `uninstall.py` removes the hooks the same surgical way and stops the watcher.

### What the wizard does

`setup_wizard.py` is the only manual step anywhere: it asks for the bot token (from [@BotFather](https://t.me/BotFather)), validates it, then captures your `chat_id` automatically (you just message the bot) or accepts it manually (get it from [@userinfobot](https://t.me/userinfobot)). It writes the config to the user-data directory and sends a test notification. Everything else — answer mode, format, redaction — is adjusted later in Telegram via the ⚙️ button or `/settings`.

### Where things live

- **Code** — the repo/plugin folder, disposable and updatable.
- **Your data** — `%APPDATA%\devin-telegram-notify\` (Windows) or `~/.config/devin-telegram-notify/` (Linux/macOS): `config.json` (token!), `notify.log`, state files. Updates never touch it; uninstall leaves it behind. Legacy installs are migrated automatically on first run.

### The watcher, autostart-free

No Startup-folder or systemd setup is needed: a `SessionStart` hook runs `ensure_watcher.py` at the start of every Devin session, which spawns the watcher if it's not running (singleton-protected). `install-autostart.ps1` remains as an optional optimization if you want notifications before the first Devin session of the day.

### Manual test

```bash
echo '{"session_id":"test-123"}' | python notify.py
```

You should receive a Telegram message and a `sent` line should appear in `notify.log` (in the user-data directory). With `"message_lang": "en"`:

```
Devin finished a turn

Chat: fix-login-bug
Project: /home/you/projects/myapp
Time: 2026-12-12 19:48:00
```

## Configuration (`config.json`)

| Key | Description |
|-----|-------------|
| `enabled` | `false` disables notifications entirely, without touching the Devin config |
| `bot_token` | Token from @BotFather |
| `chat_id` | Where to send (your personal chat id with the bot) |
| `min_interval_seconds` | Anti-spam: at most one notification per N seconds **per session**. `0` — always send |
| `sessions_db` | Optional: path to `sessions.db` (absolute, or relative to the script folder) — set this if chat titles show up as session ids (non-Windows installs) |
| `message_lang` | `"ru"` (default) or `"en"` — language of the notification text |
| `answer_mode` | `"status_only"` — completion fact only; `"preview"` (default) — first N chars inline; `"full_text"` — whole answer. Switchable in the Telegram settings panel |
| `preview_chars` | Preview length for `preview` mode, default `400` |
| `answer_format` | `"file"` (default) — full answer as a `.txt` document; `"text"` — inline in the message (trimmed to Telegram's 4096-char limit). Applies to `full_text` mode |
| `redact_secrets` | Mask tokens/keys (Telegram, GitHub, OpenAI, AWS, JWT, private keys, `password=...` assignments) in the answer before sending, default `true` |
| `chat_filter` | `"blacklist"` (default) — listed chats are muted, the rest come through; `"whitelist"` — only listed chats come through, everything else is silent (note: an empty whitelist silences everything) |
| `chat_filter_list` | List of filter entries. An entry matches the **chat title**, the **full project path**, or the **project folder name** (case-insensitive) — project entries are handy because child sessions of one project each get their own title. Usually managed from the Telegram panel (chat titles only); edit manually for project entries |
| `skip_title_prefixes` | Optional list of chat-title prefixes to silence — internal Devin sessions are always skipped |
| `watch_enabled` | `false` disables only the watcher daemon (the hook keeps working) |
| `watch_interval_seconds` | Watcher poll interval, default `3` |
| `watch_quiet_seconds` | Don't notify about messages younger than N seconds (streaming safety), default `3` |
| `watch_lookback_hours` | Ignore sessions inactive for longer than this, default `24` |
| `debug_payload` | `true` dumps the hook payload and env to `hook-debug.jsonl` (debugging) |
| `api_base` | Advanced: custom Bot API endpoint for a self-hosted `telegram-bot-api` server. Can also be set via the `TELEGRAM_API_BASE` env var without touching the config |
| `devin_exe` | Chat control: path to the Devin CLI binary if not in the standard location |
| `devin_cmd` | Chat control, advanced: full argv prefix replacing the binary path (list or string) — used by the test suite to substitute a fake agent |

## Settings panel in Telegram

A persistent **⚙️ Settings** reply-keyboard button is pinned below the chat input field, and the bot also answers `/settings` — both open an inline settings panel:

- **Answer mode** — `status` / `preview` / `full` (how much of the agent's answer to deliver)
- **Format** — `.txt file` or `in the message` (for full answers)
- **Secret redaction** — mask common token/key patterns before sending (default: on)
- **🔕 Chats** — per-chat filter: a sub-panel lists recent chats with ✅/🔕 toggles (the icon shows whether notifications from that chat currently come through — tap to flip). The mode button switches between **blacklist** (muted are marked) and **whitelist** (only marked ones sound). Filtering applies to both notification paths — the Stop hook and the watcher; muted completions are silently dropped and won't fire retroactively when you unmute. The watcher learns chats as sessions run — up to 25 most recent are shown.

Taps are applied instantly and persisted to `config.json`. The panel is served by the watcher daemon (`watch.py`), so it requires the watcher to be running; notifications themselves keep working either way. Only the configured `chat_id` can operate the panel — button taps and commands from anyone else are ignored.

## Agent questions in Telegram (answer from your phone)

When the agent uses the `ask_user_question` tool, a `PreToolUse` hook intercepts it **before the question UI appears** and forwards the full question — text, options, multiple questions at once — to Telegram with inline buttons. You can answer right from your phone: tap options, use multi-select toggles, or type a custom answer — tap «✏️ Answer with a message» first, then type it as a plain chat message (the button makes it explicit where the text goes, so random chat messages are never swallowed as answers). Every answer you give extends the wait deadline, so multi-question flows don't expire while you're mid-flow.

How it works: the hook writes the question to a file and waits; the watcher (which owns the Telegram connection — two pollers on one bot are impossible) renders it in your chat and records your taps; once every question is answered the hook unblocks and the agent receives your answers through the hook's `decision`/`reason` channel — the documented mechanism that shows the block reason to the agent. If you don't answer in time, or the watcher is down, or Telegram is unreachable, the hook releases the question and it appears in the Devin app exactly as usual — nothing ever gets stuck.

| Key | Meaning |
|---|---|
| `question_mode` | `"answer"` (default) — full answering from Telegram; `"notify"` — notification only, answer in the app; `"off"` — feature disabled |
| `question_wait_seconds` | How long the question waits for a Telegram answer before falling back to the app UI, default `180` |

While the hook waits, the question is not yet visible in the app — the fallback timer is the worst-case delay. The "✋ I'll answer in the app" button under every question releases it instantly instead.

## Chat control (browse, read and steer sessions from your phone)

Beyond notifications, the 💬 button (or `/chats`) opens a full control surface inside the same Telegram chat:

- **Folders → chats** — sessions grouped by project directory, each with a live status: 🟢 working · ❓ waiting for an answer · 🔐 waiting for a permission · ⏸ open on the PC · ⚪ idle time.
- **Opening a chat** shows the conversation itself — user messages and final agent answers, read fast and read-only straight from `sessions.db` (no expensive ACP load just to look). «📜 Earlier» pages backwards through history.
- **«✍️ Write a message»** — the next text you type is delivered to the session through ACP (`session/prompt`). The completion notification then arrives through the usual pipeline. The first write to a cold session attaches it (`session/load`) — that can take seconds; later writes are fast because the daemon keeps it warm.
- **Permissions** — when the agent asks for approval and the session is attached through the bridge, the request arrives as a Telegram card showing the exact command, with buttons for every option the agent offered. Nothing is ever auto-approved.
- **«⏹ Stop»** appears while your prompt is running and sends `session/cancel`.
- **«⚡ Connect» / «🔌 Release»** — explicitly attach a session for exact live statuses, or unload it from the daemon to free memory.
- **«➕ New chat»** inside a folder creates a fresh session with the right working directory — project skills/rules/hooks apply exactly as in Desktop.

### Statuses and the daemon process model

This installation is **migrated to daemon mode**: `"process_model": "daemon"` is set in the Devin config, so Desktop and the bot are equal clients of the same shared sessions. `session/list` exposes the exact state (`idle`/`waiting`/`working`, plus `held`) — cheap to poll, no guessing — and there is no locking in either direction: you can start a chat in Desktop, continue it from the phone, and pick it up back on the PC.

For sessions not yet loaded into the daemon (`dss` absent in the list metadata) the UI falls back to honest heuristics: fresh activity in `sessions.db` means «working», otherwise idle-time.

Migration tooling (already applied here; kept for rollback or reinstalls):

```bash
python migrate_daemon_mode.py status    # check current state
python migrate_daemon_mode.py enable    # adds "process_model": "daemon" (config backed up first)
python migrate_daemon_mode.py disable   # rollback
```

Rollback path: `disable`, then `devin daemon stop`, then restart Devin Desktop. The pre-migration config backup lives next to the config as `config.json.pre-daemon-backup`.

### Control safety

- Every control action (prompt, cancel, permission answer, attach, new session) is appended to `audit.jsonl` in the user-data directory with timestamp and session.
- `/lockdown` instantly freezes all control: buttons stop working, compose is rejected, even permission answers are blocked — for the «my account is compromised» scenario. Unlocking is deliberately **local-only** (delete `.control-lockdown` in the user-data directory) because an unlock command coming from the same compromised account would prove nothing.
- Writes go only to sessions; there is no arbitrary shell or file access surface in the bot at all.
- Same hard rule as everywhere else: only the configured `chat_id` is served.

### Requirements and honest limitations

- `devin auth login` once — the CLI key is what the bridge uses for prompts. Everything else (browsing, statuses, history) works without it.
- First `session/load` in a cold daemon can take ~15-20 s (MCP warmup, once per daemon lifetime); warm loads measure in fractions of a second even for large sessions.
- The bot UI is menu-driven, not a live stream: the open chat panel refreshes itself while events flow, but Telegram rate limits rule out per-second streaming — the completion notification is the definitive signal.

## Mobile / PC mode

The settings panel's top button is the master switch:

- **📱 Mobile mode** (default) — everything goes to Telegram: completion notifications and interactive questions.
- **💻 PC mode** — Telegram goes completely silent: no notifications, and questions are never intercepted — they appear in the Devin app natively, instantly. Useful when you're at the computer and already have Devin's own desktop notifications; switch back to mobile when you step away with just your phone.

The bot's own interactive surface (the settings panel itself) stays responsive in both modes, so you can always switch back. Same effect as `"mobile_mode": false` in `config.json`.

## Disabling

- Temporarily: set `"enabled": false` in `config.json`.
- Permanently: remove the `Stop` block from the `hooks` key in your Devin config.

## Testing

The `tests/` directory contains a black-box end-to-end suite that needs no real Telegram and no real Devin:

```bash
python tests/run_e2e.py              # core notify/watch scenarios, ~4 min
python tests/run_chatcontrol_e2e.py  # chat control: navigation, compose→prompt→notification, permissions, cancel, lockdown
python tests/run_posix.py            # install/uninstall/hook chain in a clean Linux container (needs Docker)
```

The chat-control suite drives the entire ACP path for real: `tests/fake_acp.py` emulates the `devin acp` JSON-RPC agent (handshake, replay, streaming, blocking permission requests, cancellation) while writing final assistant nodes into the fabricated `sessions.db` — so the completion notification travels the genuine watcher pipeline end-to-end.

It simulates a clean machine by redirecting `APPDATA`/`HOME` into a temp directory, fabricates a `sessions.db` using the real Devin Desktop schema, and replaces Telegram with a mock Bot API server (`tests/mock_telegram.py`) that records every call and can script `getUpdates` — so even settings-panel button taps are exercised for real. Coverage: fresh install (`install.py` + wizard, both chat_id paths), hook and watcher paths (cyrillic, compaction summaries, dedupe, hidden sessions, quiet mode), the chat filter in both modes, the settings panel end-to-end, answer-mode matrix, secret redaction, install/uninstall round-trips, legacy migration, and Telegram API outage resilience. The suite stops the live watcher for the duration of the run (the singleton mutex is global) and restarts it afterwards.

## Troubleshooting

- **No message arrives** — check `notify.log` in the user-data directory: it records `sent` lines and errors. Verify the hook fires by running the manual test above.
- **No notifications from child sessions** — the watcher is not running. Check `notify.log` for `watch: started`; it auto-starts via the SessionStart hook — or run `pythonw watch.py` manually. (The Stop hook never fires for child sessions — that is a Devin limitation.)
- **`telegram api error` in the log** — wrong `bot_token` or `chat_id`. Re-check the token with @BotFather and re-run `setup_chat_id.py` if needed.
- **The chat shows a session id instead of a title** — `sessions.db` was not found. Set `sessions_db` in `config.json` to its path, or ignore it — notifications still work.
- **Too frequent notifications** — raise `min_interval_seconds` (anti-spam is per session).

## Security

- Notifications go strictly to one hardcoded `chat_id` — use your personal user id (from @userinfobot), not a group or channel: everyone in that chat would see your session titles and project paths. Nobody else receives anything.
- The answer text is the most sensitive part: it can embed proprietary code, logs, internal paths and occasionally secrets. Telegram chats are not end-to-end encrypted — that's why the default mode is a short `preview`, not the full text, and why `redact_secrets` is on by default. Treat `full_text` as a personal-use mode.
- The bot is not a server: it only polls Telegram's `getUpdates` for the settings panel. Commands and button taps are honored **only from the configured `chat_id`** — anything from anyone else is ignored, so nobody else can change your settings or trigger actions.
- Chat control makes your Telegram account a remote control for the machine: anyone who can send prompts through the bot drives the agent with your user permissions. Guard the Telegram account (cloud password/2FA), treat `/lockdown` as the emergency brake, and review `audit.jsonl` if anything looks off. Permission requests are never auto-approved, but sessions running in bypass mode execute without asking — the prompt channel is the only gate there, which is a conscious configuration choice.
- The only secret is the token in `config.json`: whoever has it can post as the bot. `config.json` is excluded from git via `.gitignore` — never publish or commit it.
- If the token leaks — revoke it via @BotFather (`/revoke`) and put the new one in `config.json`.

## Requirements

Python 3.8+, standard library only — no dependencies. Chat-title lookup reads Devin Desktop's `sessions.db`; on non-Windows systems the default paths may not match your install — set `sessions_db` in `config.json` if needed.

## License

[MIT](LICENSE)
