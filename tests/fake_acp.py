#!/usr/bin/env python3
"""Фейковый `devin acp` для E2E-тестов чат-управления.

Говорит newline-delimited JSON-RPC по stdio, как настоящий агент, но вместо
LLM — сценарная машина. Источник данных о сессиях — та же sessions.db, что и
у продукта (изолированного окружения), поэтому фикстуры описываются один раз
в harness. Умеет:

- initialize/session/list/load/new/close/set_mode/cancel;
- replay истории из message_nodes при session/load;
- session/prompt: эхо user-сообщения, стрим agent_message_chunk,
  tool_call, при сценарии permission — блокирующий session/request_permission,
  а в конце ЗАПИСЬ финальной assistant-ноды в sessions.db — вотчер подхватывает
  её штатным циклом, и весь конвейер уведомлений проходит настоящий путь;
- daemon/sessionStatus в session/list: working, пока идёт промпт сессии;
- сценарий long — промпт тянется 30 секунд (тест cancel).

Сценарий выбирается переменной FAKE_ACP_SCENARIO (normal|permission|long),
дополнительные задержки — FAKE_ACP_DELAY. Только stdlib.
"""
import json
import os
import sqlite3
import sys
import threading
import time

SCENARIO = os.environ.get("FAKE_ACP_SCENARIO", "normal")
DELAY = float(os.environ.get("FAKE_ACP_DELAY", "0.5"))

_write_lock = threading.Lock()
_pending = {}          # id исходящих запросов (permission) -> event+result
_prompts = {}          # sid -> {"cancel": Event, "thread": t}
_db_lock = threading.Lock()

MODES = {
    "currentModeId": "bypass",
    "availableModes": [
        {"id": "accept-edits", "name": "Code"},
        {"id": "smart", "name": "Smart"},
        {"id": "ask", "name": "Ask"},
        {"id": "plan", "name": "Plan"},
        {"id": "bypass", "name": "Bypass Permissions"},
    ],
}

CONFIG_OPTIONS = [{
    "id": "mode", "name": "Session Mode", "category": "mode", "type": "select",
    "currentValue": "bypass",
    "options": [{"value": m["id"], "name": m["name"]} for m in MODES["availableModes"]],
}]


def db_path():
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(appdata, "devin", "cli", "sessions.db")


def send(obj):
    line = (json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    with _write_lock:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()


def respond(rid, result):
    send({"jsonrpc": "2.0", "id": rid, "result": result or {}})


def notify_update(sid, update):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": update}})


def db_con():
    return sqlite3.connect(db_path(), timeout=5)


def list_sessions_rows():
    rows = []
    try:
        with _db_lock, db_con() as con:
            for r in con.execute(
                "SELECT id, title, working_directory, created_at, hidden FROM sessions"
            ):
                rows.append({"id": r[0], "title": r[1], "wdir": r[2],
                             "created": r[3], "hidden": r[4]})
    except Exception:
        pass
    return rows


def read_nodes(sid):
    try:
        with _db_lock, db_con() as con:
            return list(con.execute(
                "SELECT node_id, chat_message FROM message_nodes WHERE session_id=?"
                " ORDER BY node_id ASC", (sid,)))
    except Exception:
        return []


def write_final_node(sid, text):
    """Финальная assistant-нода + last_activity_at — как живой агент."""
    try:
        with _db_lock, db_con() as con:
            row = con.execute(
                "SELECT COALESCE(MAX(node_id),0) FROM message_nodes WHERE session_id=?",
                (sid,)).fetchone()
            n = (row[0] or 0) + 1
            parent = n - 1 if n > 1 else None
            cm = {
                "role": "assistant", "content": text,
                "message_id": "fake-{}-{}".format(sid, n),
                "metadata": {"request_id": "fake-req-{}-{}".format(sid, n),
                             "finish_reason": "stop"},
            }
            con.execute(
                "INSERT INTO message_nodes (session_id, node_id, parent_node_id,"
                " chat_message, created_at) VALUES (?,?,?,?,?)",
                (sid, n, parent, json.dumps(cm, ensure_ascii=False), int(time.time())),
            )
            con.execute("UPDATE sessions SET last_activity_at=?, main_chain_id=? WHERE id=?",
                        (int(time.time()), n, sid))
            con.commit()
    except Exception:
        pass


def touch_activity(sid):
    try:
        with _db_lock, db_con() as con:
            con.execute("UPDATE sessions SET last_activity_at=? WHERE id=?",
                        (int(time.time()), sid))
            con.commit()
    except Exception:
        pass


def replay_session(sid):
    """Replay истории как у настоящего агента: user/assistant текстовые ноды
    превращаются в chunk-события."""
    for nid, raw in read_nodes(sid):
        try:
            cm = json.loads(raw)
        except Exception:
            continue
        role = cm.get("role")
        content = cm.get("content")
        text = content if isinstance(content, str) else ""
        if not text.strip():
            continue
        if role == "user":
            notify_update(sid, {"sessionUpdate": "user_message_chunk",
                                "content": {"type": "text", "text": text},
                                "_meta": {"cognition.ai/eventId": str(nid)}})
        elif role == "assistant" and not cm.get("tool_calls"):
            notify_update(sid, {"sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": text},
                                "_meta": {"cognition.ai/eventId": str(nid)}})
        time.sleep(0.01)


