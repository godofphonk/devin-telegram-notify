#!/usr/bin/env python3
"""Миграция Devin на daemon process model (и откат).

  python migrate_daemon_mode.py status    — показать текущее состояние
  python migrate_daemon_mode.py enable    — включить process_model=daemon
  python migrate_daemon_mode.py disable   — откатить

Что делает enable: бэкапит %APPDATA%\\devin\\config.json рядом с ним
(config.json.pre-daemon-backup), добавляет ключ process_model=daemon и
переписывает файл. Сами сессии при этом не трогаются — Desktop перечитывает
конфиг при запуске новых acp-процессов, поэтому полная миграция требует
перезапуска Desktop в момент, когда нет незавершённых ходов. Скрипт ничего
не перезапускает сам.

Откат disable: убирает ключ (или восстанавливает бэкап, если ключ правили
после миграции — выбирается аккуратное удаление ключа, бэкап остаётся).

После enable проверка ручная: перезапустить Desktop, открыть чат, затем
`devin daemon status` должен показать работающий daemon, а в чат-управлении
статусы станут точными (daemon/sessionStatus).
"""
import json
import os
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import notify  # noqa: E402

notify.setup_console()


def devin_config_path():
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "devin", "config.json")
    return os.path.join(os.path.expanduser("~"), ".config", "devin", "config.json")


def devin_exe():
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or ""
        cand = os.path.join(local, "Programs", "Devin", "resources", "app",
                            "extensions", "windsurf", "devin", "bin", "devin.exe")
        if os.path.exists(cand):
            return cand
    return "devin"


def load_devin_config(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def daemon_status():
    try:
        r = subprocess.run([devin_exe(), "daemon", "status"],
                           capture_output=True, text=True, timeout=10)
        return (r.stdout or r.stderr or "").strip()
    except Exception as e:
        return "не удалось проверить: {}".format(e)


def main():
    notify.setup_console()
    action = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    path = devin_config_path()
    backup = path + ".pre-daemon-backup"

    if action == "status":
        print("config: {}".format(path))
        if not os.path.exists(path):
            print("конфиг не найден")
            return 1
        cfg = load_devin_config(path)
        pm = cfg.get("process_model")
        print("process_model: {}".format(pm or "(не задан — дефолт in-process)"))
        print("daemon: {}".format(daemon_status()))
        print("backup: {}".format("есть" if os.path.exists(backup) else "нет"))
        return 0

    if action == "enable":
        if not os.path.exists(path):
            print("конфиг {} не найден — нечего мигрировать".format(path))
            return 1
        cfg = load_devin_config(path)
        if cfg.get("process_model") == "daemon":
            print("уже включено — ничего не делаю")
            return 0
        if not os.path.exists(backup):
            shutil.copy2(path, backup)
            print("бэкап: {}".format(backup))
        cfg["process_model"] = "daemon"
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
        print("process_model=daemon записан в конфиг")
        print()
        print("дальше вручную:")
        print("  1. дождись завершения активных ходов в Desktop")
        print("  2. перезапусти Desktop")
        print("  3. открой любой чат — `devin daemon status` должен показать daemon")
        print("  4. откат при проблемах: python migrate_daemon_mode.py disable")
        return 0

    if action == "disable":
        if not os.path.exists(path):
            print("конфиг не найден")
            return 1
        cfg = load_devin_config(path)
        if "process_model" not in cfg:
            print("ключа нет — уже в дефолтном состоянии")
            return 0
        del cfg["process_model"]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
        print("process_model убран из конфига (in-process дефолт)")
        print("перезапусти Desktop; работающий daemon при желании останови:")
        print("  devin daemon stop")
        print("(stop сохраняет и выгружает сессии штатно; занятые — только с --force)")
        return 0

    print("неизвестное действие: {}".format(action))
    print(__doc__)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("ошибка: {}".format(e))
        sys.exit(1)
