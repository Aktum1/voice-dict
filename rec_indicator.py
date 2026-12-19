# -*- coding: utf-8 -*-
"""Компактный индикатор записи (постоянный процесс, скрыт между сессиями).

Узкая синяя плашка по центру внизу того монитора, где сейчас курсор.
Состоянием управляет dictate.py через файл (--state-file):
  hidden  — окно скрыто (процесс уже запущен, показ мгновенный);
  record  — идёт запись: разноцветная бегущая волна и таймер;
  process — распознавание и вставка: пульсирующие точки и «распознаю».

Крестик скрывает плашку и оставляет метку --stop-file, чтобы dictate.py
остановил запись. Окно не забирает фокус и не висит в Alt+Tab.
Процесс сам завершается, когда завершается родительский dictate.py.
"""
import ctypes
import math
import sys
import time
import tkinter as tk

W, H = 214, 40
BG = "#1e63e9"
BG_WARN = "#d97706"
BORDER = "#6ea8ff"
BORDER_WARN = "#fbbf24"
LABEL = "#e6efff"
HOVER = "#ffffff"
TRANS = "#010203"

PALETTE = [
    (255, 230, 109),   # жёлтый
    (255, 162, 107),   # оранжевый
    (255, 107, 203),   # розовый
    (179, 136, 255),   # сиреневый
    (124, 224, 255),   # голубой
    (124, 255, 203),   # мятный
]
DOT_COLORS = ("#ffe66d", "#ff9ff3", "#7cffcb")

POINTS = 40             # точек в линии волны
WAVE_X0, WAVE_X1 = 14, 128
WAVE_MID = H / 2
WAVE_AMP = 9
WAVE_CENTER_X = (WAVE_X0 + WAVE_X1) // 2   # центр бывшей области волны


def _mix(c1, c2, t):
    return "#%02x%02x%02x" % tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))


def _palette_color(t):
    t = t % 1.0
    n = len(PALETTE)
    pos = t * n
    i = int(pos) % n
    frac = pos - int(pos)
    return _mix(PALETTE[i], PALETTE[(i + 1) % n], frac)


def _rounded(canvas, x1, y1, x2, y2, r, **kw):
    pts = [
        x1 + r, y1, x1 + r, y1, x2 - r, y1, x2 - r, y1,
        x2, y1, x2, y1 + r, x2, y1 + r, x2, y2 - r, x2, y2 - r,
        x2, y2, x2 - r, y2, x2 - r, y2, x1 + r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y2 - r, x1, y1 + r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, **kw)


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", ctypes.c_uint32)]


def _cursor_monitor_work_area():
    try:
        user32 = ctypes.windll.user32
        user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        user32.MonitorFromPoint.argtypes = [_POINT, ctypes.c_uint32]
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = ctypes.c_int
        point = _POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            return None
        hmon = user32.MonitorFromPoint(point, 2)   # MONITOR_DEFAULTTONEAREST
        if not hmon:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return None
        return info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom
    except Exception:
        return None


def _enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _apply_styles(hwnd):
    """Стили окна: не активируется, не в Alt+Tab, клики доходят."""
    try:
        user32 = ctypes.windll.user32
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TOOLWINDOW = 0x00000080
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(
            hwnd, GWL_EXSTYLE,
            (ex & ~0x00000020) | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
        )
    except Exception:
        pass


def _show_no_activate(hwnd):
    try:
        ctypes.windll.user32.ShowWindow(hwnd, 4)   # SW_SHOWNOACTIVATE
    except Exception:
        pass


def _hide_window(hwnd):
    try:
        ctypes.windll.user32.ShowWindow(hwnd, 0)   # SW_HIDE
    except Exception:
        pass


