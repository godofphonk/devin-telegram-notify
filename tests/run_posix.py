# -*- coding: utf-8 -*-
"""Лаунчер posix-прогона: мок Telegram на хосте + продукт в Docker-контейнере.

Контейнер стучится в мок через host.docker.internal — в Docker Desktop
этот резолв встроен. Образ python:3.12-slim должен быть доступен локально
(первый раз docker подтянет сам).

Запуск: python tests/run_posix.py
Код выхода: 0 — все проверки в контейнере зелёные.
"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mock_telegram import MockTelegram

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE = "python:3.12-slim"


def main():
    mock = MockTelegram().start()
    print("mock на хосте: {}".format(mock.url))
    base = "http://host.docker.internal:{}".format(mock.port)
    try:
        cmd = [
            "docker", "run", "--rm",
            "-v", "{}:/opt/product:ro".format(REPO),
            "-e", "TELEGRAM_API_BASE={}".format(base),
            IMAGE, "sh", "/opt/product/tests/posix_container_test.sh",
        ]
        print("docker run …")
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
        out = (proc.stdout or b"").decode("utf-8", "replace")
        err = (proc.stderr or b"").decode("utf-8", "replace")
        print(out)
        if err.strip():
            print("--- stderr ---")
            print(err[-2000:])
        ok = proc.returncode == 0 and " 0 FAIL" in out
        print("== posix launcher: {} ==".format("PASS" if ok else "FAIL"))
        return 0 if ok else 1
    finally:
        mock.stop()


if __name__ == "__main__":
    sys.exit(main())
