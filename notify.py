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
import time
import urllib.parse
import urllib.error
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


def setup_console():
    """Консоль не должна падать на символах вне системной локали.

    На Windows stdout в cmd/powershell — cp1251/cp866, и print любого эмодзи
    (⚙️ и т.п.) роняет скрипт с 'charmap' codec can't encode на ровном месте.
    replace подставляет «?» вместо падения — текст остаётся читабельным.
    Вызывать в entry-точках CLI-скриптов."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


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
    except Exception as e:
        # битый json (ручная правка с опечаткой) не должен ронять весь конвейер —
        # деградируем в пустой конфиг: уведомления молчат, но процессы живы,
        # а после исправления файла всё поднимется само без рестарта
        log("config.json не читается ({}), работаю с пустым конфигом".format(e))
        return {}


def antispam_check(session_id, min_interval):
    """True, если слать можно. НИЧЕГО не фиксирует — фиксация только после
    успешной отправки через antispam_mark. Раньше метка ставилась до отправки,
    и любой сетевой сбой при min_interval>0 терял уведомление навсегда:
    повторный цикл упирался в собственную свежую метку."""
    if min_interval <= 0 or not session_id:
        return True
    now = datetime.now().timestamp()
    state = load_state()
    last = float(state.get(session_id, 0))
    return now - last >= min_interval


def antispam_mark(session_id):
    """Фиксирует успешную отправку в .last-notify.json. Вызывать только после
    того, как Telegram подтвердил отправку."""
    if not session_id:
        return
    state = load_state()
    state[session_id] = datetime.now().timestamp()
    # не раздуваем файл: храним только последние 50 сессий
    if len(state) > 50:
        state = dict(sorted(state.items(), key=lambda kv: kv[1])[-50:])
    save_state(state)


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
    Возвращает распарсенный ответ или None при ошибке сети.

    api_base в конфиге позволяет сменить endpoint — официальный self-hosted
    telegram-bot-api server и тестовые моки работают через него же.
    Переменная окружения TELEGRAM_API_BASE — то же самое без правки конфига."""
    token = cfg.get("bot_token", "")
    base = (cfg.get("api_base") or os.environ.get("TELEGRAM_API_BASE")
            or "https://api.telegram.org").rstrip("/")
    url = "{}/bot{}/{}".format(base, token, method)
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
    except urllib.error.HTTPError as e:
        # у HTTP-ошибок Telegram всегда JSON-тело с description — только оно
        # различает безобидное «message is not modified» (тап по уже активной
        # кнопке) и настоящие сбои. Возвращаем его структурированно, чтобы
        # вызывающий мог среагировать, а не просто None как при обрыве сети.
        err = {"ok": False, "error_code": e.code}
        desc = ""
        try:
            body = json.loads(e.read().decode("utf-8", "replace"))
            if isinstance(body, dict):
                for k in ("error_code", "description", "parameters"):
                    if k in body:
                        err[k] = body[k]
                desc = body.get("description") or ""
        except Exception:
            pass
        if "message is not modified" not in desc:
            log("telegram api {} http {}: {}".format(method, e.code, desc or e))
        return err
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


def is_compaction_summary(text):
    """True, если текст — компактизационная сводка Devin, а не ответ пользователю.

    При компакции контекста Devin инъектирует в сессию assistant-ноду, чей
    контент начинается с <summary> — структурно она неотличима от финала
    (нет tool_calls, finish_reason=stop), но это машинная сводка истории,
    после которой агент продолжает работать. Других структурных маркеров
    нет (metadata/extensions идентичны нормальным финалам) — проверено на
    живой базе, поэтому единственный сигнал — сам тег в начале контента.
    Ложное срабатывание возможно лишь если пользователь сам попросит ответ,
    начинающийся с <summary> — пропуск одного уведомления дешевле, чем
    регулярные сводки вместо ответов (в активной базе таких нод сотни).
    """
    return (text or "").strip().startswith("<summary")


ANSWER_MODES = ("status_only", "preview", "full_text")
DEFAULT_PREVIEW_CHARS = 400