def _parent_alive(pid):
    if not pid:
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, 0, int(pid))  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_uint32(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259               # STILL_ACTIVE
    except Exception:
        return True


def _arg_value(name, default=None):
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
    return default


def _read_state(path):
    """Состояние или None, если файл ещё не записан целиком."""
    if not path:
        return "record"
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = f.read(32).strip()
        if value in ("hidden", "record", "process", "unsent", "warn"):
            return value
    except Exception:
        pass
    return None


def main():
    stop_file = _arg_value("--stop-file")
    paste_file = _arg_value("--paste-file")
    state_file = _arg_value("--state-file")
    parent_pid = _arg_value("--parent-pid")
    _enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.96)
    root.configure(bg=TRANS)
    try:
        root.attributes("-transparentcolor", TRANS)
    except tk.TclError:
        pass
    root.update_idletasks()
    hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
    _apply_styles(hwnd)

    canvas = tk.Canvas(root, width=W, height=H, bg=TRANS, highlightthickness=0)
    canvas.pack()
    pill = _rounded(canvas, 1, 1, W - 1, H - 1, H / 2 - 1,
                    fill=BG, outline=BORDER, width=1)

    segs = []
    for _ in range(POINTS - 1):
        segs.append(canvas.create_line(0, 0, 0, 0, fill="#ffffff", width=2,
                                       capstyle="round"))
    dots = []
    for i, color in enumerate(DOT_COLORS):
        cx = WAVE_CENTER_X + (i - 1) * 18
        dots.append(canvas.create_oval(cx - 3, WAVE_MID - 3, cx + 3, WAVE_MID + 3,
                                       fill=color, outline="",
                                       state="hidden"))
    timer = canvas.create_text(W - 44, H / 2, text="0:00", anchor="e",
                               fill=LABEL, font=("Segoe UI", 8))
    warn_msg = canvas.create_text((W - 22) // 2, H / 2 - 1,
                                  text="Поставьте курсор в поле ввода",
                                  anchor="center", fill="#ffffff",
                                  font=("Segoe UI", 8, "bold"),
                                  state="hidden")
    # Пиктограмма «вставить последний распознанный текст» (слева, режим unsent)
    paste_items = [
        canvas.create_line(21, 10, 21, 23, fill=LABEL, width=2,
                           capstyle="round", tags=("paste",), state="hidden"),
        canvas.create_line(15, 19, 21, 25, 27, 19, fill=LABEL, width=2,
                           capstyle="round", joinstyle="round",
                           tags=("paste",), state="hidden"),
        canvas.create_line(14, 30, 28, 30, fill=LABEL, width=2,
                           capstyle="round", tags=("paste",), state="hidden"),
    ]
    close_btn = canvas.create_text(
        W - 16, H / 2 - 1, text="×", anchor="center",
        fill=LABEL, font=("Segoe UI", 12, "bold"), tags=("close",),
    )

    state = {
        "visible": False, "dismissed": False,
        "prev_file_state": "hidden", "mode": "record",
        "started": time.monotonic(), "frame": 0,
    }

    def hide_self():
        _hide_window(hwnd)
        state["visible"] = False

    def on_close(_event):
        # Скрываемся и оставляем метку для dictate.py: он остановит запись.
        if stop_file:
            try:
                with open(stop_file, "w", encoding="utf-8") as f:
                    f.write("closed")
            except Exception:
                pass
        state["dismissed"] = True
        hide_self()

    def on_paste(_event):
        # Просим dictate.py вставить последний распознанный текст.
        if paste_file:
            try:
                with open(paste_file, "w", encoding="utf-8") as f:
                    f.write("paste")
            except Exception:
                pass

    canvas.tag_bind("close", "<Button-1>", on_close)
    canvas.tag_bind("paste", "<Button-1>", on_paste)
    for item in paste_items:
        canvas.tag_bind(item, "<Enter>",
                        lambda _e, it=item: canvas.itemconfigure(it, fill=HOVER))
        canvas.tag_bind(item, "<Leave>",
                        lambda _e, it=item: canvas.itemconfigure(it, fill=LABEL))
    canvas.tag_bind("close", "<Button-1>", on_close)
    canvas.tag_bind("close", "<Leave>",
                    lambda _e: canvas.itemconfigure(close_btn, fill=LABEL))

    def apply_mode(new_mode):
        if state["mode"] == new_mode:
            return
        state["mode"] = new_mode
        if new_mode == "process":
            canvas.itemconfigure(pill, fill=BG, outline=BORDER)
            for seg in segs:
                canvas.itemconfigure(seg, state="hidden")
            for dot in dots:
                canvas.itemconfigure(dot, state="normal")
            canvas.itemconfigure(warn_msg, state="hidden")
            for item in paste_items:
                canvas.itemconfigure(item, state="hidden")
            sec = int(time.monotonic() - state["started"])
            canvas.itemconfigure(timer, state="normal",
                                 text=f"{sec // 60}:{sec % 60:02d}")
        elif new_mode == "unsent":
            # текст не вставлен: точки и слева значок «вставить текст»
            canvas.itemconfigure(pill, fill=BG, outline=BORDER)
            for seg in segs:
                canvas.itemconfigure(seg, state="hidden")
            for dot in dots:
                canvas.itemconfigure(dot, state="normal")
            canvas.itemconfigure(warn_msg, state="hidden")
            canvas.itemconfigure(timer, state="hidden")
            for item in paste_items:
                canvas.itemconfigure(item, state="normal")
        elif new_mode == "warn":
            canvas.itemconfigure(pill, fill=BG_WARN, outline=BORDER_WARN)
            for seg in segs:
                canvas.itemconfigure(seg, state="hidden")
            for dot in dots:
                canvas.itemconfigure(dot, state="hidden")
            for item in paste_items:
                canvas.itemconfigure(item, state="hidden")
            canvas.itemconfigure(timer, state="hidden")
            canvas.itemconfigure(warn_msg, state="normal")
        else:
            canvas.itemconfigure(pill, fill=BG, outline=BORDER)
            for seg in segs:
                canvas.itemconfigure(seg, state="normal")
            for dot in dots:
                canvas.itemconfigure(dot, state="hidden")
            for item in paste_items:
                canvas.itemconfigure(item, state="hidden")
            canvas.itemconfigure(warn_msg, state="hidden")
            canvas.itemconfigure(timer, state="normal", text="0:00")

    def move_to_cursor_monitor():
        area = _cursor_monitor_work_area()
        if area:
            left, top, right, bottom = area
            x = left + max(0, (right - left - W) // 2)
            y = bottom - H - 40
        else:
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            x, y = (sw - W) // 2, sh - H - 72
        root.geometry(f"{W}x{H}+{x}+{y}")

    def show_for_record():
        apply_mode("record")
        state["started"] = time.monotonic()
        move_to_cursor_monitor()
        root.update_idletasks()
        _show_no_activate(hwnd)
        state["visible"] = True

    def show_for_warn():
        apply_mode("warn")
        move_to_cursor_monitor()
        root.update_idletasks()
        _show_no_activate(hwnd)
        state["visible"] = True

    phase = 0.0
    dot_phase = 0.0

    def frame():
        nonlocal phase, dot_phase
        phase += 0.045          # медленная, спокойная волна
        dot_phase += 0.15       # точки «распознавания» пляшут живее
        state["frame"] += 1

        if state["frame"] % 3 == 0:
            incoming = _read_state(state_file)
            if incoming is not None:
                prev = state["prev_file_state"]
                if incoming != prev:
                    state["prev_file_state"] = incoming
                    if incoming in ("record", "warn"):
                        state["dismissed"] = False

                if incoming == "record":
                    if not state["dismissed"]:
                        if not state["visible"]:
                            show_for_record()
                        elif state["mode"] != "record":
                            apply_mode("record")
                elif incoming == "warn":
                    if not state["dismissed"]:
                        if not state["visible"]:
                            show_for_warn()
                        elif state["mode"] != "warn":
                            apply_mode("warn")
                elif incoming == "process":
                    if state["visible"]:
                        apply_mode("process")
                elif incoming == "unsent":
                    # некуда вставлять: точки и значок «вставить» слева
                    if state["visible"]:
                        apply_mode("unsent")
                elif incoming == "hidden":
                    if state["visible"]:
                        hide_self()
        if state["frame"] % 45 == 0 and not _parent_alive(parent_pid):
            root.destroy()
            return

        if state["visible"]:
            if state["mode"] in ("process", "unsent"):
                for i, dot in enumerate(dots):
                    cx = WAVE_CENTER_X + (i - 1) * 18
                    dy = 4.6 * math.sin(dot_phase * 2.6 + i * 1.15)
                    r = 2.3 + 1.4 * math.sin(dot_phase * 3.1 + i * 1.15)
                    canvas.coords(dot, cx - r, WAVE_MID + dy - r,
                                  cx + r, WAVE_MID + dy + r)
            else:
                ys = []
                for i in range(POINTS):
                    t = i / (POINTS - 1)
                    env = math.sin(math.pi * t) ** 0.7
                    ys.append(WAVE_MID + WAVE_AMP * env * math.sin(
                        6.28318 * (t * 1.7) - phase * 2.1
                    ))
                for i, seg in enumerate(segs):
                    x0 = WAVE_X0 + (WAVE_X1 - WAVE_X0) * i / (POINTS - 1)
                    x1 = WAVE_X0 + (WAVE_X1 - WAVE_X0) * (i + 1) / (POINTS - 1)
                    color = _palette_color(i / (POINTS - 2) + phase * 0.09)
                    canvas.coords(seg, x0, ys[i], x1, ys[i + 1])
                    canvas.itemconfigure(seg, fill=color)
        root.after(33, frame)

    def tick():
        if state["visible"] and state["mode"] != "process":
            sec = int(time.monotonic() - state["started"])
            canvas.itemconfigure(timer, text=f"{sec // 60}:{sec % 60:02d}")
        root.after(500, tick)

    frame()
    tick()
    root.mainloop()


if __name__ == "__main__":
    main()
