#!/usr/bin/env python3
"""Демон-наблюдатель: поллит sessions.db и шлёт уведомления о завершённых ходах.

Stop-хук Devin не вызывается для дочерних сессий, поэтому этот процесс следит
за message_nodes напрямую: ход считается завершённым, когда новейшее
assistant-сообщение не содержит вызовов инструментов и имеет непустой текст.

Запускается в фоне (pythonw) через Task Scheduler — см. install-autostart.ps1.
Конфиг читается заново каждый цикл, логи — в общий notify.log.
"""
import json
import os
import sqlite3
import sys
import time

import notify

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WATCH_STATE_PATH = os.path.join(BASE_DIR, ".watch-state.json")

MIN_CONTENT_LEN = 10   # короткие/пустые assistant-ноды — артефакты стриминга
SCAN_NODES = 100       # сколько последних нод сессии сканировать на финал
MAX_KEYS_PER_SESSION = 50
MAX_SESSIONS_IN_STATE = 100


def load_watch_state():
    try:
        with open(WATCH_STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_watch_state(state):
    try:
        if len(state) > MAX_SESSIONS_IN_STATE:
            state = dict(list(state.items())[-MAX_SESSIONS_IN_STATE:])
        with open(WATCH_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception as e:
        notify.log("watch state save error: {}".format(e))


def newest_final(con, session_id):
    """Новейшая финальная assistant-нода сессии: без tool_calls, с текстом.

    Возвращает {"key", "ts"} или None. Ключ — request_id/message_id, нужен
    для дедупликации: Devin перезаписывает ноды при компакции/гидратации,
    но request_id при этом сохраняется.
    """
    rows = con.execute(
        "SELECT node_id, created_at, chat_message FROM message_nodes"
        " WHERE session_id=? ORDER BY created_at DESC LIMIT ?",
        (session_id, SCAN_NODES),
    )
    for nid, ts, raw in rows:
        try:
            cm = json.loads(raw)
        except Exception:
            continue
        if cm.get("role") != "assistant":
            continue
        if cm.get("tool_calls"):
            continue
        content = (cm.get("content") or "").strip()
        if len(content) < MIN_CONTENT_LEN:
            continue
        meta = cm.get("metadata") or {}
        key = meta.get("request_id") or cm.get("message_id") or "node:{}".format(nid)
        return {"key": key, "ts": ts}
    return None


def cycle(cfg, state, quiet, lookback_h, seed):
    con = notify.open_sessions_db(cfg)
    if con is None:
        return
    try:
        cutoff = time.time() - lookback_h * 3600
        sessions = list(
            con.execute(
                "SELECT id, title, working_directory FROM sessions"
                " WHERE hidden=0 AND last_activity_at>=?",
                (cutoff,),
            )
        )
        now = time.time()
        min_interval = int(cfg.get("min_interval_seconds", 0) or 0)
        skip_prefixes = tuple(cfg.get("skip_title_prefixes") or ()) + notify.INTERNAL_TITLE_PREFIXES

        for sid, title, wdir in sessions:
            fin = newest_final(con, sid)
            if not fin:
                continue
            entry = state.setdefault(sid, {"keys": []})
            if fin["key"] in entry["keys"]:
                continue
            if seed:
                # первый цикл после запуска: существующие финалы помечаем
                # уведомлёнными молча — иначе шквал уведомлений о прошлом
                entry["keys"].append(fin["key"])
                continue
            if title and title.startswith(skip_prefixes):
                entry["keys"].append(fin["key"])
                continue
            if now - fin["ts"] < quiet:
                continue  # сообщение могло ещё дописываться — следующий цикл
            if not notify.antispam_check(sid, min_interval):
                # антиспам (или дедуп с хуком): ключ метим, чтобы не долбить
                entry["keys"].append(fin["key"])
                continue
            chat_name = title or sid[:12]
            text = notify.format_message(cfg, chat_name, wdir or "?")
            if notify.send_telegram(cfg, text):
                notify.log("watch sent: чат {!r} проект {}".format(chat_name, wdir))
                entry["keys"].append(fin["key"])
                entry["keys"] = entry["keys"][-MAX_KEYS_PER_SESSION:]
            # при ошибке сети ключ не метим — повторим на следующем цикле
    finally:
        con.close()


def single_instance():
    """True, если это единственный запущенный экземпляр демона.

    Windows — именованный mutex (умирает вместе с процессом, без stale-файлов),
    posix — pidfile с проверкой живости процесса.
    """
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW(None, False, "DevinTelegramNotifyWatchMutex")
        return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    pidfile = os.path.join(BASE_DIR, ".watch.pid")
    try:
        if os.path.exists(pidfile):
            with open(pidfile) as f:
                old = int(f.read().strip())
            os.kill(old, 0)
            return False  # процесс жив
    except (ValueError, OSError):
        pass  # pidfile битый или процесс мёртв — захватываем
    try:
        with open(pidfile, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    return True


def main():
    if not single_instance():
        notify.log("watch: уже запущен, выход")
        return
    notify.log("watch: started")
    state = load_watch_state()
    seeded = False
    while True:
        interval = 15
        try:
            cfg = notify.load_config()
            interval = max(5, int(cfg.get("watch_interval_seconds", 15) or 15))
            quiet = max(0, int(cfg.get("watch_quiet_seconds", 10) or 10))
            lookback_h = float(cfg.get("watch_lookback_hours", 24) or 24)
            if cfg.get("enabled", True) and cfg.get("watch_enabled", True):
                cycle(cfg, state, quiet, lookback_h, seed=not seeded)
                seeded = True
                save_watch_state(state)
        except Exception as e:
            notify.log("watch cycle error: {}".format(e))
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        notify.log("watch fatal: {}".format(e))
    sys.exit(0)