def run_prompt(sid, text, fut_id):
    """Сценарная машина промпта. Пишет события/ноды, в конце отвечает на prompt."""
    cancel_ev = threading.Event()
    _prompts[sid] = {"cancel": cancel_ev}

    def cancelled():
        if cancel_ev.is_set():
            respond(fut_id, {"stopReason": "cancelled"})
            return True
        return False

    def sleep_chk(sec):
        steps = int(sec / 0.1) or 1
        for _ in range(steps):
            if cancel_ev.is_set():
                return True
            time.sleep(0.1)
        return cancel_ev.is_set()

    try:
        # эхо пользовательского сообщения
        notify_update(sid, {"sessionUpdate": "user_message_chunk",
                            "content": {"type": "text", "text": text}})
        touch_activity(sid)
        if sleep_chk(DELAY):
            cancelled()
            return

        if SCENARIO == "long":
            # длинная работа для теста cancel: мыслим по кругу
            deadline = time.time() + 30
            while time.time() < deadline:
                if sleep_chk(0.5):
                    cancelled()
                    return
                notify_update(sid, {"sessionUpdate": "agent_thought_chunk",
                                    "content": {"type": "text", "text": "working…"}})
                touch_activity(sid)
            final = "Долгая работа завершена."
        else:
            for piece in ("Принято — ", "выполняю задачу."):
                if sleep_chk(DELAY):
                    cancelled()
                    return
                notify_update(sid, {"sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": piece}})

            if SCENARIO == "permission":
                tcid = "exec:fake1"
                notify_update(sid, {
                    "sessionUpdate": "tool_call", "toolCallId": tcid,
                    "title": "Run command", "kind": "execute",
                    "content": [{"type": "content", "content": {
                        "type": "resource",
                        "resource": {"uri": "tool:exec", "text": "echo hello"}}}],
                    "status": "pending"})
                # блокирующий запрос разрешения
                preq = "perm-{}-1".format(sid)
                ev = threading.Event()
                _pending[preq] = {"ev": ev, "result": None}
                send({"jsonrpc": "2.0", "id": preq, "method": "session/request_permission",
                      "params": {
                          "sessionId": sid,
                          "toolCall": {"toolCallId": tcid, "title": "Run command",
                                       "kind": "execute",
                                       "content": [{"type": "content", "content": {
                                           "type": "resource",
                                           "resource": {"uri": "tool:exec",
                                                        "text": "echo hello"}}}]},
                          "options": [
                              {"optionId": "allow_once", "name": "Allow once",
                               "kind": "allow_once"},
                              {"optionId": "allow_always", "name": "Allow always",
                               "kind": "allow_always"},
                              {"optionId": "reject_once", "name": "Reject",
                               "kind": "reject_once"},
                          ]}})
                ev.wait(timeout=60)
                if cancelled():
                    return
                ans = (_pending.get(preq) or {}).get("result") or {}
                outcome = (ans.get("outcome") or {}).get("outcome")
                notify_update(sid, {
                    "sessionUpdate": "tool_call_update", "toolCallId": tcid,
                    "status": "completed" if outcome == "selected" else "failed",
                    "content": [{"type": "content", "content": {
                        "type": "text", "text": "hello"}}]})
                touch_activity(sid)
                if outcome != "selected":
                    final = "Команда не была разрешена — остановился."
                    write_final_node(sid, final)
                    notify_update(sid, {"sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": final}})
                    respond(fut_id, {"stopReason": "end_turn"})
                    return
            else:
                notify_update(sid, {
                    "sessionUpdate": "tool_call", "toolCallId": "exec:fake0",
                    "title": "Ran echo", "kind": "execute", "status": "completed"})

            if sleep_chk(DELAY):
                cancelled()
                return
            final = "Готово: задача выполнена (fake acp)."
            notify_update(sid, {"sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": final}})

        write_final_node(sid, final)
        touch_activity(sid)
        respond(fut_id, {"stopReason": "end_turn"})
    finally:
        _prompts.pop(sid, None)


