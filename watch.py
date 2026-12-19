#!/usr/bin/env python3
"""Демон-наблюдатель: поллит sessions.db и шлёт уведомления о завершённых ходах.

Stop-хук Devin не вызывается для дочерних сессий, поэтому этот процесс следит
за message_nodes напрямую: ход считается завершённым, когда новейшее
assistant-сообщение в видимой main chain не содержит вызовов инструментов
и имеет непустой текст.

Запускается в фоне (pythonw) через Task Scheduler — см. install-autostart.ps1.
Конфиг читается заново каждый цикл, логи — в общий notify.log.
"""
import json
import os
import sqlite3
import sys
import time

import notify

try:
    import chat_control
except Exception as _cc_import_err:
    chat_control = None
    notify.log("chat_control недоступен ({}), чаты отключены".format(_cc_import_err))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WATCH_STATE_PATH = os.path.join(notify.DATA_DIR, ".watch-state.json")

MIN_CONTENT_LEN = 10   # короткие/пустые assistant-ноды — артефакты стриминга
MAX_KEYS_PER_SESSION = 50
MAX_SESSIONS_IN_STATE = 100
MAX_KNOWN_CHATS = 25   # реестр чатов для панели фильтра, самые свежие

QUESTIONS_DIR = os.path.join(notify.DATA_DIR, "questions")
QUESTION_EXPIRE_MARGIN = 90     # сообщение помечается просроченным после wait+margin
QUESTION_FILES_TTL = 24 * 3600  # файлы вопросов живут не дольше суток


def question_path(qid):
    return os.path.join(QUESTIONS_DIR, qid + ".json")


def read_question_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write_question_file(path, rec):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        notify.log("question write error: {}".format(e))


def write_answer_file(qid, obj):
    path = os.path.join(QUESTIONS_DIR, qid + ".answer.json")
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        notify.log("answer write error: {}".format(e))


def question_project_label(con, rec):
    sid = rec.get("session_id")
    if not sid or con is None:
        return ""
    try:
        row = con.execute(
            "SELECT title, working_directory FROM sessions WHERE id=?", (sid,)
        ).fetchone()
    except Exception:
        row = None
    if not row:
        return ""
    title, wdir = row
    name = os.path.basename((wdir or "").rstrip("\\/")) or ""
    # как в уведомлениях о завершении: чат — первичная идентификация для юзера,
    # иначе при нескольких сессиях одного проекта вопрос неотличим
    parts = []
    if title:
        parts.append("Чат: {}".format(title))
    if name:
        parts.append("Проект: {}".format(name))
    return "\n".join(parts) or "Сессия: {}".format(sid)


def find_active_question():
    """Самый свежий отправленный вопрос, который ещё ждёт ответов —
    для маршрутизации free-text ответов."""
    if not os.path.isdir(QUESTIONS_DIR):
        return None, None
    best = None
    try:
        names = os.listdir(QUESTIONS_DIR)
    except OSError:
        return None, None
    for name in names:
        if not name.endswith(".json") or name.endswith(".answer.json") or name.endswith(".tmp"):
            continue
        path = os.path.join(QUESTIONS_DIR, name)
        rec = read_question_file(path)
        if not isinstance(rec, dict):
            continue
        if rec.get("status") != "sent" or rec.get("mode") == "notify":
            continue
        total = len(rec.get("questions") or [])
        if int(rec.get("current_q") or 0) >= total:
            continue
        if best is None or float(rec.get("ts") or 0) > float(best[1].get("ts") or 0):
            best = (path, rec)
    return best if best else (None, None)


