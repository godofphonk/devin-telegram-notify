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
MAX_KEYS_PER_SESSION = 50
MAX_SESSIONS_IN_STATE = 100


def load_watch_state():
    try:
        with open(WATCH_STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
        if isinstance(state, dict) and "sessions" in state:
            return state
    except Exception:
        pass
    return {"gwm": 0, "sessions": {}}


def save_watch_state(state):
    try:
        ss = state.get("sessions")
        if ss and len(ss) > MAX_SESSIONS_IN_STATE:
            state["sessions"] = dict(list(ss.items())[-MAX_SESSIONS_IN_STATE:])
        with open(WATCH_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception as e:
        notify.log("watch state save error: {}".format(e))


def scan_new_rows(con, since_rowid):
    """Новые ноды всех сессий с rowid > since_rowid — индексированный запрос.

    Новые ноды всегда появляются в конце таблицы, поэтому вместо пер-сессионных
    сканов (дорогих из-за отсутствия составного индекса) достаточно одного
    глобального водмарка по rowid — в idle это ~0.5 мс.
    """
    return list(
        con.execute(
            "SELECT rowid, session_id, node_id, created_at, chat_message"
            " FROM message_nodes WHERE rowid>? ORDER BY rowid DESC LIMIT 2000",
            (since_rowid,),
        )
    )


def final_of(raw, nid, ts):
    """Если нода — финальное assistant-сообщение, вернуть {"key", "ts"}, иначе None.

    Финал — сообщение без tool_calls с непустым текстом. Ключ — request_id/
    message_id: Devin перезаписывает ноды при компакции/гидратации, но ключ
    при этом сохраняется, что даёт дедупликацию.
    """
    try:
        cm = json.loads(raw)
    except Exception:
        return None
    if cm.get("role") != "assistant":
        return None
    if cm.get("tool_calls"):
        return None
    content = (cm.get("content") or "").strip()
    if len(content) < MIN_CONTENT_LEN:
        return None
    meta = cm.get("metadata") or {}
    key = meta.get("request_id") or cm.get("message_id") or "node:{}".format(nid)
    return {"key": key, "ts": ts}


def cycle(cfg, state, quiet, lookback_h, seed):
    con = notify.open_sessions_db(cfg)
    if con is None:
        return
    try:
        now = time.time()
        cutoff = now - lookback_h * 3600
        meta = {}
        for sid, title, wdir, hidden in con.execute(
            "SELECT id, title, working_directory, hidden FROM sessions"
            " WHERE last_activity_at>=?",
            (cutoff,),
        ):
            meta[sid] = (title, wdir, hidden)

        sess_state = state.setdefault("sessions", {})
        gwm = int(state.get("gwm") or 0)

        rows = scan_new_rows(con, gwm)
        if rows:
            state["gwm"] = max(r[0] for r in rows)

        # новые финалы → в ожидание; у сессии актуальное только новейшее.
        # rows отсортированы DESC — идём в обратном порядке, чтобы новейший
        # финал сессии записывался последним и вытеснял более старые
        for rowid, sid, nid, ts, raw in reversed(rows):
            m = meta.get(sid)
            if m is None or m[2]:  # нет метаданных или скрытая служебная — пропуск
                continue
            fin = final_of(raw, nid, ts)
            if not fin:
                continue
            entry = sess_state.setdefault(sid, {"keys": [], "pending": None})
            entry.setdefault("keys", [])
            if fin["key"] in entry["keys"]:
                continue
            if seed:
                # совсем первый запуск: существующие финалы помечаем
                # уведомлёнными молча — иначе шквал уведомлений о прошлом
                entry["keys"].append(fin["key"])
                continue
            entry["pending"] = fin

        min_interval = int(cfg.get("min_interval_seconds", 0) or 0)
        skip_prefixes = tuple(cfg.get("skip_title_prefixes") or ()) + notify.INTERNAL_TITLE_PREFIXES

        for sid, entry in list(sess_state.items()):
            pend = entry.get("pending")
            if not pend:
                continue
            if now - pend["ts"] < quiet:
                continue  # сообщение могло ещё дописываться — следующий цикл
            m = meta.get(sid)
            title, wdir = (m[0], m[1]) if m else (None, None)
            if title and title.startswith(skip_prefixes):
                entry["keys"].append(pend["key"])
                entry["pending"] = None
                continue
            if not notify.antispam_check(sid, min_interval):
                # антиспам (или дедуп с хуком): ключ метим, чтобы не долбить
                entry["keys"].append(pend["key"])
                entry["pending"] = None
                continue
            chat_name = title or sid[:12]
            text = notify.format_message(cfg, chat_name, wdir or "?")
            if notify.send_telegram(cfg, text):
                notify.log("watch sent: чат {!r} проект {}".format(chat_name, wdir))
                entry["keys"].append(pend["key"])
                entry["keys"] = entry["keys"][-MAX_KEYS_PER_SESSION:]
                entry["pending"] = None
            # при ошибке сети pending остаётся — повторим на следующем цикле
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
    # seed нужен только при совсем свежем стейте (первый запуск вовсе):
    # перезапуски с сохранённым водмарком догоняют пропущенное штатно
    seed_pending = not state.get("gwm")
    while True:
        interval = 15
        try:
            cfg = notify.load_config()
            interval = max(1, int(cfg.get("watch_interval_seconds", 3) or 3))
            quiet = max(0, int(cfg.get("watch_quiet_seconds", 3) or 3))
            lookback_h = float(cfg.get("watch_lookback_hours", 24) or 24)
            if cfg.get("enabled", True) and cfg.get("watch_enabled", True):
                cycle(cfg, state, quiet, lookback_h, seed=seed_pending)
                seed_pending = False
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