# --- Фильтр чатов ---
#
# Записи chat_filter_list совпадают с названием чата, полным путём проекта
# или именем его папки (без учёта регистра). Режим blacklist (дефолт) —
# молчат перечисленные; whitelist — звучат только перечисленные. Проект в
# matching включён сознательно: дочерние сессии одного проекта имеют разные
# названия, и глушить/разрешать целый проект часто удобнее, чем чаты поштучно.

def chat_matches_filter(entry, chat_name, project_dir):
    """True, если запись фильтра относится к этому чату/проекту."""
    e = (entry or "").strip()
    if not e:
        return False
    el = e.lower()
    if el == (chat_name or "").strip().lower():
        return True
    proj = (project_dir or "").strip().rstrip("\\/")
    if proj:
        if os.path.normpath(el) == os.path.normpath(proj.lower()):
            return True
        if el == os.path.basename(proj).lower():
            return True
    return False


def chat_listed(cfg, chat_name, project_dir):
    """True, если чат/проект присутствует в списке фильтра."""
    entries = cfg.get("chat_filter_list") or []
    return any(chat_matches_filter(e, chat_name, project_dir) for e in entries)


def chat_allowed(cfg, chat_name, project_dir):
    """True, если уведомления от этого чата разрешены фильтром.

    Пустой whitelist означает тишину вовсе — это логически consistentное
    поведение, и панель настроек показывает эффективное состояние каждого
    чата, так что ошибочное переключение видно сразу.
    """
    listed = chat_listed(cfg, chat_name, project_dir)
    if cfg.get("chat_filter") == "whitelist":
        return listed
    return not listed  # blacklist — дефолт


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
        "menu_hint": "💬 Чаты — просмотр и управление сессиями, ⚙️ — настройки. Закреплены под полем ввода. Команды: /chats /settings",
        "truncated": "\n\n…(обрезано: не влезло в сообщение)",
        "more": "\n…(+{} симв.)",
        "chats_btn": "🔕 Чаты ›",
        "cf_title": "🔕 Фильтр чатов",
        "cf_bl": "чёрный список",
        "cf_wl": "белый список",
        "cf_desc_bl": "молчат чаты с 🔕, остальные приходят",
        "cf_desc_wl": "звучат только чаты с ✅, остальные молчат",
        "cf_mode_btn": "⇄ Режим: {}",
        "cf_hint": "Тап по чату переключает. Запись фильтра совпадает с названием чата, путём проекта или именем его папки — проектные записи можно добавить в config.json.",
        "cf_empty": "Известных чатов пока нет — они появятся здесь после работы сессий.",
        "cf_inlist": "В списке фильтра: {}",
        "fb_saved": "✓ Сохранено",
        "fb_already": "Уже выбрано",
        "fb_cf_mute": "🔕 {} — заглушён",
        "fb_cf_sound": "✅ {} — звучит",
        "fb_cf_mode": "⇄ Режим фильтра: {}",
        "sub_mode_btn": "📝 Тип сообщений ›",
        "sub_fmt_btn": "📄 Вид получения ответа ›",
        "sub_mode_title": "📝 Тип сообщений",
        "sub_fmt_title": "📄 Вид получения ответа",
        "sub_mode_desc": "Что показывать из ответа Devin:\n🚫 Статус — только факт завершения\n✉️ Превью — начало ответа\n📃 Полный — весь ответ целиком",
        "sub_fmt_desc": "Как доставлять текст ответа:\n📄 .txt файл — вложением, удобно для длинных\n💬 Текстом — прямо в сообщении",
        "q_title": "❓ Агент ждёт ответа",
        "q_progress": "Вопрос {}/{}",
        "q_free_hint": "…или напиши свой ответ — нажми «✏️ Ответить сообщением»",
        "q_armed_hint": "✏️ Напиши ответ следующим сообщением в этот чат",
        "q_done_btn": "✓ Готово",
        "q_text_btn": "✏️ Ответить сообщением",
        "q_native_btn": "✋ Отвечу в приложении",
        "fb_q_armed": "✏️ Жду сообщение с ответом",
        "q_expired": "⌛ Время ожидания вышло — ответь в приложении",
        "q_sent_note": "✓ Ответы переданы агенту",
        "q_notify_note": "(это уведомление — отвечай в приложении Devin)",
        "q_multi_hint": "можно выбрать несколько, затем «Готово»",
        "fb_q_got": "✓ Принято ({}/{})",
        "fb_q_done": "✓ Все ответы отправлены",
        "fb_q_native": "Отвечай в приложении",
        "back_btn": "‹ Назад",
        "mm_mobile": "📱 Режим: мобильный",
        "mm_pc": "💻 Режим: ПК",
        "state_mm_mobile": "Режим: 📱 мобильный — всё приходит в Telegram",
        "state_mm_pc": "Режим: 💻 ПК — в Telegram тишина, всё в приложении",
        "fb_mm_mobile": "📱 Мобильный режим — уведомления и вопросы в Telegram",
        "fb_mm_pc": "💻 Режим ПК — Telegram молчит, отвечай в приложении",
        "chats_open_btn": "💬 Чаты",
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
        "menu_hint": "💬 Chats — browse and control sessions, ⚙️ — settings. Pinned below the input field. Commands: /chats /settings",
        "truncated": "\n\n…(truncated: didn't fit in the message)",
        "more": "\n…(+{} chars)",
        "chats_btn": "🔕 Chats ›",
        "cf_title": "🔕 Chat filter",
        "cf_bl": "blacklist",
        "cf_wl": "whitelist",
        "cf_desc_bl": "chats with 🔕 are muted, the rest come through",
        "cf_desc_wl": "only chats with ✅ come through, the rest are muted",
        "cf_mode_btn": "⇄ Mode: {}",
        "cf_hint": "Tap a chat to toggle. A filter entry matches the chat title, the project path or its folder name — project entries can be added in config.json.",
        "cf_empty": "No known chats yet — they will appear here after sessions run.",
        "cf_inlist": "In filter list: {}",
        "fb_saved": "✓ Saved",
        "fb_already": "Already selected",
        "fb_cf_mute": "🔕 {} — muted",
        "fb_cf_sound": "✅ {} — unmuted",
        "fb_cf_mode": "⇄ Filter mode: {}",
        "sub_mode_btn": "📝 Message type ›",
        "sub_fmt_btn": "📄 Answer delivery ›",
        "sub_mode_title": "📝 Message type",
        "sub_fmt_title": "📄 Answer delivery",
        "sub_mode_desc": "How much of Devin's answer to show:\n🚫 Status — completion fact only\n✉️ Preview — beginning of the answer\n📃 Full — the entire answer",
        "sub_fmt_desc": "How to deliver the answer text:\n📄 .txt file — as attachment, good for long ones\n💬 Text — right in the message",
        "q_title": "❓ Agent is waiting for an answer",
        "q_progress": "Question {}/{}",
        "q_free_hint": "…or tap «✏️ Answer with a message» to type your own",
        "q_armed_hint": "✏️ Type your answer as the next message in this chat",
        "q_done_btn": "✓ Done",
        "q_text_btn": "✏️ Answer with a message",
        "q_native_btn": "✋ I'll answer in the app",
        "fb_q_armed": "✏️ Waiting for your message",
        "q_expired": "⌛ Timed out — answer in the app",
        "q_sent_note": "✓ Answers passed to the agent",
        "q_notify_note": "(notification only — answer in the Devin app)",
        "q_multi_hint": "pick several, then «Done»",
        "fb_q_got": "✓ Got it ({}/{})",
        "fb_q_done": "✓ All answers sent",
        "fb_q_native": "Answer in the app",
        "back_btn": "‹ Back",
        "mm_mobile": "📱 Mode: mobile",
        "mm_pc": "💻 Mode: PC",
        "state_mm_mobile": "Mode: 📱 mobile — everything goes to Telegram",
        "state_mm_pc": "Mode: 💻 PC — Telegram stays silent, answer in the app",
        "fb_mm_mobile": "📱 Mobile mode — notifications and questions in Telegram",
        "fb_mm_pc": "💻 PC mode — Telegram silent, answer in the app",
        "chats_open_btn": "💬 Chats",
    },
}


