#!/usr/bin/env python3
"""Установщик devin-telegram-notify: хирургически мержит хуки в user config Devin.

Что делает:
  1. Переносит пользовательские данные в user-data каталог (миграция legacy).
  2. Добавляет Stop-hook (notify.py) и SessionStart-hook (ensure_watcher.py)
     в конфиг Devin, НЕ трогая существующие хуки и настройки.
  3. Запускает watcher сразу, без перезагрузки.
  4. Подсказывает следующий шаг — setup_wizard.py, если бот ещё не настроен.

Идемпотентен: повторный запуск ничего не дублирует. Бэкап конфига — рядом
с оригиналом с timestamp.
"""
import json
import os
import shutil
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

sys.path.insert(0, BASE_DIR)
import notify  # noqa: E402 — импорт сам выполняет миграцию legacy-данных
import ensure_watcher  # noqa: E402

SCRIPTS = {
    # Stop=60: в режиме ответа файлом хук делает до двух вызовов Telegram
    # (сообщение + документ, внутренние таймауты 15+30) — на медленной сети
    # 15 секунд не хватало, и Devin убивал хук посреди отправки уведомления
    # формат: event -> (script, timeout, matcher|None)
    "Stop": ("notify.py", 60, None),
    "SessionStart": ("ensure_watcher.py", 10, None),
    # перехват вопросов агента: внутри ждём ответа из Telegram до
    # question_wait_seconds (дефолт 180) — timeout хука с запасом
    "PreToolUse": ("question_hook.py", 240, "^ask_user_question$"),
}


def devin_config_path():
    """User-level конфиг Devin по платформе."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "devin", "config.json")
    return os.path.join(os.path.expanduser("~"), ".config", "devin", "config.json")


def hook_command(script_name):
    """Команда хука: bare python с каскадом fallback.

    Почему не абсолютный путь к интерпретатору в кавычках: cmd.exe не умеет
    исполнять quoted first token ("C:\\...\\python.exe" — «не является
    командой»), а голые python/python3/py резолвятся. Каскад нужен потому что
    на Linux/macOS часто есть только python3, а py — надёжный лаунчер Windows.
    Прямые слэши в пути скрипта работают везде.
    """
    script = os.path.join(BASE_DIR, script_name).replace("\\", "/")
    return 'python "{0}" || python3 "{0}" || py "{0}"'.format(script)


def load_devin_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def merge_hooks(cfg):
    """Добавляет наши хуки в конфиг, не дублируя. Возвращает список изменений."""
    hooks = cfg.setdefault("hooks", {})
    changes = []
    for event, (script, timeout, matcher) in SCRIPTS.items():
        cmd = hook_command(script)
        entries = hooks.setdefault(event, [])
        # дедупликация по абсолютному пути скрипта (совпадение по голому имени
        # файла нельзя использовать — чужой notify.py помешал бы установке)
        script_abs = os.path.join(BASE_DIR, script).replace("\\", "/").lower()
        present = False
        for entry in entries:
            for h in entry.get("hooks", []):
                if script_abs not in (h.get("command") or "").replace("\\", "/").lower():
                    continue
                present = True
                # после апгрейда команда или timeout могли устареть — обновляем,
                # иначе старые установки навсегда остаются на первых версиях
                if matcher and entry.get("matcher") != matcher:
                    entry["matcher"] = matcher
                if h.get("command") != cmd or h.get("timeout") != timeout:
                    h["command"] = cmd
                    h["timeout"] = timeout
                    tag = "{} -> {} (refresh)".format(event, script)
                    if tag not in changes:
                        changes.append(tag)
        if not present:
            entry = {"hooks": [{"type": "command", "command": cmd, "timeout": timeout}]}
            if matcher:
                entry["matcher"] = matcher
            entries.append(entry)
            changes.append("{} -> {}".format(event, script))
    return changes


def main():
    print("devin-telegram-notify installer")
    print("================================")

    cfg_path = devin_config_path()
    cfg = load_devin_config(cfg_path)

    if os.path.exists(cfg_path):
        backup = cfg_path + ".bak-{}".format(datetime.now().strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(cfg_path, backup)
        print("backup: {}".format(backup))

    changes = merge_hooks(cfg)
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    tmp = cfg_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, cfg_path)

    if changes:
        for c in changes:
            print("hook added: {}".format(c))
    else:
        print("hooks already present — nothing to merge")

    # user-data каталог и миграция уже выполнены при импорте notify
    print("user data: {}".format(notify.DATA_DIR))

    # watcher — сразу, без перезагрузки
    try:
        ensure_watcher.main()
        print("watcher: started (auto-starts on every Devin session from now on)")
    except Exception as e:
        print("watcher start failed: {}".format(e))

    app_cfg = notify.load_config()
    if not app_cfg.get("bot_token") or not app_cfg.get("chat_id"):
        print()
        print("NEXT STEP: run  python setup_wizard.py  — bot token and chat_id setup")
    else:
        print("bot already configured — done!")
    return 0


if __name__ == "__main__":
    notify.setup_console()
    try:
        sys.exit(main() or 0)
    except Exception as e:
        print("install error: {}".format(e))
        sys.exit(1)