def scan_questions(cfg):
    """Подхват новых question-файлов, протухание старых, уборка.

    Хук пишет status=pending; мы пересылаем в Telegram и помечаем sent.
    Ответы юзера пишутся в тот же файл обработчиком колбэков."""
    if not os.path.isdir(QUESTIONS_DIR):
        return
    con = notify.open_sessions_db(cfg)
    now = time.time()
    wait_s = max(30, int(cfg.get("question_wait_seconds", 180) or 180))
    try:
        names = os.listdir(QUESTIONS_DIR)
    except OSError:
        return
    for name in names:
        if not name.endswith(".json") or name.endswith(".answer.json") or name.endswith(".tmp"):
            continue
        path = os.path.join(QUESTIONS_DIR, name)
        rec = read_question_file(path)
        if not isinstance(rec, dict) or not rec.get("qid"):
            continue
        qid = rec["qid"]
        status = rec.get("status")
        age = now - float(rec.get("ts") or now)

        # новый вопрос от хука — переслать в Telegram
        if status == "pending":
            label = question_project_label(con, rec)
            rec["_label"] = label
            text = notify.question_msg_text(cfg, rec, label)
            kb = notify.question_keyboard(cfg, rec)
            params = {"chat_id": cfg.get("chat_id", ""), "text": text}
            if kb:
                params["reply_markup"] = kb
            resp = notify.api_call(cfg, "sendMessage", params)
            if resp and resp.get("ok"):
                rec["status"] = "sent"
                rec["message_id"] = (resp.get("result") or {}).get("message_id")
                notify.log("question {} → telegram (mid {})".format(qid, rec["message_id"]))
            else:
                rec["send_failures"] = int(rec.get("send_failures") or 0) + 1
            write_question_file(path, rec)
            continue

        # протухание: хук уже не ждёт — пометить сообщение. Отсчёт от последней
        # активности юзера, иначе флоу умирал посреди ответов
        act = max(float(rec.get("ts") or now), float(rec.get("act_ts") or 0))
        if status == "sent" and now - act > wait_s + QUESTION_EXPIRE_MARGIN:
            if rec.get("message_id") and rec.get("mode") != "notify":
                edit_message(cfg, cfg.get("chat_id", ""), rec["message_id"],
                             notify.tr(cfg, "q_expired"), {"inline_keyboard": []})
            rec["status"] = "expired"
            write_question_file(path, rec)
            continue

        # хук отпустил вопрос по таймауту — сообщение обязано перестать
        # выглядеть живым, иначе юзер тапает мёртвые кнопки в никуда
        if status == "timeout" and not rec.get("_finalized"):
            if rec.get("message_id") and rec.get("mode") != "notify":
                edit_message(cfg, cfg.get("chat_id", ""), rec["message_id"],
                             notify.tr(cfg, "q_expired"), {"inline_keyboard": []})
            rec["_finalized"] = True
            write_question_file(path, rec)
            continue

        # ответ потреблён — финализировать сообщение однажды. Хук question-файл
        # не переписывает, поэтому ориентируемся на сам answer-файл, а не на
        # статус consumed (его ставит обработчик колбэков — race безопасен)
        ans_exists = os.path.exists(os.path.join(QUESTIONS_DIR, qid + ".answer.json"))
        if status in ("sent", "consumed") and ans_exists and not rec.get("_finalized"):
            if rec.get("message_id") and rec.get("mode") != "notify":
                edit_message(cfg, cfg.get("chat_id", ""), rec["message_id"],
                             notify.question_summary_text(cfg, rec, rec.get("_label") or ""),
                             {"inline_keyboard": []})
            rec["_finalized"] = True
            write_question_file(path, rec)
            continue

        # уборка старых файлов
        if age > QUESTION_FILES_TTL:
            for suffix in (".json", ".answer.json"):
                try:
                    os.remove(os.path.join(QUESTIONS_DIR, qid + suffix))
                except OSError:
                    pass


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
        # tmp+replace — иначе убитый посреди записи процесс оставлял битый
        # json, и водмарк/offset терялись (шквал повторных уведомлений)
        tmp = WATCH_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, WATCH_STATE_PATH)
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
            " FROM message_nodes WHERE rowid>? ORDER BY rowid ASC LIMIT 2000",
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
    if notify.is_compaction_summary(content):
        return None  # инъекция компактизации — агент продолжает работать
    meta = cm.get("metadata") or {}
    key = meta.get("request_id") or cm.get("message_id") or "node:{}".format(nid)
    return {"key": key, "ts": ts, "text": content, "nid": nid}