def tr(cfg, key):
    """Строка интерфейса по языку конфига (ru по умолчанию)."""
    lang = "en" if cfg.get("message_lang") == "en" else "ru"
    return SETTINGS_STRINGS[lang][key]


def settings_keyboard(cfg):
    """Inline-клавиатура главной панели — навигация по разделам.
    Режим и формат вынесены в подменю: главная не вываливает всё сразу."""
    red = cfg.get("redact_secrets", True)
    mobile = cfg.get("mobile_mode", True)
    return {"inline_keyboard": [
        [{"text": tr(cfg, "mm_mobile") if mobile else tr(cfg, "mm_pc"),
          "callback_data": "toggle_mobile"}],
        [{"text": tr(cfg, "sub_mode_btn"), "callback_data": "sub_mode"}],
        [{"text": tr(cfg, "sub_fmt_btn"), "callback_data": "sub_fmt"}],
        [{"text": tr(cfg, "redact_on") if red else tr(cfg, "redact_off"),
          "callback_data": "toggle_redact"}],
        [{"text": tr(cfg, "chats_btn"), "callback_data": "chats_panel"}],
    ]}


def mode_keyboard(cfg):
    """Клавиатура подменю типа сообщений: три режима + назад."""
    mode = get_answer_mode(cfg)
    mark = lambda label, cur: label + (" ✓" if cur else "")
    return {"inline_keyboard": [
        [
            {"text": mark(tr(cfg, "m_status"), mode == "status_only"), "callback_data": "mode_status"},
            {"text": mark(tr(cfg, "m_preview"), mode == "preview"), "callback_data": "mode_preview"},
            {"text": mark(tr(cfg, "m_full"), mode == "full_text"), "callback_data": "mode_full"},
        ],
        [{"text": tr(cfg, "back_btn"), "callback_data": "back_settings"}],
    ]}


