#!/usr/bin/env python3
"""Чат-управление Devin из Telegram: папки → чаты → просмотр/отправка/стоп.

UI-слой поверх acp_bridge (управление) и chatdb (чтение истории). Встроен
в watch.py: тот владеет единственным getUpdates-поллером и вызывает
handle_update/tick. Состояние навигации и ввода — в .watch-state.json под
ключом "cc", переживает рестарты демона.

Модель данных статусов: для daemon-hosted сессий точное состояние приходит
в session/list (_meta daemon/sessionStatus: idle/waiting/working + held),
для in-process — эвристика по свежести last_activity_at и lock-признаку.
Мост стартует лениво при первом обращении к чатам — до этого статусы
считаются только по базе, ничего лишнего не порождается.

Безопасность: audit.jsonl на каждое управляющее действие; /lockdown —
мгновенная блокировка всего управления, снимается только локально
(удалением файла .control-lockdown — сценарий «аккаунт угнали» подразумевает,
что разблокировке из того же аккаунта доверять нельзя).
"""
import json
import os
import threading
import time

import chatdb
import notify
from acp_bridge import AcpBridge, AcpError

DATA_DIR = notify.DATA_DIR
AUDIT_PATH = os.path.join(DATA_DIR, "audit.jsonl")
LOCKDOWN_PATH = os.path.join(DATA_DIR, ".control-lockdown")
MAX_AUDIT_BYTES = 1024 * 1024

COMPOSE_TTL = 300          # armed-ввод протухает за 5 минут
PERM_FILES_TTL = 24 * 3600
STATUS_CACHE_TTL = 12      # как часто перечитывать session/list через мост
PANEL_REFRESH_MIN = 4      # не чаще, чем раз в N секунд правим одну панель
ACTIVITY_WORKING_SEC = 90  # эвристика working по свежести записи в базе

MAX_FOLDER_ROWS = 12
MAX_CHAT_ROWS = 12
CB = "cc"  # неймспейс callback_data, чтобы не пересекаться с настройками/вопросами

_bridge = None
_bridge_lock = threading.Lock()
_status_cache = {"ts": 0, "map": {}}
_pending_perms = {}        # key -> rec (in-memory, ACP-запросы живут в памяти процесса)
_perms_lock = threading.Lock()
_perm_seq = [0]


# ---------- утилиты ----------

