#!/usr/bin/env python3
"""Stop-hook для Devin: отправляет уведомление в Telegram, когда агент завершает ход.

Читает JSON-payload хука из stdin, настройки — из config.json рядом со скриптом.
Имя чата берёт из sessions.db Devin Desktop (read-only), fallback — id из payload.
Никогда не завершается с ошибкой (exit 0), чтобы не мешать работе агента.
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def user_data_dir():
    """Каталог пользовательских данных: конфиг, логи, state.

    Код плагина/репозитория может обновляться и пересоздаваться, поэтому
    секреты и состояние живут отдельно: %APPDATA%\\devin-telegram-notify
    на Windows, ~/.config/devin-telegram-notify на Linux/macOS.
    """
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "devin-telegram-notify")
    return os.path.join(os.path.expanduser("~"), ".config", "devin-telegram-notify")


DATA_DIR = user_data_dir()
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
STATE_PATH = os.path.join(DATA_DIR, ".last-notify.json")
LOG_PATH = os.path.join(DATA_DIR, "notify.log")
DEBUG_PATH = os.path.join(DATA_DIR, "hook-debug.jsonl")

MAX_LOG_BYTES = 1024 * 1024

# файлы пользовательских данных, которые раньше лежали рядом со скриптами
DATA_FILES = (
    "config.json", "notify.log", "notify.log.1",
    "hook-debug.jsonl", "hook-debug.jsonl.1",
    ".last-notify.json", ".watch-state.json", ".watch.pid",
)


def migrate_legacy_data():
    """Переносит данные из каталога скриптов (legacy layout) в DATA_DIR.

    Идемпотентно: каждый файл переносится, только если целевого ещё нет.
    """
    import shutil
    moved = []
    for name in DATA_FILES:
        src = os.path.join(BASE_DIR, name)
        dst = os.path.join(DATA_DIR, name)
        if os.path.exists(src) and not os.path.exists(dst):
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                shutil.move(src, dst)
                moved.append(name)
            except Exception:
                pass
    return moved


migrate_legacy_data()

# Префиксы названий служебных сессий Devin (авто-генерация названия чата и т.п.) —
# их завершение не является работой пользовательского чата, уведомление не шлём.
INTERNAL_TITLE_PREFIXES = ("Output a summary",)


def log(msg):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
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
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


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


def clean_text(text):
    """Чинит осиротевшие суррогаты из json-парсинга (эмодзи вне BMP).

    Python json.loads не склеивает суррогатные пары из \\uXXXX — эмодзи
    приезжают парой lone surrogates, и utf-8 encode падает. Roundtrip через
    utf-16 склеивает валидные пары обратно, ignore выбрасывает остатки.
    """
    if not text:
        return text
    try:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")
    except Exception:
        return text.encode("utf-8", "ignore").decode("utf-8", "ignore")


def api_call(cfg, method, params=None, files=None, timeout=15):
    """Вызов Telegram Bot API. files — {field: (filename, bytes, mime)} для multipart.
    Возвращает распарсенный ответ или None при ошибке сети."""
    token = cfg.get("bot_token", "")
    url = "https://api.telegram.org/bot{}/{}".format(token, method)
    params = {k: clean_text(v) if isinstance(v, str) else v for k, v in (params or {}).items()}
    if files:
        boundary = "----devinnotify{}".format(os.urandom(8).hex())
        parts = []
        for k, v in params.items():
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            parts.append(
                "--{}\r\nContent-Disposition: form-data; name=\"{}\"\r\n\r\n{}\r\n".format(
                    boundary, k, v
                ).encode("utf-8")
            )
        for field, (filename, content, mime) in files.items():
            if isinstance(content, str):
                content = clean_text(content).encode("utf-8")
            parts.append(
                "--{}\r\nContent-Disposition: form-data; name=\"{}\"; filename=\"{}\"\r\n"
                "Content-Type: {}\r\n\r\n".format(boundary, field, filename, mime).encode("utf-8")
                + content + b"\r\n"
            )
        parts.append("--{}--\r\n".format(boundary).encode("utf-8"))
        req = urllib.request.Request(
            url, data=b"".join(parts),
            headers={"Content-Type": "multipart/form-data; boundary={}".format(boundary)},
        )
    else:
        enc = {
            k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
            for k, v in params.items()
        }
        req = urllib.request.Request(url, data=urllib.parse.urlencode(enc).encode("utf-8"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log("telegram api {} network error: {}".format(method, e))
        return None


def send_telegram(cfg, text, reply_markup=None):
    """Шлёт сообщение в Telegram. True при успехе, ошибки пишет в лог."""
    params = {"chat_id": cfg.get("chat_id", ""), "text": text}
    if reply_markup:
        params["reply_markup"] = reply_markup
    result = api_call(cfg, "sendMessage", params)
    if not result or not result.get("ok"):
        if result is not None:
            log("telegram api error: {}".format(result))
        return False
    return True


def send_document(cfg, content, filename, caption=None):
    """Шлёт файл (строка/байты) как документ. True при успехе."""
    params = {"chat_id": cfg.get("chat_id", "")}
    if caption:
        params["caption"] = caption[:1024]
    result = api_call(
        cfg, "sendDocument", params,
        files={"document": (filename, content, "text/plain")}, timeout=30,
    )
    if not result or not result.get("ok"):
        if result is not None:
            log("telegram sendDocument error: {}".format(result))
        return False
    return True


# --- Маскировка секретов в тексте ответа ---
#
# Telegram-чаты не шифруются end-to-end, а в ответах агента случайно бывают
# токены и ключи. Паттерны настроены на высокую точность (не трогают обычный
# код и прозу), но задания вида password="..." маскируются даже в примерах —
# перестраховка здесь дешевле утечки.

REDACT_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S),
     "[redacted private key]"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"), "[redacted-token]"),          # telegram bot token
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[redacted-token]"),  # github
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[redacted-token]"),
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), "[redacted-token]"),                  # openai
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted-key]"),                       # aws access key
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}\b"), "[redacted-jwt]"),
]

REDACT_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|api[_-]?secret|secret|password|passwd|token|access[_-]?token)\b"
    r"(\s*[:=]\s*)([\"']?)([\w\-\.\+/=]{8,})(\3)"
)


def redact(text):
    """Маскирует типичные секреты/токены в тексте."""
    if not text:
        return text
    for rx, repl in REDACT_PATTERNS:
        text = rx.sub(repl, text)
    text = REDACT_ASSIGNMENT.sub(lambda m: "{}{}{}[redacted]{}".format(
        m.group(1), m.group(2), m.group(3), m.group(5)), text)
    return text


ANSWER_MODES = ("status_only", "preview", "full_text")
DEFAULT_PREVIEW_CHARS = 400


def get_answer_mode(cfg):
    """Режим доставки ответа: status_only | preview | full_text.

    Миграция со старых ключей: явный send_answer_text=false -> status_only,
    true -> full_text; без ключей (свежая установка) -> preview. Полный текст
    не включён по умолчанию сознательно: ответы агента могут содержать код,
    пути и секреты, а Telegram-чаты не шифруются end-to-end.
    """
    mode = cfg.get("answer_mode")
    if mode in ANSWER_MODES:
        return mode
    legacy = cfg.get("send_answer_text")
    if legacy is False:
        return "status_only"
    if legacy is True:
        return "full_text"
    return "preview"


# --- Настройки: inline-панель в Telegram ---

SETTINGS_STRINGS = {
    "ru": {
        "panel": "⚙️ Настройки уведомлений",
        "m_status": "🚫 Статус",
        "m_preview": "✉️ Превью",
        "m_full": "📃 Полный",
        "fmt_file": "📄 .txt файл",
        "fmt_text": "💬 Текстом",
        "redact_on": "🛡 Маскировка секретов: вкл",
        "redact_off": "🛡 Маскировка секретов: выкл",
        "mode_names": {"status_only": "только статус", "preview": "превью ({} симв.)", "full_text": "полный"},
        "state_mode": "Текст ответа: {}",
        "state_fmt": "Формат полного: {}",
        "f_file": "файл .txt", "f_text": "текст в сообщении",
        "state_redact": "Маскировка секретов: {}",
        "on": "вкл", "off": "выкл",
        "warn": "⚠️ В ответах могут быть код, пути и секреты — Telegram не шифрует чаты end-to-end.",
        "settings_btn": "⚙️ Настройки",
        "menu_hint": "Кнопка ⚙️ закреплена под полем ввода — настройки всегда в одном тапе. Команда: /settings",
        "truncated": "\n\n…(обрезано: не влезло в сообщение)",
        "more": "\n…(+{} симв.)",
    },
    "en": {
        "panel": "⚙️ Notification settings",
        "m_status": "🚫 Status",
        "m_preview": "✉️ Preview",
        "m_full": "📃 Full",
        "fmt_file": "📄 .txt file",
        "fmt_text": "💬 In message",
        "redact_on": "🛡 Secret redaction: on",
        "redact_off": "🛡 Secret redaction: off",
        "mode_names": {"status_only": "status only", "preview": "preview ({} chars)", "full_text": "full"},
        "state_mode": "Answer text: {}",
        "state_fmt": "Full-answer format: {}",
        "f_file": ".txt file", "f_text": "in the message",
        "state_redact": "Secret redaction: {}",
        "on": "on", "off": "off",
        "warn": "⚠️ Answers may contain code, paths and secrets — Telegram chats are not end-to-end encrypted.",
        "settings_btn": "⚙️ Settings",
        "menu_hint": "The ⚙️ button is pinned below the input field — settings are always one tap away. Command: /settings",
        "truncated": "\n\n…(truncated: didn't fit in the message)",
        "more": "\n…(+{} chars)",
    },
}


def tr(cfg, key):
    """Строка интерфейса по языку конфига (ru по умолчанию)."""
    lang = "en" if cfg.get("message_lang") == "en" else "ru"
    return SETTINGS_STRINGS[lang][key]


def settings_keyboard(cfg):
    """Inline-клавиатура панели настроек, отражающая текущее состояние."""
    mode = get_answer_mode(cfg)
    fmt = cfg.get("answer_format", "file")
    red = cfg.get("redact_secrets", True)
    mark = lambda label, cur: label + (" ✓" if cur else "")
    return {"inline_keyboard": [
        [
            {"text": mark(tr(cfg, "m_status"), mode == "status_only"), "callback_data": "mode_status"},
            {"text": mark(tr(cfg, "m_preview"), mode == "preview"), "callback_data": "mode_preview"},
            {"text": mark(tr(cfg, "m_full"), mode == "full_text"), "callback_data": "mode_full"},
        ],
        [
            {"text": mark(tr(cfg, "fmt_file"), fmt == "file"), "callback_data": "fmt_file"},
            {"text": mark(tr(cfg, "fmt_text"), fmt != "file"), "callback_data": "fmt_text"},
        ],
        [
            {"text": tr(cfg, "redact_on") if red else tr(cfg, "redact_off"),
             "callback_data": "toggle_redact"},
        ],
    ]}


def settings_panel_text(cfg):
    mode = get_answer_mode(cfg)
    fmt = cfg.get("answer_format", "file")
    red = cfg.get("redact_secrets", True)
    n = int(cfg.get("preview_chars", DEFAULT_PREVIEW_CHARS) or DEFAULT_PREVIEW_CHARS)
    mode_name = tr(cfg, "mode_names")[mode]
    if mode == "preview":
        mode_name = mode_name.format(n)
    return "{}\n\n{}\n{}\n{}\n\n{}".format(
        tr(cfg, "panel"),
        tr(cfg, "state_mode").format(mode_name),
        tr(cfg, "state_fmt").format(tr(cfg, "f_file") if fmt == "file" else tr(cfg, "f_text")),
        tr(cfg, "state_redact").format(tr(cfg, "on") if red else tr(cfg, "off")),
        tr(cfg, "warn"),
    )


def menu_keyboard(cfg):
    """Постоянная reply-клавиатура с кнопкой настроек под полем ввода.

    Отдельная всегда-доступная кнопка — вместо inline-кнопок под каждым
    уведомлением. Нажатие приходит обычным сообщением с текстом кнопки.
    """
    return {"keyboard": [[{"text": tr(cfg, "settings_btn")}]], "resize_keyboard": True}


def save_config_keys(updates):
    """Атомарно обновляет ключи config.json (читает свежий файл, пишет через tmp)."""
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    cfg.update(updates)
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)


MAX_TG_MESSAGE = 4096


def send_notification(cfg, chat_name, project_dir, answer_text=None):
    """Полное уведомление: базовое сообщение + ответ агента согласно answer_mode.

    status_only — только факт завершения; preview — первые preview_chars
    символов в сообщении; full_text — полный ответ файлом (answer_format=file)
    или текстом в сообщении с обрезкой под лимит Telegram. Секреты маскируются
    во всех режимах, если redact_secrets включён.
    """
    base = format_message(cfg, chat_name, project_dir)
    answer = (answer_text or "").strip()
    mode = get_answer_mode(cfg)

    if answer and cfg.get("redact_secrets", True):
        answer = redact(answer)

    if not answer or mode == "status_only":
        return send_telegram(cfg, base)

    if mode == "preview":
        n = int(cfg.get("preview_chars", DEFAULT_PREVIEW_CHARS) or DEFAULT_PREVIEW_CHARS)
        if len(answer) > n:
            answer = answer[:n].rstrip() + tr(cfg, "more").format(len(answer) - n)
        budget = MAX_TG_MESSAGE - len(base) - 2
        if len(answer) > budget:
            answer = answer[:budget]
        return send_telegram(cfg, base + "\n\n" + answer)

    # full_text
    fmt = cfg.get("answer_format", "file")
    if fmt != "file":
        budget = MAX_TG_MESSAGE - len(base) - 2
        if len(answer) > budget:
            answer = answer[: max(0, budget - len(tr(cfg, "truncated")))] + tr(cfg, "truncated")
        return send_telegram(cfg, base + "\n\n" + answer)

    ok = send_telegram(cfg, base)
    if ok:
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        send_document(cfg, answer, "devin-answer-{}.txt".format(ts))
    return ok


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

    if send_notification(cfg, chat_name, project_dir, payload.get("last_assistant_message")):
        log("sent: чат {!r} проект {}".format(chat_name, project_dir))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("error: {}".format(e))
    sys.exit(0)