def fmt_keyboard(cfg):
    """Клавиатура подменю вида получения ответа: файл/текст + назад."""
    fmt = cfg.get("answer_format", "file")
    mark = lambda label, cur: label + (" ✓" if cur else "")
    return {"inline_keyboard": [
        [
            {"text": mark(tr(cfg, "fmt_file"), fmt == "file"), "callback_data": "fmt_file"},
            {"text": mark(tr(cfg, "fmt_text"), fmt != "file"), "callback_data": "fmt_text"},
        ],
        [{"text": tr(cfg, "back_btn"), "callback_data": "back_settings"}],
    ]}


def _mode_name(cfg):
    mode = get_answer_mode(cfg)
    n = int(cfg.get("preview_chars", DEFAULT_PREVIEW_CHARS) or DEFAULT_PREVIEW_CHARS)
    name = tr(cfg, "mode_names")[mode]
    return name.format(n) if mode == "preview" else name


def mode_panel_text(cfg):
    return "{}\n\n{}\n\n{}".format(
        tr(cfg, "sub_mode_title"),
        tr(cfg, "sub_mode_desc"),
        tr(cfg, "state_mode").format(_mode_name(cfg)),
    )


def fmt_panel_text(cfg):
    fmt = cfg.get("answer_format", "file")
    return "{}\n\n{}\n\n{}".format(
        tr(cfg, "sub_fmt_title"),
        tr(cfg, "sub_fmt_desc"),
        tr(cfg, "state_fmt").format(tr(cfg, "f_file") if fmt == "file" else tr(cfg, "f_text")),
    )


MAX_CHATS_PANEL_ROWS = 10


def chats_panel_text(cfg, chats):
    """Текст панели фильтра чатов. chats — список {"title", "project"}."""
    wl = cfg.get("chat_filter") == "whitelist"
    mode = tr(cfg, "cf_wl") if wl else tr(cfg, "cf_bl")
    desc = tr(cfg, "cf_desc_wl") if wl else tr(cfg, "cf_desc_bl")
    n = len(cfg.get("chat_filter_list") or [])
    parts = [
        tr(cfg, "cf_title"),
        "",
        "⇄ {} — {}".format(mode, desc),
        tr(cfg, "cf_inlist").format(n),
        "",
    ]
    if not chats:
        parts.append(tr(cfg, "cf_empty"))
        parts.append("")
    parts.append(tr(cfg, "cf_hint"))
    return "\n".join(parts)


