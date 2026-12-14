#!/usr/bin/env python3
"""E2E-тесты чат-управления (chat_control + acp_bridge + chatdb).

Полный путь как у пользователя: изолированная машина, мок Telegram, фейковый
`devin acp` (tests/fake_acp.py), настоящий watcher. Промпт идёт через ACP,
финал пишется в sessions.db, уведомление приходит штатным конвейером —
проверяется интеграция всех трёх подсистем сразу.

Запуск: python tests/run_chatcontrol_e2e.py
Останавливает живого демона на время прогона (глобальный mutex).
"""
import json
import os
import subprocess
import sys
import time

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import IsolatedEnv, REPO  # noqa: E402
from mock_telegram import MockTelegram  # noqa: E402

RESULTS = []

FAKE_ACP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_acp.py")


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print("  {} {}".format("PASS" if cond else "FAIL", name)
          + (" — " + str(detail)[:140] if detail and not cond else ""))


def section(title):
    print()
    print("== {} ==".format(title))


def base_config(mock, env):
    return {
        "bot_token": "test-token",
        "chat_id": mock.chat_id,
        "message_lang": "ru",
        "answer_mode": "preview",
        "min_interval_seconds": 0,
        "watch_interval_seconds": 1,
        "watch_quiet_seconds": 1,
        "devin_cmd": [sys.executable, FAKE_ACP],
    }


def find_cb(mock, needle, since=0):
    """callback_data первой кнопки, чей текст содержит needle (новейшие сообщения
    первыми). since — не искать в сообщениях старше этого message_id."""
    best = None
    for mid, rec in sorted(mock.sent_msgs.items(), reverse=True):
        if mid <= since:
            continue
        mk = rec.get("markup") or {}
        for row in (mk.get("inline_keyboard") or []):
            for b in row:
                if needle in (b.get("text") or ""):
                    return mid, b.get("callback_data")
    return best or (None, None)


def all_texts(mock):
    return [m["params"].get("text") or "" for m in mock.by_method("sendMessage")] + \
           [m["params"].get("text") or "" for m in mock.by_method("editMessageText")]


