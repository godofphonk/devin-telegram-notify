#!/usr/bin/env python3
"""Поднимает watch.py в фоне, если он не запущен. Вызывается SessionStart-хуком.

watch.py сам защищён от двойного запуска (mutex на Windows, pidfile на posix),
поэтому достаточно просто запустить его detached: повторный экземпляр мгновенно
выйдет сам. Это убирает необходимость в автозагрузке ОС — демон поднимается
при первой сессии Devin после включения компьютера.
"""
import os
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def main():
    script = os.path.join(BASE_DIR, "watch.py")
    if os.name == "nt":
        pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        exe = pythonw if os.path.exists(pythonw) else "pythonw"
        subprocess.Popen(
            [exe, script],
            cwd=BASE_DIR,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0x8)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200),
            close_fds=True,
        )
    else:
        subprocess.Popen(
            [sys.executable, script],
            cwd=BASE_DIR,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