def chat_cb_id(title):
    """Короткий стабильный id чата для callback_data кнопок фильтра.

    Индекс использовать нельзя: порядок чатов в панели зависит от свежести
    активности и может измениться между рендером и тапом — тап по строке
    переключил бы не тот чат. Хеш от названия стабилен, коллизии на ≤25
    чатах практически исключены, в лимит 64 байта callback_data помещается.
    """
    import hashlib
    return hashlib.sha1((title or "").encode("utf-8")).hexdigest()[:10]


def chats_keyboard(cfg, chats):
    """Inline-клавиатура фильтра: режим, по кнопке на чат (✅/🔕 — эффективное
    состояние), назад. Иконка показывает, приходят ли уведомления СЕЙЧАС —
    независимо от механики режима."""
    wl = cfg.get("chat_filter") == "whitelist"
    mode = tr(cfg, "cf_wl") if wl else tr(cfg, "cf_bl")
    rows = [[{"text": tr(cfg, "cf_mode_btn").format(mode), "callback_data": "cf_mode"}]]
    for ch in chats[:MAX_CHATS_PANEL_ROWS]:
        on = chat_allowed(cfg, ch.get("title"), ch.get("project"))
        title = (ch.get("title") or "?")[:30]
        rows.append([{
            "text": "{} {}".format("✅" if on else "🔕", title),
            "callback_data": "cf_tog:{}".format(chat_cb_id(ch.get("title"))),
        }])
    rows.append([{"text": tr(cfg, "back_btn"), "callback_data": "back_settings"}])
    return {"inline_keyboard": rows}


def settings_panel_text(cfg):
    mode = get_answer_mode(cfg)
    fmt = cfg.get("answer_format", "file")
    red = cfg.get("redact_secrets", True)
    n = int(cfg.get("preview_chars", DEFAULT_PREVIEW_CHARS) or DEFAULT_PREVIEW_CHARS)
    mode_name = tr(cfg, "mode_names")[mode]
    if mode == "preview":
        mode_name = mode_name.format(n)
    mobile = cfg.get("mobile_mode", True)
    return "{}\n\n{}\n{}\n{}\n{}\n\n{}".format(
        tr(cfg, "panel"),
        tr(cfg, "state_mm_mobile") if mobile else tr(cfg, "state_mm_pc"),
        tr(cfg, "state_mode").format(mode_name),
        tr(cfg, "state_fmt").format(tr(cfg, "f_file") if fmt == "file" else tr(cfg, "f_text")),
        tr(cfg, "state_redact").format(tr(cfg, "on") if red else tr(cfg, "off")),
        tr(cfg, "warn"),
    )


def question_summary_text(cfg, rec, project_label):
    """Финализированное сообщение после передачи ответов агенту — со сводкой,
    какой ответ на какой вопрос ушёл. Иначе сообщение просто затиралось плашкой
    «переданы» и юзер не видел, что именно он наотвечал."""
    lines = [tr(cfg, "q_sent_note")]
    if project_label:
        lines.append(project_label)
    lines.append("")
    answers = rec.get("answers") or {}
    for i, q in enumerate(rec.get("questions") or []):
        ent = answers.get(str(i)) or {}
        sel = ent.get("selected") or []
        custom = (ent.get("custom_text") or "").strip()
        parts = list(sel)
        if custom and custom not in parts:
            parts.append(custom)
        ans = "; ".join(p for p in parts if p) or "—"
        qtext = (q.get("question") or "?").replace("\n", " ")
        if len(qtext) > 80:
            qtext = qtext[:77] + "…"
        hdr = "[{}] ".format(q.get("header")) if q.get("header") else ""
        lines.append("{}. {}{} → {}".format(i + 1, hdr, qtext, ans))
    return "\n".join(lines)


