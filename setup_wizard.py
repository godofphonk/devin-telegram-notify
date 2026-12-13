#!/usr/bin/env python3
"""Интерактивная настройка devin-telegram-notify: токен бота и chat_id.

Токен и chat_id — единственное, что нельзя автоматизировать установщиком.
Всё остальное (режимы, формат, маскировка) потом переключается прямо
в Telegram кнопкой ⚙️ или командой /settings.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import notify  # noqa: E402


def input_keep(prompt, current):
    """input с сохранением текущего значения при пустом вводе."""
    if current:
        print("{} [оставить текущий — Enter]".format(prompt))
    else:
        print(prompt)
    try:
        v = input("> ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return current
    return v or current


def check_token(token):
    """Проверяет токен через getMe. Возвращает (ok, username)."""
    resp = notify.api_call({"bot_token": token}, "getMe", timeout=10)
    if resp and resp.get("ok"):
        return True, (resp.get("result") or {}).get("username") or "?"
    return False, None


def detect_chat_id(token, wait_seconds=120):
    """Ждёт любое сообщение боту и забирает chat_id автора."""
    deadline = time.time() + wait_seconds
    offset = None
    print("Напиши боту любое сообщение в Telegram (жду {} сек)...".format(wait_seconds))
    while time.time() < deadline:
        params = {"timeout": 20}
        if offset is not None:
            params["offset"] = offset
        resp = notify.api_call({"bot_token": token}, "getUpdates", params, timeout=30)
        if not resp or not resp.get("ok"):
            time.sleep(2)
            continue
        for upd in resp.get("result") or []:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or upd.get("channel_post") or {}
            chat = msg.get("chat") or {}
            if chat.get("id"):
                return str(chat["id"])
    return None


def main():
    print("devin-telegram-notify setup wizard")
    print("==================================")
    print("config: {}".format(notify.CONFIG_PATH))
    print()

    cfg = notify.load_config()

    # --- bot token ---
    cur_token = cfg.get("bot_token", "")
    if cur_token:
        masked = cur_token[:6] + "..." + cur_token[-4:]
        print("Текущий токен: {}".format(masked))
    print("Вставь токен бота от @BotFather" + (" или Enter чтобы оставить:" if cur_token else ":"))
    try:
        token = input("> ").strip() or cur_token
    except (EOFError, KeyboardInterrupt):
        print("\nотменено")
        return 1
    if not token:
        print("без токена продолжить нельзя")
        return 1

    ok, username = check_token(token)
    if not ok:
        print("Токен не прошёл проверку getMe — проверь правильность.")
        return 1
    print("бот проверен: @{}".format(username))
    cfg["bot_token"] = token

    # --- chat_id ---
    cur_chat = cfg.get("chat_id", "")
    if cur_chat:
        print("Текущий chat_id: {}".format(cur_chat))
    print()
    print("chat_id — это твой личный id в Telegram (узнать: @userinfobot).")
    print("  [1] определить автоматически — напиши боту любое сообщение")
    print("  [2] ввести вручную")
    if cur_chat:
        print("  [Enter] оставить текущий")
    try:
        choice = input("> ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nотменено")
        return 1

    chat_id = cur_chat
    if choice == "1":
        chat_id = detect_chat_id(token) or chat_id
        if chat_id and chat_id != cur_chat:
            print("пойман chat_id: {}".format(chat_id))
        elif not chat_id:
            print("не дождался сообщения")
    elif choice == "2":
        chat_id = input_keep("Введи chat_id:", cur_chat)

    if not chat_id:
        print("без chat_id продолжить нельзя")
        return 1
    cfg["chat_id"] = str(chat_id)

    # язык по умолчанию для новых установок — не спрашиваем, переключается в панели
    os.makedirs(notify.DATA_DIR, exist_ok=True)
    tmp = notify.CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, notify.CONFIG_PATH)
    print("config saved: {}".format(notify.CONFIG_PATH))

    # --- тест ---
    print()
    print("Шлю тестовое уведомление...")
    if notify.send_notification(cfg, "setup wizard", os.getcwd(), "Настройка завершена — уведомления работают."):
        print("OK — проверь Telegram. Настройки: кнопка ⚙️ или /settings в чате с ботом.")
    else:
        print("отправка не удалась — смотри лог: {}".format(notify.LOG_PATH))
        return 1
    return 0


if __name__ == "__main__":
    notify.setup_console()
    try:
        sys.exit(main() or 0)
    except Exception as e:
        print("wizard error: {}".format(e))
        sys.exit(1)
