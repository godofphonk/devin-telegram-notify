#!/usr/bin/env python3
"""Ловит chat_id из первого входящего сообщения боту и вписывает в config.json.

Запусти скрипт, затем напиши боту любое сообщение (например /start) в Telegram.
"""
import json
import os
import sys
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import notify  # noqa: E402

CONFIG_PATH = notify.CONFIG_PATH

WAIT_SECONDS = int(sys.argv[1]) if len(sys.argv) > 1 else 150


def main():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    token = cfg.get("bot_token", "")
    if not token:
        print("bot_token не заполнен в config.json")
        return 1

    deadline = time.time() + WAIT_SECONDS
    offset = None
    print("Ожидаю сообщение боту ({} сек)...".format(WAIT_SECONDS), flush=True)

    while time.time() < deadline:
        url = "https://api.telegram.org/bot{}/getUpdates?timeout=20".format(token)
        if offset is not None:
            url += "&offset={}".format(offset)
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            print("poll error: {}".format(e), flush=True)
            time.sleep(2)
            continue

        chat_id = None
        for upd in data.get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message") or upd.get("channel_post") or {}
            chat = msg.get("chat") or {}
            if chat.get("id"):
                chat_id = chat["id"]  # берём самый свежий чат в пачке

        if chat_id is not None:
            cfg["chat_id"] = str(chat_id)
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
            print("CHAT_ID={} записан в config.json".format(chat_id), flush=True)
            return 0

    print("Не дождался сообщения за {} сек".format(WAIT_SECONDS), flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main() or 0)