def question_msg_text(cfg, rec, project_label):
    """Текст сообщения с вопросом агента. rec — запись question-файла."""
    qs = rec.get("questions") or []
    total = len(qs)
    cur_i = min(int(rec.get("current_q") or 0), max(total - 1, 0))
    q = qs[cur_i] if qs else {}
    lines = [tr(cfg, "q_title")]
    if project_label:
        lines.append(project_label)
    lines.append("")
    if total > 1:
        lines.append("{} {}".format(tr(cfg, "q_progress").format(cur_i + 1, total),
                                    "[{}]".format(q.get("header")) if q.get("header") else ""))
    elif q.get("header"):
        lines.append("[{}]".format(q.get("header")))
    lines.append(q.get("question") or "?")
    if q.get("multi_select"):
        lines.append("({})".format(tr(cfg, "q_multi_hint")))
    if rec.get("mode") == "notify":
        lines.append("")
        lines.append(tr(cfg, "q_notify_note"))
        # в notify-режиме кнопок нет — покажем варианты текстом
        for opt in (q.get("options") or []):
            lines.append("  • {} — {}".format(opt.get("label"), opt.get("description") or ""))
    else:
        lines.append("")
        if rec.get("awaiting_text") is not None:
            lines.append(tr(cfg, "q_armed_hint"))
        else:
            lines.append(tr(cfg, "q_free_hint"))
    return "\n".join(lines)


def question_keyboard(cfg, rec):
    """Кнопки вариантов активного вопроса. None — если вопросов нет/notify-режим."""
    if rec.get("mode") == "notify":
        return None
    qs = rec.get("questions") or []
    if not qs:
        return None
    cur_i = min(int(rec.get("current_q") or 0), len(qs) - 1)
    q = qs[cur_i]
    qid = rec.get("qid")
    multi = bool(q.get("multi_select"))
    sel = set((rec.get("sel_buf") or {}).get(str(cur_i)) or [])
    rows = []
    for oi, opt in enumerate(q.get("options") or []):
        label = (opt.get("label") or "?")[:40]
        if multi:
            label = ("✓ " if oi in sel else "") + label
            cb = "qt:{}:{}:{}".format(qid, cur_i, oi)
        else:
            cb = "qa:{}:{}:{}".format(qid, cur_i, oi)
        rows.append([{"text": label, "callback_data": cb}])
    if multi:
        rows.append([{"text": tr(cfg, "q_done_btn"), "callback_data": "qd:{}:{}".format(qid, cur_i)}])
    if rec.get("awaiting_text") is None:
        # текстовый ввод активируется только явным тапом — иначе интуитивно
        # непонятно, куда писать, и случайные сообщения проглатывались бы
        rows.append([{"text": tr(cfg, "q_text_btn"),
                      "callback_data": "qf:{}:{}".format(qid, cur_i)}])
    rows.append([{"text": tr(cfg, "q_native_btn"), "callback_data": "qn:{}".format(qid)}])
    return {"inline_keyboard": rows}


def menu_keyboard(cfg):
    """Постоянная reply-клавиатура с кнопкой настроек под полем ввода.

    Отдельная всегда-доступная кнопка — вместо inline-кнопок под каждым
    уведомлением. Нажатие приходит обычным сообщением с текстом кнопки.
    """
    return {"keyboard": [[{"text": tr(cfg, "chats_open_btn")},
                          {"text": tr(cfg, "settings_btn")}]], "resize_keyboard": True}


def save_config_keys(updates):
    """Атомарно обновляет ключи config.json (читает свежий файл, пишет через tmp)."""
    cfg = load_config()
    if not cfg and os.path.exists(CONFIG_PATH) and os.path.getsize(CONFIG_PATH) > 2:
        # файл есть, но не парсится (опечатка при ручной правке) — затирать
        # пользовательские токен/настройки пустышкой нельзя: лучше пропуск
        # изменения, токен дороже. После исправления файла всё заработает само.
        log("save_config_keys: config.json битый — изменения не сохранены")
        return
    cfg.update(updates)
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)


MAX_TG_MESSAGE = 4096


def open_chat_markup(cfg, session_id):
    """Inline-кнопка «💬 открыть чат» под уведомлением — в один тап переносит
    в чат-управление. callback обрабатывает watcher (chat_control), поэтому
    кнопка работает и на уведомлениях, отправленных одноразовым хуком."""
    if not session_id:
        return None
    label = "💬 Открыть чат" if cfg.get("message_lang") != "en" else "💬 Open chat"
    return {"inline_keyboard": [[{"text": label, "callback_data": "cc:c:{}".format(session_id)}]]}


