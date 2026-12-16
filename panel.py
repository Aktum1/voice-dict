import os
import subprocess
import sys
import time
import tkinter as tk
from tkinter import ttk
from tkinter import messagebox

import autostart


HERE = os.path.dirname(os.path.abspath(__file__))
DICTATE_PY = os.path.join(HERE, "dictate.py")
LOG_PATH = os.path.join(HERE, "dictate.log")


class Panel(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Voice-Dict Panel")
        self.resizable(False, False)

        self.proc: subprocess.Popen | None = None
        self._ui_updating = False

        self.engine_var = tk.StringVar(value="gigaam")
        self.threads_var = tk.IntVar(value=8)
        self.mute_var = tk.BooleanVar(value=True)
        self.live_var = tk.BooleanVar(value=False)
        self.hotkey_var = tk.StringVar(value="ctrl_r")
        self.paste_var = tk.StringVar(value="unicode")
        self.mode_var = tk.StringVar(value="toggle")
        try:
            self.autostart_var = tk.BooleanVar(value=autostart.installed())
        except Exception:
            self.autostart_var = tk.BooleanVar(value=False)

        self._build_ui()
        self.after(500, self._tick)

    def _build_ui(self):
        pad = 8
        root = ttk.Frame(self, padding=pad)
        root.grid(row=0, column=0, sticky="nsew")

        # Row 0: Engine
        ttk.Label(root, text="Движок:").grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            root,
            textvariable=self.engine_var,
            values=["gigaam", "whisper"],
            state="readonly",
            width=12,
        ).grid(row=0, column=1, sticky="w")

        # Row 1: Threads
        ttk.Label(root, text="Threads:").grid(row=1, column=0, sticky="w")
        ttk.Spinbox(root, from_=0, to=32, textvariable=self.threads_var, width=8).grid(
            row=1, column=1, sticky="w"
        )

        # Row 2: Mode
        ttk.Label(root, text="Режим:").grid(row=2, column=0, sticky="w")
        ttk.Combobox(
            root,
            textvariable=self.mode_var,
            values=["toggle", "push"],
            state="readonly",
            width=12,
        ).grid(row=2, column=1, sticky="w")

        # Row 3: Paste
        ttk.Label(root, text="Вставка:").grid(row=3, column=0, sticky="w")
        ttk.Combobox(
            root,
            textvariable=self.paste_var,
            values=["unicode", "ctrlv", "shiftins"],
            state="readonly",
            width=12,
        ).grid(row=3, column=1, sticky="w")

        # Row 4: Mute + streaming
        ttk.Checkbutton(root, text="Mute beeps", variable=self.mute_var).grid(
            row=4, column=0, sticky="w"
        )
        ttk.Checkbutton(root, text="Стриминг (текст по ходу речи)",
                        variable=self.live_var).grid(
            row=4, column=1, sticky="w"
        )

        # Row 5: autostart
        ttk.Checkbutton(root, text="Запускать при входе в Windows",
                        variable=self.autostart_var,
                        command=self.toggle_autostart).grid(
            row=5, column=0, columnspan=2, sticky="w"
        )

        # Row 6: Hotkey
        ttk.Label(root, text="Хоткей:").grid(row=6, column=0, sticky="w")
        ttk.Entry(root, textvariable=self.hotkey_var, width=14).grid(row=6, column=1, sticky="w")

        # Row 7: Start/Stop
        self.status_var = tk.StringVar(value="Остановлено")
        ttk.Label(root, textvariable=self.status_var, foreground="#0b6").grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )

        btns = ttk.Frame(root)
        btns.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(8, 0))

        self.btn_start = ttk.Button(btns, text="Start", command=self.start)
        self.btn_stop = ttk.Button(btns, text="Stop", command=self.stop, state="disabled")
        self.btn_check_mic = ttk.Button(btns, text="Проверить микрофон", command=self.check_mic)

        self.btn_start.grid(row=0, column=0, padx=(0, 6))
        self.btn_stop.grid(row=0, column=1, padx=(0, 6))
        self.btn_check_mic.grid(row=0, column=2)

        # Row 8: Log
        ttk.Label(root, text="tail dictate.log").grid(row=9, column=0, sticky="w", pady=(10, 0))
        self.log_text = tk.Text(root, width=55, height=10, wrap="word")
        self.log_text.grid(row=10, column=0, columnspan=2, sticky="nsew")
        self.log_text.configure(state="disabled")

    def _set_running(self, running: bool):
        if running:
            self.status_var.set("Запущено (слушает хоткей)")
            self.status_var.set(self.status_var.get())
            self.status_var.trace_add("write", lambda *_: None)
            self.status_var_widget_color("#0b6")
            self.btn_start.configure(state="disabled")
            self.btn_stop.configure(state="normal")
        else:
            self.status_var.set("Остановлено")
            self.status_var_widget_color("#c00")
            self.btn_start.configure(state="normal")
            self.btn_stop.configure(state="disabled")

    def status_var_widget_color(self, color: str):
        # Tkinter label color is configured via ttk theme, so we keep it simple.
        pass

    def _tail_log(self, n_lines: int = 120) -> str:
        try:
            if not os.path.exists(LOG_PATH):
                return "(лог ещё не создан)"
            with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            tail = lines[-n_lines:]
            return "".join(tail)
        except Exception as e:
            return f"(ошибка чтения лога: {e})"

    def _refresh_log(self):
        txt = self._tail_log(120)
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("1.0", txt)
        self.log_text.configure(state="disabled")

    def _tick(self):
        running = self.proc is not None and (self.proc.poll() is None)
        if running:
            if self.btn_stop["state"] == "disabled":
                self.btn_start.configure(state="disabled")
                self.btn_stop.configure(state="normal")
        else:
            if self.proc is not None and self.proc.poll() is not None:
                self.proc = None
            if self.btn_start["state"] == "disabled":
                self.btn_start.configure(state="normal")
                self.btn_stop.configure(state="disabled")
        # log refresh
        self._refresh_log()
        self.after(1500, self._tick)

    def start(self):
        if self.proc is not None and self.proc.poll() is None:
            return

        if sys.platform != "win32":
            messagebox.showerror("Windows only", "Это приложение только для Windows")
            return

        cmd = [
            sys.executable,
            "-u",
            DICTATE_PY,
            "--engine",
            self.engine_var.get(),
            "--threads",
            str(self.threads_var.get()),
            "--hotkey",
            self.hotkey_var.get(),
            "--mode",
            self.mode_var.get(),
            "--paste",
            self.paste_var.get(),
        ]
        if self.mute_var.get():
            cmd.append("--mute")
        if self.live_var.get():
            cmd.append("--live")

        # Запуск без окна консоли
        creationflags = 0
        try:
            creationflags = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
        except Exception:
            creationflags = 0

        self.proc = subprocess.Popen(
            cmd,
            cwd=HERE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        time.sleep(0.2)
        running = self.proc is not None and (self.proc.poll() is None)
        self._refresh_log()
        if not running:
            messagebox.showerror(
                "Ошибка запуска",
                "Не удалось запустить dictate.py. Посмотрите tail dictate.log ниже.",
            )

    def stop(self):
        if self.proc is None:
            return
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        finally:
            self.proc = None
            self._refresh_log()

    def toggle_autostart(self):
        want = bool(self.autostart_var.get())
        try:
            if want:
                autostart.install()
            else:
                autostart.remove()
        except Exception as e:
            messagebox.showerror("Автозапуск", f"Не получилось изменить автозапуск: {e}")
            self.autostart_var.set(autostart.installed())

    def check_mic(self):
        cmd = [sys.executable, os.path.join(HERE, "check_mics.py")]
        try:
            out = subprocess.check_output(cmd, cwd=HERE, text=True, errors="replace")
        except Exception as e:
            out = str(e)
        messagebox.showinfo("Микрофоны", out)


def main():
    app = Panel()
    app.mainloop()


if __name__ == "__main__":
    main()