def cycle(cfg, state, quiet, lookback_h, seed):
    con = notify.open_sessions_db(cfg)
    if con is None:
        return
    try:
        now = time.time()
        cutoff = now - lookback_h * 3600
        meta = {}
        try:
            rows_meta = con.execute(
                "SELECT id, title, working_directory, hidden, main_chain_id FROM sessions"
                " WHERE last_activity_at>=?",
                (cutoff,),
            ).fetchall()
        except sqlite3.OperationalError:
            # старая схема без main_chain_id — цепочку построить нельзя,
            # работаем в прежнем fail-open режиме, а не умираем целиком
            rows_meta = [
                (sid, title, wdir, hidden, None)
                for sid, title, wdir, hidden in con.execute(
                    "SELECT id, title, working_directory, hidden FROM sessions"
                    " WHERE last_activity_at>=?",
                    (cutoff,),
                )
            ]
        for sid, title, wdir, hidden, main_chain_id in rows_meta:
            meta[sid] = (title, wdir, hidden, main_chain_id)

        sess_state = state.setdefault("sessions", {})
        gwm = int(state.get("gwm") or 0)

        # реестр известных чатов — из него строится панель фильтра; пишется
        # независимо от финалов, чтобы чат можно было заглушить превентивно
        skip_prefixes0 = tuple(cfg.get("skip_title_prefixes") or ()) + notify.INTERNAL_TITLE_PREFIXES
        known = state.setdefault("known_chats", {})
        for sid, (title, wdir, hidden, _main_chain_id) in meta.items():
            if hidden or not title or title.startswith(skip_prefixes0):
                continue
            known[title] = {"title": title, "project": wdir or "", "last": now}
        if len(known) > MAX_KNOWN_CHATS:
            ordered = sorted(known.values(), key=lambda c: -(c.get("last") or 0))
            state["known_chats"] = {c["title"]: c for c in ordered[:MAX_KNOWN_CHATS]}

        rows = scan_new_rows(con, gwm)
        if rows:
            state["gwm"] = max(r[0] for r in rows)

        # новые финалы → в ожидание; у сессии актуальное только новейшее.
        # rows отсортированы ASC — более поздний финал той же сессии идёт
        # позже и вытесняет предыдущий в pending
        chain_cache = {}
        for rowid, sid, nid, ts, raw in rows:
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
            tip = notify.session_main_chain_tip(con, sid, m[3])
            fin["main"] = bool(notify.node_in_main_chain(con, sid, nid, tip, chain_cache))
            if seed:
                # совсем первый запуск: существующие финалы помечаем
                # уведомлёнными молча — иначе шквал уведомлений о прошлом
                entry["keys"].append(fin["key"])
                continue
            cur = entry.get("pending")
            if cur and cur.get("main") and not fin["main"]:
                # подтверждённый main-финал нельзя вытеснять боковой веткой —
                # иначе финал субагента затирал бы легитимный ответ пользователю
                continue
            entry["pending"] = fin

        min_interval = int(cfg.get("min_interval_seconds", 0) or 0)
        skip_prefixes = tuple(cfg.get("skip_title_prefixes") or ()) + notify.INTERNAL_TITLE_PREFIXES

        send_chain_cache = {}
        for sid, entry in list(sess_state.items()):
            pend = entry.get("pending")
            if not pend:
                continue
            if now - pend["ts"] < quiet:
                continue  # сообщение могло ещё дописываться — следующий цикл
            if not pend.get("main") and pend.get("nid") is not None:
                # вставка ноды и обновление main_chain_id могли попасть в разные
                # циклы — перепроверяем по свежему кончику перед решением;
                # всё ещё вне main chain → финал субагента, молчим
                mrow = meta.get(sid)
                tip = notify.session_main_chain_tip(con, sid, mrow[3] if mrow else None)
                if notify.node_in_main_chain(con, sid, pend["nid"], tip, send_chain_cache):
                    pend["main"] = True
                else:
                    notify.log("watch skip side-branch final: {}".format(sid[:12]))
                    # ключ не консумируем: main-копия с тем же request_id
                    # при гидратации ещё может прийти и должна пройти
                    entry["pending"] = None
                    continue
            m = meta.get(sid)
            title, wdir = (m[0], m[1]) if m else (None, None)
            if title and title.startswith(skip_prefixes):
                entry["keys"].append(pend["key"])
                entry["pending"] = None
                continue
            chat_name = title or sid[:12]
            if not cfg.get("mobile_mode", True):
                # режим ПК — мастер-выключатель: глушим и консумируем сразу,
                # иначе при возврате в mobile накопленное выплеснется пачкой
                entry["keys"].append(pend["key"])
                entry["pending"] = None
                continue
            if not notify.chat_allowed(cfg, chat_name, wdir):
                # фильтр: ключ метим обработанным — молча пропускаем и не
                # всплываем при снятии фильтра; антиспам не расходуется
                notify.log("watch skip filtered chat: {!r}".format(chat_name))
                entry["keys"].append(pend["key"])
                entry["pending"] = None
                continue
            if not notify.antispam_check(sid, min_interval):
                # антиспам (или дедуп с хуком): ключ метим, чтобы не долбить
                entry["keys"].append(pend["key"])
                entry["pending"] = None
                continue
            if notify.send_notification(cfg, chat_name, wdir or "?", pend.get("text"), session_id=sid):
                notify.antispam_mark(sid)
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
    posix — pidfile с проверкой живости процесса. Pidfile пишется на всех
    платформах — uninstall убивает демона точечно по нему.
    """
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW(None, False, "DevinTelegramNotifyWatchMutex")
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return False
        write_pidfile()
        return True
    pidfile = os.path.join(notify.DATA_DIR, ".watch.pid")
    try:
        if os.path.exists(pidfile):
            with open(pidfile) as f:
                old = int(f.read().strip())
            os.kill(old, 0)
            return False  # процесс жив
    except (ValueError, OSError):
        pass  # pidfile битый или процесс мёртв — захватываем
    write_pidfile()
    return True


def write_pidfile():
    try:
        with open(os.path.join(notify.DATA_DIR, ".watch.pid"), "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass


def send_settings_panel(cfg):
    """Панель настроек новым сообщением."""
    notify.api_call(cfg, "sendMessage", {
        "chat_id": cfg.get("chat_id", ""),
        "text": notify.settings_panel_text(cfg),
        "reply_markup": notify.settings_keyboard(cfg),
    })


def known_chats_sorted(state):
    """Известные чаты, свежие первыми — порядок тот же, что при рендере
    клавиатуры, поэтому индекс в cf_tog:<n> указывает на нужный чат."""
    known = state.get("known_chats") or {}
    return sorted(known.values(), key=lambda c: -(c.get("last") or 0))


def edit_message(cfg, chat, message_id, text, markup):
    """Правит сообщение панели. False — если сообщение недоступно для правки
    (удалено пользователем и т.п.): вызывающий в этом случае шлёт панель заново.
    Сетевые сбои и «not modified» считаются не требующими пересылки."""
    params = {
        "chat_id": chat,
        "message_id": message_id,
        "text": text,
    }
    # None нельзя передавать как есть: urlencode превращает его в строку "None",
    # и Telegram отвечает 400 «can't parse reply keyboard markup». Снятие
    # клавиатуры — это пустой {"inline_keyboard": []}, а не None
    if markup is not None:
        params["reply_markup"] = markup
    resp = notify.api_call(cfg, "editMessageText", params)
    if resp is None or resp.get("ok"):
        return True
    desc = resp.get("description") or ""
    if "not modified" in desc:
        return True
    if "message to edit not found" in desc or "message can't be edited" in desc:
        notify.log("panel edit: {} — пересылаю заново".format(desc))
        return False
    return True


def edit_chats_panel(cfg, chat, message_id, state):
    chats = known_chats_sorted(state)
    return edit_message(cfg, chat, message_id,
                        notify.chats_panel_text(cfg, chats), notify.chats_keyboard(cfg, chats))


def toggle_chat_in_filter(cur, ch):
    """Переключает чат в списке фильтра: совпадающие записи удаляются,
    иначе добавляется название. Возвращает новый список."""
    title, project = ch.get("title"), ch.get("project")
    entries = list(cur.get("chat_filter_list") or [])
    if any(notify.chat_matches_filter(e, title, project) for e in entries):
        entries = [e for e in entries if not notify.chat_matches_filter(e, title, project)]
    else:
        entries.append(title)
    return entries


def handle_update(cfg, upd, state):
    """Разбор одного update: команды и нажатия inline-кнопок настроек."""
    # чат-управление смотрит первым: свой неймспейс колбэков (cc:*), кнопку
    # «💬 Чаты», /lockdown и armed compose. Сбой в нём не должен уносить
    # настройки/вопросы — поэтому изолирован try'ем
    if chat_control is not None:
        try:
            if chat_control.handle_update(cfg, upd, state):
                return
        except Exception as e:
            notify.log("chat_control update error: {}".format(e))
    my_chat = str(cfg.get("chat_id", ""))

    cq = upd.get("callback_query")
    if cq:
        msg = cq.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        notify.log("cb recv: data={!r} chat={!r} mid={}".format(
            cq.get("data"), chat, msg.get("message_id")))

        def answer(text=""):
            # text — уведомление вверху экрана: единственный канал мгновенного
            # фидбека о тапе (документация требует отвечать всегда, иначе висит
            # спиннер). Без текста пользователь не отличал успех от поломки.
            notify.api_call(cfg, "answerCallbackQuery", {
                "callback_query_id": cq.get("id"),
                "text": text[:200],
            })

        if not my_chat or chat != my_chat:
            notify.log("cb DROP: chat mismatch")
            answer()
            return
        data = cq.get("data") or ""
        if data == "open_settings":
            answer()
            send_settings_panel(cfg)
            return
        try:
            cur = notify.load_config()  # свежий конфиг — cfg мог устареть за long-poll
        except Exception:
            cur = cfg
        mid = msg.get("message_id")

        if data == "sub_mode":
            answer()
            if not edit_message(cur, chat, mid,
                                notify.mode_panel_text(cur), notify.mode_keyboard(cur)):
                send_settings_panel(cur)
            return
        if data == "sub_fmt":
            answer()
            if not edit_message(cur, chat, mid,
                                notify.fmt_panel_text(cur), notify.fmt_keyboard(cur)):
                send_settings_panel(cur)
            return
        if data == "chats_panel":
            answer()
            if not edit_chats_panel(cur, chat, mid, state):
                send_settings_panel(cur)
            return
        if data == "back_settings":
            answer()
            if not edit_message(cur, chat, mid,
                                notify.settings_panel_text(cur), notify.settings_keyboard(cur)):
                send_settings_panel(cur)
            return
        if data == "cf_mode":
            new_mode = "blacklist" if cur.get("chat_filter") == "whitelist" else "whitelist"
            notify.save_config_keys({"chat_filter": new_mode})
            new_cfg = notify.load_config()
            answer(notify.tr(new_cfg, "fb_cf_mode").format(
                notify.tr(new_cfg, "cf_wl") if new_mode == "whitelist" else notify.tr(new_cfg, "cf_bl")))
            if not edit_chats_panel(new_cfg, chat, mid, state):
                send_settings_panel(new_cfg)
            return
        if data.startswith("cf_tog:"):
            want = data.split(":", 1)[1]
            chats = known_chats_sorted(state)
            hit = next(
                (c for c in chats[:notify.MAX_CHATS_PANEL_ROWS]
                 if notify.chat_cb_id(c.get("title")) == want),
                None,
            )
            # совместимость со старыми панелями: числовой индекс
            if hit is None and want.isdigit():
                idx = int(want)
                if 0 <= idx < min(len(chats), notify.MAX_CHATS_PANEL_ROWS):
                    hit = chats[idx]
            if hit is not None:
                notify.save_config_keys({"chat_filter_list": toggle_chat_in_filter(cur, hit)})
                new_cfg = notify.load_config()
                now_on = notify.chat_allowed(new_cfg, hit.get("title"), hit.get("project"))
                fb = notify.tr(new_cfg, "fb_cf_sound" if now_on else "fb_cf_mute")
                answer(fb.format((hit.get("title") or "?")[:60]))
                if not edit_chats_panel(new_cfg, chat, mid, state):
                    send_settings_panel(new_cfg)
            else:
                answer()
            return

        # ---- колбэки вопросов агента (qa/qt/qd/qn/qf) ----
        if data.startswith(("qa:", "qt:", "qd:", "qn:", "qf:")) and len(data) > 4:
            parts = data.split(":")
            verb = parts[0]
            qid = parts[1]
            path = question_path(qid)
            rec = read_question_file(path)
            if not isinstance(rec, dict):
                answer()  # устаревшая/неизвестная кнопка — молча глушим спиннер
                return
            qs = rec.get("questions") or []
            total = len(qs)
            cur_i = int(rec.get("current_q") or 0)
            answers = rec.setdefault("answers", {})

            def finalize_native():
                write_answer_file(qid, {"status": "native"})
                if rec.get("message_id"):
                    edit_message(cfg, chat, rec["message_id"], notify.tr(cfg, "q_native_btn"), {"inline_keyboard": []})

            def finalize_answered():
                # файл для хука: answers в формате списка по индексам
                out = []
                for i in range(total):
                    ent = (answers.get(str(i)) or {})
                    out.append({
                        "question_index": i,
                        "selected": ent.get("selected") or [],
                        "custom_text": ent.get("custom_text") or "",
                    })
                write_answer_file(qid, {"status": "answered", "answers": out})
                rec["status"] = "consumed"  # хук подхватит; scan финализирует сообщение
                write_question_file(path, rec)
                if rec.get("message_id"):
                    edit_message(cfg, chat, rec["message_id"],
                             notify.question_summary_text(cfg, rec, rec.get("_label") or ""),
                             {"inline_keyboard": []})

            def rerender():
                if rec.get("message_id"):
                    edit_message(cfg, chat, rec["message_id"],
                                 notify.question_msg_text(cur, rec, rec.get("_label") or ""),
                                 notify.question_keyboard(cur, rec))

            if rec.get("status") != "sent":
                answer()  # уже consumed/expired — поздно
                return
            rec["act_ts"] = time.time()

            if verb == "qn":
                answer(notify.tr(cfg, "fb_q_native"))
                rec["status"] = "native"
                write_question_file(path, rec)
                finalize_native()
                return

            if cur_i >= total:
                answer()
                return
            q = qs[cur_i]

            if verb == "qf":
                # активация текстового ввода — только по явному тапу, иначе
                # интуитивно непонятно куда писать, а случайные сообщения
                # юзера проглатывались бы как ответы
                rec["awaiting_text"] = cur_i
                write_question_file(path, rec)
                answer(notify.tr(cfg, "fb_q_armed"))
                rerender()
                return

            if verb == "qa":
                try:
                    oi = int(parts[3])
                    opt = (q.get("options") or [])[oi]
                except Exception:
                    answer()
                    return
                answers[str(cur_i)] = {"selected": [opt.get("label") or ""], "custom_text": ""}
                rec.pop("awaiting_text", None)
                rec["current_q"] = cur_i + 1
                write_question_file(path, rec)
                if rec["current_q"] >= total:
                    answer(notify.tr(cfg, "fb_q_done"))
                    finalize_answered()
                else:
                    answer(notify.tr(cfg, "fb_q_got").format(rec["current_q"], total))
                    rerender()
                return

            if verb == "qt":
                try:
                    qi2, oi = int(parts[2]), int(parts[3])
                except Exception:
                    answer()
                    return
                if qi2 != cur_i:
                    answer()
                    return
                buf = rec.setdefault("sel_buf", {}).setdefault(str(cur_i), [])
                if oi in buf:
                    buf.remove(oi)
                else:
                    buf.append(oi)
                write_question_file(path, rec)
                answer()
                rerender()
                return

            if verb == "qd":
                buf = (rec.get("sel_buf") or {}).get(str(cur_i)) or []
                labels = []
                opts = q.get("options") or []
                for oi in sorted(buf):
                    if 0 <= oi < len(opts):
                        labels.append(opts[oi].get("label") or "")
                answers[str(cur_i)] = {"selected": labels, "custom_text": ""}
                rec["sel_buf"].pop(str(cur_i), None) if rec.get("sel_buf") else None
                rec.pop("awaiting_text", None)
                rec["current_q"] = cur_i + 1
                write_question_file(path, rec)
                if rec["current_q"] >= total:
                    answer(notify.tr(cfg, "fb_q_done"))
                    finalize_answered()
                else:
                    answer(notify.tr(cfg, "fb_q_got").format(rec["current_q"], total))
                    rerender()
                return

        keymap = {
            "mode_status": ("answer_mode", "status_only"),
            "mode_preview": ("answer_mode", "preview"),
            "mode_full": ("answer_mode", "full_text"),
            "fmt_file": ("answer_format", "file"),
            "fmt_text": ("answer_format", "text"),
        }
        already = False
        if data in keymap:
            k, v = keymap[data]
            # сравниваем с эффективным значением: ключ может отсутствовать,
            # а дефолты — answer_mode=preview, answer_format=file
            cur_v = notify.get_answer_mode(cur) if k == 'answer_mode' else cur.get(k, 'file')
            already = cur_v == v
            if not already:
                notify.log("cb save: {}={}".format(k, v))
                notify.save_config_keys({k: v})
        elif data == "toggle_redact":
            notify.save_config_keys({"redact_secrets": not cur.get("redact_secrets", True)})
        elif data == "toggle_mobile":
            notify.save_config_keys({"mobile_mode": not cur.get("mobile_mode", True)})
        else:
            answer()
            return
        try:
            new_cfg = notify.load_config()  # перечитываем — панель показывает новое состояние
        except Exception:
            return
        if data == "toggle_mobile":
            # режим — мастер-выключатель, тост объясняет семантику, а не просто «сохранено»
            answer(notify.tr(new_cfg, "fb_mm_mobile" if new_cfg.get("mobile_mode", True) else "fb_mm_pc"))
        else:
            answer(notify.tr(new_cfg, "fb_already" if already else "fb_saved"))
        # перерендер в контексте: режим/формат — своё подменю (тап мог прийти
        # и со старой панели — тогда она превращается в подменю, это нормально),
        # redact — главная панель
        if data.startswith("mode_"):
            if not edit_message(new_cfg, chat, mid,
                                notify.mode_panel_text(new_cfg), notify.mode_keyboard(new_cfg)):
                send_settings_panel(new_cfg)
        elif data.startswith("fmt_"):
            if not edit_message(new_cfg, chat, mid,
                                notify.fmt_panel_text(new_cfg), notify.fmt_keyboard(new_cfg)):
                send_settings_panel(new_cfg)
        else:
            if not edit_message(new_cfg, chat, mid,
                                notify.settings_panel_text(new_cfg), notify.settings_keyboard(new_cfg)):
                send_settings_panel(new_cfg)
        return

    msg = upd.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id", ""))
    if my_chat and chat == my_chat:
        raw = (msg.get("text") or "").strip()
        # вариационные селекторы эмодзи (U+FE0F) клиенты могут нормализовать —
        # сравниваем без них, иначе тап по ⚙️ у части пользователей молчал бы
        norm = lambda s: (s or "").replace("️", "")
        btn_labels = {norm(notify.SETTINGS_STRINGS[l]["settings_btn"]) for l in notify.SETTINGS_STRINGS}
        if raw.lower().startswith(("/settings", "/start")) or norm(raw) in btn_labels:
            send_settings_panel(cfg)
            return
        # free-text ответ на активный вопрос агента — только если юзер явно
        # активировал ввод кнопкой «✏️ Ответить сообщением»: иначе интуитивно
        # непонятно куда писать, а случайные сообщения проглатывались бы
        if raw and not raw.startswith("/"):
            qpath, rec = find_active_question()
            if rec is not None and rec.get("awaiting_text") is not None:
                cur_i = int(rec.get("current_q") or 0)
                answers = rec.setdefault("answers", {})
                ent = answers.setdefault(str(cur_i), {"selected": [], "custom_text": ""})
                ent["custom_text"] = raw
                ent.setdefault("selected", [])
                rec.pop("awaiting_text", None)
                rec["act_ts"] = time.time()
                total = len(rec.get("questions") or [])
                rec["current_q"] = cur_i + 1
                write_question_file(qpath, rec)
                if rec["current_q"] >= total:
                    out = []
                    for i in range(total):
                        e = (answers.get(str(i)) or {})
                        out.append({
                            "question_index": i,
                            "selected": e.get("selected") or [],
                            "custom_text": e.get("custom_text") or "",
                        })
                    write_answer_file(rec["qid"], {"status": "answered", "answers": out})
                    rec["status"] = "consumed"
                    write_question_file(qpath, rec)
                    if rec.get("message_id"):
                        edit_message(cfg, chat, rec["message_id"],
                             notify.question_summary_text(cfg, rec, rec.get("_label") or ""),
                             {"inline_keyboard": []})
                else:
                    if rec.get("message_id"):
                        edit_message(cfg, chat, rec["message_id"],
                                     notify.question_msg_text(cfg, rec, rec.get("_label") or ""),
                                     notify.question_keyboard(cfg, rec))


def setup_bot_menu(state):
    """Команда /settings в меню бота + единоразовое закрепление reply-клавиатуры.

    Reply-клавиатуру нельзя приделать к панели (у неё inline-кнопки), поэтому
    она уходит отдельным сообщением один раз — дальше живёт в чате постоянно.
    """
    try:
        cfg = notify.load_config()
    except Exception:
        return
    if not cfg.get("bot_token") or not cfg.get("chat_id"):
        return
    notify.api_call(cfg, "setMyCommands", {"commands": [
        {"command": "chats", "description": "Чаты Devin — просмотр и управление"},
        {"command": "settings", "description": "Notification settings"},
        {"command": "lockdown", "description": "Freeze all control (emergency)"},
    ]})
    # ключ версионируется: состав кнопок менялся (добавилась «💬 Чаты»), и
    # пользователи старой раскладки никогда бы её не увидели — клавиатура
    # отправляется заново один раз на версию
    if state.get("menu_kb_sent_v2"):
        return
    resp = notify.api_call(cfg, "sendMessage", {
        "chat_id": cfg.get("chat_id", ""),
        "text": notify.tr(cfg, "menu_hint"),
        "reply_markup": notify.menu_keyboard(cfg),
    })
    if resp and resp.get("ok"):
        state["menu_kb_sent_v2"] = True


def tg_listener(state):
    """Фоновый long-polling Telegram: кнопки и команды настроек.

    Работает только пока жив демон — без вотчера панель недоступна,
    уведомления при этом штатно ходят через хук.
    """
    setup_bot_menu(state)
    while True:
        try:
            cfg = notify.load_config()
            if not (cfg.get("enabled", True) and cfg.get("watch_enabled", True)):
                time.sleep(5)
                continue
            if not cfg.get("bot_token") or not cfg.get("chat_id"):
                time.sleep(10)
                continue
            resp = notify.api_call(cfg, "getUpdates", {
                "offset": int(state.get("tg_offset") or 0),
                "timeout": 25,
                "allowed_updates": ["message", "callback_query"],
            }, timeout=35)
            if not resp or not resp.get("ok"):
                time.sleep(5)
                continue
            for upd in resp.get("result") or []:
                state["tg_offset"] = upd["update_id"] + 1
                try:
                    handle_update(cfg, upd, state)
                except Exception as e:
                    notify.log("tg update error: {}".format(e))
        except Exception as e:
            notify.log("tg listener error: {}".format(e))
            time.sleep(5)


def main():
    if not single_instance():
        notify.log("watch: уже запущен, выход")
        return
    notify.log("watch: started")
    state = load_watch_state()
    # seed нужен только при совсем свежем стейте (первый запуск вовсе):
    # перезапуски с сохранённым водмарком догоняют пропущенное штатно
    seed_pending = not state.get("gwm")

    import threading

    def listener_supervisor():
        while True:
            try:
                tg_listener(state)
            except Exception as e:
                notify.log("tg listener crash — перезапуск: {}".format(e))
            notify.log("tg listener неожиданно завершился — перезапуск")
            time.sleep(5)

    t = threading.Thread(target=listener_supervisor, daemon=True)
    t.start()

    while True:
        interval = 15
        try:
            cfg = notify.load_config()
            interval = max(1, int(cfg.get("watch_interval_seconds", 3) or 3))
            quiet = max(0, int(cfg.get("watch_quiet_seconds", 3) or 3))
            lookback_h = float(cfg.get("watch_lookback_hours", 24) or 24)
            # heartbeat — хук вопросов по нему судит, жив ли демон
            try:
                with open(os.path.join(notify.DATA_DIR, ".watch-heartbeat"), "w") as f:
                    f.write(str(time.time()))
            except Exception:
                pass
            if cfg.get("enabled", True) and cfg.get("watch_enabled", True):
                cycle(cfg, state, quiet, lookback_h, seed=seed_pending)
                seed_pending = False
                scan_questions(cfg)
                if chat_control is not None:
                    try:
                        chat_control.tick(cfg, state)
                    except Exception as e:
                        notify.log("chat_control tick error: {}".format(e))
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
