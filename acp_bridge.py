#!/usr/bin/env python3
"""ACP-мост к Devin: persistent-процесс `devin acp --process-model daemon`.

Один экземпляр AcpBridge на процесс watcher'а. Протокол — newline-delimited
JSON-RPC поверх stdio. Модель concurrency:

- stdin защищён write-lock'ом, писать можно из любых потоков;
- reader-поток разбирает строки и раскладывает: ответы — в future'ы по id,
  session/update — в подписчиков сессий, входящие запросы (с id) — в обработчики;
- session/prompt может выполняться минутами — методы возвращают RpcFuture,
  а сетевые/долгие операции вызывающий крутит в своих потоках;
- если acp-процесс умер, все pending-запросы завершаются ошибкой, при следующем
  обращении поднимается новый процесс (сессии в daemon не зависят от relay).

Никаких решений о UI здесь нет — только транспорт и демультиплексирование.
Только stdlib.
"""
import json
import os
import subprocess
import threading
import time

PROTOCOL_VERSION = 1

# сколько ждём initialize/handshake и обычные запросы
RPC_TIMEOUT = 30
# session/load большой сессии с прогретым daemon — секунды, но первый прогрев
# MCP в холодном daemon занимал до ~20 с; берём с запасом
LOAD_TIMEOUT = 120
# повторный запуск процесса после смерти — не чаще, чем раз в N секунд,
# иначе при системной поломке бинарника получим busy-loop перезапусков
RESTART_MIN_INTERVAL = 5


def default_devin_exe():
    """Стандартный путь devin.exe Desktop-установки на Windows + fallbacks."""
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or ""
        cand = os.path.join(
            local, "Programs", "Devin", "resources", "app", "extensions",
            "windsurf", "devin", "bin", "devin.exe",
        )
        if os.path.exists(cand):
            return cand
        return "devin.exe"
    return "devin"


class RpcFuture:
    """Минимальный future: результат/ошибка + done-колбэки."""

    def __init__(self):
        self._ev = threading.Event()
        self._result = None
        self._error = None
        self._callbacks = []
        self._lock = threading.Lock()

    def set_result(self, value):
        with self._lock:
            if self._ev.is_set():
                return
            self._result = value
            self._ev.set()
            cbs = list(self._callbacks)
        for cb in cbs:
            try:
                cb(self)
            except Exception:
                pass

    def set_error(self, err):
        with self._lock:
            if self._ev.is_set():
                return
            self._error = err
            self._ev.set()
            cbs = list(self._callbacks)
        for cb in cbs:
            try:
                cb(self)
            except Exception:
                pass

    def add_done_callback(self, cb):
        with self._lock:
            if self._ev.is_set():
                run = True
            else:
                self._callbacks.append(cb)
                run = False
        if run:
            try:
                cb(self)
            except Exception:
                pass

    def done(self):
        return self._ev.is_set()

    def result(self, timeout=None):
        if not self._ev.wait(timeout):
            raise TimeoutError("rpc future timeout")
        if self._error is not None:
            raise self._error
        return self._result

    @property
    def error(self):
        return self._error


class AcpError(Exception):
    """JSON-RPC ошибка от агента. data сохраняется — там errorKind/retryable."""

    def __init__(self, message, code=None, data=None):
        super().__init__(message)
        self.code = code
        self.data = data or {}

    @property
    def error_kind(self):
        return (self.data or {}).get("cognition.ai/errorKind") or ""

    @property
    def retryable(self):
        return bool((self.data or {}).get("cognition.ai/retryable"))


