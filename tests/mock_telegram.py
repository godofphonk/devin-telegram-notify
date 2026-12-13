#!/usr/bin/env python3
"""Мок Telegram Bot API для end-to-end тестов.

HTTP-сервер на 127.0.0.1, реализующий подмножество Bot API: getMe, sendMessage,
sendDocument (multipart), editMessageText, getUpdates (long-poll со скриптованной
очередью), answerCallbackQuery, setMyCommands. Каждый вызов записывается в
self.calls — тесты проверяют, что продукт отправил, не трогая настоящий Telegram.
Только stdlib.
"""
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MockTelegram:
    def __init__(self, host="127.0.0.1"):
        self.calls = []          # {"method", "params", "ts"} — все вызовы по порядку
        self.updates = []        # очередь апдейтов для getUpdates
        self.next_update_id = 1
        self.next_message_id = 100
        self.chat_id = "1337"
        self.failing = False     # True — «сеть упала»: соединения рвутся без ответа
        self.sent_msgs = {}      # message_id -> {"text", "markup"} — для семантики edit
        self.deleted = set()     # удалённые message_id
        self.lock = threading.Lock()
        self._srv = ThreadingHTTPServer((host, 0), self._handler())
        self._srv.daemon_threads = True
        # outage-симуляция рвёт соединения на стороне клиента — трейсы обрывов
        # в stderr не нужны, они проекция тестового сценария, а не сбой мока
        self._srv.handle_error = lambda *a, **k: None
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    # --- lifecycle ---

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._srv.shutdown()
        self._srv.server_close()

    @property
    def url(self):
        return "http://127.0.0.1:{}".format(self.port)

    # --- scripting api для тестов ---

    def inject_message(self, text, chat_id=None):
        """Пользователь написал боту сообщение (команда, текст reply-кнопки)."""
        with self.lock:
            self.updates.append({
                "update_id": self.next_update_id,
                "message": {
                    "message_id": self.next_message_id,
                    "chat": {"id": int(chat_id or self.chat_id)},
                    "text": text,
                },
            })
            self.next_update_id += 1
            self.next_message_id += 1

    def inject_callback(self, data, message_id=None, chat_id=None):
        """Пользователь нажал inline-кнопку с callback_data. Без явного
        message_id — последнее отправленное ботом сообщение (реалистично:
        пользователь тапает по существующей панели, а не по несуществующей)."""
        if message_id is None:
            message_id = self.last_sent_message_id() or 1
        with self.lock:
            self.updates.append({
                "update_id": self.next_update_id,
                "callback_query": {
                    "id": "cbq{}".format(self.next_update_id),
                    "data": data,
                    "message": {
                        "message_id": message_id,
                        "chat": {"id": int(chat_id or self.chat_id)},
                    },
                },
            })
            self.next_update_id += 1

    # --- assertions api ---

    def by_method(self, method):
        with self.lock:
            return [c for c in self.calls if c["method"] == method]

    def messages(self):
        """Все sendMessage (и editMessageText) с текстом и markup."""
        out = []
        for c in self.by_method("sendMessage") + self.by_method("editMessageText"):
            out.append(c["params"])
        return out

    def wait_calls(self, method, count=1, timeout=8):
        """Ждёт, пока метод не будет вызван count раз. True/False."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if len(self.by_method(method)) >= count:
                return True
            time.sleep(0.1)
        return False

    def clear(self):
        with self.lock:
            self.calls = []

    def delete_message(self, message_id):
        """Помечает сообщение удалённым (без вызова API — действие пользователя)."""
        with self.lock:
            self.deleted.add(message_id)

    def last_sent_message_id(self):
        with self.lock:
            return max(self.sent_msgs) if self.sent_msgs else None

    # --- http layer ---

    def _handler(self):
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                if mock.failing:
                    # имитация упавшей сети/API: рвём соединение без ответа
                    self.close_connection = True
                    return
                parts = self.path.split("/")
                method = parts[-1] if parts else ""
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                ctype = self.headers.get("Content-Type", "")
                if "multipart/form-data" in ctype:
                    params, files = parse_multipart(body, ctype)
                else:
                    params = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode("utf-8")).items()}
                    files = {}
                resp = mock._dispatch(method, params, files)
                status, payload = resp if isinstance(resp, tuple) else (200, resp)
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        return H

    def _record(self, method, params):
        with self.lock:
            self.calls.append({"method": method, "params": dict(params), "ts": time.time()})

    def _dispatch(self, method, params, files):
        if method == "getMe":
            return {"ok": True, "result": {"id": 42, "username": "mock_notify_bot", "is_bot": True}}
        if method == "sendMessage":
            markup = params.get("reply_markup")
            if isinstance(markup, str):
                try:
                    params["reply_markup"] = json.loads(markup)
                except Exception:
                    pass
            self._record(method, params)
            with self.lock:
                mid = self.next_message_id
                self.next_message_id += 1
                self.sent_msgs[mid] = {
                    "text": params.get("text") or "",
                    "markup": params.get("reply_markup"),
                }
            return {"ok": True, "result": {"message_id": mid}}
        if method == "editMessageText":
            markup = params.get("reply_markup")
            if isinstance(markup, str):
                try:
                    params["reply_markup"] = json.loads(markup)
                except Exception:
                    pass
            self._record(method, params)
            mid = int(params.get("message_id", 0))
            with self.lock:
                cur = self.sent_msgs.get(mid)
                is_deleted = mid in self.deleted
            if cur is None or is_deleted:
                # как настоящий Telegram: HTTP 400 с description в теле
                return (400, {"ok": False, "error_code": 400,
                              "description": "Bad Request: message to edit not found"})
            new_text = params.get("text") or ""
            new_markup = params.get("reply_markup")
            if new_text == cur["text"] and new_markup == cur["markup"]:
                return (400, {"ok": False, "error_code": 400,
                              "description": "Bad Request: message is not modified: specified new message content and reply markup are exactly the same as a current content and reply markup of the message"})
            with self.lock:
                self.sent_msgs[mid] = {"text": new_text, "markup": new_markup}
            return {"ok": True, "result": {"message_id": mid}}
        if method == "deleteMessage":
            self._record(method, params)
            with self.lock:
                self.deleted.add(int(params.get("message_id", 0)))
            return {"ok": True, "result": True}
        if method == "sendDocument":
            for field, doc in files.items():
                params["document_filename"] = doc["filename"]
                params["document_content"] = doc["content"].decode("utf-8", "replace")
            self._record(method, params)
            return {"ok": True, "result": {"message_id": 0}}
        if method == "getUpdates":
            offset = int(params.get("offset") or 0)
            timeout = min(int(params.get("timeout") or 0), 5)  # кепим long-poll для скорости тестов
            deadline = time.time() + timeout
            while True:
                with self.lock:
                    ready = [u for u in self.updates if u["update_id"] >= offset]
                if ready or time.time() >= deadline:
                    return {"ok": True, "result": ready}
                time.sleep(0.1)
        if method in ("answerCallbackQuery", "setMyCommands"):
            self._record(method, params)
            return {"ok": True, "result": True}
        self._record(method, params)
        return {"ok": True, "result": {}}


def parse_multipart(body, ctype):
    """Минимальный разбор multipart/form-data: params + files{field: {filename, content}}."""
    boundary = None
    for part in ctype.split(";"):
        part = part.strip()
        if part.startswith("boundary="):
            boundary = part.split("=", 1)[1]
    params, files = {}, {}
    if not boundary:
        return params, files
    delim = ("--" + boundary).encode()
    for chunk in body.split(delim):
        chunk = chunk.strip(b"\r\n")
        if not chunk or chunk == b"--":
            continue
        head, _, content = chunk.partition(b"\r\n\r\n")
        if not content:
            continue
        content = content.rstrip(b"\r\n")
        headers = head.decode("utf-8", "replace")
        name = ""
        filename = None
        for piece in headers.split(";"):
            piece = piece.strip()
            if piece.startswith('name="'):
                name = piece.split('"')[1]
            elif piece.startswith('filename="'):
                filename = piece.split('"')[1]
        if filename:
            files[name] = {"filename": filename, "content": content}
        elif name:
            params[name] = content.decode("utf-8", "replace")
    return params, files


if __name__ == "__main__":
    # smoke: сервер поднимается и отвечает на getMe
    import urllib.request
    m = MockTelegram().start()
    r = urllib.request.urlopen(
        urllib.request.Request(m.url + "/bottok/getMe", data=b""), timeout=5
    )
    print(json.loads(r.read())["result"]["username"], "ok on", m.url)
    m.stop()