def handle(msg):
    rid = msg.get("id")
    method = msg.get("method")

    # ответ на наш исходящий запрос (permission)
    if rid is not None and method is None:
        pend = _pending.get(str(rid)) or _pending.get(rid)
        if pend is not None:
            pend["result"] = msg.get("result") or {}
            pend["ev"].set()
        return

    if method == "initialize":
        respond(rid, {
            "protocolVersion": 1,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": False, "audio": False,
                                       "embeddedContext": True},
                "sessionCapabilities": {"list": {}, "close": {}},
            },
        })
        return

    if method == "session/list":
        out = []
        for r in list_sessions_rows():
            if r["hidden"]:
                continue
            working = r["id"] in _prompts
            out.append({
                "sessionId": r["id"],
                "cwd": r["wdir"],
                "title": r["title"],
                "updatedAt": r["created"],
                "_meta": {
                    "cognition.ai/isLocked": False,
                    "cognition.ai/hasUserMessages": True,
                    "cognition.ai/daemon/sessionStatus": {
                        "held": True, "state": "working" if working else "idle"},
                },
            })
        respond(rid, {"sessions": out})
        return

    if method == "session/load":
        sid = (msg.get("params") or {}).get("sessionId")
        threading.Thread(target=lambda: (
            replay_session(sid), respond(rid, {"modes": MODES, "configOptions": CONFIG_OPTIONS})
        ), daemon=True).start()
        return

    if method == "session/new":
        cwd = (msg.get("params") or {}).get("cwd") or ""
        sid = "fake-{:06x}".format(int(time.time() * 1000) % 0xFFFFFF)
        try:
            with _db_lock, db_con() as con:
                now = int(time.time())
                con.execute(
                    "INSERT INTO sessions (id, working_directory, backend_type, model,"
                    " agent_mode, created_at, last_activity_at, title, hidden)"
                    " VALUES (?,?,?,?,?,?,?,?,0)",
                    (sid, cwd, "local", "test-model", "standard", now, now, None))
                con.commit()
        except Exception:
            pass
        respond(rid, {"sessionId": sid, "modes": MODES, "configOptions": CONFIG_OPTIONS})
        return

    if method == "session/prompt":
        sid = (msg.get("params") or {}).get("sessionId")
        blocks = (msg.get("params") or {}).get("prompt") or []
        text = "".join(b.get("text") or "" for b in blocks if isinstance(b, dict))
        threading.Thread(target=run_prompt, args=(sid, text, rid), daemon=True).start()
        return

    if method == "session/cancel":
        sid = (msg.get("params") or {}).get("sessionId")
        rec = _prompts.get(sid)
        if rec:
            rec["cancel"].set()
        return  # notification — без ответа

    if method == "session/close":
        respond(rid, {})
        return

    if method == "session/set_mode":
        params = msg.get("params") or {}
        sid = params.get("sessionId")
        notify_update(sid, {"sessionUpdate": "current_mode_update",
                            "currentModeId": params.get("modeId")})
        respond(rid, {})
        return

    if rid is not None:
        respond(rid, {})


def main():
    # stdin/stdout в бинарном режиме — utf-8 независимо от локали Windows
    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        try:
            msg = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            continue
        try:
            handle(msg)
        except Exception:
            pass


if __name__ == "__main__":
    main()
