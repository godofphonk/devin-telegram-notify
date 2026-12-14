#!/usr/bin/env python3
"""Read-only слой поверх sessions.db для чат-интерфейса.

Группировка сессий по проектам, обход main chain (история — лес нод,
не плоский лог: ветвления/откаты возможны, main_chain_id в sessions указывает
на актуальный кончик), рендер сообщений в текстовые блоки для Telegram.

Все функции принимают уже открытое соединение (notify.open_sessions_db) —
read-only, WAL-safe, ничего не пишет.
"""
import json
import os


def norm_dir(p):
    return os.path.normcase(os.path.normpath(p or ""))


def list_sessions(con):
    """Все видимые сессии: id, title, wdir, activity, created, hidden, model."""
    rows = []
    try:
        for r in con.execute(
            "SELECT id, title, working_directory, last_activity_at, created_at,"
            " hidden, agent_mode, model FROM sessions"
        ):
            rows.append({
                "id": r[0], "title": r[1] or "", "wdir": r[2] or "",
                "last_activity_at": r[3] or 0, "created_at": r[4] or 0,
                "hidden": bool(r[5]), "agent_mode": r[6] or "", "model": r[7] or "",
            })
    except Exception:
        pass
    return rows


INTERNAL_PREFIXES = ("Output a summary",)


def visible_sessions(rows):
    """Отбрасывает скрытые служебные сессии и генеративные саммари."""
    out = []
    for s in rows:
        if s.get("hidden"):
            continue
        t = s.get("title") or ""
        if t.startswith(INTERNAL_PREFIXES):
            continue
        out.append(s)
    return out


def group_by_project(rows):
    """{norm_wdir: {"wdir": красивый путь, "sessions": [..свежие первыми..]}}.

    Пустой working_directory группируется отдельно — такие сессии есть
    (созданные из home-окна Desktop), прятать их было бы нечестно.
    """
    groups = {}
    for s in rows:
        key = norm_dir(s.get("wdir")) or "(no cwd)"
        g = groups.setdefault(key, {"wdir": s.get("wdir") or "", "sessions": []})
        g["sessions"].append(s)
    for g in groups.values():
        g["sessions"].sort(key=lambda x: -(x.get("last_activity_at") or 0))
    return groups


def folder_label(wdir):
    """Имя папки проекта для кнопки."""
    base = os.path.basename((wdir or "").rstrip("\\/"))
    return base or wdir or "?"


def load_chain_nodes(con, sid):
    """Ноды истории в хронологическом порядке: [{node_id, parent, raw, ts}].

    Идём плоско по node_id, а не по цепочке parent от main_chain_id —
    осознанно. Проверено на живой daemon-сессии: при прерывании хода новое
    сообщение пользователя цепляется в parent ДО прерванного хода, и обход
    main chain теряет само прерванное сообщение пользователя — человек
    воспринимает это как потерю его действий. Плоский порядок показывает
    реальную хронологию; размножение копий при гидратации гасится
    дедупликацией по ключу сообщения в render_entries, а не обходом цепи.
    """
    nodes = []
    try:
        for nid, parent, raw, ts in con.execute(
            "SELECT node_id, parent_node_id, chat_message, created_at"
            " FROM message_nodes WHERE session_id=? ORDER BY node_id",
            (sid,),
        ):
            nodes.append({"node_id": nid, "parent": parent, "raw": raw, "ts": ts or 0})
    except Exception:
        return []
    return nodes


