#!/usr/bin/env python3
"""Деинсталлятор devin-telegram-notify.

Что делает:
  1. Убирает наши Stop/SessionStart хуки из user config Devin, не трогая
     чужие хуки и настройки.
  2. Останавливает запущенный watcher.

Чего НЕ делает (и печатает инструкцию):
  - не удаляет пользовательские данные (токен, логи) — они в user-data каталоге;
  - не удаляет сами файлы проекта.
"""
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

sys.path.insert(0, BASE_DIR)
import notify  # noqa: E402
from install import devin_config_path, load_devin_config  # noqa: E402

def is_our_command(cmd):
    """Хук относится к нам, если путь ведёт в каталог проекта или дефолтный clone.

    По голому имени файла (notify.py) не матчим — чужие хуки с таким же
    именем трогать нельзя.
    """
    norm = (cmd or "").replace("\\", "/").lower()
    if not norm:
        return False
    base = BASE_DIR.replace("\\", "/").lower()
    if base in norm:
        return True
    # дефолтное имя каталога после git clone — для случаев, когда проект
    # переехал с момента установки
    if "devin-telegram-notify" in norm and "notify.py" in norm:
        return True
    if "devin-telegram-notify" in norm and "ensure_watcher.py" in norm:
        return True
    if "devin-telegram-notify" in norm and "question_hook.py" in norm:
        return True
    return False


def strip_hooks(cfg):
    """Удаляет наши хуки. Возвращает количество удалённых."""
    removed = 0
    hooks = cfg.get("hooks") or {}
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        for entry in entries:
            hs = entry.get("hooks")
            if isinstance(hs, list):
                before = len(hs)
                entry["hooks"] = [h for h in hs if not is_our_command(h.get("command"))]
                removed += before - len(entry["hooks"])
        # чистим опустевшие структуры
        entries[:] = [e for e in entries if e.get("hooks")]
        if not entries:
            del hooks[event]
    if not hooks and "hooks" in cfg:
        del cfg["hooks"]
    return removed


def stop_watcher():
    """Останавливает watcher, если запущен: точечно по pidfile.

    Fallback без pidfile (демон старых версий): powershell-скан, но только
    процессы, чья командная строка ведёт в КАТАЛОГ ЭТОГО ПРОЕКТА — чужие
    watch.py других проектов не трогаем.
    """
    pidfile = os.path.join(notify.DATA_DIR, ".watch.pid")
    try:
        if os.path.exists(pidfile):
            with open(pidfile) as f:
                pid = int(f.read().strip())
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True, timeout=10)
            else:
                os.kill(pid, 15)
            print("watcher: stopped (pid {})".format(pid))
            return
        if os.name == "nt":
            base = BASE_DIR.replace("\\", "\\\\").replace('"', "")
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
                 "Where-Object { $_.CommandLine -match 'watch\\.py' -and $_.CommandLine -like '*%s*' } | "
                 "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" % base],
                capture_output=True, timeout=15,
            )
            print("watcher: stopped (scan fallback)")
        else:
            print("watcher: pidfile отсутствует — не запущен")
    except Exception as e:
        print("watcher stop: {} (не критично)".format(e))


def main():
    print("devin-telegram-notify uninstaller")
    print("==================================")

    cfg_path = devin_config_path()
    if not os.path.exists(cfg_path):
        print("devin config not found: {}".format(cfg_path))
    else:
        cfg = load_devin_config(cfg_path)
        backup = cfg_path + ".bak-{}".format(datetime.now().strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(cfg_path, backup)
        removed = strip_hooks(cfg)
        tmp = cfg_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, cfg_path)
        print("hooks removed: {} (backup: {})".format(removed, backup))

    stop_watcher()

    print()
    print("Осталось вручную, если нужно совсем чисто:")
    print("  - пользовательские данные (токен, логи): {}".format(notify.DATA_DIR))
    print("  - файлы проекта: {}".format(BASE_DIR))
    return 0


if __name__ == "__main__":
    notify.setup_console()
    try:
        sys.exit(main() or 0)
    except Exception as e:
        print("uninstall error: {}".format(e))
        sys.exit(1)
