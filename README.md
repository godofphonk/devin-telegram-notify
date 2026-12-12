# devin-telegram-notify

Telegram notifications when [Devin](https://devin.ai) — the AI coding agent — finishes a turn. Powered by Devin's `Stop` hook (end-of-turn event); requires Devin installed with hooks support.

## How it works

1. A `Stop` hook is registered in the Devin user config that runs `python notify.py` at the end of every agent turn — across all projects and sessions.
2. `notify.py` reads the hook payload from stdin and sends a message via the Telegram Bot API.
3. The chat title is looked up in the Devin Desktop `sessions.db` (opened read-only): among sessions with the same working directory, the freshest one by `last_activity_at` is picked — almost always the session whose turn just ended. If the database is unavailable, it falls back to the id from the payload.
4. Settings live in `config.json` next to the script.

## Files

| File | Purpose |
|------|---------|
| `notify.py` | Notification sender script |
| `setup_chat_id.py` | One-shot helper: captures `chat_id` from the bot's first incoming message and writes it into `config.json` |
| `config.json` | Bot token, chat_id, settings (**gitignored** — contains a secret) |
| `config.example.json` | Template for `config.json` — copy and fill in your values |
| `notify.log` | Delivery/error log, rotated at 1 MB (created automatically) |
| `.last-notify.json` | Anti-spam state (created automatically) |
| `hook-debug.jsonl` | Hook payload/env dump — only when `debug_payload` is `true`, rotated at 1 MB |

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Copy `config.example.json` to `config.json` and paste the token.
3. Set `chat_id` to your own Telegram user id — get it from [@userinfobot](https://t.me/userinfobot), or run `python setup_chat_id.py` and send any message (e.g. `/start`) to your bot: the script writes `chat_id` into `config.json` automatically.
4. Register the hook in your Devin config — `%APPDATA%\devin\config.json` on Windows, `~/.config/devin/config.json` on Linux/macOS. Merge the `Stop` entry into the existing top-level `hooks` object — do **not** replace the whole file (it also holds `permissions` and other settings):

```json
"hooks": {
  "Stop": [
    {
      "hooks": [
        {
          "type": "command",
          "command": "python \"C:/path/to/notify.py\"",
          "timeout": 15
        }
      ]
    }
  ]
}
```

Use `python` or `python3` (or a full path to the interpreter) — whatever launches Python 3 on your system. If a `Stop` hook already exists, add this command object to its `hooks` array instead of creating a duplicate key.

5. Test manually:

```bash
echo '{"session_id":"test-123"}' | python notify.py
```

You should receive a Telegram message and a `sent` line should appear in `notify.log`.

With `"message_lang": "en"` the message looks like this:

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
| `skip_title_prefixes` | Optional list of chat-title prefixes to silence — internal Devin sessions are always skipped |
| `debug_payload` | `true` dumps the hook payload and env to `hook-debug.jsonl` (debugging) |

## Disabling

- Temporarily: set `"enabled": false` in `config.json`.
- Permanently: remove the `Stop` block from the `hooks` key in your Devin config.

## Troubleshooting

- **No message arrives** — check `notify.log` next to the script: it records `sent` lines and errors. Verify the hook fires by running the manual test above.
- **`telegram api error` in the log** — wrong `bot_token` or `chat_id`. Re-check the token with @BotFather and re-run `setup_chat_id.py` if needed.
- **The chat shows a session id instead of a title** — `sessions.db` was not found. Set `sessions_db` in `config.json` to its path, or ignore it — notifications still work.
- **Too frequent notifications** — raise `min_interval_seconds` (anti-spam is per session).

## Security

- Notifications go strictly to one hardcoded `chat_id` — use your personal user id (from @userinfobot), not a group or channel: everyone in that chat would see your session titles and project paths. Nobody else receives anything.
- The bot is not a server: incoming messages from anyone just sit unread in Telegram's queue — they affect nothing and trigger nothing. There is no way to meaningfully "talk" to the bot — it only sends.
- The only secret is the token in `config.json`: whoever has it can post as the bot. `config.json` is excluded from git via `.gitignore` — never publish or commit it.
- If the token leaks — revoke it via @BotFather (`/revoke`) and put the new one in `config.json`.

## Requirements

Python 3.8+, standard library only — no dependencies. Chat-title lookup reads Devin Desktop's `sessions.db`; on non-Windows systems the default paths may not match your install — set `sessions_db` in `config.json` if needed.

## License

[MIT](LICENSE)