def _content_text(content):
    """Текст из content chat_message: строка или список блоков."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text") or "")
            elif isinstance(b, str):
                parts.append(b)
        return "".join(parts)
    return ""


def entry_of(node):
    """Один узел → {"kind", "text", "node_id", "ts", "key"} или None.

    Показываем: пользовательские сообщения и финальные тексты ассистента.
    Tool-вызовы/системные/thinking не рендерим — это «читабельная лента»,
    а не полный дебаг-лог; tool summary может появиться позже отдельной фичей.
    key — стабильный идентификатор сообщения (request_id/message_id): daemon
    при гидратации хода переписывает весь контекст новыми нодами, и одно
    реальное сообщение живёт в таблице в нескольких копиях с одним ключом.
    """
    try:
        cm = json.loads(node["raw"])
    except Exception:
        return None
    meta = cm.get("metadata") or {}
    key = meta.get("request_id") or cm.get("message_id") or ""
    role = cm.get("role")
    if role == "user":
        text = _content_text(cm.get("content")).strip()
        if not text:
            return None
        return {"kind": "user", "text": text, "node_id": node["node_id"], "ts": node["ts"], "key": key}
    if role == "assistant":
        if cm.get("tool_calls"):
            return None
        text = _content_text(cm.get("content")).strip()
        if len(text) < 2:
            return None
        if text.startswith("<summary"):
            return None  # компактизационная инъекция — не ответ пользователю
        return {"kind": "assistant", "text": text, "node_id": node["node_id"], "ts": node["ts"], "key": key}
    return None


def render_entries(nodes):
    """Хронологический список отображаемых записей.

    Дедупликация по стабильному ключу сообщения: без неё гидратационные
    копии одного сообщения размножают ленту (пользователь видел «test» x4
    и «okay» x2 от одного реального сообщения каждого). Первое вхождение
    выигрывает — оно хронологически раннее, а содержимое копий идентично.
    Подряд идущие финалы ассистента с РАЗНЫМИ ключами склеиваются —
    это легитимные соседние сообщения одного хода.
    """
    entries = []
    seen_keys = set()
    for n in nodes:
        e = entry_of(n)
        if not e:
            continue
        if e["key"]:
            if e["key"] in seen_keys:
                continue
            seen_keys.add(e["key"])
        if entries and entries[-1]["kind"] == e["kind"] and e["kind"] == "assistant":
            # consecutive assistant finals — редкость, но склеиваем читабельно
            entries[-1]["text"] += "\n\n" + e["text"]
            entries[-1]["node_id"] = e["node_id"]
        else:
            entries.append(e)
    return entries


def history_page(con, sid, before_node=None, max_entries=12, max_chars=6000):
    """Страница истории назад от кончика (или от before_node для «раньше»).

    Возвращает {"entries": [...], "cursor": node_id|None, "has_more": bool}.
    cursor — node_id самой старой показанной записи: следующая страница
    запрашивается с before_node=cursor. None — больше ничего нет.
    max_chars — бюджет на страницу по ОТОБРАЖАЕМОЙ длине (несколько сообщений),
    а не на одно: реальные ответы агента длинные, иначе страницы выходили бы
    по одной записи.
    """
    nodes = load_chain_nodes(con, sid)
    entries = render_entries(nodes)
    if before_node is not None:
        entries = [e for e in entries if e["node_id"] < before_node]
    page = []
    chars = 0
    for e in reversed(entries):
        cost = min(len(e["text"]), 3800) + 20
        if page and (len(page) >= max_entries or chars + cost > max_chars):
            break
        page.append(e)
        chars += cost
    page.reverse()
    if not page:
        return {"entries": [], "cursor": None, "has_more": False}
    oldest = page[0]["node_id"]
    has_more = any(e["node_id"] < oldest for e in entries)
    return {
        "entries": page,
        "cursor": oldest if has_more else None,
        "has_more": has_more,
    }


def format_entries(entries, redact=None):
    """Записи → список сообщений для Telegram (plain text, без parse_mode).

    Мелкие записи пакуются по несколько в сообщение, длинные идут отдельными
    сообщениями почти целиком (до ~3800 символов, дальше обрезка — иначе
    читабельная лента превращалась бы в огрызки по 1200 символов).
    """
    MSG = 3800

    def render_one(e):
        text = e["text"]
        if redact:
            text = redact(text)
        if len(text) > MSG:
            text = text[:MSG].rstrip() + "\n…(обрезано, полный текст в Devin)"
        icon = "👤" if e["kind"] == "user" else "🤖"
        return "{}\n{}".format(icon, text)

    messages = []
    buf = []
    buf_len = 0
    for e in entries:
        piece = render_one(e)
        if len(piece) > 1500:
            # длинная запись — своим сообщением; накопленное сначала выпускаем
            if buf:
                messages.append("\n\n──────────\n\n".join(buf))
                buf, buf_len = [], 0
            messages.append(piece)
            continue
        if buf and buf_len + len(piece) + 20 > 3500:
            messages.append("\n\n──────────\n\n".join(buf))
            buf, buf_len = [], 0
        buf.append(piece)
        buf_len += len(piece) + 20
    if buf:
        messages.append("\n\n──────────\n\n".join(buf))
    return messages


def last_activity_map(con):
    """{session_id: last_activity_at} — одним запросом для статусов."""
    out = {}
    try:
        for sid, act in con.execute("SELECT id, last_activity_at FROM sessions"):
            out[sid] = act or 0
    except Exception:
        pass
    return out
