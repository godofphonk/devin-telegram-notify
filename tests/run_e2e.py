#!/usr/bin/env python3
"""End-to-end тесты devin-telegram-notify на изолированной «чистой машине».

Black-box: продукт запускается subprocess-ами в перенаправленном окружении
(APPDATA/HOME → temp), Telegram заменён моком (TELEGRAM_API_BASE), sessions.db
фабрикуется по реальной схеме. Никакого monkeypatching — тестируется ровно тот
код и те пути, что у пользователя.

Запуск: python tests/run_e2e.py
Останавливает живой демон на время прогона (глобальный mutex) и поднимает
его обратно в конце.
"""
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import IsolatedEnv, REPO  # noqa: E402
from mock_telegram import MockTelegram  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print("  {} {}".format("PASS" if cond else "FAIL", name) + (" — " + str(detail)[:100] if detail and not cond else ""))


def section(title):
    print()
    print("== {} ==".format(title))



def notif_texts(mock):
    """Тексты именно УВЕДОМЛЕНИЙ о завершении — без служебного меню-клавиатуры."""
    out = []
    for m in mock.by_method("sendMessage"):
        t = m["params"].get("text") or ""
        if "завершил работу" in t or "Devin finished" in t:
            out.append(t)
    return out

def base_config(mock):
    return {
        "bot_token": "test-token",
        "chat_id": mock.chat_id,
        "message_lang": "ru",
        "answer_mode": "preview",
        "preview_chars": 400,
        "min_interval_seconds": 0,
        "watch_interval_seconds": 1,
        "watch_quiet_seconds": 1,
        "watch_lookback_hours": 24,
    }


# ---------- S1: чистая установка install.py ----------