def wait_text(mock, needle, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for t in all_texts(mock):
            if needle in t:
                return t
        time.sleep(0.3)
    return None


def wait_button(mock, needle, timeout=15, since=0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        mid, cb = find_cb(mock, needle, since=since)
        if cb:
            return mid, cb
        time.sleep(0.3)
    return None, None


def audit_lines(env):
    p = os.path.join(env.user_data, "audit.jsonl")
    try:
        with open(p, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except Exception:
        return []


def fixture_env(scenario="normal"):
    """Изолированная среда с двумя проектами и историей."""
    env = IsolatedEnv()
    env.create_db()
    env.add_session("alpha-1", "alpha-task", "C:/proj/alpha")
    env.add_node("alpha-1", {"role": "user", "content": "old-entry-marker: начальная задача",
                             "metadata": {"is_user_input": True}}, seconds_ago=3000)
    for i in range(14):
        env.add_final("alpha-1", "Промежуточный ответ номер {}.".format(i), seconds_ago=2900 - i * 100)
    env.add_node("alpha-1", {"role": "user", "content": "последний вопрос пользователя",
                             "metadata": {"is_user_input": True}}, seconds_ago=400)
    env.add_final("alpha-1", "Последний ответ агента в alpha-task.", seconds_ago=300)
    env.add_session("beta-1", "beta-task", "C:/proj/beta")
    env.add_node("beta-1", {"role": "user", "content": "задача для beta",
                            "metadata": {"is_user_input": True}}, seconds_ago=200)
    env.add_final("beta-1", "Ответ в beta-task.", seconds_ago=100)
    env.add_session("hidden-1", "Output a summary hidden", "C:/proj/alpha", hidden=1)
    return env


def spawn_watcher(env, mock, scenario):
    os.environ["FAKE_ACP_SCENARIO"] = scenario
    os.environ["FAKE_ACP_DELAY"] = "0.3"
    return env.spawn("watch.py", mock_url=mock.url)


def stop_watcher(proc):
    try:
        proc.kill()
    except Exception:
        pass
    time.sleep(0.5)


# ---------- сценарий 1: навигация + compose + prompt + paging + lockdown ----------

def s1_main_flow():
    section("CC1: навигация, история, compose→prompt→уведомление, paging, lockdown")
    env = fixture_env()
    mock = MockTelegram().start()
    proc = None
    try:
        cfg = base_config(mock, env)
        env.write_app_config(cfg)
        proc = spawn_watcher(env, mock, "normal")
        time.sleep(2)

        # --- открытие панели чатов кнопкой меню ---
        before = mock.last_sent_message_id() or 0
        mock.inject_message("💬 Чаты")
        mid, cb = wait_button(mock, "📁", timeout=10)
        check("кнопка «💬 Чаты» открывает панель папок", cb is not None)
        # названия папок — в тексте кнопок, не сообщения (панель компактная)
        _, cb_alpha = find_cb(mock, "alpha")
        check("в панели есть папка alpha", cb_alpha is not None)
        check("скрытая служебная сессия не видна",
              find_cb(mock, "hidden")[1] is None
              and not any("hidden" in t for t in all_texts(mock)))

        # --- вход в папку alpha (тапаем именно кнопку alpha — порядок папок
        # зависит от свежести активности и не гарантирован) ---
        if cb_alpha:
            mock.inject_callback(cb_alpha, message_id=mid)
            mid2, cb2 = wait_button(mock, "alpha-task", timeout=10)
            check("в папке виден чат alpha-task со статусом", cb2 is not None)
        else:
            mid2, cb2 = None, None

        # --- открытие чата: история + панель управления ---
        if cb2:
            mock.inject_callback(cb2, message_id=mid2)
            t = wait_text(mock, "Последний ответ агента", timeout=10)
            check("история чата рендерится из базы", t is not None)
            check("в истории видно сообщение пользователя",
                  wait_text(mock, "последний вопрос пользователя", timeout=5) is not None)
            mid3, cb3 = wait_button(mock, "✍️", timeout=8)
            check("панель чата с кнопкой «Написать»", cb3 is not None)
        else:
            mid3, cb3 = None, None

        # --- paging: «Раньше» показывает старые записи ---
        if cb3:
            _, cb_more = find_cb(mock, "Раньше")
            check("кнопка «Раньше» есть", cb_more is not None)
            if cb_more:
                mock.inject_callback(cb_more, message_id=mid3)
                t = wait_text(mock, "Промежуточный ответ номер", timeout=8)
                check("paging показывает более старую историю", t is not None)

        # --- compose: arm → текст уходит в Devin ---
        if cb3:
            mock.inject_callback(cb3, message_id=mid3)
            time.sleep(1)
            mock.inject_message("сделай тестовую задачу")
            t = wait_text(mock, "Отправлено", timeout=12)
            check("compose: сообщение принято и отправлено в сессию", t is not None)
            time.sleep(1)
            acts = [a["action"] for a in audit_lines(env)]
            check("audit: prompt_send записан", "prompt_send" in acts, acts)

        # --- полный цикл: финал в базе → штатное уведомление watcher'а ---
        t = wait_text(mock, "завершил работу", timeout=25)
        check("уведомление о завершении пришло штатным конвейером", t is not None)
        if t:
            check("в уведомлении превью ответа агента", "Готово: задача выполнена" in t, t[:200])
            # кнопка «Открыть чат» в уведомлении — deep link в чат-управление
            mid_open, cb_open = find_cb(mock, "Открыть чат")
            check("в уведомлении есть кнопка «Открыть чат»", cb_open is not None)
            if cb_open:
                mock.inject_callback(cb_open, message_id=mid_open)
                t2 = wait_text(mock, "alpha-task", timeout=10)
                check("кнопка ведёт в чат сессии", t2 is not None)

        # --- lockdown: управление блокируется ---
        mock.inject_message("/lockdown")
        t = wait_text(mock, "заблокировано", timeout=8)
        check("/lockdown подтверждается", t is not None)
        lock_file = os.path.join(env.user_data, ".control-lockdown")
        check("lockdown-файл создан", os.path.exists(lock_file))
        n_before = len(mock.by_method("sendMessage"))
        if cb3:
            mock.inject_callback(cb3, message_id=mid3)
            time.sleep(2)
            mock.inject_message("этот текст не должен уйти")
            time.sleep(2)
            acts = [a["action"] for a in audit_lines(env)]
            n_prompts = acts.count("compose_capture")
            check("в lockdown compose не срабатывает", n_prompts == 1, acts)
        # локальная разблокировка — удалением файла
        try:
            os.remove(lock_file)
        except OSError:
            pass
    finally:
        stop_watcher(proc)
        mock.stop()
        env.cleanup()


# ---------- сценарий 2: permissions ----------

def s2_permissions():
    section("CC2: permission request → кнопки → ответ → завершение")
    env = fixture_env()
    mock = MockTelegram().start()
    proc = None
    try:
        env.write_app_config(base_config(mock, env))
        proc = spawn_watcher(env, mock, "permission")
        time.sleep(2)

        mock.inject_message("💬 Чаты")
        mid, cb = wait_button(mock, "alpha", timeout=10)
        mock.inject_callback(cb, message_id=mid)
        mid, cb = wait_button(mock, "alpha-task", timeout=10)
        mock.inject_callback(cb, message_id=mid)
        mid, cb = wait_button(mock, "✍️", timeout=10)
        mock.inject_callback(cb, message_id=mid)
        time.sleep(1)
        mock.inject_message("запусти команду")
        # ждём карточку разрешения с точной командой
        t = wait_text(mock, "просит разрешение", timeout=15)
        check("permission-карточка пришла", t is not None)
        check("в карточке видна команда", t and "echo hello" in t, (t or "")[:200])
        mid, cb_allow = wait_button(mock, "Allow once", timeout=8)
        check("кнопка Allow once есть", cb_allow is not None)
        if cb_allow:
            mock.inject_callback(cb_allow, message_id=mid)
            time.sleep(1)
            acts = [a["action"] for a in audit_lines(env)]
            check("audit: permission_answer записан", "permission_answer" in acts, acts)
            t = wait_text(mock, "завершил работу", timeout=20)
            check("после allow промпт завершился и пришло уведомление", t is not None)
        # reject-ветка: второй промпт, отклоняем
        _, cbw = wait_button(mock, "✍️", timeout=8)
        if cbw:
            mock.inject_callback(cbw)
            time.sleep(1)
            mock.inject_message("ещё одна команда")
            wait_text(mock, "просит разрешение", timeout=15)
            mid, cb_rej = wait_button(mock, "Отклонить", timeout=8)
            check("кнопка отклонения есть", cb_rej is not None)
            if cb_rej:
                mock.inject_callback(cb_rej, message_id=mid)
                t = wait_text(mock, "не была разрешена", timeout=15)
                check("reject доходит до агента (финал с отказом)", t is not None)
    finally:
        stop_watcher(proc)
        mock.stop()
        env.cleanup()


# ---------- сценарий 3: cancel ----------

def s3_cancel():
    section("CC3: стоп активного промпта")
    env = fixture_env()
    mock = MockTelegram().start()
    proc = None
    try:
        env.write_app_config(base_config(mock, env))
        proc = spawn_watcher(env, mock, "long")
        time.sleep(2)

        mock.inject_message("💬 Чаты")
        mid, cb = wait_button(mock, "alpha", timeout=10)
        mock.inject_callback(cb, message_id=mid)
        mid, cb = wait_button(mock, "alpha-task", timeout=10)
        mock.inject_callback(cb, message_id=mid)
        mid, cb = wait_button(mock, "✍️", timeout=10)
        mock.inject_callback(cb, message_id=mid)
        time.sleep(1)
        mock.inject_message("долгая работа")
        t = wait_text(mock, "Отправлено", timeout=12)
        check("долгий промпт отправлен", t is not None)

        # панель обновляется live-событиями — в ней появляется кнопка «⏹ Стоп»
        mid, cb_stop = wait_button(mock, "⏹", timeout=15)
        check("кнопка стоп появляется при активном промпте", cb_stop is not None)
        if cb_stop:
            mock.inject_callback(cb_stop, message_id=mid)
            time.sleep(3)
            acts = [a["action"] for a in audit_lines(env)]
            check("audit: cancel записан", "cancel" in acts, acts)
            # отменённый промпт не пишет финал — уведомления быть не должно
            time.sleep(6)
            notifs = [t for t in all_texts(mock) if "завершил работу" in t]
            check("отменённый промпт не порождает уведомление о завершении",
                  not notifs, notifs[:1])
    finally:
        stop_watcher(proc)
        mock.stop()
        env.cleanup()


# ---------- сценарий 4: новый чат ----------

def s4_new_chat():
    section("CC4: создание нового чата из папки")
    env = fixture_env()
    mock = MockTelegram().start()
    proc = None
    try:
        env.write_app_config(base_config(mock, env))
        proc = spawn_watcher(env, mock, "normal")
        time.sleep(2)

        mock.inject_message("💬 Чаты")
        mid, cb = wait_button(mock, "📁", timeout=10)
        mock.inject_callback(cb, message_id=mid)
        mid, cb_new = wait_button(mock, "Новый чат", timeout=10)
        check("кнопка нового чата есть", cb_new is not None)
        if cb_new:
            mock.inject_callback(cb_new, message_id=mid)
            t = wait_text(mock, "Новый чат создан", timeout=12)
            check("чат создаётся через session/new", t is not None)
            acts = [a["action"] for a in audit_lines(env)]
            check("audit: new_session записан", "new_session" in acts, acts)
            # compose сразу armed — сообщение уйдёт в НОВУЮ сессию
            time.sleep(1)
            mock.inject_message("первое задание")
            t = wait_text(mock, "Отправлено", timeout=12)
            check("первый промпт в новый чат уходит", t is not None)
            news = [a for a in audit_lines(env) if a["action"] == "compose_capture"]
            newsid = [a for a in audit_lines(env) if a["action"] == "new_session"]
            if news and newsid:
                check("compose ушёл именно в новую сессию",
                      news[-1].get("session") == newsid[-1].get("session"),
                      (news[-1:], newsid[-1:]))
    finally:
        stop_watcher(proc)
        mock.stop()
        env.cleanup()


# ---------- сценарий 5: пагинация списка чатов ----------

def s5_paging():
    section("CC5: пагинация чатов в большой папке")
    env = fixture_env()
    # 15 чатов в одной папке — больше лимита панели (12)
    for i in range(15):
        env.add_session("big-{:02d}".format(i), "big-chat-{:02d}".format(i), "C:/proj/big")
    mock = MockTelegram().start()
    proc = None
    try:
        env.write_app_config(base_config(mock, env))
        proc = spawn_watcher(env, mock, "normal")
        time.sleep(2)

        mock.inject_message("💬 Чаты")
        mid, cb = wait_button(mock, "big", timeout=10)
        check("папка big видна", cb is not None)
        if not cb:
            return
        mock.inject_callback(cb, message_id=mid)
        mid, cb_next = wait_button(mock, "Старше", timeout=10)
        check("кнопка «Старше» есть при 15 чатах", cb_next is not None)
        # на первой странице — самые свежие 12, big-chat-14 не виден
        _, cb14 = find_cb(mock, "big-chat-14")
        check("15-й чат не влезает на первую страницу", cb14 is None)
        if cb_next:
            mock.inject_callback(cb_next, message_id=mid)
            mid, cb14b = wait_button(mock, "big-chat-14", timeout=10)
            check("на второй странице старшие чаты видны", cb14b is not None)
            _, cb_back = find_cb(mock, "Новее")
            check("кнопка «Новее» для возврата есть", cb_back is not None)
    finally:
        stop_watcher(proc)
        mock.stop()
        env.cleanup()


# ---------- сценарий 6: дедупликация гидратационных копий (юнит-логика) ----------

def s6_dedup():
    """Daemon переписывает контекст хода новыми нодами: одно сообщение живёт
    в нескольких копиях с одним request_id. Реальный кейс из живой базы:
    пользователь видел «test» x4 и «okay» x2. Проверяем чистую логику."""
    section("CC6: дедупликация hydration-копий в render_entries")
    sys.path.insert(0, REPO)
    import chatdb
    import json as _json

    def node(nid, role, key, text):
        cm = {"role": role, "content": text}
        if key:
            cm["metadata"] = {"request_id": key}
        return {"node_id": nid, "parent": nid - 1, "raw": _json.dumps(cm), "ts": 100 + nid}

    nodes = [
        # пользователь отправил «test» один раз — но в таблице 4 копии от гидратаций
        node(2, "user", "aaaa1111", "test"),
        node(9, "user", "aaaa1111", "test"),
        node(16, "user", "aaaa1111", "test"),
        node(24, "user", "aaaa1111", "test"),
        # второе сообщение пользователя — одно
        node(31, "user", "bbbb2222", "test conversation just reply okay"),
        # финал ассистента — две копии (стриминговый артефакт записи)
        node(32, "assistant", "cccc3333", "okay"),
        node(33, "assistant", "cccc3333", "okay"),
    ]
    entries = chatdb.render_entries(nodes)
    texts = [e["text"] for e in entries]
    check("ровно 3 записи после дедупа", len(entries) == 3)
    check("«test» один раз", texts.count("test") == 1)
    check("«okay» один раз, не склеен с копией", texts.count("okay") == 1)
    check("порядок хронологический", texts == ["test", "test conversation just reply okay", "okay"])

    # два РАЗНЫХ ответа ассистента подряд не должны схлопываться дедупом
    nodes2 = [
        node(1, "user", "u1", "вопрос"),
        node(2, "assistant", "a1", "первая часть"),
        node(3, "assistant", "a2", "вторая часть"),
    ]
    entries2 = chatdb.render_entries(nodes2)
    check("разные ключи ассистента склеиваются в одно сообщение",
          len(entries2) == 2 and "первая часть" in entries2[-1]["text"] and "вторая часть" in entries2[-1]["text"])

    # сообщения без ключей не теряются
    nodes3 = [node(1, "user", "", "без ключа один"), node(2, "user", "", "без ключа два")]
    entries3 = chatdb.render_entries(nodes3)
    check("безключевые сообщения не дедупятся", len(entries3) == 2)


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
    print("chat-control e2e suite")
    print("изолированная машина, мок Telegram, fake acp")
    stop_live_daemon()
    time.sleep(1)
    scenarios = [s1_main_flow, s2_permissions, s3_cancel, s4_new_chat, s5_paging, s6_dedup]
    failed = []
    for sc in scenarios:
        try:
            sc()
        except Exception as e:
            failed.append(sc.__name__)
            print("  EXCEPTION in {}: {}".format(sc.__name__, e))
    start_live_daemon()

    print()
    print("=" * 40)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("итого: {}/{} проверок PASS".format(passed, total))
    fails = [(n, d) for n, ok, d in RESULTS if not ok]
    for n, d in fails:
        print("  FAIL: {} {}".format(n, ("— " + str(d)[:120]) if d else ""))
    if failed:
        print("  упавшие сценарии:", ", ".join(failed))
    return 1 if fails or failed else 0


if __name__ == "__main__":
    sys.exit(main())