def send_notification(cfg, chat_name, project_dir, answer_text=None, session_id=None):
    """Полное уведомление: базовое сообщение + ответ агента согласно answer_mode.

    status_only — только факт завершения; preview — первые preview_chars
    символов в сообщении; full_text — полный ответ файлом (answer_format=file)
    или текстом в сообщении с обрезкой под лимит Telegram. Секреты маскируются
    во всех режимах, если redact_secrets включён.
    """
    base = format_message(cfg, chat_name, project_dir)
    answer = (answer_text or "").strip()
    mode = get_answer_mode(cfg)
    markup = open_chat_markup(cfg, session_id)

    if answer and cfg.get("redact_secrets", True):
        answer = redact(answer)

    if not answer or mode == "status_only":
        return send_telegram(cfg, base, reply_markup=markup)

    if mode == "preview":
        n = int(cfg.get("preview_chars", DEFAULT_PREVIEW_CHARS) or DEFAULT_PREVIEW_CHARS)
        if len(answer) > n:
            answer = answer[:n].rstrip() + tr(cfg, "more").format(len(answer) - n)
        budget = MAX_TG_MESSAGE - len(base) - 2
        if len(answer) > budget:
            answer = answer[:budget]
        return send_telegram(cfg, base + "\n\n" + answer, reply_markup=markup)

    # full_text
    fmt = cfg.get("answer_format", "file")
    if fmt != "file":
        budget = MAX_TG_MESSAGE - len(base) - 2
        if len(answer) > budget:
            answer = answer[: max(0, budget - len(tr(cfg, "truncated")))] + tr(cfg, "truncated")
        return send_telegram(cfg, base + "\n\n" + answer, reply_markup=markup)

    ok = send_telegram(cfg, base, reply_markup=markup)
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


