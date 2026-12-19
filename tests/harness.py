#!/usr/bin/env python3
"""Harness изолированной «чистой машины» для e2e тестов.

Изоляция без виртуалки: все пути в продукте вычисляются из переменных
окружения (APPDATA на Windows, HOME/.config на posix), поэтому перенаправление
env в temp-каталог даёт полную имитацию свежей машины — свои sessions.db,
devin config, user-data каталог. Схема sessions.db снята с реальной базы
Devin Desktop. Только stdlib.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUTO_PARENT = object()

# файлы продукта, которые копируются в «клон» на чистой машине
PRODUCT_FILES = [
    "notify.py", "watch.py", "ensure_watcher.py", "install.py", "uninstall.py",
    "question_hook.py", "acp_bridge.py", "chatdb.py", "chat_control.py",
    "setup_wizard.py", "setup_chat_id.py", "hooks.json", "config.example.json",
    "install-autostart.ps1",
]

SESSIONS_SCHEMA = """CREATE TABLE sessions (
  id TEXT PRIMARY KEY,
  working_directory TEXT NOT NULL,
  backend_type TEXT NOT NULL,
  model TEXT NOT NULL,
  agent_mode TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  last_activity_at INTEGER NOT NULL, title TEXT, main_chain_id INTEGER,
  shell_last_seen_index INTEGER DEFAULT 0, cogs_json TEXT, workspace_dirs TEXT,
  hidden INTEGER NOT NULL DEFAULT 0, metadata TEXT)"""

NODES_SCHEMA = """CREATE TABLE message_nodes (
  row_id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  node_id INTEGER NOT NULL,
  parent_node_id INTEGER,
  chat_message TEXT NOT NULL,
  created_at INTEGER NOT NULL, metadata TEXT,
  FOREIGN KEY (session_id) REFERENCES sessions(id),
  UNIQUE(session_id, node_id))"""


class IsolatedEnv:
    """Изолированная среда: копия продукта + пустые APPDATA/HOME + фабрика БД."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="dtn-e2e-")
        self.appdata = os.path.join(self.root, "appdata")
        self.home = os.path.join(self.root, "home")
        self.repo = os.path.join(self.root, "repo")
        self.devin_dir = os.path.join(self.appdata, "devin")
        self.db_path = os.path.join(self.devin_dir, "cli", "sessions.db")
        self.user_data = os.path.join(self.appdata, "devin-telegram-notify")
        for d in (self.appdata, self.home, os.path.dirname(self.db_path)):
            os.makedirs(d, exist_ok=True)
        shutil.os.makedirs(self.repo, exist_ok=True)
        for f in PRODUCT_FILES:
            src = os.path.join(REPO, f)
            if os.path.exists(src):
                shutil.copy2(src, self.repo)
        self._node_counters = {}
        self._procs = []

    # --- окружение для subprocess ---

    def env(self, mock_url=None):
        e = dict(os.environ)
        e["APPDATA"] = self.appdata
        e["HOME"] = self.home
        e["USERPROFILE"] = self.home
        if mock_url:
            e["TELEGRAM_API_BASE"] = mock_url
        return e

    def run(self, script, args=None, input_text=None, mock_url=None, timeout=30, cwd=None):
        """Запуск скрипта продукта в изоляции. Возвращает CompletedProcess."""
        cmd = [sys.executable, os.path.join(self.repo, script)] + (args or [])
        return subprocess.run(
            cmd, input=input_text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=self.env(mock_url), timeout=timeout,
            cwd=cwd or self.repo,
        )

    def kill_external_watchers(self):
        """Убить любые живые watch.py процессы вне изолированного repo.

        Глобальный mutex вотчера один на машину, а супервизор MyMultiTool
        перезапускает живой экземпляр посреди сьюта — однократной остановки
        в начале недостаточно. На момент спавна изолированные вотчеры этого
        env ещё не существуют, поэтому всё с 'watch' в cmdline — чужое.
        """
        if os.name == "nt":
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
                 "Where-Object { $_.CommandLine -match 'watch\\.py' } | "
                 "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
                capture_output=True, timeout=15,
            )
        else:
            subprocess.run(["pkill", "-f", "watch.py"], capture_output=True, timeout=5)
        time.sleep(0.3)  # даём ядру щель на освобождение mutex

    def spawn(self, script, mock_url=None):
        """Фоновый запуск (вотчер) с отслеживанием для cleanup."""
        if os.path.basename(script) == "watch.py":
            self.kill_external_watchers()
        p = subprocess.Popen(
            [sys.executable, os.path.join(self.repo, script)],
            env=self.env(mock_url), cwd=self.repo,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._procs.append(p)
        return p

    # --- фабрика sessions.db ---

    def create_db(self):
        con = sqlite3.connect(self.db_path)
        con.execute(SESSIONS_SCHEMA)
        con.execute(NODES_SCHEMA)
        con.commit()
        con.close()

    def add_session(self, sid, title, wdir, hidden=0, active_seconds_ago=0):
        now = int(time.time())
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT OR REPLACE INTO sessions (id, working_directory, backend_type, model,"
            " agent_mode, created_at, last_activity_at, title, hidden)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, wdir, "local", "test-model", "standard", now - 3600,
             now - active_seconds_ago, title, hidden),
        )
        con.commit()
        con.close()

    def add_node(self, sid, chat_message, seconds_ago=0, parent_node_id=AUTO_PARENT,
                 update_main_chain=True):
        """Вставка ноды. chat_message — dict (сериализуется) или готовая строка.

        По умолчанию нода продолжает линейную main chain. Для имитации веток
        (subagent transcripts, abandoned retries) можно передать parent_node_id
        и update_main_chain=False — так работает реальная sessions.db Devin.
        Возвращает node_id вставленной ноды.
        """
        con = sqlite3.connect(self.db_path)
        n = self._node_counters.get(sid, 0) + 1
        self._node_counters[sid] = n
        raw = chat_message if isinstance(chat_message, str) else json.dumps(chat_message, ensure_ascii=False)
        parent = (n - 1 if n > 1 else None) if parent_node_id is AUTO_PARENT else parent_node_id
        con.execute(
            "INSERT INTO message_nodes (session_id, node_id, parent_node_id,"
            " chat_message, created_at) VALUES (?,?,?,?,?)",
            (sid, n, parent, raw, int(time.time()) - seconds_ago),
        )
        # main_chain_id указывает на кончик видимой ветки; боковые ветки его не двигают
        if update_main_chain:
            con.execute("UPDATE sessions SET main_chain_id=? WHERE id=?", (n, sid))
        con.commit()
        con.close()
        return n

    def add_final(self, sid, text, seconds_ago=0, request_id=None,
                  parent_node_id=AUTO_PARENT, update_main_chain=True):
        """Финальное assistant-сообщение — структура как в реальной базе."""
        return self.add_node(sid, {
            "role": "assistant",
            "content": text,
            "message_id": "msg-{}-{}".format(sid, self._node_counters.get(sid, 0) + 1),
            "metadata": {
                "request_id": request_id or "req-{}-{}-{}".format(sid, int(time.time() * 1000), self._node_counters.get(sid, 0)),
                "finish_reason": "stop",
                "is_user_input": None,
            },
        }, seconds_ago=seconds_ago, parent_node_id=parent_node_id,
            update_main_chain=update_main_chain)

    def add_tool_turn(self, sid, seconds_ago=0):
        """Промежуточный ход: assistant с tool_calls + tool result — не финал."""
        self.add_node(sid, {
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "t1", "type": "exec"}],
            "message_id": "m", "metadata": {},
        }, seconds_ago=seconds_ago)
        return self.add_node(sid, {"role": "tool", "content": "output", "message_id": "m2", "metadata": {}},
                             seconds_ago=seconds_ago)

    # --- файлы среды ---

    def devin_config(self):
        p = os.path.join(self.devin_dir, "config.json")
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def app_config(self):
        p = os.path.join(self.user_data, "config.json")
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def write_app_config(self, cfg):
        os.makedirs(self.user_data, exist_ok=True)
        with open(os.path.join(self.user_data, "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)

    def log_lines(self):
        p = os.path.join(self.user_data, "notify.log")
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                return f.readlines()
        except Exception:
            return []

    # --- cleanup ---

    def cleanup(self):
        for p in self._procs:
            try:
                p.kill()
            except Exception:
                pass
        # install.py поднимает вотчер detached (pythonw) — он переживает сценарий
        # и держит глобальный mutex, мешая следующим. Добиваем всё, чья командная
        # строка ведёт в изолированный repo. Сначала ждём pidfile — вотчер мог
        # ещё не успеть записать его к моменту cleanup.
        time.sleep(1.5)
        pidfile = os.path.join(self.user_data, ".watch.pid")
        try:
            if os.path.exists(pidfile):
                with open(pidfile) as f:
                    pid = int(f.read().strip())
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                                   capture_output=True, timeout=5)
                else:
                    os.kill(pid, 15)
        except Exception:
            pass
        if os.name == "nt":
            marker = self.repo.replace("\\", "/").replace("/", "\\")
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name like 'python%%'\" | "
                 "Where-Object { $_.CommandLine -like '*%s*' } | "
                 "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" % marker],
                capture_output=True, timeout=15,
            )
        else:
            subprocess.run(["pkill", "-f", self.repo], capture_output=True, timeout=5)
        shutil.rmtree(self.root, ignore_errors=True)
