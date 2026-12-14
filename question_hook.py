#!/usr/bin/env python3
"""PreToolUse-хук на ask_user_question: пересылает вопрос в Telegram.

Протокол (файловый, потому что два поллера getUpdates на одном боте невозможны —
этот процесс в Telegram не ходит вовсе, всё делает watch.py):

  hook пишет  <data>/questions/<qid>.json        status=pending
  watcher     пересылает в Telegram, обновляет   status=sent
  юзер тапает watcher пишет  <qid>.answer.json   status=answered
  hook читает answer-файл и выходит с decision:block + reason с ответами —
  тул «проваливается», но reason показывается агенту, и тот работает дальше.

Фолбэки (всегда выход 0 — вопрос появляется в IDE как обычно):
  question_mode=off/notify, нет конфига, watcher мёртв (stale heartbeat),
  watcher не смог отправить в Telegram за grace-период, таймаут ожидания,
  юзер тапнул «ответлю в приложении» (status=native).
"""
import io
import json
import os
import sys
import time
import uuid

sys.dont_write_bytecode = True

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import notify  # noqa: E402

QUESTIONS_DIR = os.path.join(notify.DATA_DIR, "questions")

DEFAULT_WAIT = 180       # сколько ждём ответа из Telegram, сек
SENT_GRACE = 20          # за это время watcher должен пометить вопрос как sent
HEARTBEAT_STALE = 30     # heartbeat старше этого — watcher считается мёртвым


def read_stdin():
    try:
        raw = sys.stdin.buffer.read()
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def write_atomic(path, obj):
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path):
    try:
        with io.open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def watcher_alive():
    hb = os.path.join(notify.DATA_DIR, ".watch-heartbeat")
    try:
        return time.time() - os.path.getmtime(hb) < HEARTBEAT_STALE
    except OSError:
        return False


def reason_text(qs, answers, lang):
    """Текст, который увидит агент в reason блокировки. Должен быть недвусмысленным:
    ответы уже даны, переспрашивать нельзя."""
    if lang == "en":
        head = ("The user has ALREADY answered your question(s) via Telegram. "
                "Do NOT re-ask — use these answers and continue working:")
        tpl = "Q{idx}{hdr}: {ans}"
        custom = "(custom text)"
    else:
        head = ("Пользователь УЖЕ ответил на ваши вопросы через Telegram. "
                "НЕ переспрашивайте — используйте эти ответы и продолжайте работу:")
        tpl = "Вопрос {idx}{hdr}: {ans}"
        custom = "(свой текст)"
    lines = [head]
    amap = {a.get("question_index", i): a for i, a in enumerate(answers)}
    for i, q in enumerate(qs):
        a = amap.get(i, {})
        sel = a.get("selected") or []
        custom_text = (a.get("custom_text") or "").strip()
        parts = list(sel)
        if custom_text and custom_text not in parts:
            parts.append("{} {}".format(custom, custom_text) if sel else custom_text)
        ans = "; ".join(p for p in parts if p) or "—"
        hdr = " [{}]".format(q.get("header")) if q.get("header") else ""
        lines.append(tpl.format(idx=i + 1, hdr=hdr, ans=ans))
    return "\n".join(lines)


def debug_log(obj):
    """Каждый вызов хука — в jsonl. Хук иначе невидим: при mismatch/pадении
    на входе не остаётся никаких следов, а это главный диагностический канал."""
    try:
        rec = dict(obj)
        rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with io.open(os.path.join(notify.DATA_DIR, "question-hook-debug.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def main():
    payload = read_stdin()
    debug_log({
        "event": "invoked",
        "tool_name": payload.get("tool_name"),
        "has_questions": bool((payload.get("tool_input") or {}).get("questions")),
        "keys": sorted(payload.keys()),
        "ti_keys": sorted((payload.get("tool_input") or {}).keys()),
    })
    questions = ((payload.get("tool_input") or {}).get("questions")) or []
    if not questions:
        return 0  # не наш формат — не мешаем

    try:
        cfg = notify.load_config()
    except Exception:
        return 0
    if not cfg.get("enabled", True):
        return 0
    if not cfg.get("mobile_mode", True):
        return 0  # режим ПК — вопросы не перехватываем, остаются в приложении
    mode = cfg.get("question_mode", "answer")
    if mode not in ("notify", "answer"):
        return 0

    if not os.path.isdir(QUESTIONS_DIR):
        try:
            os.makedirs(QUESTIONS_DIR)
        except Exception:
            return 0

    qid = uuid.uuid4().hex[:10]
    qpath = os.path.join(QUESTIONS_DIR, qid + ".json")
    rec = {
        "qid": qid,
        "status": "pending",
        "ts": time.time(),
        "session_id": payload.get("session_id"),
        "questions": questions,
        "mode": mode,
    }
    try:
        write_atomic(qpath, rec)
    except Exception:
        return 0

    if mode == "notify":
        return 0  # watcher перешлёт, вопрос в IDE появляется немедленно

    # answer-режим: ждём ответа из Telegram
    if not watcher_alive():
        return 0  # демон мёртв — не задерживаем нативный вопрос

    wait_s = max(30, int(cfg.get("question_wait_seconds", DEFAULT_WAIT) or DEFAULT_WAIT))
    start = time.time()
    deadline = start + wait_s
    hard_cap = start + wait_s * 3   # сколько ни отвечай активно — потолок ожидания
    sent_deadline = start + SENT_GRACE
    apath = os.path.join(QUESTIONS_DIR, qid + ".answer.json")
    progress_seen = 0

    while time.time() < deadline:
        ans = read_json(apath)
        if isinstance(ans, dict):
            if ans.get("status") == "native":
                return 0  # юзер выбрал ответить в приложении — не держим
            if ans.get("status") == "answered":
                lang = cfg.get("message_lang", "ru")
                out = {
                    "decision": "block",
                    "reason": reason_text(questions, ans.get("answers") or [], lang),
                }
                # stdout пишем байтами UTF-8 напрямую: консоль Windows по дефолту
                # cp1251, и кириллица в reason превращалась бы для агента в мусор
                sys.stdout.buffer.write(
                    json.dumps(out, ensure_ascii=False).encode("utf-8") + b"\n"
                )
                # question-файл не перезаписываем: наша копия rec устарела ещё
                # на старте, а watcher писал туда message_id/ответы — перезапись
                # убьёт их. answer-файл сам по себе доказательство потребления,
                # scan_questions финализирует сообщение по нему.
                return 0
        # watcher не сумел отправить в Telegram за grace-период — fallback
        cur = read_json(qpath)
        if time.time() > sent_deadline and (not cur or cur.get("status") == "pending"):
            return 0
        if cur and cur.get("status") == "expired":
            return 0
        # юзер прямо сейчас отвечает (прогресс в question-файле) — продлеваем,
        # но не бесконечно: hard_cap защищает от вечного ожидания
        if cur:
            prog = len(cur.get("answers") or {})
            if prog > progress_seen:
                progress_seen = prog
                deadline = min(max(deadline, time.time() + 90), hard_cap)
        time.sleep(1)

    try:
        fresh = read_json(qpath) or rec
        fresh["status"] = "timeout"
        write_atomic(qpath, fresh)
    except Exception:
        pass
    return 0  # таймаут — нативный вопрос в IDE


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)  # хук не должен ломать сессию никогда
