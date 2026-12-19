# -*- coding: utf-8 -*-
"""Компактный индикатор записи.

Узкая плашка по центру внизу: медленная плавная звуковая волна, таймер и
маленький крестик, чтобы закрыть плашку (и заодно остановить запись).
Запускается из dictate.py на старте записи и закрывается на стопе.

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
WAVE_LEFT = (176, 220, 255)
WAVE_RIGHT = (255, 255, 255)
TRANS = "#010203"

POINTS = 40             # точек в линии волны
WAVE_X0, WAVE_X1 = 14, 128
WAVE_MID = H / 2
WAVE_AMP = 9


def _mix(c1, c2, t):
    return "#%02x%02x%02x" % tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))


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
    """Рабочая область монитора, на котором сейчас курсор.

    На нескольких экранах плашку нужно показывать там, где человек работает,
    а не на основном мониторе. Координаты — физические пиксели (до этого
    включаем DPI-awareness, иначе на масштабировании 125% окно уедет).
    """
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


def _stop_file_from_args():
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--stop-file" and i + 1 < len(args):
            return args[i + 1]
    return None


def main():
    stop_file = _stop_file_from_args()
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

    # волна: короткие отрезки с плавным переливом цвета
    segs = []
    for i in range(POINTS - 1):
        color = _mix(WAVE_LEFT, WAVE_RIGHT, i / (POINTS - 2))
        segs.append(canvas.create_line(0, 0, 0, 0, fill=color, width=2,
                                       capstyle="round"))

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
    started = time.monotonic()

    def frame():
        nonlocal phase
        phase += 0.028          # очень медленное «дыхание» волны
        ys = []
        for i in range(POINTS):
            t = i / (POINTS - 1)
            env = math.sin(math.pi * t) ** 0.7
            ys.append(WAVE_MID + WAVE_AMP * env * math.sin(
                6.28318 * (t * 1.6) - phase * 1.9
            ))
        for i, seg in enumerate(segs):
            x0 = WAVE_X0 + (WAVE_X1 - WAVE_X0) * i / (POINTS - 1)
            x1 = WAVE_X0 + (WAVE_X1 - WAVE_X0) * (i + 1) / (POINTS - 1)
            canvas.coords(seg, x0, ys[i], x1, ys[i + 1])
        root.after(40, frame)

    def tick():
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