class AcpBridge:
    """Persistent ACP-клиент поверх `devin acp`.

    on_permission(req_id, session_id, params) — входящий session/request_permission;
    ответить обязательно через respond(req_id, outcome) (или просто не отвечать —
    тогда агент ждёт). on_notify(session_id, update) — каждый session/update.
    Оба колбэка вызываются из reader-потока: блокировать его нельзя,
    тяжёлое перекладывать в свои потоки.
    """

    def __init__(self, exe=None, log=None, on_permission=None, on_notify=None,
                 spawn=None):
        self.exe = exe or default_devin_exe()
        self.log = log or (lambda msg: None)
        self.on_permission = on_permission
        self.on_notify = on_notify
        # точка подмены транспорта для тестов: spawn(argv) -> process-like.
        # CREATE_NO_WINDOW обязателен: watcher живёт в pythonw без консоли,
        # и без флага каждый spawn devin.exe (консольного приложения) создаёт
        # ВИДИМОЕ окно консоли на рабочем столе пользователя.
        self._spawn = spawn or (lambda argv: subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))
        self._proc = None
        self._proc_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 1
        self._pending = {}          # id -> RpcFuture
        self._pending_lock = threading.Lock()
        self._session_listeners = {}  # sid -> [callable(update)]
        self._listeners_lock = threading.Lock()
        self._initialized = False
        self._agent_caps = {}
        self._last_spawn_attempt = 0.0
        self._reader_thread = None

    # ---------- процесс ----------

    def _prestart_daemon(self):
        """Идемпотентный `devin daemon start` ПЕРЕД запуском relay — скрыто.

        Зачем: relay при отсутствии daemon поднимает его сам, но тогда
        daemon — внук процесса без консоли и получает ВИДИМОЕ консольное
        окно на рабочем столе. Если daemon уже запущен (нашим скрытым
        вызовом), relay просто подключается к существующему, и никаких
        окон не появляется никогда. daemon start идемпотентен, ошибки
        не критичны — relay поднимет daemon сам как fallback.
        """
        if isinstance(self.exe, (list, tuple)):
            return  # тестовый префикс (python fake_acp.py) — daemon не нужен
        try:
            subprocess.run(
                [self.exe, "daemon", "start"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            self.log("acp: prestart daemon не удался ({}), relay поднимет сам".format(e))

    def _ensure_process(self):
        with self._proc_lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            now = time.time()
            if now - self._last_spawn_attempt < RESTART_MIN_INTERVAL:
                raise AcpError("acp процесс перезапускается слишком часто — "
                               "что-то системно сломано", code=None)
            self._last_spawn_attempt = now
            self._initialized = False
            self._fail_all_pending(AcpError("acp процесс перезапущен"))
            self._prestart_daemon()
            # exe может быть списком-префиксом (тесты: python fake_acp.py)
            prefix = list(self.exe) if isinstance(self.exe, (list, tuple)) else [self.exe]
            argv = prefix + ["acp", "--process-model", "daemon"]
            try:
                self._proc = self._spawn(argv)
            except Exception as e:
                self._proc = None
                raise AcpError("не удалось запустить {}: {}".format(argv[0], e))
            self.log("acp: процесс запущен (pid {})".format(self._proc.pid))
            self._reader_thread = threading.Thread(
                target=self._reader_loop, args=(self._proc,), daemon=True,
            )
            self._reader_thread.start()
            return self._proc

    def _reader_loop(self, proc):
        """Единственный читатель stdout. Смерть процесса = конец цикла."""
        try:
            for raw in iter(proc.stdout.readline, b""):
                if not raw.strip():
                    continue
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    self.log("acp: нечитаемая строка в stdout")
                    continue
                try:
                    self._dispatch(msg)
                except Exception as e:
                    self.log("acp dispatch error: {}".format(e))
        except Exception as e:
            self.log("acp reader error: {}".format(e))
        # процесс умер — все ожидающие запросы завершаются ошибкой
        self._fail_all_pending(AcpError("acp процесс завершился"))
        self.log("acp: процесс завершился")

    def _fail_all_pending(self, err):
        with self._pending_lock:
            pend = list(self._pending.values())
            self._pending.clear()
        for f in pend:
            f.set_error(err)

    def _dispatch(self, msg):
        if "id" in msg and ("result" in msg or "error" in msg):
            # ответ на наш запрос
            with self._pending_lock:
                fut = self._pending.pop(msg["id"], None)
            if fut is None:
                return
            if "error" in msg:
                err = msg["error"] or {}
                fut.set_error(AcpError(
                    err.get("message") or "acp error",
                    code=err.get("code"), data=err.get("data"),
                ))
            else:
                fut.set_result(msg.get("result") or {})
            return

        method = msg.get("method") or ""
        if method == "session/update":
            params = msg.get("params") or {}
            sid = params.get("sessionId") or ""
            update = params.get("update") or {}
            with self._listeners_lock:
                listeners = list(self._session_listeners.get(sid) or [])
            for cb in listeners:
                try:
                    cb(update)
                except Exception:
                    pass
            if self.on_notify:
                try:
                    self.on_notify(sid, update)
                except Exception:
                    pass
            return

        if "id" in msg and method:
            # входящий запрос от агента — требует ответа
            if method == "session/request_permission":
                if self.on_permission:
                    try:
                        self.on_permission(msg["id"], (msg.get("params") or {}).get("sessionId") or "",
                                           msg.get("params") or {})
                    except Exception as e:
                        self.log("acp permission handler error: {}".format(e))
                else:
                    # некому спросить — честный cancel, чтобы агент не висел вечно
                    self.respond_permission(msg["id"], None)
            elif method.startswith("terminal/") or method.startswith("fs/"):
                # мы не объявляем эти capabilities, поэтому сюда попадать не
                # должны; если всё же попали — method-not-found, а не зависание
                self._send({"jsonrpc": "2.0", "id": msg["id"], "error": {
                    "code": -32601, "message": "method not implemented by client"}})
            else:
                # неизвестные cognition-расширения: пустой result безопаснее,
                # чем ошибка — не ломаем поток агента, но и не притворяемся
                self.log("acp: неизвестный входящий запрос {}".format(method))
                self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
            return
        # входящие уведомления без id (_cognition.ai/* и прочие) — игнорируем

    # ---------- низкий уровень ----------

    def _send(self, obj):
        line = (json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                raise AcpError("acp процесс не запущен")
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except Exception as e:
                raise AcpError("запись в acp не удалась: {}".format(e))

    def _request(self, method, params):
        """Отправить запрос, вернуть RpcFuture."""
        with self._pending_lock:
            rid = self._next_id
            self._next_id += 1
            fut = RpcFuture()
            self._pending[rid] = fut
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                        "params": params or {}})
        except Exception as e:
            with self._pending_lock:
                self._pending.pop(rid, None)
            fut.set_error(e if isinstance(e, AcpError) else AcpError(str(e)))
        return fut

    def _notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _ensure_initialized(self):
        self._ensure_process()
        if self._initialized:
            return
        fut = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {
                # fs/terminal сознательно не объявляем: команды выполняются
                # внутри daemon'а, а UI терминала в Telegram всё равно нет
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
            "clientInfo": {"name": "devin-telegram-notify", "version": "1"},
        })
        res = fut.result(timeout=RPC_TIMEOUT)
        self._agent_caps = (res or {}).get("agentCapabilities") or {}
        self._initialized = True
        self.log("acp: initialize ok")

    # ---------- публичное api ----------

    def agent_capabilities(self):
        return dict(self._agent_caps)

    def list_sessions(self, timeout=RPC_TIMEOUT):
        """Список сессий с _meta (isLocked, daemon/sessionStatus и т.п.)."""
        self._ensure_initialized()
        res = self._request("session/list", {}).result(timeout=timeout)
        return (res or {}).get("sessions") or []

    def add_session_listener(self, sid, cb):
        with self._listeners_lock:
            self._session_listeners.setdefault(sid, []).append(cb)

    def remove_session_listener(self, sid, cb):
        with self._listeners_lock:
            lst = self._session_listeners.get(sid) or []
            if cb in lst:
                lst.remove(cb)
            if not lst:
                self._session_listeners.pop(sid, None)

    def load_session(self, sid, cwd):
        """session/load + сбор replay-событий. Возвращает (result, events).

        События сессии при replay приходят до ответа; параллельно их получают
        и зарегистрированные listeners — дедупликация на стороне UI по eventId.
        """
        self._ensure_initialized()
        events = []

        def collect(update):
            events.append(update)

        self.add_session_listener(sid, collect)
        try:
            fut = self._request("session/load", {
                "sessionId": sid, "cwd": cwd, "mcpServers": [],
            })
            res = fut.result(timeout=LOAD_TIMEOUT)
        finally:
            self.remove_session_listener(sid, collect)
        return res or {}, events

    def new_session(self, cwd, timeout=RPC_TIMEOUT):
        self._ensure_initialized()
        res = self._request("session/new", {"cwd": cwd, "mcpServers": []}).result(timeout=timeout)
        return (res or {}).get("sessionId") or ""

    def prompt(self, sid, text):
        """Отправить prompt. Возвращает RpcFuture — исполнение может идти
        минутами; завершение — stopReason в result или AcpError."""
        self._ensure_initialized()
        return self._request("session/prompt", {
            "sessionId": sid,
            "prompt": [{"type": "text", "text": text}],
        })

    def cancel(self, sid):
        """session/cancel — уведомление без ответа; ход завершится
        stopReason=cancelled в ответе на исходный prompt."""
        self._ensure_initialized()
        self._notify("session/cancel", {"sessionId": sid})

    def close_session(self, sid, force=False, timeout=RPC_TIMEOUT):
        """Отсоединиться от сессии. force=True — выгрузить из daemon вовсе
        (cognition-расширение, подтверждено экспериментально)."""
        self._ensure_initialized()
        params = {"sessionId": sid}
        if force:
            params["_meta"] = {"cognition.ai/force": True}
        try:
            self._request("session/close", params).result(timeout=timeout)
            return True
        except AcpError:
            return False

    def set_mode(self, sid, mode_id, timeout=RPC_TIMEOUT):
        """Переключение режима сессии (plan/smart/bypass/...)."""
        self._ensure_initialized()
        res = self._request("session/set_mode", {
            "sessionId": sid, "modeId": mode_id,
        }).result(timeout=timeout)
        return res or {}

    def respond_permission(self, req_id, option_id):
        """Ответ на session/request_permission. option_id=None — cancelled."""
        if option_id:
            outcome = {"outcome": "selected", "optionId": option_id}
        else:
            outcome = {"outcome": "cancelled"}
        self._send({"jsonrpc": "2.0", "id": req_id,
                    "result": {"outcome": outcome}})

    def shutdown(self):
        """Мягко закрыть relay (сессии в daemon не затрагиваются)."""
        with self._proc_lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._fail_all_pending(AcpError("bridge остановлен"))
