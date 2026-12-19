# -*- coding: utf-8 -*-
"""Компактный индикатор записи.

Узкая синяя плашка по центру внизу того монитора, где сейчас курсор.
Пока идёт запись — разноцветная бегущая волна и таймер; после остановки
волна сменяется на пульсирующие точки и надпись «распознаю», пока текст
не будет распознан и вставлен. Справа маленький крестик: закрыть плашку и
остановить запись.

С состоянием плашки dictate.py общается через файл (--state-file):
«record» — идёт запись, «process» — идёт распознавание и вставка.

Окно не забирает фокус и не висит в Alt+Tab, но клики по крестику доходят.
Если процесс индикатора почему-то не закрыли, он сам выйдет через
MAX_SECONDS секунд.
"""
import ctypes
import math
import sys
import time
import tkinter as tk

MAX_SECONDS = 600

W, H = 214, 40
BG = "#1e63e9"
BORDER = "#6ea8ff"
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


def _mix(c1, c2, t):
    return "#%02x%02x%02x" % tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))


def _palette_color(t):
    """Цвет из круговой палитры по параметру t (0..1)."""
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


def _keep_out_of_the_way(root):
    """Не забирать фокус и не показываться в Alt+Tab.

    Клики при этом доходят: крестик закрытия должен работать. Окно не
    активируется при клике (WS_EX_NOACTIVATE), так что курсор в приложении
    не теряется.
    """
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TOOLWINDOW = 0x00000080
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(
            hwnd, GWL_EXSTYLE,
            (ex & ~0x00000020) | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
        )
        user32.ShowWindow(hwnd, 4)      # SW_SHOWNOACTIVATE
        return True
    except Exception:
        return False


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", ctypes.c_uint32)]


def _cursor_monitor_work_area():
    """Рабочая область монитора, на котором сейчас курсор."""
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


def _arg_value(name):
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
    return None


def _read_state(path):
    if not path:
        return "record"
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = f.read(32).strip()
        return "process" if value == "process" else "record"
    except Exception:
        return "record"


def main():
    stop_file = _arg_value("--stop-file")
    state_file = _arg_value("--state-file")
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

    area = _cursor_monitor_work_area()
    if area:
        left, top, right, bottom = area
        x = left + max(0, (right - left - W) // 2)
        y = bottom - H - 40
    else:
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        x, y = (sw - W) // 2, sh - H - 72
    root.geometry(f"{W}x{H}+{x}+{y}")

    canvas = tk.Canvas(root, width=W, height=H, bg=TRANS, highlightthickness=0)
    canvas.pack()

    _rounded(canvas, 1, 1, W - 1, H - 1, H / 2 - 1,
             fill=BG, outline=BORDER, width=1)

    # Волна: короткие разноцветные отрезки; цвет бежит по волне вместе с фазой.
    segs = []
    for _ in range(POINTS - 1):
        segs.append(canvas.create_line(0, 0, 0, 0, fill="#ffffff", width=2,
                                       capstyle="round"))

    # Точки «распознаю»: видны вместо волны после остановки записи.
    dots = []
    for i, color in enumerate(DOT_COLORS):
        cx = 34 + i * 18
        dots.append(canvas.create_oval(cx - 3, WAVE_MID - 3, cx + 3, WAVE_MID + 3,
                                       fill=color, outline="",
                                       state="hidden"))

    timer = canvas.create_text(W - 44, H / 2, text="0:00", anchor="e",
                               fill=LABEL, font=("Segoe UI", 8))

    close_btn = canvas.create_text(
        W - 16, H / 2 - 1, text="×", anchor="center",
        fill=LABEL, font=("Segoe UI", 12, "bold"), tags=("close",),
    )

    def on_close(_event):
        # Оставляем метку: dictate.py увидит её и остановит запись, а не
        # останется «висеть» без плашки.
        if stop_file:
            try:
                with open(stop_file, "w", encoding="utf-8") as f:
                    f.write("closed")
            except Exception:
                pass
        try:
            root.destroy()
        except Exception:
            pass

    canvas.tag_bind("close", "<Button-1>", on_close)
    canvas.tag_bind("close", "<Enter>",
                    lambda _e: canvas.itemconfigure(close_btn, fill=HOVER))
    canvas.tag_bind("close", "<Leave>",
                    lambda _e: canvas.itemconfigure(close_btn, fill=LABEL))

    phase = 0.0
    state = {"mode": "record", "check": 0}
    started = time.monotonic()

    def apply_mode(new_mode):
        if new_mode == state["mode"]:
            return
        state["mode"] = new_mode
        if new_mode == "process":
            for seg in segs:
                canvas.itemconfigure(seg, state="hidden")
            for dot in dots:
                canvas.itemconfigure(dot, state="normal")
            canvas.itemconfigure(timer, text="распознаю")
        else:
            for seg in segs:
                canvas.itemconfigure(seg, state="normal")
            for dot in dots:
                canvas.itemconfigure(dot, state="hidden")
            canvas.itemconfigure(timer, text="0:00")

    def frame():
        nonlocal phase
        phase += 0.095          # заметное, но плавное движение
        if state["check"] <= 0:
            apply_mode(_read_state(state_file))
            state["check"] = 3
        state["check"] -= 1

        if state["mode"] == "process":
            for i, dot in enumerate(dots):
                cx = 34 + i * 18
                dy = 3.2 * math.sin(phase * 2.1 + i * 1.25)
                r = 2.6 + 1.0 * math.sin(phase * 2.6 + i * 1.25)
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
                color = _palette_color(i / (POINTS - 2) + phase * 0.22)
                canvas.coords(seg, x0, ys[i], x1, ys[i + 1])
                canvas.itemconfigure(seg, fill=color)
        root.after(33, frame)

    def tick():
        if state["mode"] != "process":
            sec = int(time.monotonic() - started)
            canvas.itemconfigure(timer, text=f"{sec // 60}:{sec % 60:02d}")
        root.after(500, tick)

    frame()
    tick()
    root.after(MAX_SECONDS * 1000, root.destroy)

    root.update_idletasks()
    if not _keep_out_of_the_way(root):
        root.deiconify()

    root.mainloop()


if __name__ == "__main__":
    main()
