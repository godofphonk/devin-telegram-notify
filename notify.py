#!/usr/bin/env python3
"""Stop-hook для Devin: отправляет уведомление в Telegram, когда агент завершает ход.

Читает JSON-payload хука из stdin, настройки — из config.json рядом со скриптом.
Имя чата берёт из sessions.db Devin Desktop (read-only), fallback — id из payload.
Никогда не завершается с ошибкой (exit 0), чтобы не мешать работе агента.
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, ".last-notify.json")
LOG_PATH = os.path.join(BASE_DIR, "notify.log")
DEBUG_PATH = os.path.join(BASE_DIR, "hook-debug.jsonl")

MAX_LOG_BYTES = 1024 * 1024

# Префиксы названий служебных сессий Devin (авто-генерация названия чата и т.п.) —
# их завершение не является работой пользовательского чата, уведомление не шлём.
INTERNAL_TITLE_PREFIXES = ("Output a summary",)


def log(msg):
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > MAX_LOG_BYTES:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("{} {}\n".format(datetime.now().isoformat(timespec="seconds"), msg))
    except Exception:
        pass


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception as e:
        log("state save error: {}".format(e))


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def antispam_check(session_id, min_interval):
    """True, если слать можно (и фиксирует отправку в .last-notify.json).
    Без session_id или при min_interval=0 — всегда True."""
    if min_interval <= 0 or not session_id:
        return True
    now = datetime.now().timestamp()
    state = load_state()
    last = float(state.get(session_id, 0))
    if now - last < min_interval:
        return False
    state[session_id] = now
    # не раздуваем файл: храним только последние 50 сессий
    if len(state) > 50:
        state = dict(sorted(state.items(), key=lambda kv: kv[1])[-50:])
    save_state(state)
    return True


def send_telegram(cfg, text):
    """Шлёт сообщение в Telegram. True при успехе, ошибки пишет в лог."""
    token = cfg.get("bot_token", "")
    chat_id = cfg.get("chat_id", "")
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.telegram.org/bot{}/sendMessage".format(token), data=data
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("ok"):
        log("telegram api error: {}".format(result))
        return False
    return True


def format_message(cfg, chat_name, project_dir):
    """Текст уведомления с учётом message_lang."""
    if len(chat_name) > 150:
        chat_name = chat_name[:147] + "..."
    if cfg.get("message_lang") == "en":
        head, l_chat, l_proj, l_time = (
            "Devin finished a turn", "Chat", "Project", "Time",
        )
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    else:
        head, l_chat, l_proj, l_time = (
            "Devin завершил работу", "Чат", "Проект", "Время",
        )
        ts = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    return "{}\n\n{}: {}\n{}: {}\n{}: {}".format(
        head, l_chat, chat_name, l_proj, project_dir, l_time, ts
    )


def find_sessions_db():
    """Ищет sessions.db Devin Desktop в стандартных местах по платформам."""
    appdata = os.environ.get("APPDATA")
    home = os.path.expanduser("~")
    candidates = (
        [os.path.join(appdata, "devin", "cli", "sessions.db")] if appdata else []
    ) + [
        os.path.join(home, ".config", "devin", "cli", "sessions.db"),
        os.path.join(home, ".local", "share", "devin", "cli", "sessions.db"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return candidates[0] if candidates else ""


def resolve_session_title(project_dir, cfg):
    """Ищет название чата в sessions.db Devin Desktop (только чтение).

    Стратегия: среди сессий с тем же working_directory берём самую свежую
    по last_activity_at — сессия, чей ход только что завершился, свежая по определению.
    Возвращает (title_or_none, slug_or_none).
    """
    try:
        con = open_sessions_db(cfg)
        if con is None:
            return None, None
        rows = list(
            con.execute(
                "SELECT id, title, working_directory, last_activity_at FROM sessions"
            )
        )
        con.close()

        norm = lambda p: os.path.normcase(os.path.normpath(p or ""))
        best = None
        for sid, title, wdir, act in rows:
            # служебные сессии не участвуют в подборе вовсе — иначе сразу после
            # генерации названия они оказываются «самыми свежими» в каталоге
            if title and title.startswith(INTERNAL_TITLE_PREFIXES):
                continue
            if norm(wdir) == norm(project_dir):
                if best is None or (act or 0) > (best[3] or 0):
                    best = (sid, title, wdir, act)
        if best:
            return best[1] or None, best[0]
    except Exception as e:
        log("title resolve error: {}".format(e))
    return None, None


def resolve_db_path(cfg):
    """Путь к sessions.db: из конфига (относительный — от папки скрипта) или автопоиск."""
    db = cfg.get("sessions_db")
    if db and not os.path.isabs(db):
        db = os.path.join(BASE_DIR, db)
    return db or find_sessions_db()


def open_sessions_db(cfg):
    """Соединение с sessions.db read-only или None."""
    import sqlite3

    db = resolve_db_path(cfg)
    if not db or not os.path.exists(db):
        return None
    return sqlite3.connect(
        "file:{}?mode=ro".format(
            urllib.parse.quote(db.replace("\\", "/"), safe=":/")
        ),
        uri=True, timeout=3,
    )


def session_is_hidden(session_id, cfg):
    """True, если сессия скрытая (служебная: генерация заголовков, саммари
    для дочерних сессий) — по флагу hidden в sessions.db."""
    if not session_id:
        return False
    try:
        con = open_sessions_db(cfg)
        if con is None:
            return False
        row = con.execute("SELECT hidden FROM sessions WHERE id=?", (session_id,)).fetchone()
        con.close()
        return bool(row and row[0])
    except Exception as e:
        log("hidden check error: {}".format(e))
        return False


def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    cfg = load_config()

    project_dir = os.environ.get("DEVIN_PROJECT_DIR", "").strip() or os.getcwd()

    if cfg.get("debug_payload"):
        try:
            dbg = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "payload": payload,
                "cwd": os.getcwd(),
                "env": {
                    k: v
                    for k, v in os.environ.items()
                    if k.upper().startswith(("DEVIN", "AI_AGENT"))
                },
            }
            if (
                os.path.exists(DEBUG_PATH)
                and os.path.getsize(DEBUG_PATH) > MAX_LOG_BYTES
            ):
                os.replace(DEBUG_PATH, DEBUG_PATH + ".1")
            with open(DEBUG_PATH, "a", encoding="utf-8", errors="replace") as f:
                f.write(json.dumps(dbg, ensure_ascii=False) + "\n")
        except Exception as e:
            log("debug dump error: {}".format(e))

    if not cfg.get("enabled", True):
        return

    token = cfg.get("bot_token", "")
    chat_id = cfg.get("chat_id", "")
    if not token or not chat_id:
        log("bot_token или chat_id не заполнены в config.json")
        return

    session_id = payload.get("session_id") or ""

    # Скрытые служебные сессии (генерация саммари/заголовков) — пропускаем
    if session_is_hidden(session_id, cfg):
        log("skip hidden session: {}".format(session_id))
        return

    title, slug = resolve_session_title(project_dir, cfg)

    # Служебные сессии Devin (генерация названия чата и т.п.) — пропускаем молча
    skip_prefixes = tuple(cfg.get("skip_title_prefixes") or ()) + INTERNAL_TITLE_PREFIXES
    if title and title.startswith(skip_prefixes):
        log("skip internal session: {!r} проект {}".format(title[:60], project_dir))
        return

    # Антиспам: не чаще, чем раз в min_interval_seconds на одну сессию (0 = выключено)
    min_interval = int(cfg.get("min_interval_seconds", 0) or 0)
    if not antispam_check(session_id, min_interval):
        return

    chat_name = title or slug or (session_id[:12] if session_id else "?")
    text = format_message(cfg, chat_name, project_dir)

    if send_telegram(cfg, text):
        log("sent: чат {!r} проект {}".format(chat_name, project_dir))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("error: {}".format(e))
    sys.exit(0)