def audit(action, sid=None, details=None):
    rec = {"ts": time.time(), "action": action}
    if sid:
        rec["session"] = sid
    if details:
        rec["details"] = details
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.exists(AUDIT_PATH) and os.path.getsize(AUDIT_PATH) > MAX_AUDIT_BYTES:
            os.replace(AUDIT_PATH, AUDIT_PATH + ".1")
        with open(AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def lockdown_active():
    return os.path.exists(LOCKDOWN_PATH)


def engage_lockdown():
    try:
        with open(LOCKDOWN_PATH, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass
    audit("lockdown")


def bridge():
    """Ленивый синглтон моста. Старт devin.exe acp происходит здесь —
    до первого использования чатов никаких лишних процессов не существует."""
    global _bridge
    with _bridge_lock:
        if _bridge is None:
            exe = None
            try:
                cfg = notify.load_config()
                # devin_cmd (список/строка-команда) — полная подмена argv-префикса
                # для тестов и нестандартных установок; devin_exe — просто путь
                cmd = cfg.get("devin_cmd")
                if isinstance(cmd, str) and cmd.strip():
                    exe = cmd.strip().split()
                elif isinstance(cmd, list) and cmd:
                    exe = list(cmd)
                else:
                    exe = cfg.get("devin_exe") or None
            except Exception:
                pass
            _bridge = AcpBridge(exe=exe, log=notify.log,
                                on_permission=_on_permission_event,
                                on_notify=_on_session_event)
        return _bridge


def ccstate(state):
    return state.setdefault("cc", {})


def ago_text(ts):
    if not ts:
        return "?"
    d = time.time() - ts
    if d < 60:
        return "только что"
    if d < 3600:
        return "{} мин назад".format(int(d // 60))
    if d < 86400:
        return "{} ч назад".format(int(d // 3600))
    return "{} дн назад".format(int(d // 86400))


def edit_or_send(cfg, chat, mid, text, markup):
    """Правит панель, а если её удалили — шлёт новую. Возвращает message_id."""
    params = {"chat_id": chat, "text": text}
    if markup is not None:
        params["reply_markup"] = markup
    if mid:
        resp = notify.api_call(cfg, "editMessageText", dict(params, message_id=mid))
        if resp is None or resp.get("ok"):
            return mid
        desc = (resp or {}).get("description") or ""
        if "not modified" in desc:
            return mid
    resp = notify.api_call(cfg, "sendMessage", params)
    if resp and resp.get("ok"):
        return (resp.get("result") or {}).get("message_id")
    return mid


# ---------- статусы ----------

_qscan_cache = {"ts": 0, "sids": set()}


def question_pending_sids():
    """Множество session_id с живыми (sent) вопросами question_hook.
    Кешируется на 5 секунд: рендер панели дергает статус десятки раз,
    а перечитывать каталог на каждый чат — лишняя работа."""
    now = time.time()
    if now - _qscan_cache["ts"] < 5:
        return _qscan_cache["sids"]
    sids = set()
    qdir = os.path.join(DATA_DIR, "questions")
    if os.path.isdir(qdir):
        try:
            for name in os.listdir(qdir):
                if not name.endswith(".json") or name.endswith(".answer.json") or name.endswith(".tmp"):
                    continue
                try:
                    with open(os.path.join(qdir, name), encoding="utf-8") as f:
                        rec = json.load(f)
                except Exception:
                    continue
                if rec.get("status") == "sent" and rec.get("session_id"):
                    sids.add(rec["session_id"])
        except Exception:
            pass
    _qscan_cache["ts"] = now
    _qscan_cache["sids"] = sids
    return sids


def question_pending_for(sid):
    return sid in question_pending_sids()


def perm_pending_for(sid):
    with _perms_lock:
        return any(p.get("sid") == sid and not p.get("answered")
                   for p in _pending_perms.values())


def status_map(force=False):
    """{sid: meta из session/list} через мост, кешировано на STATUS_CACHE_TTL.

    Пустой словарь — если мост ещё не поднят или недоступен: статусы тогда
    целиком эвристические. Мост не поднимаем ради фонового обновления —
    только если уже поднят или явно force (пользователь открыл чаты).
    """
    now = time.time()
    if not force and now - _status_cache["ts"] < STATUS_CACHE_TTL:
        return _status_cache["map"]
    global _bridge
    if _bridge is None and not force:
        return _status_cache["map"]
    try:
        sessions = bridge().list_sessions(timeout=15)
        m = {}
        for s in sessions:
            meta = s.get("_meta") or {}
            m[s.get("sessionId")] = meta
        _status_cache["ts"] = now
        _status_cache["map"] = m
    except Exception as e:
        notify.log("cc status list error: {}".format(e))
    return _status_cache["map"]


def compute_status(sid, last_act, meta):
    """(emoji, краткий текст) для строки чата.

    meta — _meta из session/list (может быть None). Приоритет: permission,
    question_hook, точный daemon-state, эвристика по активности/блокировке.
    """
    if perm_pending_for(sid):
        return "🔐", "ждёт разрешения"
    if question_pending_for(sid):
        return "❓", "ждёт ответа"
    dss = (meta or {}).get("cognition.ai/daemon/sessionStatus")
    if isinstance(dss, dict):
        st = dss.get("state")
        if st == "working":
            return "🟢", "работает"
        if st == "waiting":
            return "❓", "ждёт ответа"
        return "⚪", "idle · " + ago_text(last_act)
    fresh = (time.time() - (last_act or 0)) < ACTIVITY_WORKING_SEC if last_act else False
    if fresh:
        return "🟢", "работает"
    if (meta or {}).get("cognition.ai/isLocked"):
        return "⏸", "открыт на ПК"
    return "⚪", ago_text(last_act)


# ---------- рендер панелей ----------

def kb(rows):
    return {"inline_keyboard": rows}


def btn(text, data):
    return {"text": text, "callback_data": data}


def folder_key(norm):
    import hashlib
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]


def load_sessions_view(cfg):
    """Сессии из базы + группировка. None если база недоступна."""
    con = notify.open_sessions_db(cfg)
    if con is None:
        return None
    try:
        rows = chatdb.visible_sessions(chatdb.list_sessions(con))
        return chatdb.group_by_project(rows), {s["id"]: s for s in rows}
    finally:
        con.close()


def home_panel(cfg, state, offset=0):
    """Панель папок: (текст, клавиатура, keys). keys нужен, чтобы
    по короткому хешу в callback восстановить папку — хеш стабилен."""
    view = load_sessions_view(cfg)
    if not view:
        return ("💬 Чаты\n\nsessions.db недоступна — Devin не установлен или база занята?",
                kb([[btn("🔄 Обновить", "cc:r")]]), {})
    groups, _ = view
    smap = status_map(force=True)
    lines = ["💬 Чаты", ""]
    rows = []
    keys = {}
    # свежие папки первыми
    ordered = sorted(groups.items(),
                     key=lambda kv: -max((s.get("last_activity_at") or 0)
                                         for s in kv[1]["sessions"]))
    total = len(ordered)
    window = ordered[offset:offset + MAX_FOLDER_ROWS]
    worst_rank = {"🔐": 0, "❓": 1, "🟢": 2, "⏸": 3, "⚪": 4}
    for norm, g in window:
        best_emoji = "⚪"
        best_rank = 99
        for s in g["sessions"]:
            emoji, _ = compute_status(s["id"], s.get("last_activity_at"), smap.get(s["id"]))
            r = worst_rank.get(emoji, 5)
            if r < best_rank:
                best_rank = r
                best_emoji = emoji
        key = folder_key(norm)
        keys[key] = norm
        label = chatdb.folder_label(g["wdir"])[:28]
        rows.append([btn("{} 📁 {} · {}".format(best_emoji, label, len(g["sessions"])),
                         "cc:f:{}".format(key))])
    legend = "🟢 работает · ❓ ждёт · 🔐 разрешение · ⏸ открыт на ПК · ⚪ idle"
    lines.append(legend)
    if total > MAX_FOLDER_ROWS:
        lines.append("папки {}–{} из {}".format(offset + 1, offset + len(window), total))
    nav = []
    if offset > 0:
        nav.append(btn("◂ Раньше", "cc:hp:{}".format(max(0, offset - MAX_FOLDER_ROWS))))
    if offset + MAX_FOLDER_ROWS < total:
        nav.append(btn("Ещё ▸", "cc:hp:{}".format(offset + MAX_FOLDER_ROWS)))
    if nav:
        rows.append(nav)
    rows.append([btn("🔄 Обновить", "cc:r")])
    return ("\n".join(lines), kb(rows), keys)


def folder_panel(cfg, state, norm, offset=0):
    view = load_sessions_view(cfg)
    if not view or norm not in view[0]:
        return home_panel(cfg, state)[0], home_panel(cfg, state)[1]
    groups, _ = view
    g = groups[norm]
    smap = status_map(force=True)
    label = chatdb.folder_label(g["wdir"])
    total = len(g["sessions"])
    window = g["sessions"][offset:offset + MAX_CHAT_ROWS]
    lines = ["📁 {}".format(label), ""]
    rows = []
    for s in window:
        emoji, stxt = compute_status(s["id"], s.get("last_activity_at"), smap.get(s["id"]))
        title = (s.get("title") or "(без названия)")[:26]
        rows.append([btn("{} {} · {}".format(emoji, title, stxt),
                         "cc:c:{}".format(s["id"]))])
    if total > MAX_CHAT_ROWS:
        lines.append("")
        lines.append("чаты {}–{} из {}, новые первыми".format(
            offset + 1, offset + len(window), total))
        nav = []
        if offset > 0:
            nav.append(btn("◂ Новее", "cc:fp:{}".format(max(0, offset - MAX_CHAT_ROWS))))
        if offset + MAX_CHAT_ROWS < total:
            nav.append(btn("Старше ▸", "cc:fp:{}".format(offset + MAX_CHAT_ROWS)))
        rows.append(nav)
    rows.append([btn("➕ Новый чат здесь", "cc:n"),
                 btn("🔄", "cc:r")])
    rows.append([btn("◀️ К папкам", "cc:h")])
    return "\n".join(lines), kb(rows)


def chat_header(cfg, state, sid):
    """Заголовок панели чата со статусом и режимом."""
    view = load_sessions_view(cfg)
    srow = (view[1].get(sid) if view else None) or {}
    smap = status_map(force=True)
    emoji, stxt = compute_status(sid, srow.get("last_activity_at"), smap.get(sid))
    title = srow.get("title") or "(без названия)"
    proj = chatdb.folder_label(srow.get("wdir") or "")
    svc = ccstate(state).setdefault("sessions", {}).get(sid) or {}
    mode = svc.get("mode") or ""
    lines = ["💬 {}".format(title[:60])]
    if proj:
        lines.append("📁 {}".format(proj))
    stat = "{} {}".format(emoji, stxt)
    if svc.get("prompt_active"):
        stat += " · идёт наш промпт"
    lines.append(stat)
    if mode:
        lines.append("режим: {}".format(mode))
    if (smap.get(sid) or {}).get("cognition.ai/isLocked") and not svc.get("attached"):
        lines.append("⚠️ открыт на ПК — писать нельзя, только читать")
    return "\n".join(lines)


def chat_panel(cfg, state, sid):
    svc = ccstate(state).setdefault("sessions", {}).get(sid) or {}
    rows = []
    locked_view_only = False
    smap = status_map()
    meta = smap.get(sid) or {}
    if meta.get("cognition.ai/isLocked") and not svc.get("attached"):
        locked_view_only = True
    if lockdown_active():
        rows.append([btn("🔒 управление заблокировано", "cc:noop")])
    elif not locked_view_only:
        rows.append([btn("✍️ Написать сообщение", "cc:w")])
    rows.append([btn("📜 Раньше", "cc:more"), btn("🔄 Обновить", "cc:r")])
    ctl = []
    if svc.get("prompt_active"):
        ctl.append(btn("⏹ Стоп", "cc:x"))
    if svc.get("attached"):
        ctl.append(btn("🔌 Отпустить", "cc:rel"))
    else:
        ctl.append(btn("⚡ Подключиться", "cc:att"))
    if ctl:
        rows.append(ctl)
    rows.append([btn("◀️ К чатам папки", "cc:b")])
    return chat_header(cfg, state, sid), kb(rows)


# ---------- история ----------

def send_history_page(cfg, sid, before=None):
    """Страница истории обычными сообщениями (длинные записи — отдельными).
    Возвращает page с cursor/has_more."""
    con = notify.open_sessions_db(cfg)
    if con is None:
        return None
    try:
        page = chatdb.history_page(con, sid, before_node=before)
        if not page["entries"]:
            return page
        redact = notify.redact if cfg.get("redact_secrets", True) else None
        for text in chatdb.format_entries(page["entries"], redact=redact):
            if text.strip():
                notify.send_telegram(cfg, text)
        return page
    finally:
        con.close()


# ---------- мост: события ----------

def _on_session_event(sid, update):
    """Каждый session/update из моста. Reader-поток — ничего тяжёлого."""
    stype = update.get("sessionUpdate")
    svc_ref = None
    # live-статус в открытой панели: отмечаем активность, сама правка — в tick
    try:
        # state доступен только через watcher; храним лёгкий in-memory след
        svc_ref = _live_touch.setdefault(sid, {})
        svc_ref["last_event_ts"] = time.time()
        if stype == "tool_call":
            svc_ref["last_tool"] = (update.get("title") or "")[:60]
        if stype == "current_mode_update":
            svc_ref["mode"] = update.get("currentModeId") or svc_ref.get("mode")
    except Exception:
        pass


_live_touch = {}


def _on_permission_event(req_id, sid, params):
    """Входящий session/request_permission. Reader-поток: только регистрируем,
    отправка в Telegram — из своего потока."""
    key = None
    with _perms_lock:
        _perm_seq[0] += 1
        key = "p{:03d}{}".format(_perm_seq[0] % 1000, int(time.time()) % 1000)
        _pending_perms[key] = {
            "key": key, "req_id": req_id, "sid": sid, "params": params,
            "ts": time.time(), "answered": False, "sent": False,
        }
    audit("permission_request", sid, {"key": key})
    threading.Thread(target=_deliver_permission, args=(key,), daemon=True).start()


def _deliver_permission(key):
    """Сообщение с кнопками разрешения. Отдельный поток — сеть."""
    try:
        cfg = notify.load_config()
    except Exception:
        return
    with _perms_lock:
        rec = _pending_perms.get(key)
    if not rec or rec.get("answered"):
        return
    params = rec["params"] or {}
    tc = params.get("toolCall") or {}
    title = tc.get("title") or "Разрешение"
    kind = tc.get("kind") or ""
    # команда/содержимое — главное для решения; показываем усечённо
    detail = ""
    for c in (tc.get("content") or [])[:1]:
        inner = (c.get("content") or {}) if isinstance(c, dict) else {}
        res = inner.get("resource") or {}
        txt = res.get("text") or inner.get("text") or ""
        if txt:
            detail = txt.strip()
    opts = params.get("options") or []
    sid_title = ""
    try:
        view = load_sessions_view(cfg)
        srow = (view[1].get(rec["sid"]) if view else None) or {}
        sid_title = srow.get("title") or ""
    except Exception:
        pass
    lines = ["🔐 Агент просит разрешение"]
    if sid_title:
        lines.append("Чат: {}".format(sid_title[:60]))
    lines.append("")
    lines.append("{}{}".format(title, " ({})".format(kind) if kind else ""))
    if detail:
        if len(detail) > 600:
            detail = detail[:600].rstrip() + "\n…(обрезано)"
        if cfg.get("redact_secrets", True):
            detail = notify.redact(detail)
        lines.append("")
        lines.append(detail)
    rows = []
    for oi, opt in enumerate(opts[:6]):
        name = (opt.get("name") or opt.get("optionId") or "?")[:40]
        okind = opt.get("kind") or ""
        icon = "✅" if okind.startswith("allow") else ("⛔" if okind.startswith("reject") else "•")
        rows.append([btn("{} {}".format(icon, name), "cc:p:{}:{}".format(key, oi))])
    rows.append([btn("✖ Отклонить всё", "cc:px:{}".format(key))])
    resp = notify.api_call(cfg, "sendMessage", {
        "chat_id": cfg.get("chat_id", ""), "text": "\n".join(lines),
        "reply_markup": kb(rows),
    })
    if resp and resp.get("ok"):
        with _perms_lock:
            rec["sent"] = True
            rec["mid"] = (resp.get("result") or {}).get("message_id")


def answer_permission(cfg, key, opt_idx, answer_cb):
    with _perms_lock:
        rec = _pending_perms.get(key)
    if not rec:
        answer_cb("уже неактуально")
        return
    if rec.get("answered"):
        answer_cb("уже обработано")
        return
    opts = (rec["params"] or {}).get("options") or []
    opt = None
    if opt_idx is not None and 0 <= opt_idx < len(opts):
        opt = opts[opt_idx]
    option_id = (opt or {}).get("optionId")
    try:
        bridge().respond_permission(rec["req_id"], option_id)
        with _perms_lock:
            rec["answered"] = True
            rec["answer"] = (opt or {}).get("name") or "отклонено"
        audit("permission_answer", rec["sid"], {"key": key, "option": option_id})
        answer_cb("✓ отправлено")
    except Exception as e:
        answer_cb("ошибка: {}".format(str(e)[:80]))
        return
    if rec.get("mid"):
        try:
            notify.api_call(cfg, "editMessageText", {
                "chat_id": cfg.get("chat_id", ""), "message_id": rec["mid"],
                "text": "🔐 Разрешение обработано: {}".format(rec.get("answer")),
                "reply_markup": {"inline_keyboard": []},
            })
        except Exception:
            pass


# ---------- операции с чатами ----------

def ensure_attached(sid, wdir, progress=None):
    """Загрузить сессию в наш relay, если ещё не. Возвращает (ok, err, result).

    session/load может занимать секунды (холодный daemon — до ~20 с на прогрев
    MCP); вызывать только из worker-потока, никогда из диспетчера апдейтов.
    """
    if progress:
        progress("⏳ Подключаюсь к сессии…")
    try:
        result, events = bridge().load_session(sid, wdir or os.path.expanduser("~"))
    except AcpError as e:
        return False, str(e), None
    except Exception as e:
        return False, str(e), None
    modes = ((result or {}).get("modes") or {})
    cur = modes.get("currentModeId") or ""
    svc = _live_touch.setdefault(sid, {})
    svc["attached"] = True
    if cur:
        svc["mode"] = cur
    audit("attach", sid, {"events": len(events), "mode": cur})
    return True, None, result


def compose_send(cfg, state, sid, text, chat):
    """Worker: attach (если надо) + prompt + фидбек. НЕ из диспетчера."""
    ccs = ccstate(state)
    svc = ccs.setdefault("sessions", {}).setdefault(sid, {})

    def progress(msg):
        notify.send_telegram(cfg, msg)

    view = load_sessions_view(cfg)
    srow = (view[1].get(sid) if view else None) or {}
    audit("prompt_send", sid, {"len": len(text)})
    if not svc.get("attached") and not (_live_touch.get(sid) or {}).get("attached"):
        ok, err, _ = ensure_attached(sid, srow.get("wdir"), progress=progress)
        if not ok:
            progress("❌ Не удалось подключиться: {}\n\n"
                     "Если чат открыт на ПК — закрой вкладку там или дождись "
                     "миграции на daemon.".format(err))
            audit("prompt_attach_fail", sid, {"err": err})
            return
        svc["attached"] = True
    svc["mode"] = (_live_touch.get(sid) or {}).get("mode") or svc.get("mode")
    try:
        fut = bridge().prompt(sid, text)
    except Exception as e:
        progress("❌ Отправка не удалась: {}".format(e))
        audit("prompt_send_fail", sid, {"err": str(e)})
        return
    svc["prompt_active"] = True
    progress("✅ Отправлено в «{}». Уведомлю по завершении.".format(
        (srow.get("title") or sid)[:50]))

    def done(f):
        svc["prompt_active"] = False
        err = f.error
        if err is not None:
            audit("prompt_error", sid, {"err": str(err)})
            hint = ""
            if "log in" in str(err).lower() or "auth" in str(err).lower():
                hint = ("\n\nПохоже, CLI не авторизован. Выполни один раз:\n"
                        "devin.exe auth login")
            try:
                cfg2 = notify.load_config()
                notify.send_telegram(cfg2, "❌ Промпт в «{}» завершился ошибкой: {}{}".format(
                    (srow.get("title") or sid)[:40], str(err)[:200], hint))
            except Exception:
                pass
        else:
            try:
                sr = (f.result(0) or {}).get("stopReason")
            except Exception:
                sr = None
            audit("prompt_done", sid, {"stopReason": sr})

    fut.add_done_callback(done)


def release_session(cfg, state, sid):
    """Выгрузить сессию из daemon (force close) — освобождает память и лок."""
    svc = ccstate(state).setdefault("sessions", {}).setdefault(sid, {})
    ok = False
    try:
        ok = bridge().close_session(sid, force=True)
    except Exception:
        pass
    svc["attached"] = False
    if sid in _live_touch:
        _live_touch[sid]["attached"] = False
    audit("release", sid, {"ok": ok})
    return ok


# ---------- диспетчер ----------

def handle_update(cfg, upd, state):
    """True, если update потреблён чат-управлением."""
    my_chat = str(cfg.get("chat_id", ""))
    cq = upd.get("callback_query")
    if cq:
        data = cq.get("data") or ""
        if not data.startswith(CB):
            return False
        msg = cq.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        if chat != my_chat:
            return True  # чужие — молча гасим, как остальные модули

        def answer(text=""):
            notify.api_call(cfg, "answerCallbackQuery", {
                "callback_query_id": cq.get("id"), "text": text[:200]})

        handle_callback(cfg, state, data, chat, msg.get("message_id"), answer)
        return True

    msg = upd.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id", ""))
    if chat != my_chat:
        return False
    text = (msg.get("text") or "").strip()

    # команда /lockdown работает всегда, даже в lockdown — в этом её смысл;
    # unlock намеренно отсутствует: снятие только локально (файл .control-lockdown)
    if text.lower() == "/lockdown":
        if not lockdown_active():
            engage_lockdown()
            notify.send_telegram(cfg, "🔒 Управление заблокировано.\n\n"
                                      "Снятие — только с ПК: удали файл\n"
                                      "{}".format(LOCKDOWN_PATH))
        else:
            notify.send_telegram(cfg, "🔒 Уже заблокировано.")
        return True

    ccs = ccstate(state)
    norm_btn = (text or "").replace("️", "")
    try:
        chats_btn = notify.tr(cfg, "chats_open_btn").replace("️", "")
    except Exception:
        chats_btn = "💬 Чаты"
    if text.lower() in ("/chats", "/chat") or norm_btn == chats_btn:
        if lockdown_active():
            notify.send_telegram(cfg, "🔒 Управление заблокировано (lockdown). "
                                      "Просмотр недоступен до локальной разблокировки.")
            return True
        open_home(cfg, state, chat)
        return True

    # armed compose: следующее текстовое сообщение уходит в чат Devin
    comp = ccs.get("compose")
    if comp and text and not text.startswith("/"):
        if time.time() - float(comp.get("ts") or 0) > COMPOSE_TTL:
            ccs["compose"] = None
            return False
        ccs["compose"] = None  # одноразовый захват — второе сообщение не улетит случайно
        if lockdown_active():
            notify.send_telegram(cfg, "🔒 Управление заблокировано (lockdown).")
            return True
        sid = comp.get("sid")
        audit("compose_capture", sid, {"len": len(text)})
        threading.Thread(target=compose_send, args=(cfg, state, sid, text, chat),
                         daemon=True).start()
        return True
    return False


def open_home(cfg, state, chat, offset=0):
    ccs = ccstate(state)
    text, markup, keys = home_panel(cfg, state, offset=offset)
    ccs["folder_keys"] = keys
    ccs["nav"] = {"view": "home", "offset": offset}
    mid = ccs.get("panel_mid")
    new_mid = edit_or_send(cfg, chat, mid, text, markup)
    ccs["panel_mid"] = new_mid


def open_folder(cfg, state, chat, norm, offset=0):
    ccs = ccstate(state)
    text, markup = folder_panel(cfg, state, norm, offset=offset)
    ccs["nav"] = {"view": "folder", "folder": norm, "offset": offset}
    mid = ccs.get("panel_mid")
    ccs["panel_mid"] = edit_or_send(cfg, chat, mid, text, markup)


def open_chat(cfg, state, chat, sid):
    ccs = ccstate(state)
    ccs["nav"] = {"view": "chat", "sid": sid}
    ccs.setdefault("sessions", {}).setdefault(sid, {})
    # история — обычными сообщениями (лог чата в самом Telegram), панель — внизу
    page = send_history_page(cfg, sid)
    if page is not None:
        ccs.setdefault("hist", {})[sid] = {"cursor": page.get("cursor"),
                                           "has_more": page.get("has_more")}
    text, markup = chat_panel(cfg, state, sid)
    resp = notify.api_call(cfg, "sendMessage", {
        "chat_id": cfg.get("chat_id", ""), "text": text, "reply_markup": markup})
    if resp and resp.get("ok"):
        ccs["panel_mid"] = (resp.get("result") or {}).get("message_id")


def handle_callback(cfg, state, data, chat, mid, answer):
    ccs = ccstate(state)
    if lockdown_active():
        # lockdown замораживает ВСЁ включая ответы на разрешения: сценарий —
        # скомпрометированный аккаунт, и разрешать что-либо из него нельзя
        answer("🔒 lockdown активен")
        return
    parts = data.split(":")
    verb = parts[1] if len(parts) > 1 else ""

    if verb == "noop":
        answer()
        return
    if verb == "h":
        answer()
        open_home(cfg, state, chat)
        return
    if verb == "r":
        answer("обновлено")
        nav = ccs.get("nav") or {}
        if nav.get("view") == "chat" and nav.get("sid"):
            text, markup = chat_panel(cfg, state, nav["sid"])
            ccs["panel_mid"] = edit_or_send(cfg, chat, ccs.get("panel_mid"), text, markup)
        elif nav.get("view") == "folder" and nav.get("folder"):
            open_folder(cfg, state, chat, nav["folder"], offset=int(nav.get("offset") or 0))
        else:
            open_home(cfg, state, chat, offset=int(nav.get("offset") or 0))
        return
    if verb == "b":
        answer()
        nav = ccs.get("nav") or {}
        view = load_sessions_view(cfg)
        folder = None
        if view and nav.get("sid") in (view[1] or {}):
            folder = chatdb_norm_of(view, nav["sid"])
        if folder:
            open_folder(cfg, state, chat, folder)
        else:
            open_home(cfg, state, chat)
        return
    if verb == "hp" and len(parts) > 2:
        try:
            off = int(parts[2])
        except Exception:
            off = 0
        answer()
        open_home(cfg, state, chat, offset=max(0, off))
        return
    if verb == "fp" and len(parts) > 2:
        nav = ccs.get("nav") or {}
        norm = nav.get("folder")
        try:
            off = int(parts[2])
        except Exception:
            off = 0
        answer()
        if norm:
            open_folder(cfg, state, chat, norm, offset=max(0, off))
        else:
            open_home(cfg, state, chat)
        return
    if verb == "f" and len(parts) > 2:
        key = parts[2]
        norm = (ccs.get("folder_keys") or {}).get(key)
        if not norm:
            # ключи не пережили ререндер — восстановим панель папок
            answer()
            open_home(cfg, state, chat)
            return
        answer()
        open_folder(cfg, state, chat, norm)
        return
    if verb == "c" and len(parts) > 2:
        answer()
        threading.Thread(target=open_chat, args=(cfg, state, chat, parts[2]),
                         daemon=True).start()
        return
    if verb == "more":
        nav = ccs.get("nav") or {}
        sid = nav.get("sid")
        if not sid:
            answer()
            return
        hist = (ccs.get("hist") or {}).get(sid) or {}
        if not hist.get("has_more"):
            answer("это всё — раньше ничего нет")
            return
        answer()

        def work():
            page = send_history_page(cfg, sid, before=hist.get("cursor"))
            if page is not None:
                hist2 = ccs.setdefault("hist", {}).setdefault(sid, {})
                hist2["cursor"] = page.get("cursor")
                hist2["has_more"] = page.get("has_more")

        threading.Thread(target=work, daemon=True).start()
        return
    if verb == "w":
        nav = ccs.get("nav") or {}
        sid = nav.get("sid")
        if not sid:
            answer()
            return
        ccs["compose"] = {"sid": sid, "ts": time.time()}
        answer("✏️ жду сообщение")
        try:
            new_cfg = notify.load_config()
        except Exception:
            new_cfg = cfg
        text, markup = chat_panel(new_cfg, state, sid)
        hint = "\n\n✏️ Напиши сообщение следующим текстом — оно уйдёт в этот чат Devin.\n(отмена — кнопка «🔄 Обновить» или любое меню)"
        ccs["panel_mid"] = edit_or_send(cfg, chat, ccs.get("panel_mid"), text + hint, markup)
        return
    if verb == "x":
        nav = ccs.get("nav") or {}
        sid = nav.get("sid")
        if not sid:
            answer()
            return
        try:
            bridge().cancel(sid)
            audit("cancel", sid)
            answer("⏹ отмена отправлена")
        except Exception as e:
            answer("ошибка: {}".format(str(e)[:60]))
        return
    if verb == "att":
        nav = ccs.get("nav") or {}
        sid = nav.get("sid")
        if not sid:
            answer()
            return
        answer()
        view = load_sessions_view(cfg)
        srow = (view[1].get(sid) if view else None) or {}

        def work():
            ok, err, _ = ensure_attached(sid, srow.get("wdir"),
                                         progress=lambda m: notify.send_telegram(cfg, m))
            if ok:
                ccstate(state).setdefault("sessions", {}).setdefault(sid, {})["attached"] = True
                notify.send_telegram(cfg, "⚡ Подключено — теперь статусы точные, "
                                          "а сообщения уходят мгновенно.")
            else:
                notify.send_telegram(cfg, "❌ Не подключено: {}".format(err))

        threading.Thread(target=work, daemon=True).start()
        return
    if verb == "rel":
        nav = ccs.get("nav") or {}
        sid = nav.get("sid")
        if sid:
            answer()
            threading.Thread(target=lambda: (
                release_session(cfg, state, sid),
                notify.send_telegram(cfg, "🔌 Сессия отпущена — выгружена из daemon.")
            ), daemon=True).start()
        else:
            answer()
        return
    if verb == "n":
        nav = ccs.get("nav") or {}
        norm = nav.get("folder")
        if not norm:
            answer()
            return
        answer()

        def work():
            view = load_sessions_view(cfg)
            wdir = ""
            if view and norm in view[0]:
                wdir = view[0][norm]["wdir"]
            try:
                sid = bridge().new_session(wdir or os.path.expanduser("~"))
                audit("new_session", sid, {"cwd": wdir})
                ccstate(state)["compose"] = {"sid": sid, "ts": time.time()}
                notify.send_telegram(
                    cfg, "➕ Новый чат создан в «{}».\n\n✏️ Напиши первое сообщение — "
                         "оно уйдёт в Devin.".format(chatdb.folder_label(wdir)))
            except Exception as e:
                notify.send_telegram(cfg, "❌ Не создалось: {}".format(e))

        threading.Thread(target=work, daemon=True).start()
        return
    if verb == "p" and len(parts) > 3:
        try:
            idx = int(parts[3])
        except Exception:
            answer()
            return
        answer_permission(cfg, parts[2], idx, answer)
        return
    if verb == "px" and len(parts) > 2:
        answer_permission(cfg, parts[2], None, answer)
        return
    answer()


def chatdb_norm_of(view, sid):
    srow = (view[1].get(sid)) or {}
    return chatdb.norm_dir(srow.get("wdir")) or "(no cwd)"


def tick(cfg, state):
    """Вызывается каждый цикл watcher'а (~3 с). Всё тяжёлое — по троттлам."""
    # уборка обработанных разрешений — не копим мусор в памяти неделями
    with _perms_lock:
        stale = [k for k, p in _pending_perms.items()
                 if p.get("answered") and time.time() - float(p.get("ts") or 0) > 3600]
        for k in stale:
            _pending_perms.pop(k, None)
    # live-панель: если по открытой сессии идут события — обновим заголовок
    ccs = ccstate(state)
    nav = ccs.get("nav") or {}
    sid = nav.get("sid")
    if nav.get("view") == "chat" and sid:
        touch = _live_touch.get(sid) or {}
        last = touch.get("last_event_ts") or 0
        rendered = ccs.get("panel_rendered_ts") or 0
        if last > rendered and time.time() - rendered > PANEL_REFRESH_MIN:
            ccs["panel_rendered_ts"] = time.time()
            try:
                svc = ccs.setdefault("sessions", {}).setdefault(sid, {})
                if touch.get("mode"):
                    svc["mode"] = touch["mode"]
                text, markup = chat_panel(cfg, state, sid)
                tool = touch.get("last_tool")
                if tool and svc.get("prompt_active"):
                    text += "\n\n⚙️ {}".format(tool)
                edit_or_send(cfg, str(cfg.get("chat_id", "")), ccs.get("panel_mid"), text, markup)
            except Exception as e:
                notify.log("cc panel refresh error: {}".format(e))
