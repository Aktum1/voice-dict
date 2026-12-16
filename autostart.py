# -*- coding: utf-8 -*-
"""Автозапуск диктанта при входе в Windows.

Пишет команду запуска в HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run
— это пользовательский раздел, администратор не нужен. Запускается без окна
консоли через pythonw.exe.

Использование:
  python autostart.py            # показать состояние
  python autostart.py install    # включить автозапуск
  python autostart.py remove     # выключить автозапуск
"""
import os
import sys

APP_NAME = "VoiceDict"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
HERE = os.path.dirname(os.path.abspath(__file__))
DICTATE_PY = os.path.join(HERE, "dictate.py")


def _pythonw() -> str:
    """pythonw.exe рядом с текущим Python: запуск без чёрного окна."""
    candidate = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return candidate if os.path.exists(candidate) else sys.executable


def command() -> str:
    return f'"{_pythonw()}" -u "{DICTATE_PY}"'


def _key(write: bool = False):
    import winreg
    access = winreg.KEY_SET_VALUE if write else winreg.KEY_READ
    return winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access)


def install() -> str:
    import winreg
    with _key(write=True) as key:
        winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, command())
    return command()


def remove() -> bool:
    import winreg
    with _key(write=True) as key:
        try:
            winreg.DeleteValue(key, APP_NAME)
            return True
        except FileNotFoundError:
            return False


def installed() -> bool:
    import winreg
    try:
        with _key() as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
        return bool(value)
    except (FileNotFoundError, OSError):
        return False


def main() -> int:
    action = sys.argv[1].lower() if len(sys.argv) > 1 else "status"
    if action == "install":
        print("автозапуск включён:", install())
    elif action == "remove":
        print("автозапуск выключен" if remove() else "автозапуск и так был выключен")
    elif action in ("status", "show"):
        print("автозапуск включён" if installed() else "автозапуск выключен")
        if installed():
            print("команда:", command())
    else:
        print("неизвестное действие:", action)
        print("можно: status, install, remove")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