def s1_install():
    section("S1: чистая машина — install.py")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        # пресидим чужой хук и permissions — не должны пострадать
        os.makedirs(env.devin_dir, exist_ok=True)
        foreign = {
            "hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command": "powershell x.ps1"}]}]},
            "permissions": {"allow": ["a"]},
        }
        with open(os.path.join(env.devin_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump(foreign, f)

        r = env.run("install.py", mock_url=mock.url, timeout=60)
        check("install rc=0", r.returncode == 0, r.stderr[-200:] if r.returncode else "")
        cfg = env.devin_config()
        stop_cmds = [h["command"] for e in cfg.get("hooks", {}).get("Stop", []) for h in e["hooks"]]
        ss_cmds = [h["command"] for e in cfg.get("hooks", {}).get("SessionStart", []) for h in e["hooks"]]
        check("Stop hook с notify.py", any("notify.py" in c for c in stop_cmds), stop_cmds)
        check("SessionStart с ensure_watcher", any("ensure_watcher.py" in c for c in ss_cmds), ss_cmds)
        check("чужой PostToolUse цел", cfg.get("hooks", {}).get("PostToolUse") == foreign["hooks"]["PostToolUse"])
        check("permissions целы", cfg.get("permissions") == {"allow": ["a"]})
        check("backup создан", any(f.startswith("config.json.bak") for f in os.listdir(env.devin_dir)))

        r2 = env.run("install.py", mock_url=mock.url, timeout=60)
        check("повторный install идемпотентен", "nothing to merge" in r2.stdout or r2.returncode == 0)
        cfg2 = env.devin_config()
        n = sum(1 for e in cfg2["hooks"]["Stop"] for h in e["hooks"] if "notify.py" in h["command"])
        check("нет дублей Stop", n == 1, n)
    finally:
        env.cleanup()
        mock.stop()


# ---------- S2/S3: wizard обоими путями ----------

def s2_wizard_manual():
    section("S2: wizard — ручной ввод chat_id")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        r = env.run("setup_wizard.py", input_text="test-token\n2\n1337\n", mock_url=mock.url, timeout=30)
        check("wizard rc=0", r.returncode == 0, r.stdout[-150:] if r.returncode else "")
        cfg = env.app_config()
        check("токен записан", cfg.get("bot_token") == "test-token")
        check("chat_id записан", cfg.get("chat_id") == "1337")
        msgs = mock.by_method("sendMessage")
        check("тестовое уведомление ушло", len(msgs) >= 1)
        if msgs:
            check("в тексте — setup wizard", "setup wizard" in (msgs[0]["params"].get("text") or ""))
    finally:
        env.cleanup()
        mock.stop()


def s3_wizard_autocapture():
    section("S3: wizard — авто-capture chat_id")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        mock.inject_message("привет", chat_id=1337)
        r = env.run("setup_wizard.py", input_text="test-token\n1\n", mock_url=mock.url, timeout=40)
        cfg = env.app_config()
        check("capture поймал 1337", cfg.get("chat_id") == "1337", cfg.get("chat_id"))
    finally:
        env.cleanup()
        mock.stop()


# ---------- S4: хук end-to-end ----------

def s4_hook():
    section("S4: хук end-to-end")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа чат", wdir)
        env.write_app_config(base_config(mock))

        payload = json.dumps({"session_id": "alpha", "last_assistant_message": "Готово — кириллица и эмодзи 🚀"}, ensure_ascii=False)
        r = env.run("notify.py", input_text=payload, mock_url=mock.url, cwd=wdir)
        msgs = mock.by_method("sendMessage")
        check("уведомление отправлено", len(msgs) == 1)
        if msgs:
            text = msgs[0]["params"].get("text") or ""
            check("название чата из базы", "Альфа чат" in text, text[:80])
            check("кириллица ответа цела", "Готово — кириллица" in text, text[-120:])
            check("эмодзи цел", "🚀" in text)
            check("режим preview inline", "завершил работу" in text)

        # Stop-hook не имеет node_id, но может подтвердить субагентский Stop
        # по точному тексту, который сохранён только в боковой ветке. Такой Stop
        # молчит; как только та же нода есть в main chain — это уже видимый финал.
        mock.clear()
        main_tip = env.add_tool_turn("alpha")
        hook_branch_text = "Отчёт субагента через hook path"
        env.add_final(
            "alpha", hook_branch_text, request_id="hook-side-final",
            parent_node_id=main_tip, update_main_chain=False,
        )
        env.run("notify.py", input_text=json.dumps({
            "session_id": "alpha", "last_assistant_message": hook_branch_text,
        }, ensure_ascii=False), mock_url=mock.url, cwd=wdir)
        check("hook: side-branch stop молчит", len(mock.by_method("sendMessage")) == 0,
              mock.by_method("sendMessage"))

        env.add_final(
            "alpha", hook_branch_text, request_id="hook-side-final",
            parent_node_id=main_tip, update_main_chain=True,
        )
        env.run("notify.py", input_text=json.dumps({
            "session_id": "alpha", "last_assistant_message": hook_branch_text,
        }, ensure_ascii=False), mock_url=mock.url, cwd=wdir)
        check("hook: main-chain stop проходит", len(mock.by_method("sendMessage")) == 1)

        # hidden-сессия молчит
        mock.clear()
        env.add_session("hid", "Хидден", wdir, hidden=1)
        env.run("notify.py", input_text=json.dumps({"session_id": "hid", "last_assistant_message": "x"}), mock_url=mock.url, cwd=wdir)
        check("hidden skip — нет отправки", len(mock.by_method("sendMessage")) == 0)
        check("skip hidden в логе", any("skip hidden" in l for l in env.log_lines()))

        # компактизационная сводка → статус без текста сводки
        mock.clear()
        env.run("notify.py", input_text=json.dumps({
            "session_id": "alpha", "last_assistant_message": "<summary>\n## Overview\nmachine summary"
        }), mock_url=mock.url)
        msgs = mock.by_method("sendMessage")
        check("summary → уведомление без сводки", len(msgs) == 1 and "<summary>" not in (msgs[0]["params"].get("text") or ""), msgs[0]["params"].get("text")[:100] if msgs else "none")

        # blacklist фильтр
        mock.clear()
        cfg = env.app_config()
        cfg["chat_filter_list"] = ["Альфа чат"]
        env.write_app_config(cfg)
        env.run("notify.py", input_text=json.dumps({"session_id": "alpha", "last_assistant_message": "текст"}), mock_url=mock.url, cwd=wdir)
        check("blacklist молчит", len(mock.by_method("sendMessage")) == 0)

        # pc mode — полная тишина даже без фильтра
        mock.clear()
        cfg = env.app_config()
        cfg["chat_filter_list"] = []
        cfg["mobile_mode"] = False
        env.write_app_config(cfg)
        env.run("notify.py", input_text=json.dumps({"session_id": "alpha", "last_assistant_message": "текст"}), mock_url=mock.url, cwd=wdir)
        check("pc mode: уведомления молчат", len(mock.by_method("sendMessage")) == 0)
        cfg["mobile_mode"] = True
        env.write_app_config(cfg)
        env.run("notify.py", input_text=json.dumps({"session_id": "alpha", "last_assistant_message": "текст"}), mock_url=mock.url, cwd=wdir)
        check("mobile mode: уведомления снова идут", len(mock.by_method("sendMessage")) == 1)

        # пустой stdin / мусор — не падает
        r2 = env.run("notify.py", input_text="", mock_url=mock.url, cwd=wdir)
        r3 = env.run("notify.py", input_text="не json", mock_url=mock.url, cwd=wdir)
        check("пустой/mусорный stdin rc=0", r2.returncode == 0 and r3.returncode == 0)
    finally:
        env.cleanup()
        mock.stop()


# ---------- S5: вотчер end-to-end ----------

def s5_watcher():
    section("S5: вотчер end-to-end")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа", wdir)
        env.add_session("beta", "Бета", wdir)
        env.add_session("hid", "Скрытая", wdir, hidden=1)
        env.write_app_config(base_config(mock))
        # существующий финал ДО запуска — seed не должен уведомлять
        env.add_final("alpha", "старый финал из прошлого", seconds_ago=100)

        proc = env.spawn("watch.py", mock_url=mock.url)
        time.sleep(3)
        check("вотчер жив", proc.poll() is None)
        check("seed silent — старое не уведомлено", len(notif_texts(mock)) == 0, notif_texts(mock))

        # новый финал → уведомление
        env.add_final("alpha", "Новый ответ агента про альфу")
        deadline = time.time() + 8
        while time.time() < deadline and not notif_texts(mock):
            time.sleep(0.2)
        texts0 = notif_texts(mock)
        check("новый финал уведомлён", len(texts0) >= 1)
        if texts0:
            check("чат альфа в тексте", "Альфа" in texts0[0], texts0[0][:80])
            check("ответ в превью", "Новый ответ агента" in texts0[0], texts0[0][:120])

        # субагент пишет финальный отчёт в БОКОВУЮ ветку message_nodes: формально
        # это assistant+stop без tool_calls, но он не входит в main_chain и не
        # является завершением пользовательского хода. Регрессия реального бага:
        # плоский скан watcher-а принимал такой отчёт за финал основного чата.
        mock.clear()
        main_tip = env.add_tool_turn("alpha")
        env.add_final(
            "alpha", "Отчёт субагента: задача выполнена",
            request_id="subagent-side-branch-final",
            parent_node_id=main_tip, update_main_chain=False,
        )
        time.sleep(3)
        check("subagent side-branch молчит", len(notif_texts(mock)) == 0, notif_texts(mock))

        # финал той же сессии, но уже в main_chain — уведомление обязано дойти
        env.add_final(
            "alpha", "Основной агент завершил пользовательский ход",
            parent_node_id=main_tip, update_main_chain=True,
        )
        deadline = time.time() + 8
        main_texts = []
        while time.time() < deadline:
            main_texts = notif_texts(mock)
            if any("Основной агент" in t for t in main_texts):
                break
            time.sleep(0.2)
        check("main-chain финал уведомлён", any("Основной агент" in t for t in main_texts), main_texts)

        # При гидратации/компакции Devin хранит несколько копий одного сообщения
        # с одним request_id. Если side-branch копия пришла первой, фильтр не
        # должен «съесть» ключ до main-chain копии — иначе потеряется легитимный финал.
        mock.clear()
        main_tip2 = env.add_tool_turn("alpha")
        hydrated_text = "Гидратированный финальный ответ основного чата"
        env.add_final(
            "alpha", hydrated_text, request_id="hydrated-main-final",
            parent_node_id=main_tip2, update_main_chain=False,
        )
        env.add_final(
            "alpha", hydrated_text, request_id="hydrated-main-final",
            parent_node_id=main_tip2, update_main_chain=True,
        )
        time.sleep(4)
        hydrated_hits = [t for t in notif_texts(mock) if hydrated_text in t]
        check("main-копия после side-копии доходит ровно один раз", len(hydrated_hits) == 1,
              "{} hits".format(len(hydrated_hits)))

        # дедуп: тот же request_id — тишина
        mock.clear()
        env.add_final("alpha", "Новый ответ агента про альфу", request_id=None)
        # это новый request_id — должно уведомить; а вот повторная вставка точно того же — нет
        time.sleep(3)
        n1 = len(mock.by_method("sendMessage"))
        env.add_node("alpha", json.dumps({
            "role": "assistant", "content": "Новый ответ агента про альфу",
            "message_id": "m", "metadata": {"request_id": "dup-key", "finish_reason": "stop"},
        }, ensure_ascii=False))
        time.sleep(3)
        n2 = len(mock.by_method("sendMessage"))
        first_dup = n2 - n1
        env.add_node("alpha", json.dumps({
            "role": "assistant", "content": "Новый ответ агента про альфу",
            "message_id": "m", "metadata": {"request_id": "dup-key", "finish_reason": "stop"},
        }, ensure_ascii=False))
        time.sleep(3)
        n3 = len(mock.by_method("sendMessage"))
        check("дедуп по request_id", first_dup <= 1 and n3 == n2, "n1={} n2={} n3={}".format(n1, n2, n3))

        # pc mode: watch-путь тоже молчит и консумирует (не копит на потом)
        mock.clear()
        cfg = env.app_config()
        cfg["mobile_mode"] = False
        env.write_app_config(cfg)
        time.sleep(1)
        env.add_final("alpha", "пк-режим тишина альфа")
        time.sleep(4)
        check("pc mode: watch-путь молчит", len(mock.by_method("sendMessage")) == 0)
        # обратно в mobile — накопленное НЕ выплёскивается, но новое идёт
        cfg["mobile_mode"] = True
        env.write_app_config(cfg)
        time.sleep(1)
        mock.clear()
        env.add_final("alpha", "снова мобильный режим альфа")
        deadline = time.time() + 8
        got = []
        while time.time() < deadline:
            got = [t for t in notif_texts(mock) if "альфа" in t]
            if got:
                break
            time.sleep(0.2)
        check("mobile обратно: новое уведомление идёт", any("снова мобильный" in t for t in got), got)
        check("pc-пропущенное не выплеснулось", not any("пк-режим тишина" in t for t in notif_texts(mock)))

        # tool-ходы не уведомляют
        mock.clear()
        env.add_tool_turn("beta")
        time.sleep(3)
        check("tool-ходы молчат", len(mock.by_method("sendMessage")) == 0)

        # summary-нода не уведомляет
        env.add_final("beta", "<summary>\n## Overview\ncompact")
        time.sleep(3)
        check("summary-нода молчит", len(mock.by_method("sendMessage")) == 0)
        env.add_final("beta", "Настоящий финальный ответ беты")
        ok = mock.wait_calls("sendMessage", 1, timeout=8)
        check("после summary настоящий финал доходит", ok)

        # hidden не уведомляет
        mock.clear()
        env.add_final("hid", "финал скрытой")
        time.sleep(3)
        check("hidden сессия молчит", len(mock.by_method("sendMessage")) == 0)

        # whitelist: только бета
        cfg = env.app_config()
        cfg["chat_filter"] = "whitelist"
        cfg["chat_filter_list"] = ["Бета"]
        env.write_app_config(cfg)
        mock.clear()
        env.add_final("alpha", "альфа должна молчать в whitelist")
        env.add_final("beta", "бета звучит в whitelist")
        time.sleep(4)
        texts = [m["params"].get("text") or "" for m in mock.by_method("sendMessage")]
        check("whitelist: альфа молчит", not any("альфа должна молчать" in t for t in texts), texts)
        check("whitelist: бета звучит", any("бета звучит" in t for t in texts), texts)
    finally:
        env.cleanup()
        mock.stop()


# ---------- S6: панель настроек через моковые апдейты ----------

def s6_panel():
    section("S6: панель настроек black-box")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа", wdir)
        env.add_final("alpha", "финал для реестра чатов", seconds_ago=10)
        env.write_app_config(base_config(mock))
        proc = env.spawn("watch.py", mock_url=mock.url)
        time.sleep(3)
        check("вотчер жив", proc.poll() is None)

        # /settings → панель с inline-кнопками (первым может прийти меню-хинт
        # с reply-клавиатурой — ждём именно inline-панель)
        mock.inject_message("/settings")
        panel = None
        deadline = time.time() + 8
        while time.time() < deadline:
            for m in mock.by_method("sendMessage"):
                rm = m["params"].get("reply_markup") or {}
                if "inline_keyboard" in rm:
                    panel = m["params"]
                    break
            if panel is not None:
                break
            time.sleep(0.2)
        check("панель с inline-клавиатурой отправлена", panel is not None)

        # главная панель — навигация, без прямых кнопок режимов
        if panel:
            cbs = [b["callback_data"] for row in panel["reply_markup"]["inline_keyboard"] for b in row]
            check("главная: навигация sub_mode/sub_fmt", "sub_mode" in cbs and "sub_fmt" in cbs, cbs)
            check("главная: нет прямых mode_*", not any(c.startswith("mode_") for c in cbs), cbs)
            check("главная: переключатель mobile/pc", "toggle_mobile" in cbs, cbs)

        # переключатель mobile/pc — флипает конфиг и возвращается
        mock.inject_callback("toggle_mobile")
        deadline = time.time() + 8
        while time.time() < deadline:
            if env.app_config().get("mobile_mode") is False:
                break
            time.sleep(0.2)
        check("toggle_mobile → pc mode записан", env.app_config().get("mobile_mode") is False)
        mock.inject_callback("toggle_mobile")
        deadline = time.time() + 8
        while time.time() < deadline:
            if env.app_config().get("mobile_mode") is True:
                break
            time.sleep(0.2)
        check("toggle_mobile → обратно в mobile", env.app_config().get("mobile_mode") is True)

        # навигация в подменю типа сообщений
        mock.clear()
        mock.inject_callback("sub_mode")
        ok = mock.wait_calls("editMessageText", 1, timeout=8)
        check("sub_mode → edit подменю", ok)
        ed = mock.by_method("editMessageText")
        check("подменю типа в тексте", ed and "Тип сообщений" in (ed[-1]["params"].get("text") or ""))

        # тап mode_full в подменю → конфиг меняется, остаёмся в контексте подменю
        mock.inject_callback("mode_full")
        deadline = time.time() + 8
        while time.time() < deadline:
            if env.app_config().get("answer_mode") == "full_text":
                break
            time.sleep(0.2)
        check("mode_full записан в конфиг", env.app_config().get("answer_mode") == "full_text")
        deadline = time.time() + 8
        in_ctx = False
        while time.time() < deadline:
            ed = mock.by_method("editMessageText")
            if len(ed) >= 2:
                in_ctx = "Тип сообщений" in (ed[-1]["params"].get("text") or "")
                break
            time.sleep(0.2)
        check("перерендер в контексте подменю", in_ctx)

        # фидбек-тост в answerCallbackQuery
        acq = mock.by_method("answerCallbackQuery")
        texts = [c["params"].get("text") for c in acq if c["params"].get("text")]
        check("фидбек-тосты приходят", any("Сохранено" in t for t in texts), texts)

        # подменю вида ответа
        mock.inject_callback("sub_fmt")
        deadline = time.time() + 8
        fmt_shown = False
        while time.time() < deadline:
            ed = mock.by_method("editMessageText")
            if ed and "Вид получения ответа" in (ed[-1]["params"].get("text") or ""):
                fmt_shown = True
                break
            time.sleep(0.2)
        check("sub_fmt → подменю вида", fmt_shown)
        mock.inject_callback("fmt_text")
        deadline = time.time() + 8
        while time.time() < deadline:
            if env.app_config().get("answer_format") == "text":
                break
            time.sleep(0.2)
        check("fmt_text записан в конфиг", env.app_config().get("answer_format") == "text")

        # переход в панель чатов и тап по чату
        mock.inject_callback("chats_panel")
        mock.wait_calls("editMessageText", 2, timeout=5)
        time.sleep(1)
        mock.inject_callback("cf_tog:0")
        deadline = time.time() + 8
        while time.time() < deadline:
            lst = env.app_config().get("chat_filter_list") or []
            if lst:
                break
            time.sleep(0.2)
        lst = env.app_config().get("chat_filter_list") or []
        check("cf_tog добавил чат в фильтр", "Альфа" in lst, lst)

        # переключение режима фильтра
        mock.inject_callback("cf_mode")
        deadline = time.time() + 8
        while time.time() < deadline:
            if env.app_config().get("chat_filter") == "whitelist":
                break
            time.sleep(0.2)
        check("cf_mode → whitelist", env.app_config().get("chat_filter") == "whitelist")

        # чужой chat_id игнорируется
        before = dict(env.app_config())
        mock.inject_callback("mode_status", chat_id=9999)
        time.sleep(2)
        check("чужой chat_id игнорируется", env.app_config().get("answer_mode") == before.get("answer_mode"))
    finally:
        env.cleanup()
        mock.stop()


# ---------- S7: режимы ответа через мок ----------

def s7_modes():
    section("S7: режимы доставки ответа")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа", wdir)
        cfg = base_config(mock)
        env.write_app_config(cfg)

        def fire():
            env.run("notify.py", input_text=json.dumps({
                "session_id": "alpha", "last_assistant_message": "Слово " * 300
            }, ensure_ascii=False), mock_url=mock.url, cwd=wdir)

        # status_only — нет текста ответа
        cfg["answer_mode"] = "status_only"
        env.write_app_config(cfg)
        mock.clear()
        fire()
        msgs = mock.by_method("sendMessage")
        check("status_only без ответа", len(msgs) == 1 and "Слово" not in (msgs[0]["params"].get("text") or ""))

        # full_text файлом → sendDocument
        cfg["answer_mode"] = "full_text"
        cfg["answer_format"] = "file"
        env.write_app_config(cfg)
        mock.clear()
        fire()
        docs = mock.by_method("sendDocument")
        check("full_text файлом — документ ушёл", len(docs) == 1)
        if docs:
            check("документ .txt", ".txt" in (docs[0]["params"].get("document_filename") or ""))
            check("контент документа полный", "Слово" in (docs[0]["params"].get("document_content") or ""))

        # full_text текстом — длинный обрезается до 4096
        cfg["answer_format"] = "text"
        env.write_app_config(cfg)
        mock.clear()
        fire()
        msgs = mock.by_method("sendMessage")
        check("full_text текстом ≤4096", len(msgs) == 1 and len(msgs[0]["params"].get("text") or "") <= 4096,
              len(msgs[0]["params"].get("text") or "") if msgs else "no msg")

        # маскировка секрета в превью
        cfg["answer_mode"] = "preview"
        env.write_app_config(cfg)
        mock.clear()
        env.run("notify.py", input_text=json.dumps({
            "session_id": "alpha",
            "last_assistant_message": 'Вот ключ: api_key = "sk-abcdefgh12345678ijklmnopqrst" — не храни его в коде.',
        }, ensure_ascii=False), mock_url=mock.url, cwd=wdir)
        msgs = mock.by_method("sendMessage")
        text = msgs[0]["params"].get("text") if msgs else ""
        check("секрет замаскирован", "sk-abcdefgh" not in text and "redacted" in text, text[-140:])
    finally:
        env.cleanup()
        mock.stop()


# ---------- S8: install/uninstall + миграция ----------

def s8_uninstall_migration():
    section("S8: uninstall + миграция legacy")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        os.makedirs(env.devin_dir, exist_ok=True)
        env.run("install.py", mock_url=mock.url, timeout=60)
        r = env.run("uninstall.py", mock_url=mock.url, timeout=60)
        check("uninstall rc=0", r.returncode == 0, r.stderr[-150:] if r.returncode else "")
        cfg = env.devin_config()
        stop = cfg.get("hooks", {}).get("Stop", [])
        n = sum(1 for e in stop for h in e.get("hooks", []) if "notify.py" in h.get("command", ""))
        check("наши хуки сняты", n == 0)

        # миграция: legacy config рядом со скриптами → в user-data
        legacy = {"bot_token": "legacy-token", "chat_id": "42"}
        with open(os.path.join(env.repo, "config.json"), "w", encoding="utf-8") as f:
            json.dump(legacy, f)
        env.run("notify.py", input_text="{}", mock_url=mock.url)
        moved = env.app_config()
        check("legacy config мигрирован", moved.get("bot_token") == "legacy-token", moved)
        check("legacy файл убран из repo", not os.path.exists(os.path.join(env.repo, "config.json")))
    finally:
        env.cleanup()
        mock.stop()


# ---------- S9: устойчивость к сбою сети ----------

def s9_network_failure():
    section("S9: устойчивость к падению Telegram API")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа", wdir)
        env.write_app_config(base_config(mock))
        proc = env.spawn("watch.py", mock_url=mock.url)
        time.sleep(2)

        # сеть падает → финал не должен потеряться
        mock.failing = True
        env.add_final("alpha", "финал во время outage")
        time.sleep(4)
        check("при outage нет падения вотчера", proc.poll() is None)
        mock.failing = False
        ok = mock.wait_calls("sendMessage", 1, timeout=10)
        check("после восстановления уведомление дошло", ok)
    finally:
        env.cleanup()
        mock.stop()


# ---------- S10: регрессия антиспам-бага — retry при min_interval>0 ----------

def s10_antispam_retry():
    section("S10: антиспам не хоронит retry при сетевом сбое (min_interval=30)")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа", wdir)
        cfg = base_config(mock)
        cfg["min_interval_seconds"] = 30   # продакшн-значение, с ним баг и жил
        env.write_app_config(cfg)
        proc = env.spawn("watch.py", mock_url=mock.url)
        time.sleep(2)

        # сеть падает ДО прихода финала: первая попытка отправки провалится,
        # но retry после восстановления обязан доставить — старый код метил
        # антиспам до отправки и хоронил уведомление навсегда
        mock.failing = True
        env.add_final("alpha", "финал в outage с антиспамом", request_id="req-outage-1")
        time.sleep(4)   # несколько циклов с failed-отправкой точно прошли
        mock.failing = False
        # ждём именно УВЕДОМЛЕНИЕ (меню-хинт в sendMessage не считается)
        deadline = time.time() + 12
        while time.time() < deadline and not notif_texts(mock):
            time.sleep(0.3)
        texts = notif_texts(mock)
        check("retry после outage доставил при min_interval=30", bool(texts), texts[:1])

        # а дедуп всё ещё работает: та же нода с тем же request_id повторно
        # в базе (перезапись при гидратации) не должна дать второе уведомление
        mock.clear()
        count_before = len(notif_texts(mock))
        env.add_node("alpha", {
            "role": "assistant", "content": "финал в outage с антиспамом",
            "message_id": "m", "metadata": {"request_id": "req-outage-1", "finish_reason": "stop"},
        })
        time.sleep(4)
        check("повторной отправки нет", len(notif_texts(mock)) == count_before,
              notif_texts(mock)[:1])
    finally:
        env.cleanup()
        mock.stop()


# ---------- S11: стабильность cf_tog при перестройке списка ----------

def s11_cf_tog_stability():
    section("S11: cf_tog переключает нужный чат при перестановке списка")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа", wdir)
        env.add_session("beta", "Бета", wdir)
        env.add_final("alpha", "финал альфы", seconds_ago=10)
        env.write_app_config(base_config(mock))
        proc = env.spawn("watch.py", mock_url=mock.url)
        time.sleep(3)

        # панель чатов — из реальной клавиатуры берём callback_data Альфы
        mock.inject_message("/settings")
        mock.wait_calls("sendMessage", 1, timeout=8)
        time.sleep(1)
        mock.inject_callback("chats_panel")
        mock.wait_calls("editMessageText", 1, timeout=6)
        time.sleep(1)
        alpha_cb = None
        for c in mock.by_method("editMessageText") + mock.by_method("sendMessage"):
            kb = (c["params"].get("reply_markup") or {}).get("inline_keyboard") or []
            for row in kb:
                for btn in row:
                    if "Альфа" in (btn.get("text") or ""):
                        alpha_cb = btn.get("callback_data")
        check("callback Альфы найден в клавиатуре", alpha_cb and alpha_cb.startswith("cf_tog:"), alpha_cb)

        # перестройка: у Беты свежая активность — при индексной адресации
        # старый тап по строке Альфы переключил бы Бету
        env.add_final("beta", "финал беты посвежее", seconds_ago=0)
        time.sleep(3)

        mock.inject_callback(alpha_cb)
        deadline = time.time() + 8
        while time.time() < deadline:
            if env.app_config().get("chat_filter_list"):
                break
            time.sleep(0.2)
        lst = env.app_config().get("chat_filter_list") or []
        check("переключилась именно Альфа", "Альфа" in lst and "Бета" not in lst, lst)
    finally:
        env.cleanup()
        mock.stop()


# ---------- S12: fallback при недоступном сообщении панели ----------

def s12_edit_fallback():
    section("S12: тап по удалённой панели → новая панель вместо тишины")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа", wdir)
        env.write_app_config(base_config(mock))
        proc = env.spawn("watch.py", mock_url=mock.url)
        time.sleep(3)

        mock.inject_message("/settings")
        mock.wait_calls("sendMessage", 1, timeout=8)
        panel_mid = mock.last_sent_message_id()
        check("панель отправлена", panel_mid is not None)

        # пользователь удалил панель, а потом тапнул по ней (недоступное
        # сообщение): старый код молчал, теперь панель пересылается
        mock.delete_message(panel_mid)
        mock.clear()
        mock.inject_callback("mode_full", message_id=panel_mid)
        ok = mock.wait_calls("sendMessage", 1, timeout=8)
        texts = [m["params"].get("text") or "" for m in mock.by_method("sendMessage")]
        check("панель переслана заново", ok and any("Настройки" in t or "Settings" in t for t in texts), texts[:1])
    finally:
        env.cleanup()
        mock.stop()


# ---------- S13: install обновляет устаревшие timeout хуков ----------

def s13_install_refresh():
    section("S13: install освежает устаревшие команды/timeout хуков")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        # пресидим конфиг как после установки старой версии (timeout 15/5)
        os.makedirs(env.devin_dir, exist_ok=True)
        proj = env.repo.replace("\\", "/")
        old_cfg = {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command",
                                     "command": 'python "{0}/notify.py"'.format(proj),
                                     "timeout": 15}]},
                ],
                "SessionStart": [{"hooks": [{"type": "command",
                                             "command": 'python "{0}/ensure_watcher.py"'.format(proj),
                                             "timeout": 5}]},
                ],
            },
        }
        with open(os.path.join(env.devin_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump(old_cfg, f)

        r = env.run("install.py", mock_url=mock.url, timeout=60)
        check("install rc=0", r.returncode == 0, r.stderr[-200:] if r.returncode else "")
        cfg = env.devin_config()
        stop_hooks = [h for e in cfg["hooks"]["Stop"] for h in e["hooks"] if "notify.py" in h.get("command", "")]
        ss_hooks = [h for e in cfg["hooks"]["SessionStart"] for h in e["hooks"] if "ensure_watcher" in h.get("command", "")]
        check("Stop hook ровно один", len(stop_hooks) == 1, len(stop_hooks))
        check("timeout Stop обновлён до 60", bool(stop_hooks) and stop_hooks[0].get("timeout") == 60,
              stop_hooks[0].get("timeout") if stop_hooks else None)
        check("timeout SessionStart обновлён до 10", bool(ss_hooks) and ss_hooks[0].get("timeout") == 10,
              ss_hooks[0].get("timeout") if ss_hooks else None)
        check("команда обновлена на каскад", bool(stop_hooks) and "||" in stop_hooks[0].get("command", ""),
              (stop_hooks[0].get("command") or "")[:80] if stop_hooks else "")
    finally:
        env.cleanup()
        mock.stop()


# ---------- S14: битый config.json — деградация без потерь ----------

def s15_questions():
    section("S15: вопросы агента — перехват и ответы из Telegram")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("qsess", "Кью", wdir)
        cfg = base_config(mock)
        cfg["question_mode"] = "answer"
        cfg["question_wait_seconds"] = 25
        env.write_app_config(cfg)
        proc = env.spawn("watch.py", mock_url=mock.url)
        time.sleep(3)
        check("вотчер жив", proc.poll() is None)
        # heartbeat нужен хуку — появляется после первого цикла
        hb = os.path.join(env.appdata, "devin-telegram-notify", ".watch-heartbeat")
        deadline = time.time() + 8
        while time.time() < deadline and not os.path.exists(hb):
            time.sleep(0.3)
        check("heartbeat написан", os.path.exists(hb))

        questions_payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "ask_user_question",
            "session_id": "qsess",
            "tool_input": {"questions": [
                {"question": "Кофе или чай?", "header": "Напиток",
                 "options": [{"label": "Кофе", "description": "чёрный"},
                              {"label": "Чай", "description": "зелёный"}]},
                {"question": "С сахаром?", "header": "Детали",
                 "options": [{"label": "Да", "description": ""}, {"label": "Нет", "description": ""}]},
            ]},
        }

        def run_hook(payload):
            """Запуск question_hook.py как сделал бы Devin — процесс блокируется до ответа."""
            p = subprocess.Popen(
                [sys.executable, os.path.join(env.repo, "question_hook.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env.env(mock.url), cwd=env.repo,
            )
            p.stdin.write(json.dumps(payload).encode("utf-8"))
            p.stdin.close()
            return p

        # --- сценарий 1: полный answer-флоу, кнопка + free-text ---
        mock.clear()
        p = run_hook(questions_payload)
        deadline = time.time() + 10
        sent = None
        while time.time() < deadline:
            for m in mock.by_method("sendMessage"):
                if "Кофе или чай" in (m["params"].get("text") or ""):
                    sent = m["params"]
                    break
            if sent:
                break
            time.sleep(0.3)
        check("вопрос переслан в telegram", sent is not None)
        kb = (sent or {}).get("reply_markup") or {}
        cbs = [b["callback_data"] for row in kb.get("inline_keyboard", []) for b in row]
        check("кнопки вариантов есть", any(c.startswith("qa:") for c in cbs), cbs)
        check("хук ждёт ответа", p.poll() is None)

        coffee_cb = next((c for c in cbs if c.startswith("qa:") and c.endswith(":0:0")), None)
        if coffee_cb:
            mock.inject_callback(coffee_cb)
        deadline = time.time() + 8
        q2_shown = False
        while time.time() < deadline:
            ed = mock.by_method("editMessageText")
            if ed and "С сахаром" in (ed[-1]["params"].get("text") or ""):
                q2_shown = True
                break
            time.sleep(0.3)
        check("второй вопрос показан после первого ответа", q2_shown)

        # в клавиатуре второго вопроса должна быть кнопка «✏️ Ответить сообщением»
        ed = mock.by_method("editMessageText")
        kb2 = ((ed[-1]["params"].get("reply_markup") or {}) if ed else {})
        cbs2 = [b["callback_data"] for row in kb2.get("inline_keyboard", []) for b in row]
        qf_cb = next((c for c in cbs2 if c.startswith("qf:")), None)
        check("кнопка «ответить сообщением» есть", qf_cb is not None, cbs2)

        # регрессия UX: случайное сообщение БЕЗ армирования не должно проглатываться
        mock.inject_message("случайный текст не ответ")
        time.sleep(2.5)
        not_captured = p.poll() is None
        check("неармированный текст не проглатывается", not_captured)
        # и ни один edit не должен содержать этот текст как ответ — финализации нет
        finals = [m for m in mock.by_method("editMessageText")
                  if "переданы" in (m["params"].get("text") or "")]
        check("финализации не произошло", not finals)

        # тап по «✏️ Ответить сообщением» — армирование
        if qf_cb:
            mock.inject_callback(qf_cb)
        deadline = time.time() + 6
        armed = False
        while time.time() < deadline:
            ed = mock.by_method("editMessageText")
            if ed and "следующим сообщением" in (ed[-1]["params"].get("text") or ""):
                armed = True
                break
            time.sleep(0.3)
        check("армирование меняет подсказку", armed)
        # кнопка qf при армировании скрывается
        if ed:
            kb3 = (ed[-1]["params"].get("reply_markup") or {})
            cbs3 = [b["callback_data"] for row in kb3.get("inline_keyboard", []) for b in row]
            check("qf скрыта при армировании", not any(c.startswith("qf:") for c in cbs3), cbs3)

        # теперь free-text сообщение — принимается как ответ
        mock.inject_message("без сахара, спасибо")
        try:
            out, err = p.communicate(timeout=12)
        except subprocess.TimeoutExpired:
            p.kill()
            out, err = b"", b""
        out_s = (out or b"").decode("utf-8", "replace")
        check("хук завершился после ответов", p.poll() is not None)
        decision = None
        try:
            lines = [l for l in out_s.strip().splitlines() if l.strip()]
            decision = json.loads(lines[-1]) if lines else None
        except Exception:
            pass
        check("stdout — decision block", bool(decision) and decision.get("decision") == "block", out_s[:200])
        reason = (decision or {}).get("reason") or ""
        check("reason содержит Кофе", "Кофе" in reason, reason[:200])
        check("reason содержит free-text", "без сахара" in reason, reason[:200])
        check("reason запрещает переспрашивать", "переспрашив" in reason.lower())

        # финализированное сообщение — сводка ответов, а не голая плашка
        deadline = time.time() + 6
        summary = None
        while time.time() < deadline:
            for m in mock.by_method("editMessageText"):
                t = m["params"].get("text") or ""
                if "переданы" in t and "Кофе" in t:
                    summary = t
                    break
            if summary:
                break
            time.sleep(0.3)
        check("финал — сводка с ответами", bool(summary), (summary or "")[:150])
        if summary:
            check("сводка содержит free-text ответ", "без сахара" in summary, summary[:200])
            check("сводка содержит текст вопроса", "Кофе или чай" in summary, summary[:200])

        # --- сценарий 1.5: multi_select — тоглы + Готово ---
        mock.clear()
        ms_payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "ask_user_question",
            "session_id": "qsess",
            "tool_input": {"questions": [
                {"question": "Что добавить?", "header": "Ингредиенты", "multi_select": True,
                 "options": [{"label": "Молоко", "description": ""},
                              {"label": "Сахар", "description": ""},
                              {"label": "Корица", "description": ""}]},
            ]},
        }
        pms = run_hook(ms_payload)
        deadline = time.time() + 10
        qt_cbs = []
        while time.time() < deadline:
            for m in mock.by_method("sendMessage"):
                if "Что добавить" in (m["params"].get("text") or ""):
                    kb3 = (m["params"].get("reply_markup") or {})
                    qt_cbs = [b["callback_data"] for row in kb3.get("inline_keyboard", []) for b in row]
            if qt_cbs:
                break
            time.sleep(0.3)
        check("multi: кнопки-тоглы есть", any(c.startswith("qt:") for c in qt_cbs), qt_cbs)
        check("multi: кнопка Готово есть", any(c.startswith("qd:") for c in qt_cbs), qt_cbs)
        # тогаем Молоко (0) и Корица (2), затем Готово
        t0c = next((c for c in qt_cbs if c.endswith(":0:0")), None)
        t2c = next((c for c in qt_cbs if c.endswith(":0:2")), None)
        done = next((c for c in qt_cbs if c.startswith("qd:")), None)
        if t0c:
            mock.inject_callback(t0c)
            time.sleep(1.5)
        if t2c:
            mock.inject_callback(t2c)
            time.sleep(1.5)
        if done:
            mock.inject_callback(done)
        try:
            outms, _ = pms.communicate(timeout=12)
        except subprocess.TimeoutExpired:
            pms.kill()
            outms = b""
        outms_s = (outms or b"").decode("utf-8", "replace")
        check("multi: хук завершился", pms.poll() is not None)
        check("multi: Молоко в reason", "Молоко" in outms_s, outms_s[:150])
        check("multi: Корица в reason", "Корица" in outms_s, outms_s[:150])
        check("multi: Сахара нет в reason", "Сахар" not in outms_s, outms_s[:150])

        # --- сценарий 2: таймаут — хук отпускает в нативный UI ---
        p2 = run_hook(questions_payload)
        t0 = time.time()
        out2, _ = p2.communicate(timeout=40)
        waited = time.time() - t0
        check("таймаут: хук вышел сам", p2.poll() is not None)
        check("таймаут: ждал примерно wait_seconds", 20 < waited < 35, round(waited, 1))
        check("таймаут: stdout пуст (нет block)", not (out2 or b"").strip())

        # --- сценарий 3: «отвечу в приложении» — быстрый выход ---
        mock.clear()
        p3 = run_hook(questions_payload)
        deadline = time.time() + 8
        qn_cb = None
        while time.time() < deadline:
            for m in mock.by_method("sendMessage"):
                kb2 = (m["params"].get("reply_markup") or {})
                for row in kb2.get("inline_keyboard", []):
                    for b in row:
                        if b["callback_data"].startswith("qn:"):
                            qn_cb = b["callback_data"]
            if qn_cb:
                break
            time.sleep(0.3)
        if qn_cb:
            mock.inject_callback(qn_cb)
        out3, _ = p3.communicate(timeout=12)
        check("native: хук отпустил быстро", p3.poll() is not None)
        check("native: без block", not (out3 or b"").strip())

        # --- сценарий 4: notify-режим — хук не блокирует вообще ---
        cfg2 = env.app_config()
        cfg2["question_mode"] = "notify"
        env.write_app_config(cfg2)
        p4 = run_hook(questions_payload)
        out4, _ = p4.communicate(timeout=8)
        check("notify: мгновенный выход", p4.poll() is not None)
        check("notify: без block", not (out4 or b"").strip())
        deadline = time.time() + 8
        note_shown = False
        while time.time() < deadline:
            for m in mock.by_method("sendMessage"):
                if "это уведомление" in (m["params"].get("text") or ""):
                    note_shown = True
            if note_shown:
                break
            time.sleep(0.3)
        check("notify: текст-плашка в telegram", note_shown)

        # --- сценарий 4.5: pc mode — вопрос вообще не перехватывается ---
        mock.clear()
        cfg_pc = env.app_config()
        cfg_pc["mobile_mode"] = False
        env.write_app_config(cfg_pc)
        qdir = os.path.join(env.appdata, "devin-telegram-notify", "questions")
        qfiles_before = set(os.listdir(qdir)) if os.path.isdir(qdir) else set()
        t0 = time.time()
        p = run_hook(questions_payload)
        out, _ = p.communicate(timeout=10)
        dt = time.time() - t0
        qfiles_after = set(os.listdir(qdir)) if os.path.isdir(qdir) else set()
        check("pc mode: хук вышел мгновенно", dt < 6, "{:.1f}s".format(dt))
        check("pc mode: stdout пуст", not (out or b"").strip())
        check("pc mode: question-файл не создан", qfiles_after == qfiles_before, str(qfiles_after - qfiles_before))
        time.sleep(3)
        check("pc mode: в telegram ничего не ушло",
              not any("Кофе или чай" in (m["params"].get("text") or "") for m in mock.by_method("sendMessage")))
        cfg_pc["mobile_mode"] = True
        env.write_app_config(cfg_pc)

        # --- сценарий 5: мёртвый watcher — хук не держит вопрос ---
        cfg3 = env.app_config()
        cfg3["question_mode"] = "answer"
        env.write_app_config(cfg3)
        try:
            os.remove(hb)
        except OSError:
            pass
        p5 = run_hook(questions_payload)
        out5, _ = p5.communicate(timeout=8)
        check("dead watcher: мгновенный fallback", p5.poll() is not None and not (out5 or b"").strip())
    finally:
        env.cleanup()
        mock.stop()


def s14_corrupt_config():
    section("S14: битый config.json — процессы живы, токен не затирается")
    env = IsolatedEnv()
    mock = MockTelegram().start()
    try:
        env.create_db()
        wdir = os.path.join(env.root, "proj")
        os.makedirs(wdir, exist_ok=True)
        env.add_session("alpha", "Альфа", wdir)
        env.write_app_config(base_config(mock))

        # ломаем конфиг как неосторожная ручная правка
        cfg_path = os.path.join(env.user_data, "config.json")
        broken = open(cfg_path, encoding="utf-8").read()[:-5] + "траляля"
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(broken)

        # хук не падает и rc=0
        r = env.run("notify.py", input_text=json.dumps({"session_id": "alpha"}),
                    mock_url=mock.url, cwd=wdir)
        check("хук rc=0 при битом конфиге", r.returncode == 0, r.stderr[-150:])

        # вотчер жив при битом конфиге
        proc = env.spawn("watch.py", mock_url=mock.url)
        time.sleep(3)
        check("вотчер жив при битом конфиге", proc.poll() is None)

        # save_config_keys не затирает файл пустышкой — токен на месте
        sys.path.insert(0, env.repo)
        try:
            import subprocess as sp
            sp.run([sys.executable, "-c",
                    "import sys; sys.path.insert(0, {!r}); import notify; "
                    "notify.save_config_keys({{'answer_mode': 'full_text'}})".format(env.repo)],
                   env=env.env(mock.url), capture_output=True, timeout=15)
        finally:
            pass
        content = open(cfg_path, encoding="utf-8").read()
        check("токен не затёрт", "test-token" in content, content[:80])

        # чиним конфиг — всё оживает без рестарта
        env.write_app_config(base_config(mock))
        env.add_final("alpha", "финал после починки конфига")
        deadline = time.time() + 10
        while time.time() < deadline and not notif_texts(mock):
            time.sleep(0.3)
        check("после починки конфига уведомления пошли", bool(notif_texts(mock)))
    finally:
        env.cleanup()
        mock.stop()


# ---------- инфраструктура прогона ----------

def stop_live_daemon():
    if os.name != "nt":
        return
    subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
         "Where-Object { $_.CommandLine -match 'watch\\.py' } | "
         "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
        capture_output=True, timeout=20,
    )


def start_live_daemon():
    subprocess.Popen(
        [sys.executable, os.path.join(REPO, "ensure_watcher.py")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def main():
    print("devin-telegram-notify e2e suite")
    print("изолированная чистая машина, мок Telegram, фабричная sessions.db")
    stop_live_daemon()
    time.sleep(1)
    scenarios = [
        s1_install, s2_wizard_manual, s3_wizard_autocapture, s4_hook,
        s5_watcher, s6_panel, s7_modes, s8_uninstall_migration, s9_network_failure,
        s10_antispam_retry, s11_cf_tog_stability, s12_edit_fallback,
        s13_install_refresh, s15_questions, s14_corrupt_config,
    ]
    failed_scenarios = []
    for sc in scenarios:
        try:
            sc()
        except Exception as e:
            failed_scenarios.append(sc.__name__)
            print("  EXCEPTION in {}: {}".format(sc.__name__, e))
    start_live_daemon()

    print()
    print("=" * 40)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("итого: {}/{} проверок PASS".format(passed, total))
    fails = [(n, d) for n, ok, d in RESULTS if not ok]
    for n, d in fails:
        print("  FAIL: {} {}".format(n, ("— " + str(d)[:90]) if d else ""))
    if failed_scenarios:
        print("  упавшие сценарии:", ", ".join(failed_scenarios))
    return 1 if fails or failed_scenarios else 0


if __name__ == "__main__":
    sys.exit(main())
