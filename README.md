# devin-telegram-notify

Telegram notifications when [Devin](https://devin.ai) finishes a turn — triggered by the `Stop` hook event (end of an agent turn).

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
| `notify.log` | Delivery/error log (created automatically) |
| `.last-notify.json` | Anti-spam state (created automatically) |

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Copy `config.example.json` to `config.json` and paste the token.
3. Run `python setup_chat_id.py`, then send any message (e.g. `/start`) to your bot in Telegram — the script writes `chat_id` into `config.json`.
4. Register the hook in your Devin config — `%APPDATA%\devin\config.json` on Windows, `~/.config/devin/config.json` on Linux/macOS:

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

5. Test manually:

```bash
echo '{"session_id":"test-123"}' | python notify.py
```

You should receive a Telegram message and a `sent` line should appear in `notify.log`.

## Configuration (`config.json`)

| Key | Description |
|-----|-------------|
| `enabled` | `false` disables notifications entirely, without touching the Devin config |
| `bot_token` | Token from @BotFather |
| `chat_id` | Where to send (your personal chat id with the bot) |
| `min_interval_seconds` | Anti-spam: at most one notification per N seconds **per session**. `0` — always send |
| `sessions_db` | Optional: path to `sessions.db` if it is non-standard |
| `debug_payload` | `true` dumps the hook payload and env to `hook-debug.jsonl` (debugging) |

## Disabling

- Temporarily: set `"enabled": false` in `config.json`.
- Permanently: remove the `Stop` block from the `hooks` key in your Devin config.

## Security

- Notifications go strictly to one hardcoded `chat_id` (your personal chat) — nobody else receives anything.
- The bot is not a server: incoming messages from anyone just sit unread in Telegram's queue — they affect nothing and trigger nothing. There is no way to meaningfully "talk" to the bot — it only sends.
- The only secret is the token in `config.json`: whoever has it can post as the bot. `config.json` is excluded from git via `.gitignore` — never publish or commit it.
- If the token leaks — revoke it via @BotFather (`/revoke`) and put the new one in `config.json`.

## Requirements

Python 3.8+, standard library only — no dependencies. Developed on Windows; should work on Linux/macOS as well.

## License

[MIT](LICENSE)