def resolve_session_title(project_dir, cfg, session_id=None):
    """Ищет название чата в sessions.db Devin Desktop (только чтение).

    Сначала — точное попадание по session_id из payload хука: при нескольких
    сессиях в одном проекте проектный подбор мог приписать название соседней
    более активной сессии. Fallback — самая свежая по last_activity_at сессия
    с тем же working_directory (payload старых версий мог быть без session_id).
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

        if session_id:
            for sid, title, wdir, act in rows:
                if sid == session_id:
                    if title and title.startswith(INTERNAL_TITLE_PREFIXES):
                        return None, None
                    return title or None, sid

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


def session_main_chain_tip(con, session_id, fallback=None):
    """Актуальный main_chain_id сессии; при ошибке чтения — fallback."""
    try:
        row = con.execute(
            "SELECT main_chain_id FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        if row:
            return row[0]
    except Exception:
        pass
    return fallback


def main_chain_nodes(con, session_id, tip):
    """Множество node_id видимой main chain или None, если цепочку нельзя построить."""
    if tip is None:
        return None
    try:
        rows = con.execute(
            "WITH RECURSIVE chain(node_id, parent_node_id) AS ("
            " SELECT node_id, parent_node_id FROM message_nodes"
            " WHERE session_id=? AND node_id=?"
            " UNION ALL"
            " SELECT mn.node_id, mn.parent_node_id"
            " FROM message_nodes mn"
            " JOIN chain c ON mn.node_id=c.parent_node_id AND mn.session_id=?"
            ") SELECT node_id FROM chain LIMIT 20000",
            (session_id, tip, session_id),
        )
        return {r[0] for r in rows}
    except Exception as e:
        log("main chain read error: {}".format(e))
        return None


def node_in_main_chain(con, session_id, node_id, tip, cache):
    """True, если нода принадлежит пользовательской ветке диалога.

    Субагенты пишут свои transcript-ы в боковые ветки той же sessions.db:
    их финальное assistant-сообщение выглядит как обычный stop, но не входит
    в main_chain_id. При битой/старой БД цепочка может быть неизвестна — тогда
    сохраняем прежнее fail-open поведение, чтобы не терять уведомления вовсе.
    """
    if tip is None:
        return True
    if session_id not in cache:
        cache[session_id] = main_chain_nodes(con, session_id, tip)
    chain = cache[session_id]
    if chain is None:
        return True
    return node_id in chain


def stop_text_side_branch_only(session_id, answer_text, cfg, max_age_seconds=180):
    """True только при positive evidence, что Stop принадлежит боковой ветке.

    У hook payload нет node_id, поэтому точный `last_assistant_message` ищется
    среди свежих assistant-нод сессии. Фильтр срабатывает, лишь когда такие
    совпадения есть и НИ ОДНО из них не входит в main chain. Если нода ещё не
    сохранена, текст отличается или цепочка не читается — возвращаем False и
    оставляем прежний путь уведомления без изменений.
    """
    answer = (answer_text or "").strip()
    if not session_id or not answer:
        return False
    con = None
    try:
        con = open_sessions_db(cfg)
        if con is None:
            return False
        # подтверждение повторными чтениями: кончик main chain может обновиться
        # с небольшой задержкой после записи финальной ноды — подавляем stop,
        # только если совпадение стабильно остаётся вне цепочки, иначе есть риск
        # потерять легитимное уведомление о завершении основного хода
        for attempt in range(3):
            row = con.execute(
                "SELECT main_chain_id FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            if not row:
                return False
            chain = main_chain_nodes(con, session_id, row[0])
            if chain is None:
                return False
            cutoff = int(time.time()) - max_age_seconds
            rows = list(con.execute(
                "SELECT node_id, chat_message FROM message_nodes"
                " WHERE session_id=? AND created_at>=? ORDER BY node_id DESC LIMIT 500",
                (session_id, cutoff),
            ))
            matched = False
            for nid, raw in rows:
                try:
                    cm = json.loads(raw)
                except Exception:
                    continue
                if cm.get("role") != "assistant" or cm.get("tool_calls"):
                    continue
                if (cm.get("content") or "").strip() != answer:
                    continue
                matched = True
                if nid in chain:
                    return False
            if not matched:
                return False
            if attempt < 2:
                time.sleep(0.35)
        return True
    except Exception as e:
        log("subagent stop check error: {}".format(e))
        return False
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


def main():
    # stdin читаем как байты и декодируем UTF-8 явно: JSON payload по
    # спецификации UTF-8, но sys.stdin на Windows в контексте хука открывается
    # в cp1251 (локаль системы) — русский текст превращался в мусор вида
    # «Р“РѕС‚РѕРІРѕ» ещё до парсинга. ASCII при этом выживал и маскировал баг.
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    except Exception:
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
    if not cfg.get("mobile_mode", True):
        return  # режим ПК — в Telegram не шлём вообще ничего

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

    title, slug = resolve_session_title(project_dir, cfg, session_id)

    # Служебные сессии Devin (генерация названия чата и т.п.) — пропускаем молча
    skip_prefixes = tuple(cfg.get("skip_title_prefixes") or ()) + INTERNAL_TITLE_PREFIXES
    if title and title.startswith(skip_prefixes):
        log("skip internal session: {!r} проект {}".format(title[:60], project_dir))
        return

    chat_name = title or slug or (session_id[:12] if session_id else "?")

    # Фильтр чатов: заглушённые не шлём и не расходуем окно антиспама
    if not chat_allowed(cfg, chat_name, project_dir):
        log("skip filtered chat: {!r} проект {}".format(chat_name, project_dir))
        return

    answer_text = payload.get("last_assistant_message")
    if stop_text_side_branch_only(session_id, answer_text, cfg):
        log("skip subagent side-branch stop: {}".format(session_id))
        return

    # Антиспам: не чаще, чем раз в min_interval_seconds на одну сессию (0 = выключено)
    min_interval = int(cfg.get("min_interval_seconds", 0) or 0)
    if not antispam_check(session_id, min_interval):
        return

    if is_compaction_summary(answer_text):
        # компактизационная сводка — не ответ; сам Stop при этом легитимен
        # (раз Devin его вызвал), поэтому шлём статус без текста
        log("answer is compaction summary — sending status only")
        answer_text = None

    if send_notification(cfg, chat_name, project_dir, answer_text, session_id=session_id):
        antispam_mark(session_id)
        log("sent: чат {!r} проект {}".format(chat_name, project_dir))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("error: {}".format(e))
    sys.exit(0)
